"""What a client may ask of the running service, independent of the protocol.

Reading, and changes in two steps: ``propose`` checks a change and writes nothing,
``apply`` carries it out once. Every result and every ApiError passes ``_clean``, since
clients may hand them to an LLM provider: no addresses, serial numbers, URLs or tokens.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config, ControlConfig
from bluepowmon.controller import Decision
from bluepowmon.drivers import (
    BatteryDriver,
    DriverError,
    Field,
    WriteRejected,
    field_values,
)
from bluepowmon.estimate import estimate
from bluepowmon.history import OLDEST_S, query_history
from bluepowmon.monitor import (
    OP_SETTLE_S,
    BatteryMonitor,
    ChargerMonitor,
    DeviceBusy,
    DeviceMonitor,
    OperationTimeout,
)
from bluepowmon.options import (
    ALERT_PREFIX,
    CHARGING,
    device_settings,
    option_values,
    service_settings,
)
from bluepowmon.service import INTERNAL_ERROR_KEY, SERVICE, Service
from bluepowmon.service_status import Parts, service_status
from bluepowmon.service_status import iso as _iso
from bluepowmon.settings import Setting, Value, same
from bluepowmon.store import Store, is_corrupt

log = logging.getLogger(__name__)

PROPOSAL_S = 600  # how long a proposal can be applied
MAX_PROPOSALS = 20
MAX_CHANGES = 10  # applied within CHANGES_S, all targets together; each one is an alert too
CHANGES_S = 600
YOUNG_S = 10  # what was read from a device less than this ago is not read again on request
READING_MAX_AGE_S = 180  # an older reading does not count as the present state
MAX_HOURS = OLDEST_S // 3600
MAX_ROWS = 500
MAX_ARGUMENT = 100  # characters in a text from the client; longer ones are refused
MAX_FIELDS = 50
MAX_REFRESHES = 3  # that wait for a reading of one device; each holds a connection
MAX_QUERIES = 8  # of the history, one running and the rest waiting, all clients together
MAX_TEXT = 1500  # characters in any text that leaves; the rest is cut off
MAX_ERROR_TEXT = 300  # likewise for the text of a driver's error
NEXT_STEP = (
    "Nothing has been changed yet. Show the user the old value, the new value and any warnings, "
    "and call apply_change only after they explicitly say yes.")
_NO_DATABASE = "the database cannot be used at the moment; see the service log"
_EXCHANGED = "the database was replaced meanwhile; try again in a moment"
_RECORD_IN_MEMORY = (
    "The database cannot be opened at the moment: the record of this change is only in memory, "
    "and a power cut or restart before the database is back loses it.")
_INTERNAL_ERROR = "Internal error; see the service log"
_NO_DETAILS = "the device did not answer as expected; see the service log"
_NO_WRITES = ("{}: changes are not allowed, because allow_writes is false; only the owner can "
              "set it, in the config file")


class ApiError(Exception):
    """A request that cannot be carried out. The message is meant for the client."""


# --- private data -------------------------------------------------------------

# Every pattern must take linear time and is only used on texts of limited length
# (_Redactor), because texts can come from anyone who reaches the port.
_REMOVED = "[removed]"
_CUT = "... (shortened)"
_SECRET_MIN = 4  # shorter ones would also match ordinary text
_IDENTITY_MIN = 6  # likewise for a serial number
_PATH_MIN = 8  # part of a URL's path, such as an ntfy topic, when it stands alone...
_PATH_KEY_MIN = 16  # ...or anywhere
# Shapes that are private whatever they belong to. Those that also fit ordinary numbers
# and dates need a letter among the digits.
_SHAPES = re.compile("|".join((
    r"[a-z][a-z0-9+.-]{0,30}://\S+",
    # six or more pairs of hex digits: a Bluetooth address, also as in a BlueZ path
    r"(?<![0-9a-f])[0-9a-f]{2}([:_-])[0-9a-f]{2}(?:\1[0-9a-f]{2}){4,}(?![0-9a-f])",
    r"(?<![0-9a-z])(?=[0-9 ]{0,17}[a-f])[0-9a-f]{2}(?: [0-9a-f]{2}){5,}(?![0-9a-z])",
    r"(?<![0-9a-z.])(?=[0-9.]{0,13}[a-f])[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}(?![0-9a-z])",
    r"(?<![0-9a-z])[0-9a-f]{12}(?![0-9a-z])",
)), re.IGNORECASE)

# (length of what it matches at most, pattern), so that the longest is tried first
_Secret = tuple[int, str]


def _literal(text: str) -> _Secret:
    return len(text), re.escape(text)


def _hex_secret(digits: str) -> _Secret:
    """These hex digits in pairs, with or without a separator between them."""
    pairs = [digits[i:i + 2] for i in range(0, len(digits), 2)]
    return 3 * len(pairs), "[^0-9a-z]?".join(pairs)


def _config_secrets(cfg: Config) -> set[_Secret]:
    """The addresses, URLs and tokens of the config file."""
    texts = {cfg.notify.ntfy_token, cfg.server.token}
    found = set()
    for device in cfg.devices:
        address = device.config.address.strip()
        # the word in place of the address of a disabled one is no secret, but may be common
        if device.config.enabled or re.search(r"\d", address):
            texts.add(address)
        digits = re.sub(r"[:_-]", "", address)
        if re.fullmatch(r"[0-9A-Fa-f]{12}", digits):
            found.add(_hex_secret(digits))
    for url in (cfg.notify.ntfy_url, cfg.notify.deadman_url):
        parts = urlsplit(url)
        texts |= {url, url.partition("://")[2], parts.netloc, parts.path, parts.query,
                  parts.password or ""}
        if "." in (parts.hostname or ""):
            texts.add(parts.hostname or "")
        for part in parts.path.split("/"):
            if len(part) >= _PATH_KEY_MIN:
                texts.add(part)
            elif len(part) >= _PATH_MIN:
                found.add((len(part), rf"(?<![\w-]){re.escape(part)}(?![\w-])"))
    return found | {_literal(text) for text in texts if len(text) >= _SECRET_MIN}


def _identity_secrets(block: bytes) -> set[_Secret]:
    """Every readable text in a private setting, and its hex. Empty if there is none."""
    texts = set()
    for run in re.findall(rb"[\x20-\x7e]{%d,}" % _IDENTITY_MIN, block):
        text = run.decode("ascii").strip()
        # its words too, but not ordinary ones: a serial number has a digit
        words = [w for w in re.split(r"[^\w-]+", text) if re.search(r"\d", w)]
        texts |= {t for t in (text, *words) if len(t) >= _IDENTITY_MIN}
    if not texts:
        return set()
    pieces = {p for p in re.split(rb"\x00+", block) if len(p) >= _IDENTITY_MIN}
    pieces |= {t.encode("ascii") for t in texts}
    return {_literal(t) for t in texts} | {_hex_secret(p.hex()) for p in pieces}


class _Redactor:
    """Takes private data out of texts: what is known first, so that nothing remains of
    a token that begins like an address, then whatever has a private shape."""

    def __init__(self, known: Iterable[_Secret]) -> None:
        longest_first = sorted(known, key=lambda secret: (-secret[0], secret[1]))
        self._known = re.compile("|".join(p for _, p in longest_first) or "(?!)", re.IGNORECASE)
        # What is cut off could be half a secret, which no pattern finds. So more than is
        # kept is looked at, and the end of that is dropped.
        self._margin = max(200, *(length for length, _ in longest_first), 0)

    def __call__(self, text: str) -> str:
        if len(text) <= MAX_TEXT:
            return _SHAPES.sub(_REMOVED, self._known.sub(_REMOVED, text))
        text = text[:MAX_TEXT + 2 * self._margin]
        text = self._remove(self._known, text, MAX_TEXT + self._margin)
        return self._remove(_SHAPES, text, min(MAX_TEXT, len(text) - self._margin)) + _CUT

    @staticmethod
    def _remove(pattern: re.Pattern[str], text: str, keep: int) -> str:
        """The first ``keep`` characters; a match that begins there goes entirely."""
        out, at = [], 0
        for match in pattern.finditer(text):
            if match.start() >= keep:
                break
            out += [text[at:match.start()], _REMOVED]
            at = match.end()
        return "".join((*out, text[at:max(at, keep)]))


# --- small helpers ------------------------------------------------------------

def _with_time(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row with its ``ts`` as a readable ``time``."""
    return {"time": _iso(row["ts"]), **{k: v for k, v in row.items() if k != "ts"}}


def _check_text(name: str, value: object) -> None:
    """Before any work: a huge argument must not cost time or be echoed."""
    if isinstance(value, str) and len(value) > MAX_ARGUMENT:
        raise ApiError(f"{name}: too long, at most {MAX_ARGUMENT} characters")
    if isinstance(value, int) and value.bit_length() > 64:
        raise ApiError(f"{name}: number out of range")


def _undecoded(value: str, blocks: Iterable[bytes]) -> bool:
    """Whether a driver shows raw bytes here because it does not know their meaning."""
    text = value.replace(" ", "").lower()
    if re.fullmatch(r"0x[0-9a-f]+", text):
        return True
    if len(text) % 2 or not re.fullmatch(r"[0-9a-f]+", text):
        return False
    return len(text) >= 16 or any(block.hex().endswith(text) for block in blocks)


def _moved_text(moved: list[dict[str, Any]]) -> str:
    return "; ".join(f"{c['title']}: {c['old'] or 'unknown'} -> {c['new'] or 'unknown'}"
                     for c in moved)


def _check_number(name: str, value: object, lo: float, hi: float) -> None:
    # comparisons with NaN are false
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not lo <= value <= hi):
        raise ApiError(f"{name}: must be a number from {lo:g} to {hi:g}")


def _shown(setting: Setting, value: Value | None) -> str | None:
    return None if value is None else setting.show(value)


def _unchanged(a: Value | None, b: Value | None) -> bool:
    """Unlike same(), two unknown values count as equal."""
    return (a is None and b is None) or same(a, b)


def _find(settings: Iterable[Setting], key: str) -> Setting | None:
    return next((s for s in settings if s.key == key), None)


def _storage_reason(on: bool, state: str, soc: int | None, low: int, high: int) -> str:
    """Why the storage band wants charging on or off; ``state`` is "is" or "should be"."""
    band = f"(charge at {low}%, stop at {high}%)"
    wanted = f"charging {state} {'allowed' if on else 'off'}"
    if soc is not None and low < soc < high:
        return (f"storage mode: {soc}% is within the band {band}; "
                f"{wanted} until {high if on else low}%")
    if soc is not None and on and soc <= low:
        where = "below" if soc < low else "at the bottom of"
    elif soc is not None and not on and soc >= high:
        where = "above" if soc > high else "at the top of"
    else:  # no reading, or the band has changed since the decision
        return (f"storage mode: charging is allowed up to {high}%" if on else
                f"storage mode: charging stops at {high}% and starts again at {low}%")
    return f"storage mode: {soc}% is {where} the band {band}, so {wanted}"


def _reason(d: Decision, m: BatteryMonitor) -> str:
    """What the controller wants now, and why, in words."""
    if d.wanted_on is None:
        return "no recent reading, so nothing is decided"
    r = m.reading
    state = "is" if r is not None and r.charge_mos_on == d.wanted_on else "should be"
    band = (state, None if r is None else r.soc, m.control.low_soc, m.control.high_soc)
    if not d.wanted_on:
        why = _storage_reason(False, *band)
        if m.charging == "off":
            why = f"the option charging is set to off, so charging {state} off"
    elif d.guard_active:
        why = ("a load is discharging the battery or did so in the last hours, so charging "
               f"{state} allowed")
    elif m.charging == "on":
        why = f"the option charging is set to on, so charging {state} allowed"
    elif d.calibrating:
        why = f"a calibration charge is due, so charging {state} allowed up to 100%"
    elif m.mode.value == "travel":
        why = f"travel mode: charging {state} allowed at any state of charge"
    elif m.controller is not None and m.controller.low_cell:
        why = f"a cell was low, so charging {state} allowed until the battery is full"
    else:
        why = _storage_reason(True, *band)
    if m.limits_refused is not None:
        why += ("; charging is switched neither on nor off at the moment, because the battery "
                "reports cold limits that are not accepted")
    elif d.cold_blocked and m.first_warm_due:
        why += "; held back until the first reading at or above the battery's recover temperature"
        if m.limits is not None:
            why += f" ({m.limits.recover_c:g} C)"
        why += ", because nothing is saved about this battery yet"
    elif d.cold_blocked:
        why += ("; held back because the cells are too cold, or their temperature or limit "
                "is not known")
    if d.self_protecting:
        why += "; the battery itself refuses to charge, see its protections"
    if d.write_failed:
        why += "; the battery does not follow the command"
    if d.write_undelivered:
        why += "; commands do not reach the battery"
    if d.off_reversed:
        why += ("; the battery has switched charging back on each time, so it is switched off "
                "less and less often")
    if not m.allow_writes:
        why += "; nothing is sent, because allow_writes is false"
    return why


@dataclass(frozen=True)
class _Proposal:
    target: str
    setting: Setting
    value: Value | None  # None removes the override of an option
    old: Value | None
    new: Value
    option: bool
    expires: float  # monotonic


@dataclass(frozen=True)
class _Present:
    """The state of a device, from one driver call."""

    raw: dict[int, bytes]  # empty for a live setting
    values: dict[str, Value]


@dataclass
class _Attempt:
    """How far applying a proposal to a device has come."""

    record: int
    before: _Present | None = None
    after: _Present | None = None
    sent: bool = False  # the write has begun
    rejected: bool = False
    flag_before: bool | None = None  # discharge_off_requested, if this has set it
    notes: list[str] = field(default_factory=list)


class ControlApi:
    """Used from the event loop only. Raises ApiError for whatever the client can
    understand; anything else is a fault in this program."""

    def __init__(
        self, service: Service, store: Store, db_path: str,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        proposal_s: float = PROPOSAL_S,
    ) -> None:
        self._service = service
        self._store = store
        self._db_path = db_path
        self._wall = wall
        self._mono = mono
        self._sleep = sleep
        self._proposal_s = proposal_s
        self._run_id = secrets.token_hex(4)  # says nothing but "another start"
        self._proposals: dict[str, _Proposal] = {}  # by id, oldest first
        self._applied: deque[float] = deque()  # monotonic times of the last changes
        self._applying = 0  # to a device, not yet known whether they count
        self._written_at: dict[str, float] = {}  # by device: monotonic time of the last write
        # by device: the last read on request, with its monotonic and wall time
        self._live: dict[str, tuple[float, float, dict[int, bytes], Any]] = {}
        # by device and whether the setting is live: likewise for a proposal
        self._proposed: dict[tuple[str, bool], tuple[float, _Present]] = {}
        self._refreshing: Counter[str] = Counter()  # by device, those that wait
        # by device: when its data begins, from when on that was looked for, and the
        # generation of the store that says so
        self._first_reading: dict[str, tuple[float, float, int]] = {}
        self._history_turn = asyncio.Lock()
        self._history_asked = 0  # queries that run or wait
        self._config_secrets = _config_secrets(service.file_config)
        # by device name and private setting, as far as known; old ones stay, as old
        # texts can hold them
        self._identities: dict[str, dict[int, set[_Secret]]] = {}
        self._unlearned: set[str] = set()  # devices whose copy could not be read last time
        self._learned_at: dict[str, float] = {}  # time of the settings copy last looked at
        self._known: set[_Secret] = set()  # what _redactor was made from
        self._redactor = _Redactor(())
        self._parts_failed: set[str] = set()  # of the last status, see Parts

    # --- what leaves ------------------------------------------------------------

    def _learn_private(self, name: str, raw: Mapping[int, bytes]) -> None:
        """Remember a device's serial number and the like, to recognise it in texts."""
        known = self._identities.setdefault(name, {})
        for key in self._service.devices[name].driver.private_settings & raw.keys():
            found = _identity_secrets(raw[key])
            if found:
                known[key] = known.get(key, set()) | found

    def _learn_stored(self) -> None:
        """From the settings copies that are new since the last time."""
        for name, m in self._service.devices.items():
            if not m.driver.private_settings:
                continue
            try:
                stored_at = self._store.settings_time(name)
                if stored_at is not None and stored_at != self._learned_at.get(name):
                    self._learn_private(name, self._stored_settings(name))
                    self._learned_at[name] = stored_at
            except Exception:
                if name not in self._unlearned:  # this is asked for with every status
                    log.warning("%s: private settings not read from the database", name,
                                exc_info=True)
                self._unlearned.add(name)
            else:
                self._unlearned.discard(name)

    def _identity_known(self, m: DeviceMonitor) -> bool:
        return m.driver.private_settings <= self._identities.get(m.name, {}).keys()

    def _all_known(self) -> bool:
        """The identity of every device; until then a text about internal errors, which can
        quote any driver, is not given: see _driver_text. Call _learn_stored() before."""
        return all(map(self._identity_known, self._service.devices.values()))

    def _internal_error(self, stage: str, error: BaseException) -> str:
        if not self._all_known():
            return _INTERNAL_ERROR
        text = self._without_private(repr(error))[:MAX_ERROR_TEXT]
        return f"Internal error in {stage}: {text}; see the service log"

    def _driver_text(self, m: DeviceMonitor, exc: Exception) -> str:
        """What may be said about a driver's error. It can hold the serial number, for
        example as the Bluetooth name, which cannot be taken out before it is known."""
        log.warning("control API: %s: %r", m.name, exc)
        self._learn_stored()
        if not self._identity_known(m):
            return _NO_DETAILS
        return self._clean(str(exc) or repr(exc))[:MAX_ERROR_TEXT]

    def _last_error(self, m: DeviceMonitor, error: str | None) -> str | None:
        """_driver_text for the status, which is asked for again and again: nothing is logged,
        as the monitor has done that. Call _learn_stored() before."""
        if error is None or not self._identity_known(m):
            return error and _NO_DETAILS
        return self._without_private(error)[:MAX_ERROR_TEXT]

    def _clean(self, value: Any) -> Any:
        """``value`` without private data in any of its strings, and with None for NaN
        and infinity: JSON does not have them, and one value must not cost the rest."""
        self._learn_stored()
        return self._without_private(value)

    def _without_private(self, value: Any) -> Any:
        """_clean with what has been learned until now."""
        known = self._config_secrets.union(
            *(found for keys in self._identities.values() for found in keys.values()))
        if known != self._known:
            self._known, self._redactor = known, _Redactor(known)
        redact = self._redactor

        def clean(item: Any) -> Any:
            if isinstance(item, str):
                return redact(item)
            if isinstance(item, dict):
                return {clean(key): clean(v) for key, v in item.items()}
            if isinstance(item, (list, tuple)):
                return [clean(v) for v in item]
            return None if isinstance(item, float) and not math.isfinite(item) else item

        return clean(value)

    @contextlib.contextmanager
    def _errors(self) -> Iterator[None]:
        """Turns what a client can understand into an ApiError without private data."""
        try:
            yield
        except sqlite3.Error:
            log.warning("control API: database error", exc_info=True)
            text = _NO_DATABASE
        except (ApiError, ValueError, DeviceBusy, OperationTimeout) as exc:
            text = str(exc)
        else:
            return
        raise ApiError(self._clean(text)) from None

    # --- lookups ------------------------------------------------------------------

    def _monitor(self, name: str) -> DeviceMonitor:
        _check_text("device", name)
        monitor = self._service.devices.get(name)
        if monitor is None:
            raise ApiError(f"no enabled device is called {name!r}; "
                           f"the devices are {', '.join(self._service.devices)}")
        return monitor

    def _stored_settings(self, name: str) -> dict[int, bytes]:
        return {address: bytes.fromhex(raw)
                for address, raw in self._store.latest_settings(name).items()}

    def _recent_reading(self, m: DeviceMonitor) -> Any:
        age = m.age(self._mono())
        return m.reading if age is not None and age <= READING_MAX_AGE_S else None

    async def _on_device(self, m: DeviceMonitor, work: Any) -> Any:
        """Run a coroutine that uses a device to its end, even if the caller goes away."""
        try:
            return await asyncio.shield(self._service.run_operation(work))
        except DriverError as exc:
            raise ApiError(f"{m.name}: {self._driver_text(m, exc)}") from exc

    # --- reading --------------------------------------------------------------------

    def catalogue(self) -> dict:
        """What there is: every device with what it captures and what can be set, and
        the options of the service. No present values; no device is asked. It holds for
        as long as ``status`` gives the same ``run_id``."""
        with self._errors():
            return self._clean({
                "run_id": self._run_id, "version": importlib.metadata.version("bluepowmon"),
                "devices": [self._declared(m) for m in self._service.devices.values()],
                "service_options": [s.describe() for s in service_settings()]})

    def _declared(self, m: DeviceMonitor) -> dict[str, Any]:
        controllable = isinstance(m.driver, BatteryDriver) and m.driver.controls_charge
        return {
            "name": m.name, "kind": m.kind, "driver": m.device.config.driver,
            "battery": (m.device.battery or None) if isinstance(m, ChargerMonitor) else None,
            "controllable": controllable, "allow_writes": m.allow_writes,
            "fields": [{"key": f.key, "title": f.title, "unit": f.unit, "group": f.group,
                        "stepped": f.stepped, "overview": f.overview,
                        "states": [{"value": v, "name": name} for v, name in f.states],
                        "bits": [{"mask": mask, "name": name} for mask, name in f.bits],
                        "signed": f.signed, "raw": f.raw}
                       for f in m.driver.fields],
            "settings": [s.describe() for s in m.driver.settings],
            "options": [s.describe() for s in device_settings(m.device, controllable)]}

    def status(self) -> dict:
        """The latest state of every device; reads nothing from them.

        ``values`` has the declared fields of the last reading by key; a field
        without a value is left out. ``stale`` says that reading is too old to count
        as the present, and then there is no ``estimate``. That is once it is older than
        ``stale_after_s``, for a client that shows a status for some time. ``miss`` and
        ``last_error`` say why the last poll gave no reading, or are None. ``run_id`` is
        a random text, another one after each start of the service. ``alerts`` are those
        about the service itself. ``database`` is None, or what it means for the options
        that the database cannot be opened. ``summaries_failing`` of a device is None, or
        since when and why its hourly summaries cannot be made: until that works none of its
        readings is removed, whatever ``keep_days`` says. ``first_reading`` of a device is
        when its history begins, or None. ``bluetooth`` is what Restarter.status gives, or
        None where there is no adapter to look after. ``service`` gathers what is wrong
        with the service itself, see service_status.py."""
        with self._errors():
            self._learn_stored()  # once for all of it: nothing is awaited here
            parts, service = Parts(self._parts_failed), self._service
            alerts = parts.get("alerts", service.alerts.active, [])
            backup = parts.get("backup", self._backup_status, None)
            bluetooth = parts.get("bluetooth", self._bluetooth_status, None)
            database = parts.get("database_note", lambda: service.database_note, None)
            devices = {}
            for name, m in service.devices.items():
                found = parts.get(f"device {name}", partial(self._device_status, m, parts), None)
                if found is not None:
                    devices[name] = found
            # last, as it tells which parts could not be made
            return self._without_private({
                "time": _iso(self._wall()), "run_id": self._run_id,
                "stale_after_s": READING_MAX_AGE_S,
                "service": service_status(
                    service, parts, alerts, backup, bluetooth, self._internal_error),
                "alerts": alerts,
                "database": database, "backup": backup, "bluetooth": bluetooth,
                "devices": devices})

    def _backup_status(self) -> dict[str, Any] | None:
        """The last good backup, the last try if it failed, and the last time that a backup
        or an empty database took the place of this one; None without any of that."""
        found = self._service.backup
        if not found:
            return None
        restored = found["restored"]
        return {"last_good": _iso(found["last_good"]), "last_failed": _iso(found["last_failed"]),
                "error": found["error"], "restored": restored and {
                    "at": _iso(restored["at"]), "backup": _iso(restored["backup"]),
                    "from_backup": restored.get("from_backup"),  # an older version did not save it
                    "kept": restored["kept"], "saved_options": restored["options"]}}

    def _bluetooth_status(self) -> dict[str, Any] | None:
        found = self._service.bluetooth
        if found is None:
            return None
        last = found["last"]
        return {**found, "silent_s": round(found["silent_s"], 1),
                "last": last and {**last, "at": _iso(last["at"])}}

    def _summaries_failing(self, m: DeviceMonitor) -> dict[str, Any] | None:
        failing = self._service.summaries_failing.get(m.name)
        return failing and {"since": _iso(failing["since"]), "error": failing["error"]}

    def _device_status(self, m: DeviceMonitor, parts: Parts) -> dict[str, Any]:
        state: dict[str, Any] = m.status()
        reading = state["reading"]
        values: dict[str, Any] = {}
        if reading is not None:
            # rounded as history is
            values = {key: round(v, 3) if isinstance(v, float) else v
                      for key, v in field_values(m.driver.fields, reading).items()}
            # the details and registers are raw or repeat what the other fields say
            reading = _with_time({k: v for k, v in asdict(reading).items()
                                  if k not in ("details", "registers")})
        age = state["age_s"]
        stale = age is None or age > READING_MAX_AGE_S
        found = None
        if isinstance(m, BatteryMonitor) and not stale:
            found = estimate(m.recent_currents(), m.reading.remaining_ah, m.reading.full_ah,
                             self._wall())
        out = {
            "kind": state["kind"], "reading": reading,
            "values": values, "estimate": found, "stale": stale,
            "age_s": None if age is None else round(age, 1),
            "last_poll_ok": state["last_poll_ok"], "allow_writes": state["allow_writes"],
            "miss": state["miss"], "last_error": self._last_error(m, state["last_error"]),
            "failures": state["failures"], "poll_interval_s": state["interval_s"],
            "first_reading": _iso(self._begins(m)),
            "alerts": state["alerts"], "summaries_failing": parts.get(
                f"summaries_failing {m.name}", partial(self._summaries_failing, m), None)}
        if isinstance(m, ChargerMonitor):
            out["charges_battery"] = m.device.battery or None
        if isinstance(m, BatteryMonitor):
            decision, limits = state["decision"], state["limits"]
            if decision is not None:
                decision = {**asdict(decision), "command": decision.command.name.lower(),
                            "reason": _reason(decision, m)}
            out |= {"mode": state["mode"], "mode_unsure": self._service.mode_may_differ(m.name),
                    "charging": state["charging"], "decision": decision,
                    "cold_limits": None if limits is None else asdict(limits),
                    "limits_fresh": state["limits_fresh"]}
        return out

    def _begins(self, m: DeviceMonitor) -> float | None:
        """Not before what history can be asked for: a reading older than that has its time
        from a wrong clock. Kept, as later there are only newer readings, until the clock
        proves to have been wrong itself, or there is another database."""
        since, generation = self._wall() - MAX_HOURS * 3600, self._store.generation
        first, looked_from, known = self._first_reading.get(m.name, (0.0, 0.0, None))
        if known == generation and looked_from <= since <= first:
            return first
        try:
            found = self._store.first_reading(m.kind, m.name, since)
        except sqlite3.Error:  # the status must be there above all when something is wrong
            log.debug("first reading of %s not found", m.name, exc_info=True)
            return None
        if found is not None:
            self._first_reading[m.name] = found, since, generation
        return found

    async def refresh(self, device: str) -> dict:
        """Poll a device now, then the status. A young reading is good enough, unless
        something was written since."""
        with self._errors():
            m = self._monitor(device)
            age = m.age(self._mono())
            young = (age is not None and age < YOUNG_S and m.reading_at is not None
                     and m.reading_at > self._written_at.get(device, float("-inf")))
            if not young and not await self._request_poll(m):
                raise ApiError(f"{device} gave no new reading; the status has the last one "
                               "and its age")
            return self.status()

    async def _request_poll(self, m: DeviceMonitor) -> bool:
        if self._refreshing[m.name] >= MAX_REFRESHES:
            raise ApiError(f"{m.name} is busy: others wait for a new reading of it already; "
                           "try again in a moment")
        self._refreshing[m.name] += 1
        try:
            return await m.request_poll()
        finally:
            self._refreshing[m.name] -= 1

    def history_fields(self) -> dict[str, tuple[Field, ...]]:
        """By kind of device, the fields that the drivers of the devices declare."""
        found: dict[str, dict[str, Field]] = {"battery": {}, "charger": {}}
        for m in self._service.devices.values():
            for f in m.driver.fields:
                found[m.kind].setdefault(f.key, f)
        return {kind: tuple(fields.values()) for kind, fields in found.items()}

    async def history(self, device: str, fields: list[str] | None, hours: float,
                      end_hours_ago: float, max_points: int) -> dict:
        with self._errors():
            m = self._monitor(device)
            declared = {f.key: f for f in m.driver.fields}
            # stepped fields are states and switches, not quantities
            fields = fields or [f.key for f in m.driver.fields if f.overview and not f.stepped]
            if len(fields) > MAX_FIELDS:
                raise ApiError(f"fields: too many, at most {MAX_FIELDS}")
            for name in fields:
                _check_text("fields", name)
                if name not in declared:
                    raise ApiError(f"unknown {m.kind} field {name!r}; "
                                   f"use one of {', '.join(declared)}")
            _check_number("hours", hours, 0, MAX_HOURS)
            _check_number("end_hours_ago", end_hours_ago, 0, MAX_HOURS)
            _check_number("max_points", max_points, 1, MAX_ROWS)
            end = self._wall() - end_hours_ago * 3600
            found = await self._query_history(
                device, m.kind, [declared[name] for name in fields], m.driver.fields,
                end - hours * 3600, end, int(max_points))
            points = [
                {k: {stat: v if v is None else round(v, 3) for stat, v in entry.items()}
                 if isinstance(entry, dict) else entry for k, entry in point.items()}
                for point in map(_with_time, found["points"])]
            skipped = found["not_summarised"]
            return self._clean({**found, "start": _iso(found["start"]),
                                "end": _iso(found["end"]), "points": points,
                                "truncated_before": _iso(found["truncated_before"]),
                                "not_summarised": skipped and {
                                    k: _iso(ts) for k, ts in skipped.items()}})

    async def _query_history(self, *query: Any) -> dict[str, Any]:
        """In a thread, and one at a time: the alerts need the same few threads to look
        up their server. The query ends when the caller goes away or the service stops,
        because the process waits for its threads before it ends."""
        if self._store.in_memory:
            raise ApiError("history is not available: the database cannot be opened")
        if self._history_asked >= MAX_QUERIES:
            raise ApiError("busy with other history requests; try again in a moment")
        gone = threading.Event()
        generation = self._store.generation

        def exchanged() -> bool:
            return self._store.generation != generation

        self._history_asked += 1
        try:
            async with self._history_turn:
                found = await asyncio.to_thread(
                    query_history, self._db_path, *query,
                    stop=lambda: gone.is_set() or self._service.stopping or exchanged())
            if exchanged():
                raise ApiError(_EXCHANGED)
            return found
        except sqlite3.DatabaseError as exc:
            if self._service.stopping:
                raise ApiError("the service is stopping") from None
            if exchanged():  # this is about the old file
                raise ApiError(_EXCHANGED) from None
            if is_corrupt(exc):
                self._store.note_damage(exc)
            raise
        finally:
            gone.set()
            self._history_asked -= 1

    def events(self, hours: float, limit: int, device: str | None = None) -> list[dict]:
        """Past alerts and notes, newest first; with ``device`` those of one device,
        with "" those about the service itself."""
        with self._errors():
            _check_number("hours", hours, 0, MAX_HOURS)
            if hours == 0:
                raise ApiError("hours: must be above 0")
            _check_number("limit", limit, 1, MAX_ROWS)
            if device:
                self._monitor(device)  # an unknown name is an error, not an empty list
            rows = self._store.events(self._wall() - hours * 3600, int(limit), device)
            self._learn_stored()
            if not self._all_known():
                rows = [{**row, "message": _INTERNAL_ERROR}
                        if row["key"] == INTERNAL_ERROR_KEY else row for row in rows]
            return self._clean([_with_time(row) for row in rows])

    def note(self, key: str, text: str) -> None:
        """A note of the service itself in the events, for what was done on request
        beside the devices. Never raises: what it tells of has been done."""
        try:
            self._service.post(AlertEvent(
                wall=self._wall(), key=key, tier=Tier.INFO, kind="note",
                message=self._clean(text)))
        except Exception:
            log.warning("control API: %s was not noted", key, exc_info=True)

    def changes(self, limit: int) -> list[dict]:
        """The log of changes, newest first."""
        with self._errors():
            _check_number("limit", limit, 1, MAX_ROWS)
            return self._clean([_with_time(row) for row in self._store.changes(int(limit))])

    async def device_settings(self, device: str, live: bool) -> dict:
        """From the last daily copy, or read now, at most every YOUNG_S. A read on request
        is not stored: the daily check compares with the last copy and must still find what
        has changed."""
        with self._errors():
            m = self._monitor(device)
            if live:
                last = self._live.get(device)
                if last is None or self._mono() - last[0] >= YOUNG_S:
                    last = await self._on_device(m, self._read_all(m))
                as_of: float | None
                _, as_of, raw, reading = last
            else:
                as_of = self._store.settings_time(device)
                raw, reading = self._stored_settings(device), self._recent_reading(m)
            values = m.driver.setting_values(raw, reading)
            public = {k: v for k, v in raw.items() if k not in m.driver.private_settings}
            return self._clean({
                "device": device, "source": "read now" if live else "daily copy",
                "as_of": _iso(as_of), "allow_writes": m.allow_writes,
                "writable": [self._writable(m, s, values) for s in m.driver.settings],
                "decoded": [{"name": name, "value": value}
                            for name, value in m.driver.describe_settings(public)
                            if not _undecoded(value, public.values())]})

    @staticmethod
    def _writable(m: DeviceMonitor, s: Setting, values: dict[str, Value]) -> dict[str, Any]:
        reason = m.driver.not_applicable(s.key, values)
        return {**s.describe(), "value": values.get(s.key),
                **({"not_applicable": reason} if reason else {})}

    async def _read_all(self, m: DeviceMonitor) -> tuple[float, float, dict[int, bytes], Any]:
        async with m.operation():
            raw = await m.call(m.driver.read_settings())
            self._learn_private(m.name, raw)
            if any(s.live for s in m.driver.settings):
                reading = await m.call(m.driver.read())  # type: ignore[attr-defined]
            else:
                reading = self._recent_reading(m)
            # kept before the device is free, so that a write after this drops it
            found = self._live[m.name] = self._mono(), self._wall(), raw, reading
        return found

    # --- options ----------------------------------------------------------------------

    def _option_table(self, target: str) -> list[dict[str, Any]]:
        """Every option of a target: its Setting and where its value comes from."""
        cfg = self._service.file_config
        overrides = self._service.option_overrides().get(target, {})
        set_in_file: set[str] = set()
        if target == SERVICE:
            settings = service_settings()
            present = option_values(self._service.config)
            file, default = option_values(cfg), option_values(Config(devices=()))
        else:
            m = self._monitor(target)
            controllable = isinstance(m.driver, BatteryDriver) and m.driver.controls_charge
            settings = device_settings(m.device, controllable)
            in_file = next(d for d in cfg.devices if d.name == target)
            set_in_file = {ALERT_PREFIX + name for name in in_file.alerts}
            charging = str(overrides.get(CHARGING, "auto"))
            present, file, default = (
                option_values(device, state, controllable, alert_defaults=m.driver.alert_defaults)
                for device, state in (
                    (m.device, charging), (in_file, "auto"),
                    (replace(in_file, control=ControlConfig(), alerts={}), "auto")))
        table = []
        for s in settings:
            source = "default"
            if s.key in overrides:
                source = "override"
            elif s.key in set_in_file or not same(file[s.key], default[s.key]):
                source = "config file"
            table.append({"setting": s, "value": present[s.key], "file": file[s.key],
                          "default": default[s.key], "source": source})
        return table

    def options(self) -> dict:
        """The service options by target."""
        with self._errors():
            return self._clean({
                target: [
                    {**o["setting"].describe(), "value": o["value"], "default": o["default"],
                     "source": o["source"],
                     **({"without_override": o["file"]} if o["source"] == "override" else {})}
                    for o in self._option_table(target)]
                for target in (SERVICE, *self._service.devices)})

    def _option(self, target: str, key: str) -> dict[str, Any]:
        for option in self._option_table(target):
            if option["setting"].key == key:
                return option
        where = "get_options" if target == SERVICE else "get_device_settings and get_options"
        raise ApiError(f"{target} has no setting or option {key!r}; see {where}")

    # --- proposing ----------------------------------------------------------------------

    async def propose(self, target: str, key: str, value: Value | None) -> dict:
        """Check a change and keep it for ``apply``. Changes nothing."""
        with self._errors():
            for name, text in (("key", key), ("value", value)):
                _check_text(name, text)
            if target == SERVICE:
                return self._propose_option(target, key, value)
            m = self._monitor(target)
            setting = _find(m.driver.settings, key)
            if setting is None:
                return self._propose_option(target, key, value)
            if not m.allow_writes:
                raise ApiError(_NO_WRITES.format(target))
            if value is None:
                raise ApiError(f"{key}: null is only for options; a setting of the device "
                               "needs a value")
            new = setting.parse(value)
            present = await self._present_for(m, setting)
            old = present.values.get(key)
            if same(old, new):
                raise ApiError(f"{key} is already {setting.show(old)}")
            m.driver.check_setting(key, new, present.values)
            warnings = setting.warnings(new, self._recent_reading(m))
            if old is None:
                warnings.append("The present value is not known.")
            if self._service.database_error is not None:
                warnings.append(_RECORD_IN_MEMORY)
            return self._keep(_Proposal(target, setting, new, old, new, False, self._expiry()),
                              warnings)

    def _propose_option(self, target: str, key: str, value: Value | None) -> dict:
        option = self._option(target, key)
        setting, old = option["setting"], option["value"]
        if value is None:
            if option["source"] != "override" and not self._service.may_confirm(target, key):
                raise ApiError(f"{key}: there is no override to remove")
            new = option["file"]
        else:
            value = new = setting.parse(value)
            if same(old, new) and not self._service.may_confirm(target, key):
                raise ApiError(f"{key} is already {setting.show(old)}")
        self._service.set_option(target, key, value, check_only=True)
        return self._keep(_Proposal(target, setting, value, old, new, True, self._expiry()),
                          [*setting.warnings(new, None), *self._memory_note()])

    def _memory_note(self) -> list[str]:
        if self._service.database_error is None:
            return []
        return ["the database cannot be opened at the moment: the change is "
                + self._service.change_note]

    def _expiry(self) -> float:
        return self._mono() + self._proposal_s

    def _keep(self, p: _Proposal, warnings: list[str]) -> dict:
        change_id = secrets.token_hex(8)
        self._proposals[change_id] = p
        while len(self._proposals) > MAX_PROPOSALS:
            del self._proposals[next(iter(self._proposals))]
        return self._clean({
            "change_id": change_id, "target": p.target, "key": p.setting.key,
            "title": p.setting.title, "old": _shown(p.setting, p.old),
            "new": p.setting.show(p.new), "warnings": warnings,
            "dangerous": p.setting.is_dangerous(p.new),
            "expires_at": _iso(self._wall() + self._proposal_s), "next_step": NEXT_STEP})

    # --- applying -------------------------------------------------------------------------

    async def apply(self, change_id: str) -> dict:
        """Carry out a proposal. Its id is used up, whatever comes of it, except when
        there were too many changes."""
        with self._errors():
            _check_text("change_id", change_id)
            p = self._proposals.get(change_id)
            if p is None:
                raise ApiError("unknown or already used change_id; make a new proposal")
            expired = self._mono() >= p.expires
            if not expired:
                self._check_rate()
            del self._proposals[change_id]  # before anything is awaited
            if expired:
                raise ApiError("this proposal has expired; make a new one")
            if p.option:
                return self._clean(self._apply_option(p))
            m = self._monitor(p.target)
            self._applying += 1  # _apply_setting takes it back, and always runs unless stopping
            return self._clean(await self._on_device(m, self._apply_setting(p)))

    def _check_rate(self) -> None:
        """Changes in progress count, or many at once could pass the limit."""
        now = self._mono()
        while self._applied and now - self._applied[0] >= CHANGES_S:
            self._applied.popleft()
        if len(self._applied) + self._applying >= MAX_CHANGES:
            wait = CHANGES_S - (now - self._applied[0]) if self._applied else CHANGES_S
            raise ApiError(
                f"at most {MAX_CHANGES} changes can be made in {CHANGES_S // 60} minutes; nothing "
                f"was changed, try again in {math.ceil(wait)} s. The proposal can still be used "
                "until it expires")

    def _apply_option(self, p: _Proposal) -> dict[str, Any]:
        key, setting = p.setting.key, p.setting
        present = self._option(p.target, key)["value"]
        if not same(present, p.old):
            raise ApiError(f"{key} is now {setting.show(present)}, no longer "
                           f"{setting.show(p.old)} as in the proposal; nothing was changed, "
                           "make a new proposal")
        self._service.set_option(p.target, key, p.value)
        self._applied.append(self._mono())
        notes = ["the override was removed"] if p.value is None else []
        notes += self._memory_note()
        with self._noting(notes, "the change was not added to the log of changes"):
            self._store.add_change(self._wall(), p.target, key, setting.show(p.old),
                                   setting.show(p.new), "applied", "; ".join(notes))
        self._announce(p, "applied", p.old, None, [], notes)
        return self._result(p, "applied", p.old, self._option(p.target, key)["value"], [], notes)

    async def _apply_setting(self, p: _Proposal) -> dict[str, Any]:
        """Tracked by the service, so this runs to its end. Once the attempt is
        recorded, every way out goes through _finish."""
        m = self._monitor(p.target)
        attempt: _Attempt | None = None
        try:
            async with m.operation():
                attempt = _Attempt(self._start_record(p))
                await self._write(m, p, attempt)
        except Exception as exc:
            if attempt is None:
                raise  # the device was not free, or there is no record: nothing was sent
            if not isinstance(exc, (DriverError, OperationTimeout)):
                log.exception("control API: applying %s to %s failed", p.setting.key, p.target)
            attempt.notes.append(
                str(exc) if isinstance(exc, OperationTimeout) else self._driver_text(m, exc))
        finally:
            self._applying -= 1
            if attempt is not None and attempt.sent:
                self._applied.append(self._mono())
        # No await from here on, so no poll comes between
        result = self._finish(m, p, attempt)
        if isinstance(m, BatteryMonitor) and attempt.flag_before is not None and (
                result["result"] in ("refused", "not_changed")
                or (attempt.rejected and result["result"] != "confirmed")):
            m.discharge_off_requested = attempt.flag_before  # it was not switched off
        m.wake.set()
        return result

    def _start_record(self, p: _Proposal) -> int:
        """Durable, because the write can cut the Pi's own power."""
        try:
            return self._store.add_change(
                self._wall(), p.target, p.setting.key, p.setting.show(p.old),
                p.setting.show(p.new), "started", "")
        except Exception as exc:
            log.warning("control API: change not recorded", exc_info=True)
            raise ApiError("the change could not be recorded in the database, so nothing "
                           "was sent; see the service log") from exc

    async def _present_for(self, m: DeviceMonitor, setting: Setting) -> _Present:
        """For a proposal: read at most every YOUNG_S. Applying it always reads."""
        now, last = self._mono(), self._live.get(m.name)
        kept = self._proposed.get((m.name, setting.live))
        if last is not None and now - last[0] < YOUNG_S:
            raw, reading = last[2:]
            if setting.live:
                return _Present({}, m.driver.setting_values({}, reading))
        elif kept is None or now - kept[0] >= YOUNG_S:
            return await self._on_device(m, self._read_for(m, setting))
        elif setting.live:
            return kept[1]
        else:
            raw = kept[1].raw
        # the reading that goes with them can have become too old since
        return _Present(raw, m.driver.setting_values(raw, self._recent_reading(m)))

    async def _read_for(self, m: DeviceMonitor, setting: Setting) -> _Present:
        async with m.operation():
            present = await self._read_present(m, setting)
            # kept before the device is free, as in _read_all
            self._proposed[m.name, setting.live] = self._mono(), present
        return present

    async def _read_present(self, m: DeviceMonitor, setting: Setting) -> _Present:
        """Present values by one driver call, within operation()."""
        if setting.live:
            raw: dict[int, bytes] = {}
            reading = await m.call(m.driver.read())  # type: ignore[attr-defined]
        else:
            raw = await m.call(m.driver.read_settings())
            self._learn_private(m.name, raw)
            reading = self._recent_reading(m)
        return _Present(raw, m.driver.setting_values(raw, reading))

    async def _write(self, m: DeviceMonitor, p: _Proposal, attempt: _Attempt) -> None:
        """Read, check, write once, read back. An exception before attempt.sent means
        that nothing was sent."""
        key, setting = p.setting.key, p.setting
        attempt.before = await self._read_present(m, setting)
        old = attempt.before.values.get(key)
        if not _unchanged(old, p.old):
            attempt.notes.append(f"the value is now {setting.show(old)}, no longer "
                                 f"{setting.show(p.old)} as in the proposal; make a new one")
            return
        try:
            new = setting.parse(p.new)
            m.driver.check_setting(key, new, attempt.before.values)
        except ValueError as exc:
            attempt.notes.append(str(exc))
            return
        if self._service.stopping:
            attempt.notes.append("the service is stopping")
            return
        if not m.allow_writes:
            attempt.notes.append(_NO_WRITES.format(p.target))
            return

        async def write() -> None:
            attempt.sent = True  # not before: call() may refuse to start this
            self._written_at[m.name] = self._mono()
            self._live.pop(m.name, None)
            for live in (False, True):
                self._proposed.pop((m.name, live), None)
            await m.driver.write_setting(key, new)

        if isinstance(m, BatteryMonitor):
            if key == "charge_low_temp":
                m.forget_cold_limits()
            if key == "discharge" and new is False:
                attempt.flag_before = m.discharge_off_requested
                m.discharge_off_requested = True
        try:
            await m.call(write())
        except Exception as exc:  # never sent again: the read-back shows what it did
            if not attempt.sent:
                raise
            attempt.rejected = isinstance(exc, WriteRejected)
            if not isinstance(exc, DriverError):
                log.exception("control API: writing %s to %s failed", key, p.target)
            attempt.notes.append(
                f"the device {'refused the write' if attempt.rejected else 'did not confirm it'}"
                f": {self._driver_text(m, exc)}")
        await self._sleep(OP_SETTLE_S)
        attempt.after = await self._read_present(m, setting)

    def _finish(self, m: DeviceMonitor, p: _Proposal, attempt: _Attempt) -> dict[str, Any]:
        """Judge, record and announce. A failure here is noted, never raised."""
        key, notes = p.setting.key, attempt.notes
        before, after = attempt.before, attempt.after
        old = p.old if before is None else before.values.get(key)
        actual, moved = old if before is not None else None, []
        if not attempt.sent:
            result = "refused"
            notes.insert(0, "nothing was sent")
        else:
            actual = None if after is None else after.values.get(key)
            if actual is None:
                result = "unverified"
                notes.append("the value could not be read back" if after is None else
                             "the value read back is not known; it may be partly changed")
            else:
                result = "confirmed" if same(actual, p.new) else "not_changed"
        if before is not None and after is not None:
            with self._noting(notes, "other settings could not be compared"):
                moved = self._moved(m, p.setting, before, after)
        if after is not None and after.raw:
            with self._noting(notes, "the settings read back were not stored"):
                self._store.add_settings(
                    self._wall(), m.name, {k: raw.hex() for k, raw in after.raw.items()})
        logged = [f"read back: {p.setting.show(actual)}"] if after is not None else []
        if moved:
            logged.append(f"also changed: {_moved_text(moved)}")
        with self._noting(notes, "the outcome was not added to the log of changes"):
            self._store.finish_change(attempt.record, p.setting.show(old), result,
                                      self._clean("; ".join((*logged, *notes))))
        if attempt.sent:
            self._announce(p, result, old, actual, moved, notes)
        return self._result(p, result, old, actual, moved, notes)

    @staticmethod
    def _moved(m: DeviceMonitor, setting: Setting, before: _Present,
               after: _Present) -> list[dict[str, Any]]:
        """Other settings that differ. Decoded without a reading, because what comes
        from one is measured, except for the settings declared as live."""
        live = {s.key for s in m.driver.settings if s.live} if setting.live else set()
        old, new = ({**m.driver.setting_values(state.raw, None),
                     **{k: v for k, v in state.values.items() if k in live}}
                    for state in (before, after))
        same_blocks = before.raw.keys() == after.raw.keys()
        moved = []
        for key in dict.fromkeys((*old, *new)):
            a, b = old.get(key), new.get(key)
            if key == setting.key or _unchanged(a, b):
                continue
            if b is None or (a is None and not same_blocks):
                continue  # not known, or not read before, which is no change
            declared = _find(m.driver.settings, key) or Setting(
                key=key, title=key.replace("_", " "), kind="number")
            moved.append({"key": key, "title": declared.title,
                          "old": _shown(declared, a), "new": _shown(declared, b)})
        return moved

    @staticmethod
    def _result(p: _Proposal, result: str, old: Value | None, actual: Value | None,
                moved: list[dict[str, Any]], notes: list[str]) -> dict[str, Any]:
        return {"target": p.target, "key": p.setting.key, "title": p.setting.title,
                "result": result, "old": _shown(p.setting, old), "new": p.setting.show(p.new),
                "actual": _shown(p.setting, actual), "also_changed": moved,
                "detail": "; ".join(notes)}

    @contextlib.contextmanager
    def _noting(self, notes: list[str], failure: str) -> Iterator[None]:
        """For what follows a change: a failure must not hide the result."""
        try:
            yield
        except Exception:
            log.warning("control API: %s", failure, exc_info=True)
            notes.append(failure)

    def _announce(self, p: _Proposal, result: str, old: Value | None, actual: Value | None,
                  moved: list[dict[str, Any]], notes: list[str]) -> None:
        show = p.setting.show
        change = f"{p.target}: {p.setting.title}: {show(old)} -> {show(p.new)}"
        outcome = ""
        if result == "unverified":
            outcome = " was sent, but it is not known whether it took effect"
        elif result == "not_changed" and _unchanged(actual, old):
            outcome = f" was sent but did not take effect; it is still {show(actual)}"
        elif result == "not_changed":
            outcome = f" was sent, but it changed to {show(actual)} instead"
        also = f"; also changed: {_moved_text(moved)}" if moved else ""
        with self._noting(notes, "the change was not announced"):
            self._service.post(AlertEvent(
                wall=self._wall(), key="setting_changed", tier=Tier.WARNING, kind="note",
                message=self._clean(f"Changed on request: {change}{outcome}{also}"),
                device="" if p.target == SERVICE else p.target))
