"""One monitor per battery or charger: everything that concerns that device.

A monitor polls its device in a loop of its own, stores what it reads, runs the
device's alerts, takes the daily settings copy and, for a battery whose charging
can be switched, runs its charge controller. Monitors share only what is in
Runtime. One device being away, hung or broken does not hold up another, except
that they take turns on the Bluetooth adapter (radio.py).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
)
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, TypeVar

from bluepowmon.adapter import Adapter, NoAdapter
from bluepowmon.alerts import (
    BATTERY_RULES,
    CHARGER_RULES,
    AlertEngine,
    AlertEvent,
    Context,
    Tier,
    is_charger_threshold,
    rules_for,
)
from bluepowmon.clock import ClockWatch
from bluepowmon.config import Device, PollConfig
from bluepowmon.controller import TEMP_RANGE_C, ChargeController, Command, Decision, Mode
from bluepowmon.drivers import (
    COLD_TRIP_RANGE_C,
    BatteryDriver,
    ChargerDriver,
    ColdLimitsRefused,
    DeviceNotFound,
    Driver,
    DriverError,
    ScanFailed,
    WriteRejected,
    check_cold_limits,
    without_addresses,
)
from bluepowmon.estimate import WINDOW_S
from bluepowmon.options import CHARGING
from bluepowmon.radio import Radio
from bluepowmon.readings import BatteryReading, ChargerReading, ColdLimits
from bluepowmon.settings import Value
from bluepowmon.store import Store

log = logging.getLogger(__name__)

TEMP_RISE_WINDOW_S = (30.0, 120.0)  # a previous reading this old gives a rate
LIMITS_REFRESH_S = 86400  # cold limits are read again once a day
LIMITS_RETRY_S = 3600  # after a failed daily re-read, try again this much later
LIMITS_BEFORE_ON_S = 3600  # limits older than this are read again before "charge on"
LATCH_CLEAR_S = 3600  # a cold latch that was synced stays on the disk until clear for this long
SETTINGS_REFRESH_S = 86400  # each device's settings are snapshotted once a day
SETTINGS_RETRY_S = 3600  # after a failed settings snapshot, try again this much later
SHUTDOWN_WRITE_ATTEMPTS = 3  # tries for the shutdown "charge on"...
SHUTDOWN_RETRY_S = 5.0  # ...this far apart
# Overall limit on one driver call: at most 20 s to find the device and 10 s to
# connect (drivers/scan.py), which leaves 15 s for the exchange. bleak does not
# bound start_notify or write_gatt_char; a hung BlueZ call must not stall a loop
# for ever.
DRIVER_TIMEOUT_S = 45.0
# Driver calls in the longest poll: cold limits, reading, cold limits again before
# "charge on", one write, settings.
POLL_CALLS = 5
# The longest operation (DeviceMonitor.operation): read, write, wait, read back.
OP_DRIVER_CALLS = 3
OP_SETTLE_S = 3.0
OP_MARGIN_S = 10.0  # for what it does besides; Runtime.operation_s ends one that takes longer
OP_WAIT_S = 60.0  # an operation that has not got its turn by then is refused
# Charging option "off" returns to "auto" at low_soc or this, whichever is higher.
CHARGING_OFF_MIN_SOC = 20
# A device that has given no reading for so many polls in a row is asked less often: the
# interval doubles with each further failure, up to the maximum. A reading ends that.
BACKOFF_AFTER = 5
BACKOFF_MAX_S = 900
# Whether a battery that has not been read since the start is to be charged is not known, so
# it is asked as often as usual, but only for so long.
UNREAD_BACKOFF_S = 6 * 3600
# The "SOC 24 h ago" comparison only uses a reading within this long of the
# 24 h mark, so a gap in the data (service off, battery unreachable) is not
# read as a fall in charge.
SOC_LOOKBACK_GAP_S = 7200

# When a silence has lasted so long, its beginning is saved for the next run: a service that
# restarts often would otherwise begin to count anew each time, and never tell of it.
SILENCE_SAVED_S = 180

# Saved in place of a state that has ended. Anything else there that cannot be read
# counts as the state being present, where that is the safe side.
ENDED = "none"
# As the "cold_seen" state: the cold state of earlier runs was lost, so take it as cold.
COLD_UNKNOWN = "unknown"
# why the state of the controller cannot be read; see _load_controller
NOTHING_SAVED = "nothing is saved about this battery, as at its first start"
STATE_LOST = "the database was lost or could not be opened"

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


def state_key(name: str, kind: str, what: str) -> str:
    """Key of a saved state. The devices of the plain [battery] and [charger]
    sections keep the keys from before devices had names."""
    if name == kind == "charger" and what == "alerts":
        return "alerts_charger"
    if name == kind == "battery":
        return what
    return f"{what}:{name}"


def cold_unknown(devices: Iterable[Device],
                 saved: Iterable[str] = ()) -> dict[str, str | None]:
    """State for a database that does not have the latest cold state: it can be new, or a
    backup. A cold latch may have been in the lost one. saved: keys of states; the batteries
    that they belong to count as well, as one can be out of the config for a while."""
    keys = [state_key(d.name, d.kind, "cold_seen") for d in devices if d.kind == "battery"]
    for key in saved:
        what, sep, name = key.partition(":")
        if what in ("controller", "cold_seen", "limits", "limits_refused"):
            keys.append(f"cold_seen{sep}{name}")
    return dict.fromkeys(keys, COLD_UNKNOWN)


def replaced_state(devices: Iterable[Device], known: Mapping[str, str], complete: bool,
                   saved: Iterable[str] = ()) -> dict[str, str | None]:
    """State to put into a backup that takes the place of a lost database. ``known``: what
    is left of the lost one, or newer; ``complete``: that is all there was. The cold limits
    of the backup go: the battery may have others by now, or some that were refused. So do
    those in ``known`` if a refusal of them may be lost. saved: as in cold_unknown, besides
    ``known``."""
    unknown = cold_unknown(devices, [*known, *saved])
    state: dict[str, str | None] = {
        key.replace("cold_seen", "limits", 1): None for key in unknown}
    kept = {k: v for k, v in known.items() if k not in state or complete
            or k.replace("limits", "limits_refused", 1) in known}
    return {**state, **kept, **unknown}


class Miss(Enum):
    """Why a poll gave no reading."""

    AWAY = "the device was not heard, but others were"
    DEAF = "no Bluetooth device at all is heard"
    NO_SCAN = "Bluetooth scans fail"
    NO_READING = "a device is found but gives no reading"


class DeviceBusy(Exception):
    """An operation did not get the device; nothing was sent."""


class OperationTimeout(Exception):
    """An operation took too long and was ended. What it sent may have taken effect."""


def _discard_result(task: asyncio.Future) -> None:
    """Done-callback for an abandoned driver call: retrieve its outcome so
    asyncio does not log "exception was never retrieved"."""
    if not task.cancelled():
        task.exception()


async def wait_first(sleep: Awaitable[None], *events: asyncio.Event) -> None:
    """Wait until the sleep ends or any of the events is set."""
    waits = [asyncio.ensure_future(sleep), *(asyncio.ensure_future(e.wait()) for e in events)]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            w.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


class Stages:
    """Isolates the steps of a poll: a failure is logged and counted, and the
    next step runs all the same."""

    def __init__(self, owner: str = "", mono: Callable[[], float] = time.monotonic) -> None:
        self._mono = mono
        self._owner = f"{owner} " if owner else ""
        self.failures: dict[str, int] = {}  # consecutive ones
        self.errors: dict[str, BaseException] = {}  # the last of each stage
        # monotonic; the first failure of those in a row
        self.since: dict[str, float] = {}
        # set by the owner if a stage can run more than once in a round: that a stage fails
        # again in the same one does not count
        self.round: int | None = None
        self._failed_in: dict[str, int | None] = {}  # the round of the last failure counted

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        try:
            yield
        except Exception as exc:
            log.exception("%s%s failed", self._owner, name)
            if self.round is None or self._failed_in.get(name) != self.round:
                self.failures[name] = self.failures.get(name, 0) + 1
            self._failed_in[name] = self.round
            self.errors[name] = exc
            self.since.setdefault(name, self._mono())
        else:
            self.failures[name] = 0
            self.since.pop(name, None)
            self._failed_in.pop(name, None)


@dataclass
class Runtime:
    """What all monitors share."""

    store: Store
    post: Callable[[list[AlertEvent], str], None]  # Delivery.post
    radio: Radio
    poll: PollConfig
    urgent_repeat_s: int
    mono: Callable[[], float]
    wall: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    driver_timeout_s: float = DRIVER_TIMEOUT_S
    save_options: Callable[[], None] = lambda: None  # write all present overrides
    keep_safe: Callable[[], None] = lambda: None  # see Service.keep_safe
    adapter: Adapter = field(default_factory=NoAdapter)
    # told after each poll of a device; must not raise
    polled: Callable[[DeviceMonitor], None] = lambda _monitor: None
    # what earlier runs saved could not be read, or was lost, when this one started
    saved_state_lost: bool = False
    boot_id: str | None = None  # see read_boot_id
    # set when the service is stopping: no operation starts any more
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    clock: ClockWatch = field(init=False)  # whether ``wall`` can be trusted

    def __post_init__(self) -> None:
        self.clock = ClockWatch(self.mono, self.wall)

    @property
    def operation_s(self) -> float:
        """Longest time that an operation can hold a device and the radio."""
        return OP_DRIVER_CALLS * self.driver_timeout_s + OP_SETTLE_S + OP_MARGIN_S

    async def release(self, addresses: Collection[str]) -> None:
        """End connections that BlueZ still has from a session that was cut off. A device
        that is connected does not advertise, so it would never be found. Only while no
        session with these addresses is open."""
        try:
            await self.adapter.release(addresses)
        except Exception:
            log.warning("connections left over could not be ended", exc_info=True)


class DeviceMonitor(ABC):
    allow_writes: bool  # whether anything at all may be written to the device

    def __init__(self, device: Device, driver: Driver, rt: Runtime, labelled: bool,
                 options: dict[str, Value] | None = None) -> None:
        """labelled: put the device's name in front of its notifications.
        options: the overrides that ``device`` already contains."""
        self.device = device
        self.options: dict[str, Value] = options or {}
        self.name = device.name
        self.kind = device.kind
        self.driver = driver
        driver.name = device.name
        self._rt = rt
        self._label = f"{device.name}: " if labelled else ""
        self.stages = Stages(device.name if labelled else "", rt.mono)
        self.stages.round = 0  # one for each poll, or look at the alerts between two
        # held for a whole poll; anything else that talks to the device takes it
        # through operation()
        self.lock = asyncio.Lock()
        self._operating = False  # an operation holds the device or waits for it
        self._operation_ends: float | None = None  # event loop time; one holds the device
        self.wake = asyncio.Event()  # set it to have the device polled now
        self._poll_waiters: list[asyncio.Future[bool]] = []  # answered by the next poll
        self._good_reads = 0
        self.last_poll_ok: bool | None = None  # it gave a reading; None = not polled yet
        self.failures = 0  # polls in a row without a reading
        self.last_error: str | None = None  # why the last read failed; None: it did not
        self.miss: Miss | None = None  # likewise, for the adapter
        # monotonic; the last time it gave a reading or did what an operation asked
        self.answered_at: float | None = None
        self._backed_off_at: float | None = None  # asked less often since then
        self._asked_at = rt.mono()  # when the last poll began, or its wait for a turn
        self._due_at: float | None = None  # when the next one does; None while one is going on
        self.reading: Any = None  # last good reading...
        self.reading_at: float | None = None  # ...and the monotonic time it was obtained
        self._stop: asyncio.Event | None = None  # set when the service is stopping
        self.polled = False  # the first poll has ended
        # when the loop last finished a poll, or a look at the alerts between two (_pause)
        self.progress_at = rt.mono()
        self._started = rt.mono()
        # timed-out driver calls still running their cleanup; asyncio holds
        # tasks only weakly, so without this a hung one could be collected
        self._abandoned: set[asyncio.Future] = set()
        self._settings_at: float | None = None  # last good settings copy
        self._settings_failed_at: float | None = None  # last failed attempt
        self._saved_state: dict[str, str] = {}  # last text written per state key
        self.unsaved: set[str] = set()  # the keys that could not be written last time
        # monotonic; the silence at the start had begun then, in an earlier run
        self._silent_before = self._load_silence()
        # there may be a silence in the database
        self._silence_saved = self._silent_before is not None
        self.engine = self._make_engine()

    @abstractmethod
    def _make_engine(self) -> AlertEngine:
        """Raises ValueError for an unknown threshold or rule: fail at startup."""

    def _thresholds(self) -> dict[str, float]:
        return {**self.driver.alert_defaults, **self.device.alerts}

    def reconfigure(self, device: Device, options: dict[str, Value]) -> None:
        """Use changed options: ``device`` with the overrides ``options`` applied.
        Also called when only the shared urgent_repeat_s has changed."""
        self.device, self.options = device, options
        self.engine.reconfigure(self._thresholds(), self._rt.urgent_repeat_s)

    def status(self) -> dict[str, object]:
        """``asked_less_for_s``: for how long the device has been asked less often than the
        others, because it does not answer; None if it is not. ``next_poll_s``: None while a
        poll is going on. The reading is complete: raw data in its details is not for outside.
        ``last_error`` is the text of the driver or of a library, without
        Bluetooth addresses; ``miss`` is one of the texts of Miss."""
        mono = self._rt.mono()
        return {
            "kind": self.kind, "reading": self.reading, "age_s": self.age(mono),
            "last_poll_ok": self.last_poll_ok, "alerts": self.engine.active(),
            "allow_writes": self.allow_writes,
            "failures": self.failures, "interval_s": self.interval_s,
            "asked_less_for_s":
                None if self._backed_off_at is None else mono - self._backed_off_at,
            "next_poll_s": None if self._due_at is None else max(0.0, self._due_at - mono),
            "last_error": self.last_error,
            "miss": None if self.miss is None else self.miss.value,
        }

    @abstractmethod
    async def _poll(self) -> None:
        """One poll, with the device and a radio slot held."""

    @abstractmethod
    def _silent_context(self) -> Context:
        """For the alerts, when the last poll gave no reading and nothing was asked since."""

    # --- polling -------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        """The device and a turn on the radio, for a series of driver calls."""
        async with self.lock, self._rt.radio.slot(self.device.config.address):
            yield

    @property
    def _stopping(self) -> bool:
        return self._rt.stop.is_set() or (self._stop is not None and self._stop.is_set())

    @contextlib.asynccontextmanager
    async def operation(self) -> AsyncIterator[None]:
        """exclusive() for work from outside, of at most OP_DRIVER_CALLS driver
        calls (made with ``call``) and OP_SETTLE_S of waiting. DeviceBusy if there is
        another operation already, no turn came within OP_WAIT_S, or the service is
        stopping: then the batteries need the radio. OperationTimeout when the work
        takes longer than Runtime.operation_s: nothing may keep a battery from being
        made safe at shutdown."""
        if self._stopping:
            raise DeviceBusy(f"{self.name}: the service is stopping")
        if self._operating:
            raise DeviceBusy(f"{self.name} is busy with another operation")
        self._operating = True
        try:
            async with contextlib.AsyncExitStack() as held:
                try:
                    async with asyncio.timeout(OP_WAIT_S):
                        await held.enter_async_context(self.exclusive())
                except TimeoutError:
                    raise DeviceBusy(
                        f"{self.name} was not free within {OP_WAIT_S:g} s") from None
                if self._stopping:
                    raise DeviceBusy(f"{self.name}: the service is stopping")
                limit_s = self._rt.operation_s
                try:
                    async with asyncio.timeout(limit_s) as limit:
                        self._operation_ends = limit.when()
                        yield
                except TimeoutError as exc:
                    if not limit.expired():
                        raise  # the work's own
                    raise OperationTimeout(
                        f"{self.name}: the operation took longer than {limit_s:g} s and "
                        "was ended") from exc
        finally:
            self._operating = False
            self._operation_ends = None

    async def call(self, awaitable: Awaitable[T]) -> T:
        """A driver call within operation(), with the usual time limit. DriverError
        without starting it if the operation's own limit could cut it off."""
        ends = self._operation_ends
        if ends is not None and (ends - asyncio.get_running_loop().time()
                                 < self._rt.driver_timeout_s + OP_MARGIN_S / 2):
            if asyncio.iscoroutine(awaitable):
                awaitable.close()  # never started
            raise DriverError("not sent: too late within the operation")
        result = await self._bounded(awaitable)
        self.answered_at = self._rt.mono()
        if self.backed_off:
            self.wake.set()  # it answers again
        return result

    async def request_poll(self, timeout_s: float = 100.0) -> bool:
        """Have the device polled now and wait for a poll that began after this
        call. True if it gave a new reading. Needs the loop to be running."""
        if self._stopping:
            return False
        answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._poll_waiters.append(answer)
        self.wake.set()
        try:
            done, _ = await asyncio.wait({answer}, timeout=timeout_s)
        finally:
            if answer in self._poll_waiters:
                self._poll_waiters.remove(answer)
        return bool(done) and answer.result()

    @staticmethod
    def _answer(waiters: list[asyncio.Future[bool]], ok: bool) -> None:
        for w in waiters:
            if not w.done():
                w.set_result(ok)

    async def poll(self, stop: asyncio.Event | None = None) -> None:
        self._stop = stop
        async with self.exclusive():
            if self._stopping:
                return  # stopped while waiting for a turn: leave the radio free
            self.wake.clear()  # this poll serves everyone who asked until now...
            waiters, self._poll_waiters = self._poll_waiters, []  # ...and nobody later
            before = self._good_reads
            self.stages.round += 1
            try:
                with self.stages.stage("poll"):
                    await self._poll()
            finally:
                self.last_poll_ok = self._good_reads > before
                self._count(self.last_poll_ok)
                self._answer(waiters, self.last_poll_ok)
        self.polled = True
        self.progress_at = self._rt.mono()
        self._rt.polled(self)

    def _count(self, ok: bool) -> None:
        self.failures = 0 if ok else self.failures + 1
        if not self.backed_off:
            if self._backed_off_at is not None:
                log.info("%s: asked as often as usual again", self.name)
            self._backed_off_at = None
        elif self._backed_off_at is None:
            self._backed_off_at = self._rt.mono()
            log.info("%s: no reading in %d polls, asked less often from now on", self.name,
                     self.failures)

    @property
    def interval_s(self) -> float:
        """From the beginning of one poll to that of the next."""
        normal = self._rt.poll.interval_s
        if self.failures < BACKOFF_AFTER or not self._may_back_off:
            return normal
        doublings = min(self.failures - BACKOFF_AFTER + 1, 10)  # more make no difference
        return max(normal, min(normal * 2**doublings, BACKOFF_MAX_S))

    @property
    def _may_back_off(self) -> bool:
        return True

    @property
    def backed_off(self) -> bool:
        return self.interval_s > self._rt.poll.interval_s

    @property
    def not_found(self) -> bool:
        """The last poll failed because the device was not heard, or the scan could not run."""
        return self.miss not in (None, Miss.NO_READING)

    def heard(self) -> None:
        """The device was heard in a scan for another one. If it could not be found before,
        that is news, and it is asked now, though not more often than usual. One that was
        found and then did not answer may well be heard all the time."""
        if (self.not_found and self.backed_off and self._due_at is not None
                and self._rt.mono() - self._asked_at >= self._rt.poll.interval_s):
            self.wake.set()

    def ask_afresh(self) -> None:
        """Bluetooth has been restarted: ask now, and as often as usual at first."""
        self.failures, self._backed_off_at = 0, None
        self.wake.set()

    async def loop(self, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                self._asked_at = self._rt.mono()
                await self.poll(stop)
                await self._pause(stop)
        finally:
            self._answer(self._poll_waiters, False)  # no poll will come

    async def _pause(self, stop: asyncio.Event) -> None:
        """Until the next poll. While the device is asked less often, its alerts are still
        looked at once in every usual interval: silence is to be reported on time, and this
        shows that the loop is not stuck."""
        due = self._due_at = self._asked_at + self.interval_s
        try:
            while True:
                left = max(0.0, due - self._rt.mono())
                await wait_first(
                    self._rt.sleep(min(left, self._rt.poll.interval_s)), stop, self.wake)
                if (stop.is_set() or self.wake.is_set() or not self.backed_off
                        or self._rt.mono() >= due):
                    return
                self.stages.round += 1
                self._watch()
                self.progress_at = self._rt.mono()
        finally:
            self._due_at = None

    def _watch(self) -> None:
        """What a poll without an answer does, apart from asking."""
        self._run_alerts(self._silent_context)

    def _run_alerts(self, context: Callable[[], Context]) -> None:
        events: list[AlertEvent] = []
        with self.stages.stage("alerts"):
            events = self.engine.evaluate(context())
        # queued before the alert state is saved: an alert recorded as active must
        # not be lost because its event could not be stored
        self._post(events)
        with self.stages.stage("persist alerts"):
            self._save_state(self._state_key("alerts"), json.dumps(self.engine.snapshot()))
            self._save_silence()

    def age(self, mono: float) -> float | None:
        """Seconds since the last good reading; None if there was none."""
        return None if self.reading_at is None else mono - self.reading_at

    def _silence(self, mono: float) -> float:
        return mono - self.silent_since

    @property
    def silent_since(self) -> float:
        """Monotonic time of the last reading. Until the first one: since when there was none,
        as far as an earlier run knew, or else the start."""
        if self.reading_at is not None:
            return self.reading_at
        return self._started if self._silent_before is None else self._silent_before

    @property
    def _silence_known(self) -> bool:
        """Whether silent_since is more than the start of this run."""
        return self.reading_at is not None or self._silent_before is not None

    def _load_silence(self) -> float | None:
        """Without a boot id it is not known if the times of an earlier run mean anything."""
        try:
            text = self._rt.store.get_state(self._state_key("silent_since"))
            if text is None or text == ENDED or self._rt.boot_id is None:
                return None
            saved = json.loads(text)
            since, boot = saved["since"], saved["boot"]
        except Exception:
            log.warning("%s: since when it is silent could not be read", self.name)
            return None
        if boot != self._rt.boot_id or type(since) is not int or not (
                0 <= since <= self._started):
            return None
        self._saved_state[self._state_key("silent_since")] = text
        return since

    def _save_silence(self) -> None:
        """One write when a silence has lasted, one when it ends."""
        if self._rt.boot_id is None:
            return
        if self._silence(self._rt.mono()) >= SILENCE_SAVED_S:
            text = json.dumps({"since": int(self.silent_since), "boot": self._rt.boot_id})
        elif self.reading_at is not None and self._silence_saved:
            text = ENDED
        else:
            return
        self._save_state(self._state_key("silent_since"), text)
        self._silence_saved = text != ENDED

    async def _read(self) -> Any:
        """A reading, kept as the last good one, or None. Holds the device's lock, so no
        other session with its address is open."""
        try:
            r = await self._bounded(self.driver.read())  # type: ignore[attr-defined]
        except DriverError as exc:
            log.warning("%s read failed: %s", self.name, exc)
            await self._no_answer(exc)
            return None
        except Exception as exc:
            log.exception("%s read failed", self.name)
            self.last_error, self.miss = without_addresses(repr(exc)), Miss.NO_READING
            return None
        self.reading, self.reading_at, self.last_error = r, self._rt.mono(), None
        self.answered_at, self.miss = self.reading_at, None
        self._good_reads += 1
        return r

    async def _no_answer(self, exc: DriverError) -> None:
        """Why there is no reading in this poll. Holds the device's lock, as _read does."""
        self.last_error = without_addresses(str(exc))
        if isinstance(exc, ScanFailed):
            self.miss = Miss.NO_SCAN
        elif not isinstance(exc, DeviceNotFound):
            self.miss = Miss.NO_READING
        else:
            self.miss = Miss.AWAY if exc.others_heard else Miss.DEAF
            await self._rt.release([self.device.config.address])  # for the next poll

    def _post(self, events: list[AlertEvent]) -> None:
        self._rt.post([replace(e, device=self.name) for e in events], self._label)

    # --- driver time limit ---------------------------------------------------

    async def _bounded(self, awaitable: Awaitable[T]) -> T:
        """Await a driver call for at most driver_timeout_s.

        On timeout the call is cancelled but not awaited (asyncio.wait_for would
        wait for the cancelled call to finish, and a hung cleanup would block us
        again) and DriverError is raised. The abandoned task's outcome is
        retrieved and discarded when it eventually finishes."""
        timeout = self._rt.driver_timeout_s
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

    def _state_key(self, what: str) -> str:
        return state_key(self.name, self.kind, what)

    def _load_state(self, key: str) -> dict | None:
        text = self._rt.store.get_state(key)
        if text is None:
            return None
        try:
            saved = json.loads(text)
        except ValueError:
            log.warning("ignoring unreadable saved %s state", key)
            return None
        return saved if isinstance(saved, dict) else None

    def _save_state(self, key: str, text: str, durable: bool = False) -> None:
        """Write a state value only when it differs from the last one written
        (a failed write is not recorded, so it is retried next poll).
        durable: see Store.set_state."""
        self.unsaved.discard(key)
        if self._saved_state.get(key) == text:
            return
        self.unsaved.add(key)
        self._rt.store.set_state(key, text, durable=durable)
        self._saved_state[key] = text
        self.unsaved.discard(key)

    def state_lost(self) -> None:
        """The store has another database now: write every state again."""
        self._silence_saved = True  # perhaps, an old one
        self._saved_state.clear()
        self.unsaved.clear()

    def save_known(self) -> None:
        """Write the state as it is in this run, whatever is in the store, for a store in
        memory that is to be copied into the database."""
        self.state_lost()
        self._save_state(self._state_key("alerts"), json.dumps(self.engine.snapshot()))

    # --- settings copy --------------------------------------------------------

    def _settings_due(self) -> bool:
        if self._stopping:
            return False  # a battery may be waiting for the radio to be made safe
        mono = self._rt.mono()
        if self._settings_at is not None and mono - self._settings_at < SETTINGS_REFRESH_S:
            return False
        failed = self._settings_failed_at
        return failed is None or mono - failed >= SETTINGS_RETRY_S

    async def _copy_settings(self) -> list[AlertEvent]:
        """Daily copy of the device's settings.
        Not a counted stage: a failure (device or database) is logged, retried
        SETTINGS_RETRY_S later, and never touches control or alerts. Returns
        INFO notes for watched settings that changed."""
        driver = self.driver
        try:
            values = await self._bounded(driver.read_settings())
            previous = self._rt.store.latest_settings(self.name)
            self._rt.store.add_settings(
                self._rt.wall(), self.name, {address: raw.hex() for address, raw in values.items()})
            watched = driver.watched_settings & values.keys() & previous.keys()
            changed = [
                address for address in sorted(watched)
                if driver.comparable_setting(address, bytes.fromhex(previous[address]))
                != driver.comparable_setting(address, values[address])
            ]
        except DriverError as exc:
            self._settings_failed_at = self._rt.mono()
            log.warning("%s settings not read: %s", self.name, exc)
            return []
        except Exception:
            self._settings_failed_at = self._rt.mono()
            log.exception("%s settings snapshot failed", self.name)
            return []
        self._settings_at = self._rt.mono()
        self._settings_failed_at = None
        wall = self._rt.wall()
        notes = []
        for address in changed:
            log.info("%s setting %#06x changed: %s -> %s",
                     self.name, address, previous[address], values[address].hex())
            notes.append(AlertEvent(wall=wall, key="settings_changed", tier=Tier.INFO,
                                    kind="note",
                                    message=f"{self.kind} setting {address:#06x} changed"))
        return notes

    async def close(self) -> None:
        """End a held-open connection cleanly. Never raises."""
        try:
            await self._bounded(self.driver.close())
        except Exception:
            log.warning("%s close failed", self.name, exc_info=True)


class ChargerMonitor(DeviceMonitor):
    driver: ChargerDriver
    reading: ChargerReading | None

    def __init__(self, device: Device, driver: ChargerDriver, rt: Runtime, labelled: bool,
                 battery: BatteryMonitor | None = None,
                 options: dict[str, Value] | None = None, allow_writes: bool = False) -> None:
        self._battery = battery  # the one it charges, for comparing voltages
        self._battery_used_at: float | None = None  # its last reading already compared
        self.allow_writes = allow_writes  # that of [control]: a charger has none of its own
        super().__init__(device, driver, rt, labelled, options)

    def _make_engine(self) -> AlertEngine:
        for key in self.driver.alert_defaults:
            if not is_charger_threshold(key):
                raise ValueError(f"the charger driver may not set alert threshold {key}")
        saved = self._load_state(self._state_key("alerts"))
        if saved is None and self.name == self.kind:
            saved = self._load_state("alerts")  # where it was before 2026-12-23
        # until 2026-12-26 the battery's state held voltage_mismatch; its first poll
        # drops it there, so this happens once
        if (self.name == self.kind and self._battery is not None
                and self._battery.name == self._battery.kind):
            old = (self._load_state("alerts") or {}).get("active")
            if isinstance(old, dict) and "voltage_mismatch" in old:
                saved = saved or {}
                active = saved.get("active")
                saved["active"] = {**(active if isinstance(active, dict) else {}),
                                   "voltage_mismatch": old["voltage_mismatch"]}
        return AlertEngine(self._thresholds(), self._rt.urgent_repeat_s, saved=saved,
                           rules=rules_for(CHARGER_RULES, self.driver.alert_rules),
                           boot_id=self._rt.boot_id)

    async def _poll(self) -> None:
        new = await self._read()
        with self.stages.stage("store"):
            if new is not None:
                self._rt.store.add_charger(self.name, new, self._rt.clock.observe())
        self._run_alerts(lambda: self._context(new))
        # last, as it can take long; not from a device that has just failed to answer
        if new is not None and self._settings_due():
            self._post(await self._copy_settings())

    def _silent_context(self) -> Context:
        return self._context(None)

    def _new_battery_reading(self) -> BatteryReading | None:
        """The battery's reading if it was obtained since this charger's last
        poll: alerts must not judge one old sample again and again."""
        if self._battery is None or self._battery.reading_at == self._battery_used_at:
            return None
        self._battery_used_at = self._battery.reading_at
        return self._battery.reading

    def _context(self, new: ChargerReading | None) -> Context:
        mono = self._rt.mono()
        return Context(
            mono=mono, wall=self._rt.wall(), mode=None,
            battery=self._new_battery_reading(), battery_age_s=None,
            charger=new, charger_age_s=self._silence(mono),
            decision=NO_DECISION, limits=UNKNOWN_LIMITS, soc_24h_ago=None,
            cell_temp_rise_per_min=None, max_full_ah=None, charger_enabled=True,
            shore_power_in_storage=False, age_known=self._silence_known,
        )


class BatteryMonitor(DeviceMonitor):
    driver: BatteryDriver
    reading: BatteryReading | None

    def __init__(self, device: Device, driver: BatteryDriver, rt: Runtime,
                 labelled: bool, options: dict[str, Value] | None = None) -> None:
        super().__init__(device, driver, rt, labelled, options)
        self.control = device.control
        self.mode = Mode(device.control.mode)
        # best full capacity seen: loaded once, then raised by each new reading
        self._max_full_ah: float | None = None
        try:
            self._max_full_ah = rt.store.max_full_ah(self.name)
        except Exception:
            log.exception("could not load the best full capacity; starting from none")
        self.limits: ColdLimits | None = None
        # monotonic time of the last good read; None = those in use may be out of date
        self._limits_at: float | None = None
        self._limits_failed_at: float | None = None  # last failed daily re-read
        # what the battery reported, if that was not accepted; until a read is accepted,
        # also across restarts
        self.limits_refused = self._load_refused()
        self._refused_saved = self.limits_refused is not None  # it is in the database
        # it was refused before a restart, and the battery has given no limits since
        self._refused_before = self._refused_saved
        # lowest cell temperature seen while there was no controller, also in earlier
        # runs, and what of it is in the database. inf = none, -inf = not known, take it
        # as cold
        self._coldest_before = self._cold_saved = self._load_cold_seen()
        self._unread_s = 0.0  # see _limits_unread_s
        self._unread_seen: float | None = None  # the last poll, if it counts
        self.controller: ChargeController | None = None
        self._latch_synced = False  # a set cold latch is on the disk, by a synced write
        self._latch_clear_at: float | None = None  # clear since then, but not on the disk
        # why they could not be read in this poll, if the battery was not found
        self._limits_missed: DeviceNotFound | None = None
        # that the saved limits cannot be used, while the battery's are not read either
        self._limits_warned = False
        # charging waits for the first warm reading, because nothing was saved about the battery
        self.first_warm_due = False
        self._new = False  # the latest reading was obtained in this poll
        # cell temperatures with their times: the last one, and as far back as one
        # that is TEMP_RISE_WINDOW_S[0] older
        self._temps: list[tuple[float | None, float]] = []
        self._currents: list[tuple[float, float]] = []  # see recent_currents
        self._limits_forgotten = 0  # how often
        self._pre_command = False  # last reading predates a successful send
        self.decision: Decision | None = None  # last real controller decision
        self._awaiting: bool | None = None  # Charge MOS state sent, not yet reported
        self._would: bool | None = None  # dry run: the wanted state already noted
        # discharge was switched off on purpose: no alert about it until a reading
        # shows it on again. Set it before the write.
        self.discharge_off_requested = False
        self.options_unsaved = False  # the return to "auto" is not in the database yet

    @property
    def allow_writes(self) -> bool:  # type: ignore[override]
        return self.control.allow_writes

    @property
    def charging(self) -> str:
        """The charging option: "auto" | "on" | "off"."""
        return str(self.options.get(CHARGING, "auto"))

    def reconfigure(self, device: Device, options: dict[str, Value]) -> None:
        super().reconfigure(device, options)
        self.control = device.control
        self.mode = Mode(device.control.mode)
        if self.controller is not None:
            self.controller.reconfigure(self.control)
            self.controller.set_charging(self.charging)

    def status(self) -> dict[str, object]:
        return {
            **super().status(), "limits": self.limits, "limits_fresh": self.limits_fresh,
            "decision": None if self.decision is None else self._masked(self.decision),
            "mode": self.mode.value, "charging": self.charging,
        }

    def _make_engine(self) -> AlertEngine:
        for key in self.driver.alert_defaults:
            if is_charger_threshold(key):
                raise ValueError(f"the battery driver may not set alert threshold {key}")
        return AlertEngine(self._thresholds(), self._rt.urgent_repeat_s,
                           saved=self._load_state(self._state_key("alerts")),
                           rules=rules_for(BATTERY_RULES, self.driver.alert_rules),
                           boot_id=self._rt.boot_id)

    @property
    def interval_s(self) -> float:
        if self._awaiting is None:
            return super().interval_s
        # A battery that has vanished meanwhile is not looked for without end. But it is not
        # asked less often than usual either: the last reading can be from before the command,
        # and say that charging is on when it was just switched off.
        poll = self._rt.poll
        return poll.verify_interval_s if self.failures < BACKOFF_AFTER else poll.interval_s

    @property
    def _may_back_off(self) -> bool:
        """Not if it may be waiting to be charged: its charging is off, or that is not
        known, but see UNREAD_BACKOFF_S."""
        if self.reading is None:
            return self._rt.mono() - self._started >= UNREAD_BACKOFF_S
        return self.reading.charge_mos_on

    async def _poll(self) -> None:
        self._limits_missed = None
        if not self.driver.controls_charge:
            pass  # monitor only: no controller, so nothing is ever sent
        elif self.limits is None:
            await self._read_limits()
        elif self._limits_refresh_due():
            await self._refresh_limits()
        if self._limits_missed is None:
            new = await self._read_battery()
        else:  # it is not there: no second scan of 20 s in the same poll
            await self._no_answer(self._limits_missed)
            new, self._new = None, False
        mono, wall = self._rt.mono(), self._rt.wall()
        with self.stages.stage("store"):
            if new is not None:
                self._rt.store.add_battery(self.name, new, self._rt.clock.observe())
        if self.options_unsaved:
            self.save_options()
        if new is not None and new.soc <= max(self.control.low_soc, CHARGING_OFF_MIN_SOC):
            self._end_charging_off(f"at {new.soc}% state of charge")

        decision = self._held_decision()
        with self.stages.stage("controller"):
            decision = await self._control(mono, wall)
        if self.controller is not None and self.controller.low_cell:
            self._end_charging_off("because a cell was low and the battery is to be "
                                   "charged until it is full")
        self._save_cold_state()
        self._end_cold_seen()

        self._run_alerts(lambda: self._context(mono, wall, decision))
        # last, so that a slow or failing settings read delays neither; not from a device
        # that has just failed to answer
        if new is not None and self._settings_due():
            self._post(await self._copy_settings())

    def _watch(self) -> None:
        # these are tried again at every poll if they failed
        if self.options_unsaved:
            self.save_options()
        self._save_cold_state()
        super()._watch()

    def _silent_context(self) -> Context:
        return self._context(self._rt.mono(), self._rt.wall(), self._held_decision())

    async def _read_battery(self) -> BatteryReading | None:
        r = await self._read()
        self._new = r is not None
        if r is None:
            return None
        assert self.reading_at is not None
        wall = self._rt.wall()
        self._currents = [(at, amps) for at, amps in self._currents if 0 <= wall - at <= WINDOW_S]
        self._currents.append((wall, r.current))
        self._temps.append((r.cell_temp_c, self.reading_at))
        while len(self._temps) > 2 and (
                self.reading_at - self._temps[1][1] >= TEMP_RISE_WINDOW_S[0]):
            del self._temps[0]
        if (self.controller is None and r.cell_temp_c is not None
                and TEMP_RANGE_C[0] <= r.cell_temp_c <= TEMP_RANGE_C[1]):
            self._coldest_before = min(self._coldest_before, r.cell_temp_c)
        self._pre_command = False
        if self._max_full_ah is None or r.full_ah > self._max_full_ah:
            self._max_full_ah = r.full_ah
        if self._awaiting is not None and r.charge_mos_on == self._awaiting:
            self._awaiting = None  # confirmed
        if r.discharge_mos_on:
            self.discharge_off_requested = False
        return r

    def recent_currents(self) -> tuple[tuple[float, float], ...]:
        """(wall time, current) of the readings of the last WINDOW_S, newest last.
        Empty after a restart."""
        return tuple(self._currents)

    def _end_charging_off(self, reason: str) -> None:
        """A forgotten charging option "off" must not drain the battery. It ends in
        memory first, so also when the database cannot be written."""
        if self.charging != "off":
            return
        self.options = {k: v for k, v in self.options.items() if k != CHARGING}
        if self.controller is not None:
            self.controller.set_charging(self.charging)
        self._post([AlertEvent(
            wall=self._rt.wall(), key="charging_resumed", tier=Tier.WARNING, kind="note",
            message=f'Charging option returned from "off" to "auto" {reason}')])
        self.options_unsaved = True
        self.save_options()

    def save_options(self) -> None:
        """Save the options of all devices; if that fails, again at each poll."""
        try:
            self._rt.save_options()
        except Exception:
            log.warning("%s: options not saved, trying again at the next poll", self.name,
                        exc_info=True)
            self.options_unsaved = True
        else:
            self.options_unsaved = False
        self._rt.keep_safe()

    # --- what the cold rule must not forget -------------------------------------

    def _save_cold_state(self, stopping: bool = False) -> None:
        """The latch together with new limits: those on the disk without the latch that they
        set would look to the next run like limits that have not changed, and with the old
        limits it could end the latch too early."""
        self._save_controller(stopping)
        self._save_limits()
        self._rt.keep_safe()

    @property
    def safety_unsaved(self) -> bool:
        """The database did not take the last change of what the cold rule needs."""
        waiting = {"controller", "limits"}
        if self.controller is None:  # else that has taken it over
            waiting.add("cold_seen")
        return ((self.limits_refused is not None) != self._refused_saved
                or any(self._state_key(what) in self.unsaved for what in waiting))

    @staticmethod
    def _cold_text(coldest: float) -> str:
        if coldest >= COLD_TRIP_RANGE_C[1]:
            return ENDED
        return COLD_UNKNOWN if coldest == -math.inf else str(math.floor(coldest))

    def _save_controller(self, stopping: bool) -> None:
        """Save the state of the controller or, while there is none, how cold it was.
        A cold latch is synced to the disk when it is set (and once in a run that starts
        with it), so that a power cut cannot lose it. "On" stays blocked in this poll, so
        none goes out before that. Losing a cleared one is the safe side. So a cleared one
        is written only when it has been clear for LATCH_CLEAR_S or the service is
        stopping: a cell that flickers around the limit must not cause a sync each time."""
        with self.stages.stage("persist controller"):
            if self.controller is None:
                self._save_cold_seen()
                return
            latched = self.controller.cold_latched
            self.first_warm_due = self.first_warm_due and latched
            snapshot = self.controller.snapshot()
            if latched or not self._latch_synced:
                self._latch_clear_at = None
            else:
                mono = self._rt.mono()
                if self._latch_clear_at is None:
                    self._latch_clear_at = mono
                if not stopping and mono - self._latch_clear_at < LATCH_CLEAR_S:
                    latched = True
                    snapshot["cold_latched"] = "1"
            text, limits = json.dumps(snapshot), self._limits_to_save()
            if limits is None:
                self._save_state(self._state_key("controller"), text,
                                 durable=latched and not self._latch_synced)
            else:
                self._save_with_limits(text, limits)
            self._latch_synced = latched

    def _limits_to_save(self) -> str | None:
        """Those that were read from the battery, if they are not in the database yet."""
        if self.limits_refused is not None or self._limits_at is None:
            return None
        text = self._limits_text(self.limits)
        return None if self._saved_state.get(self._state_key("limits")) == text else text

    def _save_with_limits(self, controller: str, limits: str) -> None:
        rows = {self._state_key("controller"): controller, self._state_key("limits"): limits}
        self.unsaved.update(rows)
        self._rt.store.set_cold_state(*rows.items())
        self._saved_state.update(rows)
        self.unsaved.difference_update(rows)

    def _load_controller(self) -> tuple[dict[str, str] | None, str | None]:
        """The saved state of the controller, None if there is none, and why it could not
        be read, None if it could: if not, a cold latch may have been in it. That is also
        so if there is none, whatever the reason: it was lost, the battery had another name,
        or this is its first start. Values that are not text are left out, so the controller
        uses its defaults for them."""
        try:
            text = self._rt.store.get_state(self._state_key("controller"))
        except Exception as exc:
            return None, f"database error: {exc}"
        if text is None:
            return None, STATE_LOST if self._rt.saved_state_lost else NOTHING_SAVED
        try:
            saved = {k: v for k, v in json.loads(text).items() if isinstance(v, str)}
        except Exception as exc:
            return None, f"damaged content: {exc}"
        if saved.get("cold_latched") not in ("0", "1"):
            return saved, "damaged content: no valid cold_latched"
        return saved, None

    def state_lost(self) -> None:
        super().state_lost()
        self._latch_synced = self._refused_saved = False
        self._latch_clear_at = None
        self._cold_saved = math.inf

    def save_known(self) -> None:
        super().save_known()
        if not self.driver.controls_charge:
            return
        if self.controller is not None:
            self._save_state(self._state_key("controller"),
                             json.dumps(self.controller.snapshot()))
        if self.limits is not None:
            self._save_state(self._state_key("limits"), self._limits_text(self.limits))
        refused = self.limits_refused
        self._save_state(self._state_key("limits_refused"),
                         ENDED if refused is None else self._limits_text(refused))
        self._refused_saved = refused is not None
        self._save_state(self._state_key("cold_seen"), ENDED)
        if self.controller is None:  # else it has taken that over
            self._save_cold_seen()

    def database_damaged(self) -> None:
        """While there is no controller, only the damaged file knew whether there was a
        cold latch."""
        if self.controller is None:
            self._coldest_before = -math.inf

    def adopt_saved(self) -> None:
        """After state_lost: take over from the database what an earlier run saved there and
        this one could not know, then save what holds now, before anything else can end this
        run. Of the cold side the more careful of the two holds. What cannot be read counts
        as cold and refused. Call it with the options of the database in force."""
        try:
            self._max_full_ah = max(
                self._max_full_ah or 0.0, self._rt.store.max_full_ah(self.name) or 0.0) or None
        except Exception:
            log.warning("%s: could not load the best full capacity", self.name, exc_info=True)
        if not self.driver.controls_charge:
            return
        try:
            coldest = self._load_cold_seen()
        except Exception:
            log.warning("%s: saved cold temperature not read", self.name, exc_info=True)
            coldest = -math.inf
        self._cold_saved = coldest
        self._coldest_before = min(self._coldest_before, coldest)
        try:
            refused = self._load_refused()
        except Exception:
            log.warning("%s: saved refusal of the cold limits not read", self.name, exc_info=True)
            refused = UNKNOWN_LIMITS
        self._refused_saved = refused is not None
        # limits accepted or refused in this run are newer than that
        if refused is not None and self.limits_refused is None and self._limits_at is None:
            self.limits_refused, self._refused_before = refused, True
            if self.controller is not None:
                self.controller.refuse_limits()
        if self.controller is not None:
            self.controller.note_cold(coldest)
            saved, fault = self._load_controller()
            if fault is not None:
                self._warn_controller_unreadable(fault)
                self.controller.note_cold(-math.inf)
            if (wrong := self._saved_limits()[1]) is not None:
                self._warn_limits_unusable(wrong)
                self.controller.note_cold(-math.inf)
            if saved is not None:
                if saved.get("mode") != self.mode.value:  # changed since: a new band
                    saved.pop("storage_on", None)
                self.controller.adopt(saved)
        elif self._load_controller()[1] is not None:
            self._coldest_before = -math.inf  # the next run must know that too
        self._save_cold_state()

    def _load_cold_seen(self) -> float:
        """What _save_cold_seen saved in an earlier run; inf if nothing. A value that makes
        no sense counts as very cold: a cell was cold, and how cold is not known."""
        key = self._state_key("cold_seen")
        text = self._rt.store.get_state(key)
        if text is None or text == ENDED or not self.driver.controls_charge:
            return math.inf
        if text == COLD_UNKNOWN:
            return -math.inf
        try:
            coldest = float(text)
        except ValueError:
            coldest = math.nan
        if TEMP_RANGE_C[0] <= coldest < COLD_TRIP_RANGE_C[1]:
            return coldest
        log.warning("%s: unreadable saved %s state, taken as cold", self.name, key)
        return -math.inf

    def _save_cold_seen(self) -> None:
        """Without a controller there is no cold latch to save, and the next run must know
        that a cell was cold, or that this is not known. Written only below the highest
        trip there can be, and rounded down to a whole degree, so at most once for each
        degree that it gets colder. Synced to the disk: a power cut may be how this run ends."""
        coldest = self._coldest_before
        if (not self.driver.controls_charge or coldest >= COLD_TRIP_RANGE_C[1]
                or coldest >= self._cold_saved):
            return
        self._save_state(self._state_key("cold_seen"), self._cold_text(coldest), durable=True)
        self._cold_saved = coldest if coldest == -math.inf else math.floor(coldest)

    def _end_cold_seen(self) -> None:
        """The controller has taken over what _save_cold_seen saved. That may go once the
        controller's own state is saved, and the limits by which it judged it."""
        if self._cold_saved == math.inf or self._state_key("controller") not in self._saved_state:
            return
        with self.stages.stage("persist cold limits"):
            if self._saved_limits()[0] is not None:
                self._save_state(self._state_key("cold_seen"), ENDED)
                self._cold_saved = math.inf

    def _load_refused(self) -> ColdLimits | None:
        """The limits that were refused before a restart, if none have been accepted
        since; NaN if the saved values cannot be read."""
        key = self._state_key("limits_refused")
        text = self._rt.store.get_state(key)
        if text is None or text == ENDED or not self.driver.controls_charge:
            return None
        try:
            saved = json.loads(text)
            return ColdLimits(trip_c=float(saved["trip_c"]), recover_c=float(saved["recover_c"]))
        except (ValueError, TypeError, KeyError, OverflowError):
            log.warning("%s: unreadable saved %s state, taken as refused", self.name, key)
            return UNKNOWN_LIMITS

    # --- cold limits ----------------------------------------------------------

    async def _read_limits(self) -> None:
        forgotten = self._limits_forgotten
        try:
            limits = check_cold_limits(await self._bounded(self.driver.read_cold_limits()))
        except ColdLimitsRefused as exc:
            self._refuse_limits(exc)
            return
        except DriverError as exc:
            log.warning("%s cold limits not read yet: %s", self.name, exc)
            self._note_missed(exc)
            self._use_saved_limits()
            return
        except Exception:
            log.exception("%s cold limits read failed", self.name)
            self._use_saved_limits()
            return
        if forgotten != self._limits_forgotten:
            return  # changed since: these may be the old ones
        # by way of the saved ones, so that a change since then is noticed
        saved, wrong = self._saved_limits()
        self._start_control(limits if saved is None else saved, limits_saved=saved is not None)
        if wrong is not None:
            # whether they have changed, and a cell was cold by them, is not known
            self._warn_limits_unusable(wrong)
        if saved is None:  # also if there were none: by which ones a latch ended is not known
            self.controller.note_cold(-math.inf)
        self.controller.set_limits(limits)
        self.limits, self.limits_refused = limits, None
        self._limits_at = self._rt.mono()
        log.info("%s cold limits: trip %.1f C, recover %.1f C", self.name,
                 limits.trip_c, limits.recover_c)

    def _note_missed(self, exc: DriverError) -> None:
        if isinstance(exc, DeviceNotFound):
            self._limits_missed = exc

    def _refuse_limits(self, exc: ColdLimitsRefused) -> None:
        """The battery answered, but with limits that cannot be right. The real ones may
        be higher than any known before, so "charge on" is not sent at all until a read
        is accepted, which is tried at every poll."""
        log.warning("%s cold limits refused, charging is not switched on: %s", self.name, exc)
        self.limits_refused, self._refused_before = exc.limits, False
        self._limits_at = None
        if self.controller is not None:
            self.controller.refuse_limits()
        self._save_limits()  # at once: a restart must not forget it
        self._rt.keep_safe()

    def _start_control(self, limits: ColdLimits, limits_saved: bool) -> None:
        saved, fault = self._load_controller()
        controller = ChargeController(
            self.control, limits, saved=saved, limits_saved=limits_saved)
        controller.set_charging(self.charging)  # before its first step
        controller.note_cold(self._coldest_before)
        if fault is not None:
            controller.note_cold(-math.inf)  # sets the cold latch
            self._warn_controller_unreadable(fault)
        self.limits, self.controller = limits, controller

    def _warn_controller_unreadable(self, fault: str) -> None:
        # with a database that is away it is not known whether something is saved
        self.first_warm_due = (
            fault in (NOTHING_SAVED, STATE_LOST) and not self._rt.store.in_memory)
        log.warning("%s: whether a cell was cold before is not known (%s); charging is held "
                    "until the battery is seen warm (at its recover temperature or above)",
                    self.name, fault)

    def _warn_limits_unusable(self, wrong: Exception) -> None:
        log.warning("%s: the saved cold limits cannot be used, so charging is held until the "
                    "battery is seen warm (at its recover temperature or above): %r",
                    self.name, wrong)

    def _saved_limits(self) -> tuple[ColdLimits | None, Exception | None]:
        """The saved limits, None if there are none that can be used. And what is wrong if
        there may be some that cannot: then a cell counts as having been cold."""
        try:
            text = self._rt.store.get_state(self._state_key("limits"))
            if text is None:
                return None, None
            saved = json.loads(text)
            return check_cold_limits(ColdLimits(
                trip_c=float(saved["trip_c"]), recover_c=float(saved["recover_c"]))), None
        except Exception as exc:  # the database, or nonsense in it
            return None, exc

    def _use_saved_limits(self) -> None:
        """After a restart, when the limits cannot be read: control with those read
        before it, if there are any. The battery may have others by now, so they are in
        doubt until a read works, which is tried at every poll. Not after the battery
        has reported some that were refused, in this run or before it."""
        if self.limits_refused is not None:
            return
        limits, wrong = self._saved_limits()
        if limits is None:
            if wrong is not None and not self._limits_warned:  # this is tried at every poll
                log.warning("%s: the cold limits that were saved cannot be used either, so "
                            "charging is not controlled until the battery's are read: %r",
                            self.name, wrong)
                self._limits_warned = True
            return
        self._start_control(limits, limits_saved=True)
        log.warning("%s: using the saved cold limits (trip %.1f C, recover %.1f C) until "
                    "they can be read", self.name, limits.trip_c, limits.recover_c)

    def _save_limits(self) -> None:
        """Save the limits for _use_saved_limits, if they are fresh from the battery, or
        else that they are refused. That is written when it begins, not again when the
        refused values change, and ends when limits are accepted. Accepted ones are synced
        to the disk, as the latch is: with older ones the next run could end it too early.
        That is once in a run and when they change. They go with the latch, see
        _save_cold_state, so they are not written here: if that failed, all of it waits.
        Called at every poll, so that a failed write is tried again."""
        with self.stages.stage("persist cold limits"):
            refused = self.limits_refused
            if refused is not None:
                if not self._refused_saved:
                    self._save_state(self._state_key("limits_refused"),
                                     self._limits_text(refused), durable=True)
                    self._refused_saved = True
            elif self._limits_at is not None:
                if self._refused_saved and self._limits_to_save() is None:
                    self._save_state(self._state_key("limits_refused"), ENDED)
                    self._refused_saved = False

    @staticmethod
    def _limits_text(limits: ColdLimits) -> str:
        return json.dumps({"trip_c": limits.trip_c, "recover_c": limits.recover_c})

    def forget_cold_limits(self) -> None:
        """The battery's limits were changed: read them again at the next poll. Call
        this inside the operation that writes them, before the write, so that no poll
        comes between. The old ones stay in force until then, but may be too low: see
        ChargeController.doubt_limits."""
        self._limits_at = self._limits_failed_at = None
        self._limits_forgotten += 1
        if self.controller is not None:
            self.controller.doubt_limits()

    def _limits_refresh_due(self) -> bool:
        if self._limits_at is None:  # in doubt: every poll until it works
            return True
        mono = self._rt.mono()
        if mono - self._limits_at < LIMITS_REFRESH_S:
            return False
        return self._limits_failed_at is None or mono - self._limits_failed_at >= LIMITS_RETRY_S

    async def _refresh_limits(self) -> bool:
        """Re-read of the cold limits: daily, while they are in doubt, and before "charge
        on". Returns whether it worked. Not a counted stage: a battery that is merely
        unreachable must not raise internal_error. A failed read keeps the old limits and
        is tried again LIMITS_RETRY_S later, while they are in doubt at the next poll."""
        forgotten = self._limits_forgotten
        try:
            new = check_cold_limits(await self._bounded(self.driver.read_cold_limits()))
        except ColdLimitsRefused as exc:
            self._limits_failed_at = self._rt.mono()
            self._refuse_limits(exc)
            return False
        except DriverError as exc:
            self._limits_failed_at = self._rt.mono()
            log.warning("%s cold limits re-read failed, keeping the old ones: %s",
                        self.name, exc)
            self._note_missed(exc)
            return False
        except Exception:
            self._limits_failed_at = self._rt.mono()
            log.exception("%s cold limits re-read failed, keeping the old ones", self.name)
            return False
        if forgotten != self._limits_forgotten:
            return False  # changed since: these may be the old ones
        self._limits_at = self._rt.mono()
        self._limits_failed_at = None
        if new != self.limits:
            log.info("%s cold limits changed: trip %.1f C, recover %.1f C", self.name,
                     new.trip_c, new.recover_c)
        self.limits, self.limits_refused = new, None
        if self.controller is not None:
            self.controller.set_limits(new)
        return True

    async def _may_send_on(self) -> bool:
        """Judge "charge on" again right before it is sent, by limits that are at most
        LIMITS_BEFORE_ON_S old: someone may have changed them with another app. If they
        cannot be read they are in doubt from now on."""
        if not self._limits_young() and not await self._refresh_limits():
            self._doubt_limits()
        return self._on_allowed()

    @property
    def limits_fresh(self) -> bool:
        """For the status only: this run has read the limits in use from the battery, they
        are not in doubt, and the daily re-read is not overdue."""
        at = self._limits_at
        return at is not None and self._rt.mono() - at <= LIMITS_REFRESH_S + LIMITS_RETRY_S

    def _limits_young(self) -> bool:
        """Whether the limits were read recently enough to send "charge on" by them."""
        at = self._limits_at
        return at is not None and self._rt.mono() - at <= LIMITS_BEFORE_ON_S

    def _doubt_limits(self) -> None:
        if self._limits_at is not None:
            self._limits_at = None
            if self.controller is not None:
                self.controller.doubt_limits()

    def _on_allowed(self) -> bool:
        """The cold rule for the last reading at its present age."""
        assert self.controller is not None
        return self.controller.may_send_on(
            self.reading, self.age(self._rt.mono()), certain=self._limits_at is not None)

    def _on_refusal(self) -> str:
        assert self.controller is not None
        return self.controller.on_refusal(
            self.reading, self.age(self._rt.mono()), certain=self._limits_at is not None)

    def _limits_unread_s(self, mono: float) -> float | None:
        """Seconds for which the limits have not been readable, None if they have been
        read (also if they were refused then: that is another alert). Call it once in
        each poll. The time after a poll without a reading does not count: a silent
        battery has an alert of its own."""
        if (not self.driver.controls_charge or self._limits_at is not None
                or self.limits_refused is not None):
            self._unread_s, self._unread_seen = 0.0, None
            return None
        if self._unread_seen is not None:
            self._unread_s += mono - self._unread_seen
        self._unread_seen = mono if self._new else None
        return self._unread_s

    # --- control ---------------------------------------------------------------

    def _held_decision(self) -> Decision:
        """Decision for alerts when the controller is not stepped: the last real
        one without its command or events, so flag-based alerts do not flap.
        NO_DECISION only before the controller has ever stepped."""
        if self.decision is None:
            return NO_DECISION
        return replace(self.decision, command=Command.NONE, events=())

    async def _control(self, mono: float, wall: float) -> Decision:
        # after ``wall`` was taken, so a jump before that is seen
        clock_ok = self._rt.clock.observe()
        if self.controller is None or self._pre_command:
            return self._held_decision()
        d = self.controller.step(mono, wall, self.mode, self.reading, self.age(mono),
                                 clock_ok=clock_ok)
        if not self.control.allow_writes:
            d = replace(d, events=self._dry_events(d))
        self.decision = d
        if (
            d.write_failed
            or d.write_undelivered
            or (d.wanted_on is not None and d.wanted_on != self._awaiting)
        ):
            self._awaiting = None  # gave up, slowed down, or no longer wanted
        if d.command is Command.NONE:
            return d
        if self.controller.cold_latched and not self._latch_synced:
            self._save_cold_state()  # the send can take long, and the process can end in it
        on = d.command is Command.CHARGE_ON
        self._awaiting = on
        if not self.control.allow_writes:
            log.info("%s: would send %s (allow_writes = false)", self.name, d.command.name)
            self.controller.confirm_sent(self._rt.mono(), d.command, ok=False)
            return d  # write_failed is masked for dry runs in _context
        if on:
            wanted_by = (self.control, self.mode, self.charging)
            allowed = await self._may_send_on()
            # the read can take long: what was decided may not be wanted any more
            changed = wanted_by != (self.control, self.mode, self.charging)
            if changed or not allowed:
                log.info("%s: CHARGE_ON not sent: %s", self.name,
                         self._on_refusal() if not allowed
                         else "the options were changed; the next poll decides again")
                self._awaiting = None
                # nothing went out, so no attempt is used up
                self.controller.confirm_sent(
                    self._rt.mono(), d.command, ok=False, delivered=False)
                self.decision = replace(
                    d, command=Command.NONE, cold_blocked=not allowed,
                    events=tuple(e for e in d.events if e != "charge_on_sent"))
                return self.decision
        try:
            await self._bounded(self.driver.set_charge_mos(on))
        except WriteRejected as exc:
            # the battery got it and said no: that uses up an attempt
            log.warning("%s: %s rejected by the battery: %r", self.name, d.command.name, exc)
            self.controller.confirm_sent(self._rt.mono(), d.command, ok=False, delivered=True)
            return d
        except Exception as exc:
            log.warning("%s: %s not delivered: %r", self.name, d.command.name, exc)
            self.controller.confirm_sent(self._rt.mono(), d.command, ok=False, delivered=False)
            return d
        log.info("%s: sent %s", self.name, d.command.name)
        self.controller.confirm_sent(self._rt.mono(), d.command, ok=True)
        self._pre_command = True
        return d

    def _dry_events(self, d: Decision) -> tuple[str, ...]:
        """The controller's events in a dry run: one note of what it would send for each
        change of what is wanted, not one for each retry, and no failure."""
        if d.wanted_on is not None and d.wanted_on != self._would:
            self._would = None
        events = []
        for name in d.events:
            if name in ("charge_on_sent", "charge_off_sent"):
                if self._would is None:
                    self._would = d.wanted_on
                    events.append("would_charge_on" if d.wanted_on else "would_charge_off")
            elif name != "write_failed":
                events.append(name)
        return tuple(events)

    # --- alerts ----------------------------------------------------------------

    def _masked(self, decision: Decision) -> Decision:
        """In a dry run nothing is sent, so nothing has failed."""
        return decision if self.control.allow_writes else replace(decision, write_failed=False)

    def _context(self, mono: float, wall: float, decision: Decision) -> Context:
        return Context(
            mono=mono,
            wall=wall,
            mode=self.mode,
            # alerts see a reading only in the poll that obtained it: a reading that
            # was not refreshed would advance hold timers on one old sample
            battery=self.reading if self._new else None,
            battery_age_s=self._silence(mono),
            charger=None,
            charger_age_s=None,
            decision=self._masked(decision),
            limits=self.limits or UNKNOWN_LIMITS,
            soc_24h_ago=self._soc_24h_ago(wall),
            cell_temp_rise_per_min=self._temp_rise_per_min(mono),
            max_full_ah=self._max_full_ah,
            charger_enabled=False,
            shore_power_in_storage=self.control.shore_power_in_storage,
            discharge_off_requested=self.discharge_off_requested,
            age_known=self._silence_known,
            limits_unread_s=self._limits_unread_s(mono),
            limits_refused=self.limits_refused,
            limits_refused_before=self._refused_before,
        )

    def _soc_24h_ago(self, wall: float) -> int | None:
        """SoC about 24 h ago, or None if the history cannot be read (the other
        alert rules must still run)."""
        try:
            return self._rt.store.soc_at_or_before(
                self.name, wall - 86400, SOC_LOOKBACK_GAP_S)
        except Exception:
            log.exception("could not read the SoC of 24 h ago; skipping that rule")
            return None

    def _temp_rise_per_min(self, mono: float) -> float | None:
        """Cell temperature change per minute since the newest reading that is at
        least TEMP_RISE_WINDOW_S[0] older than the latest (polls on request come at any
        distance); None when the latest is stale, that gap is outside
        TEMP_RISE_WINDOW_S, or either temperature is implausible."""
        if not self._new:  # a rate is evidence only once, from the poll that made it
            return None
        if len(self._temps) < 2:
            return None
        (prev_t, prev_at), (now_t, now_at) = self._temps[0], self._temps[-1]
        if mono - now_at > self.control.temp_max_age_s:
            return None
        gap = now_at - prev_at
        lo, hi = TEMP_RISE_WINDOW_S
        if not lo <= gap <= hi:
            return None
        lo_t, hi_t = TEMP_RANGE_C
        if now_t is None or prev_t is None:
            return None
        if not (lo_t <= now_t <= hi_t and lo_t <= prev_t <= hi_t):
            return None
        return (now_t - prev_t) / (gap / 60.0)

    # --- shutdown ----------------------------------------------------------------

    async def shutdown(self) -> None:
        """After the poll or operation in progress: one fresh reading, then charge
        on if warm (honours allow_writes)."""
        async with self.exclusive():
            if self.limits is not None and self._limits_at is None:
                await self._shutdown_limits()
                self._save_cold_state()
            new = await self._read_battery()
            with self.stages.stage("store"):
                if new is not None:
                    self._rt.store.add_battery(self.name, new, self._rt.clock.observe())
            with self.stages.stage("shutdown command"):
                await self._shutdown_command()
            self._save_cold_state(stopping=True)  # it may have found a cold cell

    async def _shutdown_limits(self) -> None:
        """Read limits that are in doubt or too old for "charge on". Without them only a
        cell at the highest possible limit may be charged, so try as often as "charge
        on". Takes at most SHUTDOWN_WRITE_ATTEMPTS driver calls and the waits between."""
        for attempt in range(1, SHUTDOWN_WRITE_ATTEMPTS + 1):
            if await self._refresh_limits():
                return
            if attempt < SHUTDOWN_WRITE_ATTEMPTS:
                await self._rt.sleep(SHUTDOWN_RETRY_S)
        self._doubt_limits()
        log.warning("%s shutdown: the cold limits cannot be read", self.name)

    async def _shutdown_command(self) -> None:
        if self.controller is None:
            return
        reading = self.reading
        if self._pre_command and reading is not None and self._awaiting is not None:
            # an acked command has not been seen in a reading yet: judge
            # by the state last commanded, not the pre-send reading
            reading = replace(reading, charge_mos_on=self._awaiting)
        cmd = self.controller.shutdown_command(reading, self.age(self._rt.mono()))
        if cmd is not Command.CHARGE_ON:
            return
        if not self.control.allow_writes:
            log.info("%s shutdown: would send CHARGE_ON (allow_writes = false)", self.name)
            return
        # as before an "on" in a poll; limits in doubt have been tried already
        if self._limits_at is not None and not self._limits_young():
            await self._shutdown_limits()
            self._save_cold_state()
        await self._shutdown_charge_on()

    async def _shutdown_charge_on(self) -> None:
        for attempt in range(1, SHUTDOWN_WRITE_ATTEMPTS + 1):
            if not self._on_allowed():  # each time: the reading gets older
                log.warning("%s shutdown: CHARGE_ON not sent: %s", self.name,
                            self._on_refusal())
                return
            try:
                await self._bounded(self.driver.set_charge_mos(True))
            except Exception as exc:
                log.warning("%s shutdown: CHARGE_ON attempt %d/%d not delivered: %r",
                            self.name, attempt, SHUTDOWN_WRITE_ATTEMPTS, exc)
                if attempt < SHUTDOWN_WRITE_ATTEMPTS:
                    await self._rt.sleep(SHUTDOWN_RETRY_S)
                continue
            log.info("%s shutdown: sent CHARGE_ON", self.name)
            return
        log.error("%s shutdown: CHARGE_ON not delivered; charging may stay off", self.name)
