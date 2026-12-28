"""The driver contract: what a battery or charger driver must and may provide.

One driver is one class for one family of devices. Everything the rest of the
program needs to know about a device is on its driver. The one exception is an
alert rule written for one make (alerts.OPTIONAL_RULES). docs/adding-a-device.md is the guide.
"""
from __future__ import annotations

import json
import math
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Self

from bluepowmon.readings import BatteryReading, ChargerReading, ColdLimits
from bluepowmon.settings import Setting, Value

# (label, value) lines for `snapshot --full`
Rows = list[tuple[str, str]]
# Looks a Bluetooth device up by address (SharedScanner.find). All drivers must
# use the one they are given: BlueZ allows a single scan at a time.
Find = Callable[[str], Awaitable[Any]]


# as bleak takes them: a Bluetooth address, or on macOS a UUID in its place
_BLE_ADDRESS = re.compile(
    r"[0-9A-F]{2}(?:(?::[0-9A-F]{2}){5}|(?:-[0-9A-F]{2}){5})"
    r"|[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}")


def normal_address(address: str) -> str:
    """The one form in which to compare addresses, however they are written."""
    return address.strip().upper().replace("-", ":")


# as people write them, and as BlueZ has them in the paths of its objects
_ADDRESS_IN_TEXT = re.compile(
    r"(?<![0-9A-F])[0-9A-F]{2}(?:[:_-][0-9A-F]{2}){5}(?![0-9A-F])", re.IGNORECASE)


def without_addresses(text: str) -> str:
    return _ADDRESS_IN_TEXT.sub("(address)", text)


def check_ble_address(address: str) -> None:
    """For DeviceConfig.validate of a driver that uses Bluetooth LE. ValueError if
    ``address`` has no known format; the message is logged, so it leaves the value out."""
    if not _BLE_ADDRESS.fullmatch(address.upper()):
        raise ValueError("address: must be a Bluetooth address, six pairs of hex digits "
                         "such as AA:BB:CC:DD:EE:01")


class DriverError(Exception):
    """A device read or write failed; no usable data was produced."""


class DeviceNotFound(DriverError):
    """The device was not heard, so no connection was tried."""

    def __init__(self, message: str = "device not found", others_heard: bool = False) -> None:
        """others_heard: the scan did hear another device, so the adapter works."""
        super().__init__(message)
        self.others_heard = others_heard


class ScanFailed(DriverError):
    """The scan could not run, so whether the device is there is not known."""


class WriteRejected(DriverError):
    """The device received a write and refused it (as opposed to not getting it)."""


class ColdLimitsRefused(DriverError):
    """The battery reported cold limits that are not plausible (as opposed to giving no
    answer). The service then never switches charging on, whatever it knew before."""

    def __init__(self, message: str, limits: ColdLimits) -> None:
        super().__init__(message)
        self.limits = limits


@dataclass(frozen=True)
class DeviceConfig:
    """The [battery] or [charger] section. A driver with keys of its own
    subclasses this (kw_only=True) and names the subclass in ``config_type``.

    Fields must be str, int, float or bool; one without a default is required.
    """

    address: str  # Bluetooth address, or whatever else the driver connects to
    enabled: bool = True
    driver: str = ""  # registry name; load_config fills in the default

    def validate(self) -> None:
        """Check the values; raise ValueError("<key>: what is wrong")."""

    @property
    def unit(self) -> object:
        """Tells devices behind one address apart, for a driver where that is possible."""
        return None

    @property
    def keeps_connection(self) -> bool:
        """The driver stays connected between calls, so nothing else can use the address."""
        return False


@dataclass(frozen=True)
class Field:
    """One value a driver captures, and where a stored reading holds it, so that
    history and the web page need no knowledge of the device.

    ``source`` is one of
    ("column", name)            a column of the device's reading table
    ("json", column, path)      an SQLite JSON path into a JSON column
    ("json_min", column)        the lowest item of a JSON array column
    ("json_max", column)        the highest item
    ("json_spread", column)     highest minus lowest
    ("product", key_a, key_b)   two other fields of the driver multiplied
    ("words", key_high, key_low)  two other fields that are the 16-bit words of one number

    The value shown is the stored one times ``scale``. Whoever queries a source
    applies it, to the fields a product or words are made of too.
    """

    key: str  # unique per driver; [a-z0-9_]+
    title: str  # shown to people: "Cell 3 voltage"
    unit: str  # "V", "A", "W", "Ah", "%", "C", "min", "" ...
    group: str  # heading in the Live view: "Charge", "Cells", ...
    source: tuple[str, ...]
    stepped: bool = False  # on/off and state values: never averaged across a change
    overview: bool = False  # belongs on the Overview card
    scale: float = 1.0  # not for a product, words or a stepped field
    # a stepped field's (value, name) pairs, as far as the meanings are known; an on/off
    # field has ((0, "off"), (1, "on")), as history and status give 0 and 1 for a boolean
    states: tuple[tuple[int | str, str], ...] = ()
    # instead of states, for a stepped field whose value is a set of flags: (mask, name)
    # of each bit whose meaning is known
    bits: tuple[tuple[int, str], ...] = ()
    signed: bool = False  # can go both ways: the page shows "+" above zero (into the battery)
    raw: bool = False  # kept for diagnosis: its meaning is not known, or it is a duplicate


# keys, column names and paths are put into SQL
_NAME = re.compile(r"[a-z0-9_]+")
# no ' inside a quoted name: it would end the SQL string that holds the path
_JSON_PATH = re.compile(r"""\$(\.[A-Za-z0-9_]+|\."[^"']+"|\[\d+\])+""", re.ASCII)
# one step of such a path: .name, ."name" or [index]
_PATH_STEP = re.compile(r"""\.([A-Za-z0-9_]+)|\."([^"']+)"|\[(\d+)\]""", re.ASCII)
# source form -> number of arguments
_SOURCE_FORMS = {"column": 1, "json": 2, "json_min": 1, "json_max": 1, "json_spread": 1,
                 "product": 2, "words": 2}
# those made of two other fields
DERIVED = frozenset({"product", "words"})


def _finite_nonzero(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value) and value != 0
    except OverflowError:  # an integer too large for a float
        return False


def _check_states(f: Field) -> None:
    if not (isinstance(f.states, tuple)
            and all(isinstance(state, tuple) and len(state) == 2 for state in f.states)):
        raise ValueError(f"field {f.key}: states must be (value, name) pairs in a tuple")
    if f.states and not f.stepped:
        raise ValueError(f"field {f.key}: only a stepped field has states")
    seen = set()
    for value, name in f.states:
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError(f"field {f.key}: state {value!r} is no whole number or text")
        if value in seen:
            raise ValueError(f"field {f.key}: state {value!r} is declared twice")
        seen.add(value)
        if not (isinstance(name, str) and name.strip()):
            raise ValueError(f"field {f.key}: state {value!r} has no name")


def _check_bits(f: Field) -> None:
    if not (isinstance(f.bits, tuple)
            and all(isinstance(bit, tuple) and len(bit) == 2 for bit in f.bits)):
        raise ValueError(f"field {f.key}: bits must be (mask, name) pairs in a tuple")
    if f.bits and (f.states or not f.stepped):
        raise ValueError(f"field {f.key}: only a stepped field without states has bits")
    seen = set()
    for mask, name in f.bits:
        # below 2**31: the web page has no larger ones
        if type(mask) is not int or not 0 < mask < 2**31 or mask & (mask - 1):
            raise ValueError(f"field {f.key}: mask {mask!r} is not a single bit")
        if mask in seen:
            raise ValueError(f"field {f.key}: mask {mask:#x} is declared twice")
        seen.add(mask)
        if not (isinstance(name, str) and name.strip()):
            raise ValueError(f"field {f.key}: mask {mask:#x} has no name")


def check_fields(fields: Sequence[Field]) -> None:
    """Raise ValueError unless every field is safe to build a query from: unique
    well-formed keys, known source forms, well-formed column names and JSON
    paths, products and words of two fields that are neither themselves, and finite
    non-zero scales, only 1 on a product, words or a stepped field. States or bits
    only on a stepped field, each value once and with a name."""
    forms: dict[str, str] = {}
    for f in fields:
        if not isinstance(f, Field):
            raise ValueError(f"field {f!r} is not a Field")
        if not (isinstance(f.key, str) and _NAME.fullmatch(f.key)):
            raise ValueError(f"field key {f.key!r} is not [a-z0-9_]+")
        if f.key in forms:
            raise ValueError(f"field {f.key} is declared twice")
        source = f.source
        if not (isinstance(source, tuple) and source
                and all(isinstance(part, str) for part in source)
                and _SOURCE_FORMS.get(source[0]) == len(source) - 1):
            raise ValueError(f"field {f.key}: unknown source {source!r}")
        forms[f.key] = source[0]
        if source[0] not in DERIVED and not _NAME.fullmatch(source[1]):
            raise ValueError(f"field {f.key}: bad column name {source[1]!r}")
        if source[0] == "json" and not _JSON_PATH.fullmatch(source[2]):
            raise ValueError(f"field {f.key}: bad JSON path {source[2]!r}")
        if not _finite_nonzero(f.scale):
            raise ValueError(f"field {f.key}: scale {f.scale!r} is not a finite non-zero number")
        if f.scale != 1 and (f.stepped or source[0] in DERIVED):
            raise ValueError(f"field {f.key}: a {source[0]} or stepped field cannot be scaled")
        _check_states(f)
        _check_bits(f)
    for f in fields:
        if f.source[0] not in DERIVED:
            continue
        for key in f.source[1:]:
            if forms.get(key, "product") in DERIVED:
                raise ValueError(
                    f"field {f.key}: {key!r} is missing or is itself made of other fields")


def field_values(fields: Sequence[Field], reading: Any) -> dict[str, int | float | str]:
    """The present value of each field in ``reading``, by key: the number history
    gives for the same reading once stored, so this follows rollup.value_sql. A
    field without a value is left out. A text counts only for a stepped field.
    """
    declared = {f.key: f for f in fields}
    stored: dict[str, Any] = {}  # by column, as the database would hold it

    def column(name: str) -> Any:
        if name not in stored:
            value = getattr(reading, name, None)
            try:  # JSON columns are text in the database: tuples become lists, and so on
                stored[name] = json.loads(json.dumps(value))
            except (TypeError, ValueError):
                stored[name] = None
        return stored[name]

    def number(value: Any) -> bool:
        return isinstance(value, int | float) and math.isfinite(value)

    def value_of(f: Field) -> Any:
        form, *args = f.source
        if form in DERIVED:
            a, b = (value_of(declared[key]) for key in args)
            if not (number(a) and number(b)):
                return None
            return a * b if form == "product" else a * 65536 + b
        value = column(args[0])
        if form == "json":
            value = _at(value, args[1])
        elif form != "column":
            items = [v for v in value if number(v)] if isinstance(value, list) else []
            if not items:
                return None
            low, high = min(items), max(items)
            value = {"json_min": low, "json_max": high, "json_spread": high - low}[form]
        if f.stepped and isinstance(value, str):
            return value
        if not number(value):
            return None
        if isinstance(value, bool):
            value = int(value)
        return value if f.scale == 1 else value * f.scale

    found = {f.key: value_of(f) for f in fields}
    return {key: value for key, value in found.items() if value is not None}


def _at(value: Any, path: str) -> Any:
    """What a JSON path that check_fields accepts points at; None if nothing."""
    for name, quoted, index in _PATH_STEP.findall(path):
        if index:
            if not isinstance(value, list) or int(index) >= len(value):
                return None
            value = value[int(index)]
        elif isinstance(value, dict):
            value = value.get(name or quoted)
        else:
            return None
    return value


class Driver(ABC):
    """What batteries and chargers have in common.

    The service makes one call at a time, but a call that exceeds its time limit
    is cancelled and not waited for, so the next one may start while its cleanup
    still runs. A cancelled call must stop: above all it must never send a
    command later (no asyncio.shield, no threads that carry on).
    """

    config_type: ClassVar[type[DeviceConfig]] = DeviceConfig
    # what the device is called, for the driver's own log lines; set by its monitor
    name: str = ""
    # settings whose change raises an INFO note (keys of read_settings)
    watched_settings: ClassVar[frozenset[int]] = frozenset()
    # alert thresholds that suit this device better than alerts.DEFAULT_THRESHOLDS;
    # the user's [alerts] section still wins. Set <key> and <key>_clear together.
    # A charger may set only the charger_* and voltage_mismatch* names, a battery none of them.
    alert_defaults: ClassVar[Mapping[str, float]] = {}
    # rules from alerts.OPTIONAL_RULES that make sense for this device
    alert_rules: ClassVar[frozenset[str]] = frozenset()
    # settings that can be written. A driver that declares any must also
    # override setting_values and write_setting. Keys of service options are
    # refused (options.RESERVED_KEYS).
    settings: ClassVar[tuple[Setting, ...]] = ()
    # keys of read_settings holding serial numbers or other identity: never shown
    # to outside clients, neither decoded nor raw
    private_settings: ClassVar[frozenset[int]] = frozenset()
    # the values of a stored reading, for history and display (see Field)
    fields: ClassVar[tuple[Field, ...]] = ()

    @classmethod
    @abstractmethod
    def from_config(cls, cfg: Any, find: Find) -> Self:
        """Build the driver. ``cfg`` is a ``config_type``. Must not connect."""

    async def read_settings(self) -> dict[int, bytes]:
        """The device's settings as raw bytes, keyed by a number that stays the
        same for the same setting (register, data point, ...). Leave out what did
        not answer; raise DriverError only if nothing did."""
        return {}

    def comparable_setting(self, address: int, raw: bytes) -> bytes:
        """``raw`` with parts that change by themselves (a clock) blanked out,
        for deciding whether a watched setting changed."""
        return raw

    def describe_settings(self, settings: Mapping[int, bytes]) -> Rows:
        """Settings in words for `snapshot --full`. Must not raise on odd data."""
        return [(f"setting {address:#06x}", raw.hex()) for address, raw in settings.items()]

    def describe_live(self, reading: Any) -> Rows:
        """Further live values of a reading for `snapshot --full`."""
        return []

    def setting_values(
        self, raw: Mapping[int, bytes], reading: Any = None
    ) -> dict[str, Value]:
        """Present values by setting key, from what read_settings returned and,
        for live settings, the last reading. Must not raise on odd data: leave
        the key out. May add helper values that check_setting needs."""
        return {}

    def check_setting(self, key: str, value: Value, current: Mapping[str, Value]) -> None:
        """Rules between settings; raise ValueError that explains. ``value`` has
        passed Setting.parse. ``current`` is from setting_values and may lack keys."""
        return None

    def not_applicable(self, key: str, current: Mapping[str, Value]) -> str:
        """Why this setting cannot be changed at present, whatever the value, or "".
        For display; check_setting must refuse the same. ``current`` as there."""
        return ""

    async def write_setting(self, key: str, value: Value) -> None:
        """Write once and return after the device acknowledged. Raises
        DriverError, WriteRejected if the device answers with a refusal."""
        raise DriverError("this driver cannot write settings")

    async def close(self) -> None:
        """End a connection the driver is holding open, if any. Never raises."""
        return None


class BatteryDriver(Driver):
    # True if the driver can switch the battery's charging path. It must then
    # provide read_cold_limits and set_charge_mos. False = monitor only: neither
    # is ever called and storage mode cannot hold the charge band.
    controls_charge: ClassVar[bool] = False

    @abstractmethod
    async def read(self) -> BatteryReading:
        """Raises DriverError."""

    async def read_cold_limits(self) -> ColdLimits:
        """The battery's own charge low-temperature limits. Raises DriverError."""
        raise DriverError("this battery driver does not read cold limits")

    async def set_charge_mos(self, on: bool) -> None:
        """Switch charging. Raises DriverError if the battery does not
        acknowledge, WriteRejected if it answers with a refusal."""
        raise DriverError("this battery driver cannot switch charging")


class ChargerDriver(Driver):
    @abstractmethod
    async def read(self) -> ChargerReading:
        """Raises DriverError."""


COLD_TRIP_RANGE_C = (-30.0, 10.0)  # plausible charge low-temperature trip values
_MAX_RECOVER_GAP_C = 10.0  # recover is at most this far above trip


def check_cold_limits(limits: ColdLimits) -> ColdLimits:
    """Return the limits, or raise ColdLimitsRefused if they are implausible: wrong
    values (or NaN, which compares false) would silently disable the cold rule."""
    trip_c, recover_c = limits.trip_c, limits.recover_c
    if not COLD_TRIP_RANGE_C[0] <= trip_c <= COLD_TRIP_RANGE_C[1]:
        raise ColdLimitsRefused(
            f"implausible charge low-temperature trip {trip_c:.1f} C", limits)
    if not trip_c <= recover_c <= trip_c + _MAX_RECOVER_GAP_C:
        raise ColdLimitsRefused(
            f"implausible charge low-temperature recover {recover_c:.1f} C (trip {trip_c:.1f} C)",
            limits)
    return limits
