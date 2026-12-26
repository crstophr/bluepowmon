"""The service: polls the devices, runs the controller and alerts, delivers.

All timers use the injected monotonic clock; the wall clock only stamps
readings and events. The Store is used from the event-loop thread only.

The battery and the charger are polled by two separate loops, each with its own
alert engine, so a device that is offline or hung holds up nothing of the
other's. The only things they share are the Bluetooth scan (drivers/scan.py)
and alert delivery (HTTP only, never a device call).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import socket
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import replace
from typing import TypeVar

import httpx

from bluepowmon.alerts import (
    BATTERY_RULES,
    CHARGER_RULES,
    AlertEngine,
    AlertEvent,
    Context,
    Tier,
)
from bluepowmon.config import Config
from bluepowmon.controller import TEMP_RANGE_C, ChargeController, Command, Decision, Mode
from bluepowmon.drivers import BatteryDriver, DriverError
from bluepowmon.drivers.renogy import ChargerDriver
from bluepowmon.drivers.wattcycle import WriteRejected
from bluepowmon.notify import (
    HTTP_TIMEOUT_S,
    Dispatcher,
    LogNotifier,
    Notifier,
    NtfyNotifier,
    deadman_ping,
)
from bluepowmon.readings import BatteryReading, ChargerReading, ColdLimits
from bluepowmon.store import Store

log = logging.getLogger(__name__)

PRUNE_EVERY_S = 3600
TEMP_RISE_WINDOW_S = (30.0, 120.0)  # a previous reading this old gives a rate
LIMITS_REFRESH_S = 86400  # cold limits are read again once a day
LIMITS_RETRY_S = 3600  # after a failed daily re-read, try again this much later
SETTINGS_REFRESH_S = 86400  # each device's settings are snapshotted once a day
SETTINGS_RETRY_S = 3600  # after a failed settings snapshot, try again this much later
# Settings whose change raises an INFO note (the rest are stored only: battery
# DP 50 appears to carry live values). Battery: data points; charger: start
# registers of the blocks in CHARGER_SETTINGS_BLOCKS.
SETTINGS_WATCHED = {"battery": frozenset({1, 70}),
                    "charger": frozenset({0x000C, 0x0014, 0xE001, 0xE034})}
# the charger clock, registers 0xE022..0xE027 = indices 33..38 of the 0xE001
# block (as hex text, four characters per register), ignored when comparing
_CHARGER_CLOCK_BLOCK = 0xE001
_CHARGER_CLOCK_HEX = slice(33 * 4, 39 * 4)
SHUTDOWN_WRITE_ATTEMPTS = 3  # tries for the shutdown "charge on"...
SHUTDOWN_RETRY_S = 5.0  # ...this far apart
# TimeoutStopSec and TimeoutStartSec in deploy/bluepowmon.service are sized from
# these constants, DRIVER_TIMEOUT_S and HTTP_TIMEOUT_S (tests/test_deploy.py)
INTERNAL_ERROR_AFTER = 3  # consecutive failures of one poll stage raise internal_error
INTERNAL_ERROR_KEY = "internal_error"
UNQUEUED_MAX = 200  # events kept in memory while the outbox cannot be written
# direct sends per poll while the outbox cannot be written (each one is an ntfy
# request counted in the watchdog budget, tests/test_deploy.py)
DIRECT_SENDS_PER_POLL = 1
# Overall limit on one driver call. bleak bounds connect() but not start_notify
# or write_gatt_char; a hung BlueZ call must not stall the loop until the
# systemd watchdog kills the service (which would skip the shutdown "charge on").
# Changing it changes the stop/start budget in the unit (tests/test_deploy.py).
DRIVER_TIMEOUT_S = 45.0
# The "SOC 24 h ago" comparison only uses a reading within this long of the
# 24 h mark, so a gap in the data (service off, battery unreachable) is not
# read as a fall in charge.
SOC_LOOKBACK_GAP_S = 7200

T = TypeVar("T")

NO_DECISION = Decision(
    command=Command.NONE, wanted_on=None, cold_blocked=False, self_protecting=False,
    guard_active=False, calibrating=False, write_failed=False,
    write_undelivered=False, events=(),
)
# Placeholder until the battery's limits are read: comparisons with NaN are
# false, so no "expected cold charge" note is issued; the controller is not
# stepped at all until real limits are known.
UNKNOWN_LIMITS = ColdLimits(trip_c=math.nan, recover_c=math.nan)


def _discard_result(task: asyncio.Future) -> None:
    """Done-callback for an abandoned driver call: retrieve its outcome so
    asyncio does not log "exception was never retrieved"."""
    if not task.cancelled():
        task.exception()


def _comparable(device: str, address: int, raw: str) -> str:
    """Settings hex text with the charger clock blanked out."""
    if device == "charger" and address == _CHARGER_CLOCK_BLOCK:
        clock = raw[_CHARGER_CLOCK_HEX]
        return raw[:_CHARGER_CLOCK_HEX.start] + "0" * len(clock) + raw[_CHARGER_CLOCK_HEX.stop:]
    return raw


def _send_unix(addr: str, data: bytes) -> None:
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        raise OSError("AF_UNIX not supported here")
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.sendto(data, addr)


def sd_notify(
    message: str,
    env: Mapping[str, str] | None = None,
    send: Callable[[str, bytes], None] = _send_unix,
) -> bool:
    """Send a systemd notification if $NOTIFY_SOCKET is set; else do nothing."""
    addr = (os.environ if env is None else env).get("NOTIFY_SOCKET", "")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]  # abstract namespace
    try:
        send(addr, message.encode())
    except OSError as exc:
        log.debug("sd_notify failed: %r", exc)
        return False
    return True


def build_dispatcher(
    cfg: Config, store: Store, http: httpx.AsyncClient,
    wall: Callable[[], float] = time.time,
    mono: Callable[[], float] = time.monotonic,
) -> Dispatcher:
    notifiers: list[Notifier] = [LogNotifier()]
    if cfg.notify.ntfy_url:
        notifiers.append(NtfyNotifier(cfg.notify.ntfy_url, cfg.notify.ntfy_token, client=http))
    return Dispatcher(store, notifiers, wall=wall, mono=mono)


class Service:
    def __init__(
        self,
        cfg: Config,
        battery: BatteryDriver,
        charger: ChargerDriver | None,
        store: Store,
        dispatcher: Dispatcher,
        mono: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        http: httpx.AsyncClient | None = None,
        driver_timeout_s: float = DRIVER_TIMEOUT_S,
    ) -> None:
        self._cfg = cfg
        self._driver_timeout_s = driver_timeout_s
        # timed-out driver calls still running their cleanup; asyncio holds
        # tasks only weakly, so without this a hung one could be collected
        self._abandoned: set[asyncio.Future] = set()
        self._battery = battery
        self._charger = charger
        self._store = store
        self._dispatcher = dispatcher
        self._mono = mono
        self._wall = wall
        self._sleep = sleep
        self._http = http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        self._mode = Mode(cfg.control.mode)
        # raises ValueError for an unknown [alerts] key: fail at startup
        self._engine = AlertEngine(cfg.alerts, cfg.notify.urgent_repeat_s,
                                   saved=self._load_state("alerts"), rules=BATTERY_RULES)
        # before 2026-12-23 both devices' alerts were saved under "alerts"
        self._chg_engine = AlertEngine(
            cfg.alerts, cfg.notify.urgent_repeat_s,
            saved=self._load_state("alerts_charger") or self._load_state("alerts"),
            rules=CHARGER_RULES)
        self._charger_task: asyncio.Task | None = None
        # one loop at a time queues and sends alerts; never held during a device call
        self._delivery = asyncio.Lock()
        # best full capacity seen: loaded once, then raised by each new reading
        self._max_full_ah: float | None = None
        try:
            self._max_full_ah = store.max_full_ah()
        except Exception:
            log.exception("could not load the best full capacity; starting from none")
        self._limits: ColdLimits | None = None
        self._bat_new = False  # the latest battery reading was obtained in this poll
        # a charger reading the battery's alert rules (voltage mismatch) have not used
        self._chg_new = False
        self._limits_at: float | None = None  # monotonic time of the last good read
        self._limits_failed_at: float | None = None  # last failed daily re-read
        # per device: monotonic time of the last good settings snapshot, and of
        # the last failed attempt
        self._settings_at: dict[str, float] = {}
        self._settings_failed_at: dict[str, float] = {}
        self._controller: ChargeController | None = None
        self._started = mono()
        # last good readings and the monotonic time each was obtained
        self._bat: BatteryReading | None = None
        self._bat_at: float | None = None
        self._prev_bat: tuple[BatteryReading, float] | None = None
        self._chg: ChargerReading | None = None
        self._chg_at: float | None = None
        self._pre_command = False  # last battery reading predates a successful send
        self._last_decision: Decision | None = None  # last real controller decision
        self._awaiting: bool | None = None  # Charge MOS state sent, not yet reported
        self._deadman_at: float | None = None
        self._backlog_since: float | None = None  # monotonic; outbox first left non-empty
        self._pruned_at: float | None = None
        # consecutive failures of each poll stage, and the last exception of each
        self._stage_failures: dict[str, int] = {}
        self._stage_errors: dict[str, BaseException] = {}
        self._internal_sent_at: float | None = None  # internal_error active since/last repeat
        self._unqueued: list[AlertEvent] = []  # events whose enqueue failed, oldest first
        self._unqueued_since: float | None = None  # monotonic; first held a non-INFO event
        self._direct_sends_left = DIRECT_SENDS_PER_POLL  # reset at the start of each poll
        self._saved_state: dict[str, str] = {}  # last text written per state key

    # --- stage isolation -----------------------------------------------------

    @contextlib.contextmanager
    def _stage(self, name: str) -> Iterator[None]:
        """Isolate one poll stage: log any failure, count it, and carry on."""
        try:
            yield
        except Exception as exc:
            log.exception("%s failed", name)
            self._stage_failures[name] = self._stage_failures.get(name, 0) + 1
            self._stage_errors[name] = exc
        else:
            self._stage_failures[name] = 0

    # --- driver time limit ---------------------------------------------------

    async def _bounded(self, awaitable: Awaitable[T]) -> T:
        """Await a driver call for at most driver_timeout_s.

        On timeout the call is cancelled but not awaited (asyncio.wait_for would
        wait for the cancelled call to finish, and a hung cleanup would block us
        again) and DriverError is raised. The abandoned task's outcome is
        retrieved and discarded when it eventually finishes."""
        timeout = self._driver_timeout_s
        task = asyncio.ensure_future(awaitable)
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
        except BaseException:  # we were cancelled: do not leave the call running
            self._abandon(task)
            raise
        if not done:
            self._abandon(task)
            raise DriverError(f"timed out after {timeout:g} s")
        return task.result()

    def _abandon(self, task: asyncio.Future) -> None:
        """Cancel a driver call without waiting for it (its cleanup may hang
        too), keeping a reference until it finishes."""
        task.cancel()
        self._abandoned.add(task)
        task.add_done_callback(self._abandoned.discard)
        task.add_done_callback(_discard_result)

    # --- persistence ---------------------------------------------------------

    def _load_state(self, key: str) -> dict | None:
        text = self._store.get_state(key)
        if text is None:
            return None
        try:
            saved = json.loads(text)
        except ValueError:
            log.warning("ignoring unreadable saved %s state", key)
            return None
        return saved if isinstance(saved, dict) else None

    def _save_state(self, key: str, text: str) -> None:
        """Write a state value only when it differs from the last one written
        (a failed write is not recorded, so it is retried next poll)."""
        if self._saved_state.get(key) == text:
            return
        self._store.set_state(key, text)
        self._saved_state[key] = text

    # --- polling -------------------------------------------------------------

    async def poll_once(self) -> None:
        """Both devices once, one after the other (run() polls them separately)."""
        await self.poll_charger()
        await self.poll_battery()

    async def poll_charger(self) -> None:
        """Everything that needs only the charger: read, store, alerts, settings."""
        if self._charger is None:
            return
        new_chg = await self._read_charger()
        mono, wall = self._mono(), self._wall()
        with self._stage("store charger"):
            if new_chg is not None:
                self._store.add_charger(new_chg)
        events: list[AlertEvent] = []
        with self._stage("charger alerts"):
            ctx = replace(self._context(mono, wall, NO_DECISION), battery=None, charger=new_chg)
            events = self._chg_engine.evaluate(ctx)
        # sent before the settings read, which can take as long as the time limit
        await self._deliver_charger(events)
        if self._settings_due("charger"):
            notes = await self._snapshot_device("charger", self._read_charger_settings)
            if notes:
                await self._deliver_charger(notes)

    async def _deliver_charger(self, events: list[AlertEvent]) -> None:
        async with self._delivery:
            self._direct_sends_left = DIRECT_SENDS_PER_POLL
            with self._stage("enqueue charger"):
                await self._enqueue(events)
            with self._stage("persist charger alerts"):
                self._save_state("alerts_charger", json.dumps(self._chg_engine.snapshot()))
            if events:
                with self._stage("flush charger"):
                    await self._flush(self._mono())

    async def poll_battery(self) -> None:
        """Everything else: battery, controller, its alerts, housekeeping."""
        if self._limits is None:
            await self._read_limits()
        elif self._limits_refresh_due():
            await self._refresh_limits()
        new_bat = await self._read_battery()
        self._bat_new = new_bat is not None
        mono, wall = self._mono(), self._wall()

        with self._stage("store battery"):
            if new_bat is not None:
                self._store.add_battery(new_bat)
        with self._stage("store prune"):
            if self._pruned_at is None or mono - self._pruned_at >= PRUNE_EVERY_S:
                self._pruned_at = mono
                self._store.prune(wall, keep_days=self._cfg.keep_days)

        decision = self._held_decision()
        with self._stage("controller"):
            decision = await self._control(mono, wall)
        with self._stage("persist controller"):
            if self._controller is not None:
                self._save_state("controller", json.dumps(self._controller.snapshot()))

        events: list[AlertEvent] = []
        with self._stage("alerts"):
            events = self._engine.evaluate(self._context(mono, wall, decision))
        self._chg_new = False
        # after the controller and alerts, so a slow or failing settings read
        # never delays control; its notes still go out with this poll's events
        if self._settings_due("battery"):
            events = [*events,
                      *await self._snapshot_device("battery", self._read_battery_settings)]
        async with self._delivery:
            await self._deliver_battery(events, mono, wall)
        with self._stage("dead-man"):
            await self._deadman(mono)

    async def _deliver_battery(self, events: list[AlertEvent], mono: float, wall: float) -> None:
        self._direct_sends_left = DIRECT_SENDS_PER_POLL
        # queue before saving alert state: an alert recorded as active must not
        # be lost because its event could not be stored
        with self._stage("enqueue"):
            await self._enqueue(events)
        with self._stage("persist alerts"):
            self._save_state("alerts", json.dumps(self._engine.snapshot()))
        internal = self._internal_error_event(mono, wall)
        if internal is not None:
            try:
                await self._enqueue([internal])
            except Exception:
                log.exception("enqueue internal_error failed")  # sent directly instead
        with self._stage("flush"):
            await self._flush(mono)

    async def _enqueue(self, events: list[AlertEvent]) -> None:
        """Queue events left over from earlier polls, then these, one at a time.
        If the outbox cannot be written, keep the unqueued ones in memory for the
        next poll, send up to the poll's remaining DIRECT_SENDS_PER_POLL of the
        non-INFO ones directly (urgent before warning, then oldest first), and
        re-raise. An event every notifier accepted directly is not kept (it
        would be delivered twice); INFO events, refused ones and ones over the
        budget are (a duplicate beats a lost alert)."""
        pending = self._unqueued + events
        self._unqueued = []
        try:
            for i, e in enumerate(pending):
                try:
                    self._dispatcher.enqueue([e])
                except Exception:
                    kept = pending[i:][-UNQUEUED_MAX:]
                    self._unqueued = kept
                    # stable sort: urgent first, list order (oldest first) within a tier
                    eligible = sorted((k for k in kept if k.tier is not Tier.INFO),
                                      key=lambda k: k.tier is not Tier.URGENT)
                    # with DIRECT_SENDS_PER_POLL > 1, update _unqueued inside this loop
                    # so a cancellation mid-loop cannot re-send an accepted event
                    for k in eligible[:max(0, self._direct_sends_left)]:
                        self._direct_sends_left -= 1
                        if await self._dispatcher.send_now(k):
                            kept = [x for x in kept if x is not k]
                    self._unqueued = kept
                    raise
        finally:
            # how long an alert has been held in memory, for the dead-man check
            if not any(k.tier is not Tier.INFO for k in self._unqueued):
                self._unqueued_since = None
            elif self._unqueued_since is None:
                self._unqueued_since = self._mono()

    def _internal_error_event(self, mono: float, wall: float) -> AlertEvent | None:
        """internal_error, built here rather than in the alert engine: raised when
        a stage has failed INTERNAL_ERROR_AFTER polls in a row, repeated while
        any stage still has, cleared when none has."""
        failing = [n for n, c in self._stage_failures.items() if c >= INTERNAL_ERROR_AFTER]
        if not failing:
            if self._internal_sent_at is None:
                return None
            self._internal_sent_at = None
            return AlertEvent(wall=wall, key=INTERNAL_ERROR_KEY, tier=Tier.URGENT,
                              kind="cleared", message="Cleared: internal error")
        if self._internal_sent_at is None:
            kind = "raised"
        elif mono - self._internal_sent_at >= self._cfg.notify.urgent_repeat_s:
            kind = "repeat"
        else:
            return None
        self._internal_sent_at = mono
        name = failing[0]
        return AlertEvent(wall=wall, key=INTERNAL_ERROR_KEY, tier=Tier.URGENT, kind=kind,
                          message=f"Internal error in {name}: {self._stage_errors[name]!r}")

    async def _read_limits(self) -> None:
        try:
            self._limits = await self._bounded(self._battery.read_cold_limits())
        except DriverError as exc:
            log.warning("cold limits not read yet: %s", exc)
            return
        except Exception:
            log.exception("cold limits read failed")
            return
        self._limits_at = self._mono()
        log.info("battery cold limits: trip %.1f C, recover %.1f C",
                 self._limits.trip_c, self._limits.recover_c)
        self._controller = ChargeController(self._cfg.control, self._limits,
                                            saved=self._load_state("controller"))

    def _limits_refresh_due(self) -> bool:
        mono = self._mono()
        if self._limits_at is not None and mono - self._limits_at < LIMITS_REFRESH_S:
            return False
        return self._limits_failed_at is None or mono - self._limits_failed_at >= LIMITS_RETRY_S

    async def _refresh_limits(self) -> None:
        """Daily re-read of the cold limits. Not a counted stage: a battery that
        is merely unreachable must not raise internal_error. A failed read keeps
        the old limits and is tried again LIMITS_RETRY_S later."""
        try:
            new = await self._bounded(self._battery.read_cold_limits())
        except DriverError as exc:
            self._limits_failed_at = self._mono()
            log.warning("cold limits re-read failed, keeping the old ones: %s", exc)
            return
        except Exception:
            self._limits_failed_at = self._mono()
            log.exception("cold limits re-read failed, keeping the old ones")
            return
        self._limits_at = self._mono()
        self._limits_failed_at = None
        if new == self._limits:
            return
        log.info("battery cold limits changed: trip %.1f C, recover %.1f C",
                 new.trip_c, new.recover_c)
        self._limits = new
        if self._controller is not None:
            self._controller.set_limits(new)

    # --- settings snapshots ----------------------------------------------------

    def _settings_due(self, device: str) -> bool:
        mono = self._mono()
        at = self._settings_at.get(device)
        if at is not None and mono - at < SETTINGS_REFRESH_S:
            return False
        failed = self._settings_failed_at.get(device)
        return failed is None or mono - failed >= SETTINGS_RETRY_S

    async def _read_battery_settings(self) -> dict[int, str]:
        values = await self._bounded(self._battery.read_settings())
        return {dp: payload.hex() for dp, payload in values.items()}

    async def _read_charger_settings(self) -> dict[int, str]:
        assert self._charger is not None
        values = await self._bounded(self._charger.read_settings())
        return {start: "".join(f"{r:04x}" for r in regs) for start, regs in values.items()}

    async def _snapshot_device(
        self, device: str, read: Callable[[], Awaitable[dict[int, str]]]
    ) -> list[AlertEvent]:
        """Daily settings snapshot of one device, after its alert evaluation.
        Not a counted stage: a failure (device or database) is logged, retried
        SETTINGS_RETRY_S later, and never touches control or alerts. Returns
        INFO notes for watched settings that changed."""
        try:
            values = await read()
            previous = self._store.latest_settings(device)
            self._store.add_settings(self._wall(), device, values)
        except DriverError as exc:
            self._settings_failed_at[device] = self._mono()
            log.warning("%s settings not read: %s", device, exc)
            return []
        except Exception:
            self._settings_failed_at[device] = self._mono()
            log.exception("%s settings snapshot failed", device)
            return []
        self._settings_at[device] = self._mono()
        self._settings_failed_at.pop(device, None)
        wall = self._wall()
        notes = []
        for address in sorted(values):
            old = previous.get(address)
            if address not in SETTINGS_WATCHED[device] or old is None:
                continue
            if _comparable(device, address, old) != _comparable(device, address, values[address]):
                log.info("%s setting %#06x changed: %s -> %s",
                         device, address, old, values[address])
                notes.append(AlertEvent(wall=wall, key="settings_changed", tier=Tier.INFO,
                                        kind="note",
                                        message=f"{device} setting {address:#06x} changed"))
        return notes

    async def _read_battery(self) -> BatteryReading | None:
        try:
            r = await self._bounded(self._battery.read())
        except DriverError as exc:
            log.warning("battery read failed: %s", exc)
            return None
        except Exception:
            log.exception("battery read failed")
            return None
        now = self._mono()
        if self._bat is not None and self._bat_at is not None:
            self._prev_bat = (self._bat, self._bat_at)
        self._bat, self._bat_at = r, now
        self._pre_command = False
        if self._max_full_ah is None or r.full_ah > self._max_full_ah:
            self._max_full_ah = r.full_ah
        if self._awaiting is not None and r.charge_mos_on == self._awaiting:
            self._awaiting = None  # confirmed
        return r

    async def _read_charger(self) -> ChargerReading | None:
        if self._charger is None:
            return None
        try:
            r = await self._bounded(self._charger.read())
        except DriverError as exc:
            log.warning("charger read failed: %s", exc)
            return None
        except Exception:
            log.exception("charger read failed")
            return None
        self._chg, self._chg_at = r, self._mono()
        self._chg_new = True
        return r

    def _battery_age(self, mono: float) -> float | None:
        return None if self._bat_at is None else mono - self._bat_at

    def _held_decision(self) -> Decision:
        """Decision for alerts when the controller is not stepped: the last real
        one without its command or events, so flag-based alerts do not flap.
        NO_DECISION only before the controller has ever stepped."""
        if self._last_decision is None:
            return NO_DECISION
        return replace(self._last_decision, command=Command.NONE, events=())

    async def _control(self, mono: float, wall: float) -> Decision:
        if self._controller is None or self._pre_command:
            return self._held_decision()
        d = self._controller.step(mono, wall, self._mode, self._bat, self._battery_age(mono))
        self._last_decision = d
        if (
            d.write_failed
            or d.write_undelivered
            or (d.wanted_on is not None and d.wanted_on != self._awaiting)
        ):
            self._awaiting = None  # gave up, slowed down, or no longer wanted
        if d.command is Command.NONE:
            return d
        on = d.command is Command.CHARGE_ON
        self._awaiting = on
        if not self._cfg.control.allow_writes:
            log.info("would send %s (allow_writes = false)", d.command.name)
            self._controller.confirm_sent(self._mono(), d.command, ok=False)
            return d  # write_failed is masked for dry runs in _context
        try:
            await self._bounded(self._battery.set_charge_mos(on))
        except WriteRejected as exc:
            # the battery got it and said no: that uses up an attempt
            log.warning("%s rejected by the battery: %r", d.command.name, exc)
            self._controller.confirm_sent(self._mono(), d.command, ok=False, delivered=True)
            return d
        except Exception as exc:
            log.warning("%s not delivered: %r", d.command.name, exc)
            self._controller.confirm_sent(self._mono(), d.command, ok=False, delivered=False)
            return d
        log.info("sent %s", d.command.name)
        self._controller.confirm_sent(self._mono(), d.command, ok=True)
        self._pre_command = True
        return d

    def _context(self, mono: float, wall: float, decision: Decision) -> Context:
        if not self._cfg.control.allow_writes:
            decision = replace(decision, write_failed=False)
        since_start = mono - self._started
        bat_age = self._battery_age(mono)
        chg_age = None if self._chg_at is None else mono - self._chg_at
        # alerts see a reading only in the poll that obtained it: a reading that
        # was not refreshed would advance hold timers on one old sample
        fresh_bat = self._bat_new
        fresh_chg = self._chg_new
        return Context(
            mono=mono,
            wall=wall,
            mode=self._mode,
            battery=self._bat if fresh_bat else None,
            battery_age_s=since_start if bat_age is None else bat_age,
            charger=self._chg if fresh_chg else None,
            charger_age_s=since_start if chg_age is None else chg_age,
            decision=decision,
            limits=self._limits or UNKNOWN_LIMITS,
            soc_24h_ago=self._soc_24h_ago(wall),
            cell_temp_rise_per_min=self._temp_rise_per_min(mono),
            max_full_ah=self._max_full_ah,
            charger_enabled=self._charger is not None,
            shore_power_in_storage=self._cfg.control.shore_power_in_storage,
        )

    def _soc_24h_ago(self, wall: float) -> int | None:
        """SoC about 24 h ago, or None if the history cannot be read (the other
        alert rules must still run)."""
        try:
            return self._store.soc_at_or_before(wall - 86400, SOC_LOOKBACK_GAP_S)
        except Exception:
            log.exception("could not read the SoC of 24 h ago; skipping that rule")
            return None

    def _temp_rise_per_min(self, mono: float) -> float | None:
        """Cell temperature change per minute between the last two readings; None
        when the latest is stale, the gap is outside TEMP_RISE_WINDOW_S, or either
        temperature is implausible."""
        if not self._bat_new:  # a rate is evidence only once, from the poll that made it
            return None
        if self._prev_bat is None or self._bat is None or self._bat_at is None:
            return None
        if mono - self._bat_at > self._cfg.control.temp_max_age_s:
            return None
        prev, at = self._prev_bat
        gap = self._bat_at - at
        lo, hi = TEMP_RISE_WINDOW_S
        if not lo <= gap <= hi:
            return None
        now_t, prev_t = self._bat.cell_temp_c, prev.cell_temp_c
        lo_t, hi_t = TEMP_RANGE_C
        if now_t is None or prev_t is None:
            return None
        if not (lo_t <= now_t <= hi_t and lo_t <= prev_t <= hi_t):
            return None
        return (now_t - prev_t) / (gap / 60.0)

    async def _flush(self, mono: float) -> None:
        """Flush the outbox and track how long it has been non-empty."""
        try:
            await self._dispatcher.flush()
        finally:
            try:
                backlog = self._dispatcher.backlog()
            except Exception:
                log.exception("outbox count failed")
                backlog = 1 if self._backlog_since is not None else 0
            if backlog == 0:
                self._backlog_since = None
            elif self._backlog_since is None:
                self._backlog_since = mono

    async def _deadman(self, mono: float) -> None:
        cfg = self._cfg.notify
        if not cfg.deadman_url:
            return
        if self._deadman_at is not None and mono - self._deadman_at < cfg.deadman_interval_s:
            return
        self._deadman_at = mono
        url = cfg.deadman_url
        if cfg.deadman_fail_suffix and self._alerts_lost(mono):
            url += cfg.deadman_fail_suffix
        await deadman_ping(url, self._http)

    def _alerts_lost(self, mono: float) -> bool:
        """Alerts are not getting through: the outbox has been stuck, an alert
        was dropped for good recently, or one has been held in memory, for
        longer than deadman_fail_after_s."""
        limit = self._cfg.notify.deadman_fail_after_s
        if self._backlog_since is not None and mono - self._backlog_since > limit:
            return True
        dropped = self._dispatcher.last_drop_at
        if dropped is not None and mono - dropped < limit:
            return True
        return self._unqueued_since is not None and mono - self._unqueued_since > limit

    # --- loop and shutdown ---------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        if self._charger is not None:
            self._charger_task = asyncio.create_task(self._charger_loop(stop))
        try:
            await self._battery_loop(stop)
        finally:
            stop.set()  # the charger loop ends after its poll; shutdown() waits for it

    async def _charger_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            started = self._mono()
            try:
                await self.poll_charger()
            except Exception:
                log.exception("charger poll failed")
            await self._wait(
                max(0.0, self._cfg.poll.interval_s - (self._mono() - started)), stop)

    async def _finish_charger(self) -> None:
        """Let the charger poll in progress end, for at most driver_timeout_s:
        breaking off a BT-2 connection may be what makes the module hang."""
        task = self._charger_task
        if task is None:
            return
        done, _ = await asyncio.wait({task}, timeout=self._driver_timeout_s)
        if not done:
            task.cancel()
            await asyncio.wait({task}, timeout=1.0)

    async def _close_charger(self) -> None:
        """End a held-open charger connection cleanly; never fails shutdown."""
        if self._charger is None:
            return
        try:
            await self._bounded(self._charger.close())
        except Exception:
            log.warning("charger close failed", exc_info=True)

    async def _battery_loop(self, stop: asyncio.Event) -> None:
        ready = False
        while not stop.is_set():
            started = self._mono()
            await self.poll_battery()
            if not ready:
                sd_notify("READY=1")
                ready = True
            sd_notify("WATCHDOG=1")
            poll = self._cfg.poll
            interval = poll.verify_interval_s if self._awaiting is not None else poll.interval_s
            await self._wait(max(0.0, interval - (self._mono() - started)), stop)

    async def _wait(self, delay: float, stop: asyncio.Event) -> None:
        """Sleep for delay, returning early if stop is set."""
        sleeper = asyncio.ensure_future(self._sleep(delay))
        stopper = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({sleeper, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (sleeper, stopper):
                t.cancel()
            await asyncio.gather(sleeper, stopper, return_exceptions=True)

    async def shutdown(self) -> None:
        """One fresh reading, charge on if warm (honours allow_writes), flush."""
        new_bat = await self._read_battery()
        with self._stage("store battery"):
            if new_bat is not None:
                self._store.add_battery(new_bat)
        with self._stage("shutdown command"):
            if self._controller is not None:
                mono = self._mono()
                reading = self._bat
                if self._pre_command and reading is not None and self._awaiting is not None:
                    # an acked command has not been seen in a reading yet: judge
                    # by the state last commanded, not the pre-send reading
                    reading = replace(reading, charge_mos_on=self._awaiting)
                cmd = self._controller.shutdown_command(reading, self._battery_age(mono))
                if cmd is Command.CHARGE_ON:
                    if self._cfg.control.allow_writes:
                        await self._shutdown_charge_on()
                    else:
                        log.info("shutdown: would send CHARGE_ON (allow_writes = false)")
        # the battery is safe first; only then wait for the charger
        with self._stage("finish charger"):
            await self._finish_charger()
        with self._stage("close charger"):
            await self._close_charger()
        with self._stage("flush"):
            async with self._delivery:
                await self._dispatcher.flush()
        with self._stage("close http"):
            await self._http.aclose()

    async def _shutdown_charge_on(self) -> None:
        for attempt in range(1, SHUTDOWN_WRITE_ATTEMPTS + 1):
            try:
                await self._bounded(self._battery.set_charge_mos(True))
            except Exception as exc:
                log.warning("shutdown: CHARGE_ON attempt %d/%d not delivered: %r",
                            attempt, SHUTDOWN_WRITE_ATTEMPTS, exc)
                if attempt < SHUTDOWN_WRITE_ATTEMPTS:
                    await self._sleep(SHUTDOWN_RETRY_S)
                continue
            log.info("shutdown: sent CHARGE_ON")
            return
        log.error("shutdown: CHARGE_ON not delivered; charging may stay off")
