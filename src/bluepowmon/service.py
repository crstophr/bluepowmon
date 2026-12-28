"""The service: runs a monitor per device, and what they share.

Every battery and charger has a DeviceMonitor (monitor.py) with a loop of its own.
Beside them run a delivery loop (alerts out, dead-man ping)
and a heartbeat for systemd. All timers use the injected monotonic clock; the wall
clock only stamps readings and events. The Store is used from the event-loop
thread only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import socket
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterator,
    Mapping,
)
from dataclasses import dataclass, replace
from typing import Any, cast

import httpx

from bluepowmon import clock
from bluepowmon.adapter import Adapter, NoAdapter
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config, Device
from bluepowmon.delivery import Delivery
from bluepowmon.drivers import BatteryDriver, ChargerDriver, Driver, normal_address
from bluepowmon.monitor import (
    DRIVER_TIMEOUT_S,
    POLL_CALLS,
    BatteryMonitor,
    ChargerMonitor,
    DeviceBusy,
    DeviceMonitor,
    Runtime,
    Stages,
    state_key,
    wait_first,
)
from bluepowmon.notify import (
    HTTP_TIMEOUT_S,
    Dispatcher,
    LogNotifier,
    Notifier,
    NtfyNotifier,
    deadman_ping,
)
from bluepowmon.options import (
    CHARGING,
    RESERVED_KEYS,
    apply_device,
    apply_service,
    device_settings,
    service_settings,
    valid_overrides,
)
from bluepowmon.radio import Radio
from bluepowmon.recovery import PAUSE_MAX_S, STATE_KEY, Restarter
from bluepowmon.safety import DONE_KEY, OPTIONS_KEY, Kept, Sidecar
from bluepowmon.service_alerts import ServiceAlerts
from bluepowmon.settings import Setting, Value
from bluepowmon.store import Store

log = logging.getLogger(__name__)

INTERNAL_ERROR_AFTER = 3  # consecutive failures of one poll stage raise internal_error
INTERNAL_ERROR_KEY = "internal_error"
DATABASE_KEY = "database_unavailable"
NOT_KEPT_KEY = "state_not_kept"
KEPT_UNREAD_KEY = "kept_options_unread"
MODE_CHANGED_KEY = "mode_changed_back"
STUCK_KEY = "kept_file_not_removed"
# systemd is told every HEARTBEAT_S that all is well. While starting and stopping,
# which take longer the more devices there are, each heartbeat also asks for
# EXTEND_S more, so the limits in deploy/bluepowmon.service fit any number of
# devices (tests/test_deploy.py).
HEARTBEAT_S = 30
EXTEND_S = 180
STALL_MARGIN_S = 60
BLOCKED_MAX_S = 3600  # for so long at most still_alive() speaks for the event loop
DEADMAN_MISSED = 3  # without a ping that got through for so many intervals, that is a fault
DELIVERY_END_S = 60  # at shutdown, for the delivery round in progress and for the last one

SERVICE = "service"  # target of the options that belong to no device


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


@contextlib.contextmanager
def still_alive() -> Iterator[None]:
    """Around work that can block the event loop for minutes, as the conversion of an old
    database does: tell systemd meanwhile, from a thread, what the heartbeat would. Else it
    ends the service in the middle and starts it again, for ever."""
    done = threading.Event()

    def tell() -> None:
        for _ in range(int(BLOCKED_MAX_S / HEARTBEAT_S)):
            if done.wait(HEARTBEAT_S):
                return
            sd_notify("WATCHDOG=1")
            sd_notify(f"EXTEND_TIMEOUT_USEC={EXTEND_S * 1_000_000}")

    thread = threading.Thread(target=tell, name="still alive", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def build_dispatcher(
    cfg: Config, store: Store, http: httpx.AsyncClient,
    wall: Callable[[], float] = time.time,
    mono: Callable[[], float] = time.monotonic,
) -> Dispatcher:
    notifiers: list[Notifier] = [LogNotifier()]
    if cfg.notify.ntfy_url:
        notifiers.append(NtfyNotifier(cfg.notify.ntfy_url, cfg.notify.ntfy_token, client=http))
    return Dispatcher(store, notifiers, wall=wall, mono=mono)


def _controllable(driver: Driver) -> bool:
    return isinstance(driver, BatteryDriver) and driver.controls_charge


@dataclass(frozen=True)
class Failing:
    """A stage that has failed INTERNAL_ERROR_AFTER times in a row."""

    stage: str  # with the device, if there are several
    error: BaseException  # the last one
    age_s: float  # since the first one


class Service:
    def __init__(
        self,
        cfg: Config,
        drivers: Mapping[str, Driver],
        store: Store,
        dispatcher: Dispatcher,
        mono: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        http: httpx.AsyncClient | None = None,
        driver_timeout_s: float = DRIVER_TIMEOUT_S,
        database_error: str | None = None,
        being_replaced: bool = False,
        changed: Collection[tuple[str, str]] = (),
        adapter: Adapter | None = None,
        boot_id: Callable[[], str | None] | None = None,
    ) -> None:
        """drivers: one per enabled device, by device name.
        database_error: why the database could not be opened. ``store`` is then one in
        memory, until database_returned(), with what could be saved of a damaged one.
        being_replaced: it is damaged, and the Keeper begins with that at once. So it raises
        the alert only if that fails.
        changed: (target, key) of the options in ``store`` that an earlier run changed; the
        others were not known to it.
        adapter: None does nothing.
        boot_id: asked once; None: clock.read_boot_id."""
        self.database_error = database_error
        # the options in the database have not been seen in this run
        self.saved_options_due = (
            database_error is not None
            and (bool(changed) or store.get_state(OPTIONS_KEY) is None))
        # monotonic; see database_away_s and options_unread_s
        self._database_left_at = None if database_error is None else mono()
        self._options_unread_at: float | None = None
        # kept by the Keeper: "last_good", "last_failed" (times) and "error"; None: no
        # backups. "restored": see Keeper
        self.backup: dict[str, Any] | None = None
        # likewise: devices whose hourly summaries cannot be made, with "since" and "error"
        self.summaries_failing: dict[str, dict[str, Any]] = {}
        self._changed = set(changed)  # options changed while it is away
        self._changed_here: set[tuple[str, str]] = set()  # of those, the ones of this run
        # --- see keep_safe
        self._sidecar: Sidecar | None = None  # None: there is no place for one
        self._kept_there = False  # there is a file, which the database must end
        self._kept_id: str | None = None  # its id, if known
        self._kept_tried: Kept | None = None  # what was written last, or failed to be
        self._kept_failed = False  # that failed
        self._end_failed = False  # the last try to end it
        # it is of no use any more, but could not be removed
        self._kept_stuck = False
        self._kept_batteries: tuple[str, ...] = ()  # those of an earlier run, see Kept
        # what that left, while this run has not had the database; see Kept.base
        self._carried: Kept | None = None
        self._kept_unread = False  # see kept_options_unread
        # see kept_options_unread, _show_changed_back and options_lost
        self.mode_unsure: set[str] = set()
        # --- see options_lost
        self._all_lost = False  # the saved options, or
        self.modes_lost: set[str] = set()  # the saved mode of these batteries
        self._lost_untold = False
        self._lost_at = 0.0  # monotonic
        # the modes in force that came from an old file, until the saved ones apply
        self._outdated_modes: dict[str, str] = {}
        self._changed_back: dict[str, tuple[str, str]] = {}  # (from, to) of these batteries
        self._taking_over = False  # see database_returned
        self._file = cfg  # as in the config file; options are always applied to this
        self._store = store
        self._mono = mono
        self._wall = wall
        self._sleep = sleep
        self._http = http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        saved = self._load_options()
        self._options = valid_overrides(cfg, saved.pop(SERVICE, None))
        options = {d.name: self._usable(d, drivers[d.name], saved.pop(d.name, None))
                   for d in cfg.devices if d.config.enabled and d.name in drivers}
        for target, values in {SERVICE: self._options, **options}.items():
            if values:
                log.info("%s: options changed from the config file: %s", target, values)
        # saved but not in force: those of devices that may come back, and what could
        # not be read at the start (see _save_options)
        self._unused_options = saved
        if saved:
            log.warning("saved options kept but not used, no such device enabled: %s",
                        ", ".join(sorted(saved)))
        # the config in force: the file with all options applied
        self.config = cfg = replace(
            apply_service(cfg, self._options) if self._options else cfg,
            devices=tuple(self._effective(d, drivers[d.name], options[d.name])
                          if options.get(d.name) else d for d in cfg.devices))
        self.delivery = Delivery(dispatcher, store, mono)
        self._rt = Runtime(
            store=store, post=self.delivery.post, radio=Radio(cfg.poll.max_parallel, sleep),
            poll=cfg.poll, urgent_repeat_s=cfg.notify.urgent_repeat_s, mono=mono, wall=wall,
            sleep=sleep, driver_timeout_s=driver_timeout_s, save_options=self._save_options,
            keep_safe=self.keep_safe, adapter=adapter or NoAdapter(),
            saved_state_lost=database_error is not None,
            boot_id=(boot_id or clock.read_boot_id)())
        # every enabled device by name, batteries first
        self.devices: dict[str, DeviceMonitor] = {}
        batteries, chargers = cfg.enabled("battery"), cfg.enabled("charger")
        for d in batteries:
            self.devices[d.name] = BatteryMonitor(
                d, cast(BatteryDriver, drivers[d.name]), self._rt, len(batteries) > 1,
                options=options[d.name])
        for d in chargers:
            self.devices[d.name] = ChargerMonitor(
                d, cast(ChargerDriver, drivers[d.name]), self._rt, len(chargers) > 1,
                battery=cast("BatteryMonitor | None", self.devices.get(d.battery)),
                options=options[d.name], allow_writes=cfg.control.allow_writes)
        self.stages = Stages(mono=mono)
        self._tasks: dict[str, asyncio.Task] = {}  # the loop of each device
        self._operations: set[asyncio.Task] = set()  # see run_operation
        self._delivering: asyncio.Task | None = None
        self._dispatcher = dispatcher
        self._delivered_at = mono()  # when the last delivery round ended
        self._deadman_at: float | None = None
        self._deadman_ok_at: float | None = None  # the last one that got through
        self._deadman_failure: str | None = None  # why the last one did not
        self._begun = mono()
        self._internal_sent_at: float | None = None  # internal_error active since/last repeat
        self._stalled: frozenset[str] = frozenset()  # as last logged
        self.alerts = ServiceAlerts(
            self.post, mono, wall, lambda: self.config.notify.urgent_repeat_s)
        # None: there is no adapter that could be restarted
        self._restarter: Restarter | None = None
        if adapter is not None and not isinstance(adapter, NoAdapter):
            self._restarter = Restarter(
                self, self._rt, cfg.bluetooth, adapter, self._saved_recovery())
            self._rt.polled = self._restarter.polled
        if self.saved_options_due:
            log.warning("the saved mode and options could not be read, the config file applies: "
                        "the database cannot be opened: %s", database_error)
        if database_error is not None and not being_replaced:
            self.database_unavailable(database_error)
        if self._options_unread:
            self._post_options_unread()
        self._tell_lost(self._changed)

    @property
    def batteries(self) -> list[BatteryMonitor]:
        return [m for m in self.devices.values() if isinstance(m, BatteryMonitor)]

    @property
    def chargers(self) -> list[ChargerMonitor]:
        return [m for m in self.devices.values() if isinstance(m, ChargerMonitor)]

    # --- options -----------------------------------------------------------------

    def _load_options(self) -> dict[str, Any]:
        """The saved overrides, unchecked. Without them the service still starts, but
        must not overwrite them: ``_options_unread``."""
        self._options_unread = False
        for _ in range(2):
            try:
                found = self._read_options()
            except Exception as exc:
                error = exc
            else:
                self._options_unread_at = None
                return found
        log.warning("saved options could not be read, the config file applies: %r", error)
        self._note_unread()
        return {}

    def _note_unread(self) -> None:
        self._options_unread = True
        if self._options_unread_at is None:
            self._options_unread_at = self._mono()

    @property
    def options_unread_s(self) -> float | None:
        """For how long the options in force may not be the saved ones, because those could
        not be read, or None. A change saves them with it, but they are only in force after
        the next start, or when each has been set. Without a database it is None too: that is
        told by itself."""
        if (self.database_error is not None or self._options_unread_at is None
                or not (self._options_unread or self.waiting_options())):
            return None
        return self._mono() - self._options_unread_at

    def waiting_options(self) -> list[tuple[str, str]]:
        """(target, key) of the options that are saved but not in force, although there is
        such an option; as far as that has been read, see _options_unread."""
        found = []
        for target in (SERVICE, *self.devices):
            saved = self._unused_options.get(target)
            if isinstance(saved, dict) and saved:
                found += [(target, s.key) for s in self._settings(target) if s.key in saved]
        return found

    def may_confirm(self, target: str, key: str) -> bool:
        """Whether the saved value of an option may be another one than that in force. Then
        setting the present value says that it is right, and so does removing an override
        that is not in force. While the database is away, what an earlier run left in the file
        may be older than what the database has; but not what has been set in this run."""
        if self.database_error is not None and (target, key) in self._changed_here:
            return False
        return (self.saved_options_due or self._options_unread or self._carried is not None
                or (target, key) in self.waiting_options()
                or (key == "mode" and target in self.mode_unsure))

    def mode_may_differ(self, name: str) -> bool:
        """For a battery with a mode: whether the one in force is perhaps not the last set."""
        return _controllable(self.devices[name].driver) and self.may_confirm(name, "mode")

    def _settings(self, target: str) -> tuple[Setting, ...]:
        if target == SERVICE:
            return service_settings()
        monitor = self.devices[target]
        return device_settings(monitor.device, _controllable(monitor.driver))

    def _post_options_unread(self) -> None:
        self.post(AlertEvent(
            wall=self._wall(), key="options_unread", tier=Tier.WARNING, kind="note",
            message="The saved options, such as the mode, could not be read; "
                    "the values of the config file apply"))

    def _read_options(self) -> dict[str, Any]:
        """Raises only if the database does. In a text that is no table there is
        nothing more to lose, but the owner is told, see options_lost."""
        text, why = self._store.get_state(OPTIONS_KEY), "expected a table"
        if text is None:
            # removing the last one leaves an empty table, so there must be one if any was ever
            # set. While the database is away, saved_options_due tells it
            if self.database_error is None and any(
                    key in RESERVED_KEYS and (target, key) not in self._changed
                    for target, key in self._store.applied_changes()):
                log.warning("the saved options have gone")
                self._all_lost = self._lost_untold = True
            return {}
        try:
            saved = json.loads(text)
            if isinstance(saved, dict):
                return saved
        except Exception as exc:
            why = repr(exc)
        log.warning("saved options ignored, they make no sense: %s", why)
        self._all_lost = self._lost_untold = True
        return {}

    def _tell_lost(self, changed: Collection[tuple[str, str]] = ()) -> None:
        """If what has just been read was damaged or gone. changed: the options that were set
        since then."""
        if not self._lost_untold:
            return
        self._lost_untold, self._lost_at = False, self._mono()
        if self._all_lost:
            self.modes_lost |= {b.name for b in self.batteries if _controllable(b.driver)
                                 and (b.name, "mode") not in changed}
        self.mode_unsure |= self.modes_lost
        if (text := self.options_lost) is not None:
            self.post(AlertEvent(wall=self._wall(), key="options_unread", tier=Tier.WARNING,
                                 kind="note", message=text))

    @property
    def options_lost(self) -> str | None:
        """What the owner must know if the saved options, or the mode of a battery in them, are
        damaged or gone. That stays until the mode of each such battery is set, also to the one
        in force, or this run ends. Without a battery that has a mode only the latter ends it."""
        if names := self.modes_lost & self.mode_unsure:
            return (f"The saved mode of {', '.join(sorted(names))} is damaged or gone, so that of "
                    "the config file applies. Set the mode, also if it is right, and check the "
                    "other options")
        if self._all_lost and not any(_controllable(b.driver) for b in self.batteries):
            return ("The saved options are damaged or gone, so those of the config file apply: "
                    "check them. This stays until the service is restarted")
        return None

    @property
    def options_lost_s(self) -> float:
        """For how long, if there are any."""
        return self._mono() - self._lost_at

    def _mode_lost(self, name: str) -> None:
        self.modes_lost.add(name)
        self._lost_untold = True

    def _usable(self, device: Device, driver: Driver, saved: object) -> dict[str, Value]:
        """The saved overrides of a device that hold on the present config file."""
        options = valid_overrides(device, saved, _controllable(driver),
                                  alert_defaults=driver.alert_defaults)
        if _controllable(driver) and saved is not None and "mode" not in options and (
                not isinstance(saved, dict) or "mode" in saved):
            self._mode_lost(device.name)
        if CHARGING in options and not device.control.allow_writes:
            log.warning("%s: saved option %s ignored: allow_writes is false",
                        device.name, CHARGING)
            del options[CHARGING]
        return options

    @staticmethod
    def _effective(device: Device, driver: Driver, options: Mapping[str, Value]) -> Device:
        return apply_device(device, options, _controllable(driver),
                            alert_defaults=driver.alert_defaults)[0]

    def option_overrides(self) -> dict[str, dict[str, Value]]:
        """The overrides in force, by target; targets without any are left out.
        ``charging`` is only there when it is not "auto"."""
        found = {SERVICE: self._options, **{m.name: m.options for m in self.devices.values()}}
        return {target: dict(options) for target, options in found.items() if options}

    def _save_options(self, target: str = "", key: str = "",
                      options: Mapping[str, Value] | None = None) -> None:
        """Save the overrides in force; for a change of ``key``, with ``options`` in
        place of the target's own. What is saved but not in force is kept, except that
        key. If it could not be read at the start and still cannot, ValueError."""
        unused = self._unused_options
        if self._options_unread:
            try:
                unused = self._read_options()
            except Exception as exc:
                raise ValueError("the options saved earlier cannot be read, and saving this "
                                 "would overwrite them; nothing was changed") from exc
            unused = {t: {k: v for k, v in o.items() if (t, k) not in self._changed}
                      if isinstance(o, dict) else o for t, o in unused.items()}
        if isinstance(own := unused.get(target), dict):
            unused = {**unused, target: {k: v for k, v in own.items() if k != key}}
        self._store.set_state(OPTIONS_KEY, json.dumps(self._with_unused(
            unused, {} if options is None else {target: options})), durable=True)
        self._unused_options, self._options_unread = unused, False
        self._tell_lost(self._changed)

    def _with_unused(self, unused: Mapping[str, Any],
                     new: Mapping[str, Mapping[str, Value]] | None = None) -> dict[str, Any]:
        """All options to save: ``unused``, those in force, and ``new`` in place of those."""
        text = {**unused, **self.option_overrides(), **(new or {})}
        for name, kept in unused.items():
            if isinstance(kept, dict) and text[name] is not kept:
                # those in force first: valid_overrides drops the later of two that
                # contradict each other
                text[name] = {**text[name], **kept}
        return {t: o for t, o in text.items() if o}

    def set_option(self, target: str, key: str, value: Value | None, *,
                   check_only: bool = False) -> None:
        """Change an option of the service or of a device; None goes back to the
        config file. ValueError says why a change is refused. That and a database
        error, which is passed on, leave everything as it was, as check_only does."""
        monitor = self.devices.get(target)
        if target == SERVICE:
            options = dict(self._options)
        elif monitor is not None:
            options = dict(monitor.options)
        else:
            raise ValueError(f"no enabled device is called {target!r}")
        setting = next((s for s in self._settings(target) if s.key == key), None)
        if setting is None:
            raise ValueError(f"unknown option: {key}")
        options.pop(key, None)
        if value is not None:
            value = setting.parse(value)
            if key != CHARGING:
                options[key] = value
            elif value != "auto":  # auto is what applies without an override
                if monitor is None or not monitor.allow_writes:
                    raise ValueError("charging: has no effect while allow_writes is false; "
                                     "the owner sets that in the config file")
                options[key] = value
        cfg = self._config_with(target, options)
        if check_only:
            return
        self._save_options(target, key, options)
        # nothing below can fail
        if self.database_error is not None:
            self._changed.add((target, key))
            self._changed_here.add((target, key))
        self._use(target, options, cfg)
        self.keep_safe()
        if key == "mode":
            self._outdated_modes.pop(target, None)
            if target in self.mode_unsure:
                self.mode_unsure.discard(target)
                self._show_unsure()
                self._show_changed_back()
        log.info("%s: option %s: %s", target, key, "removed" if value is None else value)

    def _file_device(self, name: str) -> Device:
        return next(d for d in self._file.devices if d.name == name)

    def _config_with(self, target: str, options: Mapping[str, Value]) -> Config:
        """The config in force, with these as all the overrides of the target."""
        if target == SERVICE:
            return replace(apply_service(self._file, options), devices=self.config.devices)
        device = self._effective(self._file_device(target), self.devices[target].driver, options)
        return replace(self.config, devices=tuple(
            device if d.name == target else d for d in self.config.devices))

    def _use(self, target: str, options: dict[str, Value], cfg: Config) -> None:
        """Put these overrides in force; ``cfg`` is what _config_with gives for them."""
        self.config = cfg
        if target == SERVICE:
            self._options = options
            self._rt.poll = cfg.poll
            self._rt.urgent_repeat_s = cfg.notify.urgent_repeat_s
            for m in self.devices.values():
                m.reconfigure(m.device, m.options)
                m.wake.set()  # it may be sleeping for the old interval
        else:
            monitor = self.devices[target]
            monitor.reconfigure(next(d for d in cfg.devices if d.name == target), options)
            monitor.wake.set()

    # --- without the database ------------------------------------------------------

    @property
    def database_note(self) -> str | None:
        """While the database cannot be opened: what that means for the options."""
        if self.database_error is None:
            return None
        if not self.saved_options_due:
            return (f"the database cannot be used: {self.database_error}. The mode and options "
                    f"in force stay as they are. Changes are {self.change_note}")
        return (f"the database cannot be opened: {self.database_error}. The saved "
                "mode and options could not be read, so those of the config file apply, except "
                f"what has been changed since. Such changes are {self.change_note}")

    @property
    def change_note(self) -> str:
        """What happens to a changed option while there is no database."""
        if self._sidecar is None or self._kept_failed:
            return ("kept in memory and saved when the database is back; a restart before that "
                    "loses them")
        return ("kept in memory and in a small file beside the database, also over a restart, "
                "and saved when the database is back")

    @property
    def database_away_s(self) -> float | None:
        """For how long the database cannot be used; None if it can."""
        if self.database_error is None or self._database_left_at is None:
            return None
        return self._mono() - self._database_left_at

    @property
    def database_alert(self) -> bool:
        return any(a["key"] == DATABASE_KEY for a in self.alerts.active())

    def database_unavailable(self, error: str) -> None:
        """It (still) cannot be opened: raise or repeat the alert."""
        self.database_error = error
        since = ", except those changed since" if self._changed else ""
        options = (f"are those of the config file{since}" if self.saved_options_due
                   else "stay as they are")
        self.alerts.set(
            DATABASE_KEY, Tier.URGENT, "database unavailable",
            f"History is not being saved: the database cannot be opened ({error}). The mode "
            f"and the other options {options}")

    def database_left(self, error: str) -> None:
        """The store has one in memory now, because the file is damaged (call this within
        quiet(), right after Store.attach). Raises no alert: it may be replaced soon."""
        self.database_error, self._database_left_at = error, self._mono()
        # an own copy of the saved ones would overwrite them
        self.saved_options_due = self.saved_options_due or self._options_unread
        self._dispatcher.forget_queue()
        for b in self.batteries:
            b.database_damaged()
        self.save_known()
        self.keep_safe()

    def save_known(self) -> None:
        """Write into the store in memory what this run knows, over what is there. That is
        to win over an older database that takes the place of the damaged one."""
        for m in self.devices.values():
            m.save_known()
        if not self.saved_options_due:
            for b in self.batteries[:1]:
                b.save_options()

    @contextlib.asynccontextmanager
    async def quiet(self) -> AsyncIterator[None]:
        """For exchanging the database: no alert is being sent and no operation runs. Both
        hold ids of rows while they wait for something."""
        while True:
            while self._operations:
                await asyncio.wait(set(self._operations))
            async with self._dispatcher.paused():
                if not self._operations:
                    yield
                    return

    def database_returned(self) -> None:
        """The store has the database again (call this within quiet(), right after
        Store.attach). Take over what was saved in it before and is not known here, and
        write what this run knows. Does not raise if the database fails. The file beside it
        stays until all batteries have done so."""
        self._taking_over = True
        try:
            self._take_over_database()
        finally:
            self._taking_over = False
        self.keep_safe(again=True)

    def _take_over_database(self) -> None:
        self.database_error = None
        self._dispatcher.forget_queue()
        if self.saved_options_due:
            self._use_saved_options()
            if self._options_unread:
                self._post_options_unread()
        else:
            self._forget_changes()
        self._carried = None
        for m in self.devices.values():
            m.state_lost()
        for b in self.batteries:
            b.adopt_saved()
        for b in self.batteries[:1]:  # there always is one, see cli
            b.save_options()
        self._report_cut_off()  # no operation runs, so these are from an earlier run
        self.alerts.set(DATABASE_KEY, Tier.URGENT, "database unavailable", None)

    def carried_is_outdated(self, done: str | None) -> None:
        """Call it before database_returned. done: the id of the last file whose options the
        database has taken over. If this run began with that one, which could not be removed,
        or with one based on it, its options are older than those in the database. Of those in
        force only what was changed after that counts then."""
        kept = self._carried
        if kept is None or done is None or done not in (kept.id, kept.base):
            return
        log.warning("the options that this run began with are older than those in the database, "
                    "which apply again")
        self.saved_options_due = True
        self._changed = set(self._changed_here)
        if done != kept.id:
            self._changed |= kept.changed_since
        self._outdated_modes = {
            b.name: b.mode.value for b in self.batteries
            if _controllable(b.driver) and (b.name, "mode") not in self._changed}

    def _show_changed_back(self) -> None:
        """The mode of a battery is another one since the database opened, and nobody has asked
        for that. This stays until its mode is set, also to the one in force, or this run ends."""
        self._changed_back = {
            name: modes for name, modes in self._changed_back.items() if name in self.mode_unsure}
        changes = "; ".join(f"{name}: from {old} to {new}"
                            for name, (old, new) in sorted(self._changed_back.items()))
        self.alerts.set(
            MODE_CHANGED_KEY, Tier.WARNING, "mode changed without a request", None if not changes
            else "When the database could be opened, the mode saved in it came into force "
            f"({changes}). Until then the service used an older one from the file beside the "
            "database. Set the mode, also if the present one is right")

    def _forget_changes(self) -> None:
        self._changed.clear()
        self._changed_here.clear()

    # --- for the next start, while there is no database to write into: see safety.py

    def keep_in(self, sidecar: Sidecar, carried: Kept | None = None) -> None:
        """The place for the file. carried: what an earlier run left there, if the database
        could not take it; its options are in the store in memory."""
        self._sidecar = sidecar
        if carried is not None:
            self._kept_there, self._kept_id = True, carried.id
            self._carried = carried
            self._kept_batteries = carried.batteries
        else:  # the start has taken it over
            self._kept_stuck = sidecar.exists
        self.keep_safe()
        self._show_stuck()

    def keep_safe(self, again: bool = False) -> None:
        """Call this when an option may have changed, or whether the database takes what the
        cold rule needs. Without a database that does, there is to be a file beside it with
        the present options: it is written when that begins and when an option changes, at once
        and only once. ``again``: at each round of the Keeper, and when the database is back.
        Only then the file is removed, if the database has it all and takes a write, and what
        has failed before is tried again. It is also removed if it has old options and cannot
        be written: the next start would take them for the latest. Never raises."""
        if self._sidecar is None or self._taking_over:
            return
        if self._database_has_all() and (not self._kept_there or (again and self._end_kept())):
            self._kept_ended(remove=again)
            return
        facts = self._facts()
        if facts == self._kept_tried and not (again and self._kept_failed):
            return
        self._kept_tried = facts
        try:
            self._kept_id = self._sidecar.write(facts)
        except Exception as exc:
            # what is there is the old one, or the new one that may not be on the disk
            found = self._sidecar.read()
            self._kept_there = found is not None
            if found is not None:
                self._kept_stuck, self._kept_id = False, found.id or self._kept_id
            if self._database_has_all() and (found is None or self._end_kept()):
                log.warning("the file beside the database could not be written; it is not needed "
                            "any more: %r", exc)
                self._kept_ended(remove=True)
                return
            self._show_stuck()
            if not self._kept_failed:
                log.error("the options could not be kept beside the database either: %r", exc)
            self._kept_failed = True
            also = "" if found is not None else (
                ". It would also forget that a cell was cold, if the database can be used then")
            self.alerts.set(
                NOT_KEPT_KEY, Tier.WARNING, "options not saved",
                f"Neither the database nor the file beside it can be written ({exc}). A changed "
                f"mode or other option may not survive a restart or a power cut{also}")
        else:
            self._kept_there, self._kept_stuck = True, False
            self._show_stuck()
            self._kept_works()

    def _kept_ended(self, remove: bool) -> None:
        """There is no file, or the database has ended it."""
        assert self._sidecar is not None
        if remove and self._kept_stuck:
            self._kept_stuck = not self._sidecar.remove()
        self._show_stuck()
        self._kept_tried = None
        self._kept_works()

    def _show_stuck(self) -> None:
        assert self._sidecar is not None
        self.alerts.set(
            STUCK_KEY, Tier.WARNING, "file not removed", None if not self._kept_stuck else (
                f"{self._sidecar.path} is not needed any more, but cannot be "
                "removed. As long as it is there, each start waits until the batteries are seen "
                "warm, and one that cannot open the database may use the old mode in it until it "
                "can. It is tried again every 10 minutes; otherwise delete it yourself"))

    def _database_has_all(self) -> bool:
        return not (self.database_error is not None or self._store.in_memory
                    or (self.saved_options_due and self._changed)
                    or any(b.safety_unsaved or b.options_unsaved for b in self.batteries))

    def _facts(self) -> Kept:
        batteries = tuple(sorted({*self._kept_batteries, *(
            state_key(b.name, "battery", "cold_seen") for b in self.batteries)}))
        facts = Kept(batteries=batteries)
        if (kept := self._carried) is not None and kept.id is not None:
            mine = self._changes(self._changed_here)
            facts = replace(facts, base=kept.id, since=mine) if kept.base is None else (
                replace(facts, base=kept.base, since={
                    t: {**kept.since.get(t, {}), **mine.get(t, {})}
                    for t in {**kept.since, **mine}}))
        if not self.saved_options_due and not self._options_unread:
            return replace(facts, options=self._with_unused(self._unused_options))
        return replace(facts, changes=self._changes(self._changed))

    def _changes(self, changed: Collection[tuple[str, str]]) -> dict[str, dict[str, Any]]:
        """The present values of these options, by target; None for one without an override."""
        present, changes = self.option_overrides(), {}
        for target, key in sorted(changed):
            changes.setdefault(target, {})[key] = present.get(target, {}).get(key)
        return changes

    def _end_kept(self) -> bool:
        """Only when the database has all. This write is synced, and with it all before it;
        only then the file may go. False if it failed."""
        try:
            self._store.put({DONE_KEY: self._kept_id or ""})
        except sqlite3.Error as exc:
            if not self._end_failed:
                log.warning("the file beside the database stays there: %s", exc)
            self._end_failed = True
            return False
        self._kept_stuck = True  # until it is removed, see keep_safe
        self._kept_there = self._end_failed = False
        self._kept_id, self._kept_batteries = None, ()
        return True

    def _kept_works(self) -> None:
        if not self._kept_failed:
            return
        self._kept_failed = False
        self.alerts.set(NOT_KEPT_KEY, Tier.WARNING, "options not saved", None)

    def kept_options_unread(self) -> None:
        """An earlier run left such a file, and it could not be read. The warning stays until
        the mode of each battery is set, also to the one in force, or this run ends. Without a
        battery that has a mode only the latter ends it."""
        self._kept_unread = True
        self.mode_unsure = {b.name for b in self.batteries if _controllable(b.driver)}
        self._show_unsure()

    def _show_unsure(self) -> None:
        text = None
        modes = any(_controllable(b.driver) for b in self.batteries)
        if self._kept_unread and (self.mode_unsure or not modes):
            text = ("The file with the options changed while the database could not be used cannot "
                    "be read. Such a change")
            text += (", also of the mode, is lost: check the options, and set the mode, also if "
                     f"it is right, of: {', '.join(sorted(self.mode_unsure))}" if modes else
                     " is lost: check the options. This stays until the service is restarted")
        self.alerts.set(KEPT_UNREAD_KEY, Tier.WARNING, "latest options not read", text)

    def retry_saved_options(self) -> None:
        """If the database is back but the saved options could not be read then."""
        if self.saved_options_due and self.database_error is None:
            self._use_saved_options()
            if not self.saved_options_due:
                for b in self.batteries[:1]:
                    b.save_options()

    def _use_saved_options(self) -> None:
        """Put the saved options in force that were not changed since the start. If they
        cannot be read they stay due. If they cannot be applied they are kept in the
        database, and the next start tries it."""
        saved = self._load_options()
        if self._options_unread:
            return
        self.saved_options_due, changed = False, set(self._changed)
        try:
            self._apply_saved_options(saved)
        except Exception:
            log.exception("the saved options could not be applied")
            self._note_unread()  # so that _save_options keeps them
        self._tell_lost(changed)
        before, self._outdated_modes = self._outdated_modes, {}
        for name, old in before.items():
            if (new := self.devices[name].mode.value) != old:
                self._changed_back[name] = (old, new)
                self.mode_unsure.add(name)
        self._show_changed_back()

    def _apply_saved_options(self, saved: dict[str, Any]) -> None:
        for target in (SERVICE, *self.devices):
            found = saved.pop(target, None)
            present = self._options if target == SERVICE else self.devices[target].options
            if not (found is None or isinstance(found, dict) or target == SERVICE
                    or (target, "mode") in self._changed) and _controllable(
                        self.devices[target].driver):
                self._mode_lost(target)
            # those changed first: valid_overrides drops the later of two that contradict
            # each other. Others can only be from an old file, see carried_is_outdated
            found = {**{k: v for k, v in present.items() if (target, k) in self._changed},
                     **{k: v for k, v in (found if isinstance(found, dict) else {}).items()
                        if (target, k) not in self._changed}}
            options = (valid_overrides(self._file, found) if target == SERVICE else
                       self._usable(self._file_device(target), self.devices[target].driver, found))
            if options != present:
                self._use(target, options, self._config_with(target, options))
                log.info("%s: saved options in force again: %s", target, options)
        self._unused_options = saved
        self._forget_changes()

    # --- for the control API -------------------------------------------------------

    def now(self) -> float:
        """The wall clock."""
        return self._wall()

    @property
    def clock_trusted(self) -> bool:
        return self._rt.clock.trusted

    @property
    def clock_untrusted_s(self) -> float | None:
        """For how long the wall clock has not been trusted; None if it is."""
        return self._rt.clock.untrusted_s

    @property
    def clock_jumped_s(self) -> float | None:
        """How far the clock jumped ahead lately, if that was far; see ClockWatch."""
        return self._rt.clock.jumped_s

    @property
    def in_memory(self) -> bool:
        """The database cannot be used: what is recorded is only in memory."""
        return self._store.in_memory

    @property
    def last_failure(self) -> tuple[float, str] | None:
        """When and why an alert last could not be sent."""
        return self._dispatcher.last_failure

    def failure_within(self, seconds: float) -> str | None:
        return self._dispatcher.failure_within(seconds)

    def last_drop(self) -> tuple[float, str] | None:
        return self._dispatcher.last_drop()

    def look_at_clock(self) -> bool:
        """Whether the wall clock can be trusted now, not only at the last heartbeat."""
        return self._rt.clock.observe()

    @property
    def file_config(self) -> Config:
        """The config file, without any option changed while running."""
        return self._file

    @property
    def stopping(self) -> bool:
        return self._rt.stop.is_set()

    def post(self, event: AlertEvent) -> None:
        """Queue an event for delivery and add it to the history. Never raises."""
        self.delivery.post([event])

    def run_operation(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Run work on a device to its end, whatever happens to the caller:
        shutdown() waits for it, and nothing here cancels it. Await the task through
        asyncio.shield. DeviceBusy if the service is stopping."""
        if self.stopping:
            coro.close()
            raise DeviceBusy("the service is stopping")
        task = asyncio.create_task(coro)
        self._operations.add(task)
        task.add_done_callback(self._operations.discard)
        return task

    @property
    def bluetooth(self) -> dict[str, Any] | None:
        """See Restarter.status; None if there is no adapter to look after."""
        return None if self._restarter is None else self._restarter.status()

    def _saved_recovery(self) -> str | None:
        if self.database_error is not None:
            return "unknown"
        try:
            return self._store.get_state(STATE_KEY)
        except Exception:
            log.warning("the number of reboots could not be read", exc_info=True)
            return "unknown"

    # --- polling -------------------------------------------------------------------

    def heard(self, address: str) -> None:
        """For SharedScanner.on_heard."""
        address = normal_address(address)
        for monitor in self.devices.values():
            if normal_address(monitor.device.config.address) == address:
                monitor.heard()

    async def poll_once(self) -> None:
        """Every device once, one after the other, then one delivery round
        (run() does all of this in parallel)."""
        for monitor in [*self.chargers, *self.batteries]:
            await monitor.poll()
        await self.deliver()

    # --- delivery and housekeeping ---------------------------------------------

    async def deliver(self) -> None:
        """One round of everything that is not about a single device."""
        mono, wall = self._mono(), self._wall()
        self.delivery.start_round()
        with self.stages.stage("enqueue"):
            await self.delivery.push()
        internal = self._internal_error_event(mono, wall)
        if internal is not None:
            self.delivery.post([internal])
            try:
                await self.delivery.push()  # sent directly if it cannot be queued
            except Exception:
                log.warning("internal_error could not be queued")
        with self.stages.stage("flush"):
            await self.delivery.flush(mono)
        with self.stages.stage("dead-man"):
            await self._deadman(mono)

    def failing(self) -> Failing | None:
        """A stage that has failed INTERNAL_ERROR_AFTER times in a row."""
        owners = [*((f"{m.name} " if len(self.devices) > 1 else "", m.stages)
                    for m in self.devices.values()), ("", self.stages)]
        for owner, stages in owners:
            for name, count in stages.failures.items():
                if count >= INTERNAL_ERROR_AFTER:
                    return Failing(owner + name, stages.errors[name],
                                   self._mono() - stages.since[name])
        return None

    def _internal_error_event(self, mono: float, wall: float) -> AlertEvent | None:
        """internal_error, built here rather than in the alert engine: raised when
        a stage has failed INTERNAL_ERROR_AFTER polls in a row, repeated while
        any stage still has, cleared when none has. It goes out without the text of the
        error, which can hold anything, such as a serial number."""
        failing = self.failing()
        if failing is None:
            if self._internal_sent_at is None:
                return None
            self._internal_sent_at = None
            return AlertEvent(wall=wall, key=INTERNAL_ERROR_KEY, tier=Tier.URGENT,
                              kind="cleared", message="Cleared: internal error")
        if self._internal_sent_at is None:
            kind = "raised"
        elif mono - self._internal_sent_at >= self.config.notify.urgent_repeat_s:
            kind = "repeat"
        else:
            return None
        self._internal_sent_at = mono
        return AlertEvent(wall=wall, key=INTERNAL_ERROR_KEY, tier=Tier.URGENT, kind=kind,
                          message=f"Internal error in {failing.stage}: "
                                  f"{type(failing.error).__name__}; see the service log")

    async def _deadman(self, mono: float) -> None:
        cfg = self.config.notify
        if not cfg.deadman_url or self._any_stalled():
            return  # stalled: silence is the alarm
        if self._deadman_at is not None and mono - self._deadman_at < cfg.deadman_interval_s:
            return
        self._deadman_at = mono
        url = cfg.deadman_url
        if cfg.deadman_fail_suffix and self.delivery.lost(mono, cfg.deadman_fail_after_s):
            url += cfg.deadman_fail_suffix
        self._deadman_failure = await deadman_ping(url, self._http)
        if self._deadman_failure is None:
            self._deadman_ok_at = self._mono()

    def dead_man(self) -> dict[str, Any]:
        """``ok_age_s``: seconds since a ping last got through, None if none has.
        ``silent_s``: likewise, or else since the start. ``overdue``: that is more than
        DEADMAN_MISSED intervals. ``working``: None if there are no pings, or none has been
        due yet. ``failure``: why the last one failed."""
        cfg, mono = self.config, self._mono()
        ok_at = self._deadman_ok_at
        silent = mono - (self._begun if ok_at is None else ok_at)
        configured = bool(cfg.notify.deadman_url)
        # one is only sent in a delivery round, so the time between two is a number of those
        interval = math.ceil(
            cfg.notify.deadman_interval_s / cfg.poll.interval_s) * cfg.poll.interval_s
        overdue = configured and silent > DEADMAN_MISSED * interval
        tried = ok_at is not None or self._deadman_failure is not None
        return {"configured": configured, "overdue": overdue, "silent_s": silent,
                "ok_age_s": None if ok_at is None else mono - ok_at,
                "failure": self._deadman_failure,
                "working": (self._deadman_failure is None and not overdue)
                if configured and (tried or overdue) else None}

    # --- loops -------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        """Poll every device until stop is set. Polls and deliveries in progress go
        on; shutdown() waits for them."""
        self._rt.stop = stop
        self._report_cut_off()  # before anything is awaited, so no new change has begun
        # no session is open yet, so what is connected is left over from a run that was killed
        await self._rt.release([m.device.config.address for m in self.devices.values()])
        if self._restarter is not None:
            await self._restarter.begin()
        now = self._delivered_at = self._mono()
        for name, monitor in self.devices.items():
            monitor.progress_at = now
            self._tasks[name] = asyncio.create_task(monitor.loop(stop), name=f"poll {name}")
        self._delivering = asyncio.create_task(self._delivery_loop(stop))
        helpers = [asyncio.create_task(self._heartbeat(stop))]
        if self._restarter is not None:
            helpers.append(asyncio.create_task(self._restarter.run(), name="bluetooth"))
        try:
            await stop.wait()
        finally:
            stop.set()  # also when cancelled: the loops end after their round
            for task in helpers[1:]:
                task.cancel()  # the batteries need the radio now
            await asyncio.gather(*helpers, return_exceptions=True)

    def _report_cut_off(self) -> None:
        """Changes whose outcome was never recorded, probably because they cut the Pi's
        power. Marked before they are announced: at most one alert for each."""
        try:
            for row_id, change in self._store.unfinished_changes():
                try:
                    self._store.finish_change(row_id, change["old"], "unverified",
                                              "the service ended before the result was known")
                    self.post(self._cut_off_event(change))
                except Exception:
                    log.warning("change %d was cut off; not reported", row_id, exc_info=True)
        except Exception:
            log.warning("changes that were cut off could not be looked up", exc_info=True)

    def _cut_off_event(self, change: Mapping[str, str]) -> AlertEvent:
        target, title = change["target"], change["key"]
        if target in self.devices:
            title = next((s.title for s in self.devices[target].driver.settings
                          if s.key == title), title)
        return AlertEvent(
            wall=self._wall(), key="setting_changed", tier=Tier.WARNING, kind="note",
            device=target,
            message=f"Changed on request: {target}: {title}: {change['old']} -> "
                    f"{change['new']}: the service ended before the result was known, so it is "
                    "not known whether it took effect")

    async def _delivery_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.delivery.wake.clear()
            await self.deliver()
            self._delivered_at = self._mono()
            await wait_first(self._sleep(self.config.poll.interval_s), stop, self.delivery.wake)

    async def _heartbeat(self, stop: asyncio.Event) -> None:
        ready = False
        while not stop.is_set():
            self._rt.clock.observe()
            if not ready and all(m.polled for m in self.devices.values()):
                ready = True
                sd_notify("READY=1")
            if not self._any_stalled():
                sd_notify("WATCHDOG=1")
                if not ready:
                    sd_notify(f"EXTEND_TIMEOUT_USEC={EXTEND_S * 1_000_000}")
            await wait_first(self._sleep(HEARTBEAT_S), stop)

    def stall_after_s(self) -> float:
        """Longest time between two finished polls of a device when everything
        that can hang does: the interval, the wait for a turn on the radio behind
        all other devices, and its own poll. Each device can have an operation
        besides its poll. A device that is asked less often needs no longer: its loop
        still comes round in every interval (DeviceMonitor._pause)."""
        monitors = self.devices.values()
        turns = math.ceil(len(self.devices) / self.config.poll.max_parallel)
        shared = max(Counter(normal_address(m.device.config.address)
                             for m in monitors).values(), default=1)
        turn_s = POLL_CALLS * self._rt.driver_timeout_s + self._rt.operation_s
        return self.config.poll.interval_s + turns * shared * turn_s + STALL_MARGIN_S

    def _any_stalled(self) -> bool:
        """A device loop or the delivery loop that has ended or got stuck, which
        only a fault in this program can cause. The watchdog then restarts the service."""
        mono, limit = self._mono(), self.stall_after_s()
        # while Bluetooth is being restarted they wait for that
        paused = PAUSE_MAX_S if self._restarter is not None and self._restarter.pausing else 0
        stalled = frozenset(
            name for name, m in self.devices.items()
            if mono - m.progress_at > limit + paused
            or (name in self._tasks and self._tasks[name].done()))
        delivered = max(self._delivered_at, self._dispatcher.active_at)
        if self._delivering is not None and (
                self._delivering.done() or mono - delivered > limit):
            stalled |= {"alert delivery"}
        if stalled and stalled != self._stalled:
            log.error("not running: %s", ", ".join(sorted(stalled)))
        self._stalled = stalled
        return bool(stalled)

    # --- shutdown ------------------------------------------------------------------

    async def shutdown(self) -> None:
        """Charge on for every battery that is warm (honours allow_writes), then
        end the chargers, deliver what is queued and close everything. An operation
        in progress ends first, one that waits for its turn is dropped."""
        self._rt.stop.set()
        beat = asyncio.create_task(self._stopping_heartbeat())
        try:
            # all batteries at once, each after its own poll or operation in progress
            await self._each("shutdown", [(b.name, b.shutdown()) for b in self.batteries])
            # the batteries are safe first; only then wait for the chargers, and for
            # what operations still have to record
            await self._end_operations()
            await self._end(set(self._tasks.values()), 2 * self._rt.driver_timeout_s)
            if self._delivering is not None:
                await self._end({self._delivering}, DELIVERY_END_S)
            await self._each("close", [(m.name, m.close()) for m in self.devices.values()])
            with self.stages.stage("flush"):
                await asyncio.wait_for(
                    self.delivery.flush(self._mono()), DELIVERY_END_S)  # the rest is kept
            with self.stages.stage("close http"):
                await asyncio.wait_for(self._http.aclose(), HTTP_TIMEOUT_S)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

    @staticmethod
    async def _each(what: str, work: list[tuple[str, Awaitable[None]]]) -> None:
        """Run for all devices in parallel; one failing does not stop the others."""
        results = await asyncio.gather(*(w for _, w in work), return_exceptions=True)
        for (name, _), result in zip(work, results, strict=True):
            if isinstance(result, Exception):
                log.error("%s of %s failed: %r", what, name, result)

    @staticmethod
    async def _end(tasks: set[asyncio.Task], timeout: float) -> None:
        """Let loops finish their round in progress, then cancel them. For a charger
        that is time for a reading and a settings read: breaking off a connection may
        make its module hang."""
        if not tasks:
            return
        _, running = await asyncio.wait(tasks, timeout=timeout)
        for task in running:
            task.cancel()
        if running:
            await asyncio.wait(running, timeout=1.0)

    async def _end_operations(self) -> None:
        """Wait for them, but never cancel one: it may be writing to a device."""
        if not self._operations:
            return
        _, running = await asyncio.wait(self._operations, timeout=self._rt.operation_s)
        if running:
            log.error("%d operation(s) did not end; stopping without them", len(running))

    async def _stopping_heartbeat(self) -> None:
        """Keep systemd from killing the service before the last battery is safe.
        Every step of shutdown() is bounded, so this ends."""
        while True:
            sd_notify("WATCHDOG=1")
            sd_notify(f"EXTEND_TIMEOUT_USEC={EXTEND_S * 1_000_000}")
            await asyncio.sleep(HEARTBEAT_S)
