"""WattCycle battery driver (wraps the wattcycle_ble library).

Each call opens a connection, does its work and disconnects: the battery
accepts one connection at a time.  The library's send_command does not check
replies and parse_frame only logs a CRC mismatch, so every reply is validated
here before anything is parsed.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import re
import struct
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

from bleak import BleakClient
from wattcycle_ble import WattcycleClient
from wattcycle_ble.models import AnalogQuantity, WarningInfo
from wattcycle_ble.protocol import (
    AUTH_KEY,
    AUTH_UUID,
    DP_ANALOG_QUANTITY,
    DP_WARNING_INFO,
    FRAME_HEAD,
    FRAME_HEAD_ALT,
    FRAME_TAIL,
    FUNC_READ,
    MIN_FRAME_SIZE,
    NOTIFY_UUID,
    build_read_frame,
    modbus_crc16,
    parse_analog_quantity,
    parse_warning_info,
    verify_crc,
)

from bluepowmon.drivers import (
    _MAX_RECOVER_GAP_C,
    BatteryDriver,
    DeviceConfig,
    DriverError,
    Field,
    Find,
    Rows,
    WriteRejected,
    check_ble_address,
    check_cold_limits,
)
from bluepowmon.drivers.scan import CONNECT_TIMEOUT_S
from bluepowmon.readings import BatteryReading, ColdLimits
from bluepowmon.settings import NO_ANSWER, Limit, Setting, Value

__all__ = [
    "BATTERY_SETTINGS_DPS",
    "CHARGE_MOS_OFF",
    "CHARGE_MOS_ON",
    "CURRENT_SIGN",
    "WRITE_ACK",
    "BatteryDriver",
    "DriverError",
    "WattcycleBattery",
    "WriteRejected",
    "build_write",
    "decode_battery_settings",
    "dp_read_frame",
    "parse_cold_limits",
    "to_reading",
    "write_ack",
]

log = logging.getLogger(__name__)


T = TypeVar("T")

# Data points read for the daily settings snapshot (function 0x03 reads only,
# all seen read by the phone app). DP 1 is also the cold-limits read, which
# stays its own call.
BATTERY_SETTINGS_DPS = (1, 30, 50, 70, 146)

# The only writes to the battery are the two Charge MOS frames below, which the
# controller sends, and the settings listed in _SETTINGS, on request.
CHARGE_MOS_OFF = bytes.fromhex("1e 00 01 06 00 82 00 01 00 1e b2 0d")
CHARGE_MOS_ON = bytes.fromhex("1e 00 01 06 00 82 00 01 01 de 73 0d")
WRITE_ACK = bytes.fromhex("7e 00 01 06 00 82 00 00 5a ef 0d")

# Library current sign is unverified; confirmed against the real battery in Task 9.
CURRENT_SIGN = 1

_FRAME_HEAD = 0x1E
_FUNC_WRITE = 0x06
_COLD_LIMITS_DP = 1
_COLD_LIMITS_READ = bytes.fromhex("1e 00 01 03 00 01 00 00 9a d4 0d")
_CHARGE_MOS_BIT = 0x02
_DISCHARGE_MOS_BIT = 0x04
_TEMP_MIN_C, _TEMP_MAX_C = -40.0, 100.0
_CELL_MIN_V, _CELL_MAX_V = 1.5, 4.5  # outside this a cell voltage is nonsense
_ITEM_SIZE = 12  # six big-endian uint16 values per DP1 item
_CHARGE_LOW_TEMP_ITEM = 1

# --- writable settings ----------------------------------------------------------
# The ranges end at the factory value on the dangerous side: protection can be
# made stricter here, never looser.

_CUTS_POWER = "cuts the power to everything on it, including the charger and possibly this Pi"
_DISCHARGE_WARNING = (
    "Switching discharge off cuts the power to everything on the battery, including the "
    f"charger and possibly this Pi; after that only the phone app can restore it. {NO_ANSWER}"
)
_CURRENT_WARNING = (
    f"With a load above this limit the battery {_CUTS_POWER}; after that it may be that only "
    "the phone app can restore it."
)
_CUTOFF_WARNING = (
    f"At a battery voltage below this limit the battery {_CUTS_POWER}, until the voltage has "
    "risen to the recover value."
)
_DISCHARGE_HOT_WARNING = (
    f"With a cell hotter than this limit the battery {_CUTS_POWER}, until the cell has cooled "
    "to the recover value."
)
_DISCHARGE_COLD_WARNING = (
    f"With a cell colder than this limit the battery {_CUTS_POWER}, until the cell has warmed "
    "to the recover value."
)


def _hottest_cell(reading: BatteryReading) -> float | None:
    """cell_temp_c is the coldest; the others are only in the details."""
    others = (reading.details.get("analog") or {}).get("cell_temperatures") or ()
    temps = [t for t in (reading.cell_temp_c, *map(_plausible, others)) if t is not None]
    return max(temps, default=None)


def _voltage(reading: BatteryReading) -> float:
    return reading.voltage


def _coldest_cell(reading: BatteryReading) -> float | None:
    return reading.cell_temp_c


_SETTINGS = (
    Setting(key="charge_voltage_limit", title="Charge voltage limit", kind="number",
            unit="V", lo=13.8, hi=14.6, step=0.1,
            help="The battery stops charging above this voltage, until it has fallen to the "
                 "recover value.",
            limit=Limit(_voltage, above=True, stops="charging")),
    Setting(key="charge_current_limit", title="Charge current limit", kind="number",
            unit="A", lo=10, hi=210, step=1,
            help="The battery stops charging when more current than this flows into it.",
            limit=Limit(lambda r: r.current, above=True, stops="charging")),
    Setting(key="discharge_current_limit", title="Discharge current limit", kind="number",
            unit="A", lo=10, hi=210, step=1, warning=_CURRENT_WARNING, dangerous=True,
            help="The battery cuts its output when more current than this is drawn.",
            limit=Limit(lambda r: -r.current, above=True, stops="discharging")),
    Setting(key="discharge_cutoff_voltage", title="Discharge cut-off voltage",
            kind="number", unit="V", lo=10.0, hi=12.0, step=0.1,
            help="The battery cuts its output below this voltage, until it has risen to the "
                 "recover value.",
            warning=_CUTOFF_WARNING, limit=Limit(_voltage, above=False, stops="discharging")),
    Setting(key="charge_high_temp", title="Charge high temperature limit", kind="number",
            unit="C", lo=40, hi=55, step=1,
            help="The battery stops charging while a cell is hotter than this, until it has "
                 "cooled to the recover value.",
            limit=Limit(_hottest_cell, above=True, stops="charging")),
    Setting(key="charge_low_temp", title="Charge low temperature limit", kind="number",
            unit="C", lo=0, hi=10, step=1,
            help="Below this cell temperature the battery stops charging, and bluepowmon does "
                 "not switch charging on, until the recover value is reached.",
            limit=Limit(_coldest_cell, above=False, stops="charging")),
    Setting(key="discharge_high_temp", title="Discharge high temperature limit",
            kind="number", unit="C", lo=45, hi=60, step=1,
            help="The battery cuts its output while a cell is hotter than this, until it has "
                 "cooled to the recover value.",
            warning=_DISCHARGE_HOT_WARNING,
            limit=Limit(_hottest_cell, above=True, stops="discharging")),
    Setting(key="discharge_low_temp", title="Discharge low temperature limit",
            kind="number", unit="C", lo=-20, hi=5, step=1,
            help="The battery cuts its output while a cell is colder than this, until it has "
                 "warmed to the recover value.",
            warning=_DISCHARGE_COLD_WARNING,
            limit=Limit(_coldest_cell, above=False, stops="discharging")),
    Setting(key="sleep_timeout", title="Sleep timeout", kind="number",
            unit="min", lo=5, hi=60, step=1),
    Setting(key="parallel_mode", title="Parallel mode", kind="switch",
            help="After a cell over-voltage, charging resumes once the cell is down to 3.54 V "
                 "with this on, and 3.35 V with it off.",
            warning="Writes several protection voltages; it also resets the charge "
                    "voltage limit to 14.6 V."),
    Setting(key="discharge", title="Discharge", kind="switch", live=True,
            help="The battery's output: off cuts the power to everything on it, and only the "
                 "phone app can switch it on again.",
            warning=_DISCHARGE_WARNING, warning_value=False, dangerous=True),
)

# --- fields ---------------------------------------------------------------------


_ON_OFF = ((0, "off"), (1, "on"))
_NORMAL = ((0, "normal"),)
# 2 was seen once, while that cell had the over-voltage warning
_CELL_STATES = (*_NORMAL, (2, "over-voltage warning"))
# seen: 1 while charging, 0 at rest
_BATTERY_MODES = ((0, "not charging"), (1, "charging"))


def _flags(*names: str) -> tuple[tuple[int, str], ...]:
    """Names of the bits from the lowest on."""
    return tuple((1 << i, name) for i, name in enumerate(names))


# The bits as wattcycle_ble's WarningInfo has them. The order of the last three
# differs between the second protection and the second warning register.
_VOLTAGE_BITS = _flags(
    "cell over-voltage", "cell under-voltage", "pack over-voltage", "pack under-voltage",
    "charge over-current", "discharge over-current", "hardware", "charge voltage high")
_TEMP_BITS = ("charge too hot", "discharge too hot", "charge too cold", "discharge too cold")
_REGISTERS = (  # (name in the details, title, bits)
    ("status_register_1", "Protections (register 1)", _VOLTAGE_BITS),
    ("status_register_2", "Protections (register 2)", _flags(
        *_TEMP_BITS, "MOS too hot", "surroundings too hot", "surroundings too cold")),
    # confirmed on the bench (docs/protocols.md)
    ("status_register_3", "Switch state (register 3)", (
        (_CHARGE_MOS_BIT, "charging switch on"), (_DISCHARGE_MOS_BIT, "discharging switch on"))),
    ("status_register_5", "Faults (register 5)", _flags(
        "cell", "charge MOS", "discharge MOS", "temperature sensor")),
    ("warning_register_1", "Warnings (register 1)", _VOLTAGE_BITS),
    ("warning_register_2", "Warnings (register 2)", _flags(
        *_TEMP_BITS, "surroundings too hot", "surroundings too cold", "MOS too hot")),
)


def _column(key: str, title: str, unit: str, group: str, **kw: Any) -> Field:
    return Field(key, title, unit, group, ("column", key), **kw)


def _detail(key: str, title: str, unit: str, group: str, path: str,
            **kw: Any) -> Field:
    return Field(key, title, unit, group, ("json", "details", path), **kw)


def _reported(part: str, name: str, title: str, unit: str = "", **kw: Any) -> Field:
    """A number of details["analog"] or details["warning"] that has no column
    field. The key says which reply it is from."""
    return _detail(f"{part}_{name}", title, unit,
                   "Status codes" if part == "warning" else "Battery report",
                   f"$.{part}.{name}", **kw)


# The unit tested has four cells; the recorded reading has two cell sensors.
_CELLS, _CELL_SENSORS = range(4), range(2)

# soh, cumulative capacity, remaining time and balance current are not declared:
# this protocol does not send them.
_FIELDS = (
    _column("soc", "State of charge", "%", "Charge", overview=True),
    _column("voltage", "Voltage", "V", "Charge", overview=True),
    _column("current", "Current", "A", "Charge", overview=True, signed=True),
    Field("power", "Power", "W", "Charge", ("product", "voltage", "current"), overview=True,
          signed=True),
    _column("remaining_ah", "Remaining capacity", "Ah", "Charge"),
    _column("full_ah", "Full capacity", "Ah", "Charge"),
    *(Field(f"cell_{n + 1}", f"Cell {n + 1} voltage", "V", "Cells",
            ("json", "cell_voltages", f"$[{n}]")) for n in _CELLS),
    Field("cell_min", "Lowest cell voltage", "V", "Cells", ("json_min", "cell_voltages")),
    Field("cell_max", "Highest cell voltage", "V", "Cells", ("json_max", "cell_voltages")),
    Field("cell_spread", "Cell voltage spread", "V", "Cells", ("json_spread", "cell_voltages")),
    *(_detail(f"cell_{n + 1}_balancing", f"Cell {n + 1} balancing", "", "Cells",
              f"$.warning.balance_states[{n}]", stepped=True, states=_ON_OFF) for n in _CELLS),
    *(_detail(f"cell_{n + 1}_state", f"Cell {n + 1} state", "", "Cells",
              f"$.warning.cell_states[{n}]", stepped=True, states=_CELL_STATES) for n in _CELLS),
    _column("cell_temp_c", "Coldest cell temperature", "C", "Temperatures", overview=True),
    *(_detail(f"cell_temp_{n + 1}", f"Cell sensor {n + 1} temperature", "C", "Temperatures",
              f"$.analog.cell_temperatures[{n}]") for n in _CELL_SENSORS),
    *(_detail(f"cell_temp_{n + 1}_state", f"Cell sensor {n + 1} state", "", "Temperatures",
              f"$.warning.cell_temperature_states[{n}]", stepped=True, states=_NORMAL)
      for n in _CELL_SENSORS),
    _column("mos_temp_c", "MOS temperature", "C", "Temperatures"),
    _column("pcb_temp_c", "Board temperature", "C", "Temperatures"),
    _column("charge_mos_on", "Charging switch", "", "Switches", stepped=True,
            states=_ON_OFF),
    _column("discharge_mos_on", "Discharging switch", "", "Switches", stepped=True,
            states=_ON_OFF),
    _reported("analog", "design_capacity", "Design capacity", "Ah"),
    _reported("analog", "cycle_number", "Charge cycles"),
    _reported("analog", "cell_count", "Cell count", raw=True),
    _reported("analog", "temperature_count", "Temperature sensor count", raw=True),
    _reported("warning", "battery_mode", "Battery mode", stepped=True, states=_BATTERY_MODES),
    *(_reported("warning", name, title, stepped=True, bits=bits)
      for name, title, bits in _REGISTERS),
    *(_reported("warning", f"{name}_state", f"{title} state", stepped=True, states=_NORMAL)
      for name, title in (
          ("voltage", "Voltage"), ("charge_current", "Charge current"),
          ("discharge_current", "Discharge current"), ("mos_temperature", "MOS temperature"),
          ("pcb_temperature", "Board temperature"))),
    _reported("warning", "cell_count", "Cell count in status reply", raw=True),
    _reported("warning", "temperature_count", "Sensor count in status reply", raw=True),
)


# setting key -> data point; how the value is encoded is in _writes
_SETTING_DPS = {
    "charge_voltage_limit": 77,
    "charge_current_limit": 84,
    "discharge_current_limit": 86,
    "discharge_cutoff_voltage": 80,
    "charge_high_temp": 2,
    "charge_low_temp": 4,
    "discharge_high_temp": 6,
    "discharge_low_temp": 8,
    "sleep_timeout": 56,
}
_DISCHARGE_MOS_DP = 131
# Parallel Mode is not a switch on the battery: the app writes these fixed values
# (cell over-voltage and recovery in mV, pack over-voltage and recovery in V x 100),
# in this order.
_PARALLEL_ON = ((71, 3650), (72, 3540), (77, 1460))
_PARALLEL_OFF = ((71, 3650), (72, 3350), (77, 1460), (78, 1340))
_DP70_OFFSETS = {71: 0, 72: 6, 77: 30, 78: 36}  # where DP 70 reads them back
_CHARGE_CURRENT_FLAG, _DISCHARGE_CURRENT_FLAG = 0x4000, 0xC000
_CURRENT_MASK = 0x3FFF  # DP 70 reads the current limits back under the same flags

# DP 1 holds these in order, one item each
_DP1_TEMP_KEYS = (
    "charge_high_temp", "charge_low_temp", "discharge_high_temp", "discharge_low_temp"
)
_HIGH_TRIPS = frozenset({"charge_high_temp", "discharge_high_temp"})  # above recover
_LOW_TRIPS = frozenset({"charge_low_temp", "discharge_low_temp"})  # at or below recover
_CUTOFF = "discharge_cutoff_voltage"  # below recover
_DISCHARGE_LIMIT = "discharge_current_limit"  # not below the present current
_PRESENT_CURRENT = "present_discharge_current"  # helper value, from the reading


def _writes(key: str, value: Value) -> list[tuple[int, bytes]]:
    """The (data point, payload) writes that set ``key`` to a parsed value."""
    if key == "parallel_mode":
        return [(dp, struct.pack(">H", v))
                for dp, v in (_PARALLEL_ON if value else _PARALLEL_OFF)]
    if key == "discharge":
        return [(_DISCHARGE_MOS_DP, bytes([1 if value else 0]))]
    if key in ("charge_voltage_limit", _CUTOFF):
        word = round(value * 100)
    elif key == "charge_current_limit":
        word = int(value) | _CHARGE_CURRENT_FLAG
    elif key == "discharge_current_limit":
        word = int(value) | _DISCHARGE_CURRENT_FLAG
    elif key == "sleep_timeout":
        word = int(value)
    else:  # temperatures
        word = round(value * 10) + 2730
    return [(_SETTING_DPS[key], struct.pack(">H", word))]


def dp_read_frame(dp: int) -> bytes:
    """Function 0x03 read of one data point: the layout of _COLD_LIMITS_READ
    (head 0x1E, version 0, address 1, DP and a zero length big-endian, the
    library's CRC big-endian, tail 0x0D)."""
    body = struct.pack(">BBBBHH", _FRAME_HEAD, 0x00, 0x01, FUNC_READ, dp, 0)
    return body + struct.pack(">H", modbus_crc16(body)) + bytes([FRAME_TAIL])


def build_write(dp: int, payload: bytes) -> bytes:
    """Function 0x06 write of one data point (docs/app-commands.md, section 1)."""
    body = struct.pack(">BBBBHH", _FRAME_HEAD, 0x00, 0x01, _FUNC_WRITE, dp, len(payload))
    body += payload
    return body + struct.pack(">H", modbus_crc16(body)) + bytes([FRAME_TAIL])


def write_ack(dp: int) -> bytes:
    """The acknowledgement of a write to dp: the same for any value written."""
    body = struct.pack(">BBBBHH", FRAME_HEAD, 0x00, 0x01, _FUNC_WRITE, dp, 0)
    return body + struct.pack(">H", modbus_crc16(body)) + bytes([FRAME_TAIL])


def _parallel_mode(dp70: bytes) -> bool | None:
    """On or off only if every value of that set matches: a half-applied change
    is neither."""
    for state, writes in ((True, _PARALLEL_ON), (False, _PARALLEL_OFF)):
        if all(
            len(dp70) >= _DP70_OFFSETS[dp] + 2 and _word(dp70, _DP70_OFFSETS[dp]) == value
            for dp, value in writes
        ):
            return state
    return None


def _normalise_current(raw: float) -> float:
    """Library current -> amps, positive into the battery."""
    return raw * CURRENT_SIGN


def _plausible(temp_c: float) -> float | None:
    return temp_c if _TEMP_MIN_C <= temp_c <= _TEMP_MAX_C else None


def _check_plausible(r: BatteryReading) -> None:
    """Refuse a reading that cannot be true: charge control rests on these values."""
    if not 0 <= r.soc <= 100:
        raise DriverError(f"implausible reading: state of charge {r.soc}%")
    if not r.cell_voltages:
        raise DriverError("implausible reading: no cells")
    for n, volts in enumerate(r.cell_voltages, 1):
        if not _CELL_MIN_V <= volts <= _CELL_MAX_V:
            raise DriverError(f"implausible reading: cell {n} at {volts:.3f} V")


def to_reading(
    aq: AnalogQuantity, wi: WarningInfo, ts: float, raw: dict[str, str] | None = None
) -> BatteryReading:
    cells = [t for t in (_plausible(x) for x in aq.cell_temperatures) if t is not None]
    return BatteryReading(
        ts=ts,
        soc=aq.soc,
        voltage=aq.module_voltage,
        current=_normalise_current(aq.current),
        cell_voltages=tuple(aq.cell_voltages),
        cell_temp_c=min(cells) if cells else None,
        mos_temp_c=_plausible(aq.mos_temperature),
        pcb_temp_c=_plausible(aq.pcb_temperature),
        remaining_ah=aq.remaining_capacity,
        full_ah=aq.total_capacity,
        design_ah=aq.design_capacity,
        cycles=aq.cycle_number,
        charge_mos_on=bool(wi.status_register_3 & _CHARGE_MOS_BIT),
        discharge_mos_on=bool(wi.status_register_3 & _DISCHARGE_MOS_BIT),
        protections=tuple(wi.protections),
        faults=tuple(wi.faults),
        warnings=tuple(wi.warnings),
        details={
            "analog": dataclasses.asdict(aq),
            "warning": dataclasses.asdict(wi),
            "raw": dict(raw or {}),
        },
    )


def parse_cold_limits(dp1_payload: bytes) -> ColdLimits:
    """Charge low-temperature trip and recover values from the DP1 payload."""
    start = _CHARGE_LOW_TEMP_ITEM * _ITEM_SIZE
    item = dp1_payload[start : start + _ITEM_SIZE]
    if len(item) < _ITEM_SIZE:
        raise DriverError(f"DP1 payload too short: {len(dp1_payload)} bytes")
    value, _max, _min, recover, _rmax, _rmin = struct.unpack(">6H", item)
    trip_c, recover_c = (value - 2730) / 10, (recover - 2730) / 10
    # A CRC-valid frame with another layout (or an all-zero item, -273 C) must
    # not silently disable the cold rule.
    return check_cold_limits(ColdLimits(trip_c=trip_c, recover_c=recover_c))


def _well_formed(reply: bytes | None) -> bool:
    """A complete frame from the battery: right head and tail, CRC valid."""
    return (
        reply is not None
        and len(reply) >= MIN_FRAME_SIZE
        and reply[0] in (FRAME_HEAD, FRAME_HEAD_ALT)
        and reply[-1] == FRAME_TAIL
        and verify_crc(reply)
    )


def _payload(reply: bytes | None, func: int, dp: int) -> bytes:
    """Validate a complete reply frame for data point dp and return its payload."""
    if reply is None:
        raise DriverError("no reply from battery")
    if len(reply) < MIN_FRAME_SIZE:
        raise DriverError(f"short reply: {len(reply)} bytes")
    if reply[0] not in (FRAME_HEAD, FRAME_HEAD_ALT):
        raise DriverError(f"bad frame head 0x{reply[0]:02x}")
    if reply[-1] != FRAME_TAIL:
        raise DriverError(f"bad frame tail 0x{reply[-1]:02x}")
    if reply[3] != func:
        raise DriverError(f"unexpected function byte 0x{reply[3]:02x}")
    if not verify_crc(reply):
        raise DriverError("reply CRC mismatch")
    (start,) = struct.unpack(">H", reply[4:6])
    if start != dp:
        raise DriverError(f"reply for wrong data point: expected data point {dp}, got {start}")
    (data_len,) = struct.unpack(">H", reply[6:8])
    if len(reply) != data_len + MIN_FRAME_SIZE:
        raise DriverError(
            f"reply length {len(reply)} does not match declared payload {data_len}"
        )
    return reply[8 : 8 + data_len]


async def _send_write(client: Any, frame: bytes, ack: bytes, what: str) -> None:
    """Send one write frame, once, and require its exact acknowledgement."""
    reply = await client.send_command(frame)
    if reply == ack:
        return
    if _well_formed(reply):
        raise WriteRejected(f"{what} write rejected: {reply.hex(' ')}")
    raise DriverError(f"{what} write not acknowledged")


class _Client(WattcycleClient):
    """The library's client with a connect limit, which it offers no way to set."""

    async def connect(self) -> None:
        # as WattcycleClient.connect does it, apart from the timeout
        self._client = BleakClient(self._address, timeout=CONNECT_TIMEOUT_S)
        await self._client.connect()
        await self._client.start_notify(NOTIFY_UUID, self._notification_handler)
        await self._client.write_gatt_char(AUTH_UUID, AUTH_KEY, response=False)
        await asyncio.sleep(0.5)


async def _disconnect(client: Any) -> None:
    try:
        await client.disconnect()
    except Exception:
        log.debug("disconnect failed", exc_info=True)


@dataclasses.dataclass(frozen=True)
class WattcycleConfig(DeviceConfig):
    def validate(self) -> None:
        check_ble_address(self.address)


class WattcycleBattery(BatteryDriver):
    config_type = WattcycleConfig
    controls_charge = True
    # DP 1 temperature and DP 70 voltage protection; DP 50 carries live values
    watched_settings = frozenset({1, 70})
    alert_rules = frozenset({"balancing"})  # its board warms against the MOS sensor
    settings = _SETTINGS
    private_settings = frozenset({146})  # holds the identity string
    fields = _FIELDS

    @classmethod
    def from_config(cls, cfg: WattcycleConfig, find: Find) -> WattcycleBattery:
        return cls(cfg.address, find=find)

    def __init__(
        self,
        address: str,
        clock: Callable[[], float] = time.time,
        *,
        client_factory: Callable[[Any], Any] = _Client,
        find: Callable[[str], Awaitable[Any]] | None = None,
    ):
        # find: how to look the device up before connecting (SharedScanner.find);
        # without it the client runs a scan of its own
        self._find = find
        self._address = address
        self._clock = clock
        self._client_factory = client_factory

    async def _session(self, work: Callable[[Any], Awaitable[T]]) -> T:
        try:
            target = await self._find(self._address) if self._find else self._address
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"battery scan failed: {exc!r}") from exc
        client = self._client_factory(target)
        client.frame_head = _FRAME_HEAD
        try:
            started = time.monotonic()
            await client.connect()
            log.debug("%s: connected in %.1f s", self.name, time.monotonic() - started)
            return await work(client)
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"battery I/O failed: {exc!r}") from exc
        finally:
            try:
                await _disconnect(client)
            finally:  # also when cancelled meanwhile
                # The library does nothing when the link has already dropped, but
                # only BleakClient.disconnect() closes its D-Bus connection, and
                # the bus allows 256. A second call returns at once.
                inner = getattr(client, "_client", None)
                if inner is not None:
                    await _disconnect(inner)

    async def read(self) -> BatteryReading:
        async def work(client: Any) -> BatteryReading:
            aq_cmd = build_read_frame(DP_ANALOG_QUANTITY, frame_head=_FRAME_HEAD)
            aq_reply = await client.send_command(aq_cmd)
            aq = parse_analog_quantity(_payload(aq_reply, FUNC_READ, DP_ANALOG_QUANTITY))
            if aq is None:
                raise DriverError("analog quantity reply could not be parsed")
            wi_cmd = build_read_frame(DP_WARNING_INFO, frame_head=_FRAME_HEAD)
            wi_reply = await client.send_command(wi_cmd)
            wi = parse_warning_info(_payload(wi_reply, FUNC_READ, DP_WARNING_INFO))
            if wi is None:
                raise DriverError("warning info reply could not be parsed")
            raw = {str(DP_ANALOG_QUANTITY): aq_reply.hex(), str(DP_WARNING_INFO): wi_reply.hex()}
            reading = to_reading(aq, wi, self._clock(), raw)
            _check_plausible(reading)
            return reading

        return await self._session(work)

    async def read_cold_limits(self) -> ColdLimits:
        async def work(client: Any) -> ColdLimits:
            reply = await client.send_command(_COLD_LIMITS_READ)
            return parse_cold_limits(_payload(reply, FUNC_READ, _COLD_LIMITS_DP))

        return await self._session(work)

    async def read_settings(self) -> dict[int, bytes]:
        async def work(client: Any) -> dict[int, bytes]:
            out: dict[int, bytes] = {}
            for dp in BATTERY_SETTINGS_DPS:
                reply = await client.send_command(dp_read_frame(dp))
                try:
                    out[dp] = _payload(reply, FUNC_READ, dp)
                except DriverError as exc:
                    log.warning("battery settings data point %d not read: %s", dp, exc)
            if not out:
                raise DriverError("no battery settings data point answered")
            return out

        return await self._session(work)

    async def set_charge_mos(self, on: bool) -> None:
        frame = CHARGE_MOS_ON if on else CHARGE_MOS_OFF

        async def work(client: Any) -> None:
            await _send_write(client, frame, WRITE_ACK, "Charge MOS")

        await self._session(work)

    def setting_values(
        self, raw: Mapping[int, bytes], reading: Any = None
    ) -> dict[str, Value]:
        out: dict[str, Value] = {}
        dp1 = raw.get(1, b"")
        for n, key in enumerate(_DP1_TEMP_KEYS):
            off = n * _ITEM_SIZE
            if off + _ITEM_SIZE <= len(dp1):
                out[key] = (_word(dp1, off) - 2730) / 10
                out[f"{key}_recover"] = (_word(dp1, off + 6) - 2730) / 10
        dp70 = raw.get(70, b"")
        parallel = _parallel_mode(dp70)
        if parallel is not None:
            out["parallel_mode"] = parallel
        for key, off in (("charge_voltage_limit", 30), (_CUTOFF, 45),
                         (f"{_CUTOFF}_recover", 51)):
            if off + 2 <= len(dp70):
                out[key] = _word(dp70, off) / 100
        for key, off in (("charge_current_limit", 66), ("discharge_current_limit", 75)):
            if off + 2 <= len(dp70):
                out[key] = (_word(dp70, off) & _CURRENT_MASK) / 10
        dp50 = raw.get(50, b"")
        if len(dp50) >= 33:
            out["sleep_timeout"] = _word(dp50, 31)
        if reading is not None:
            out["discharge"] = reading.discharge_mos_on
            current = reading.current  # + is charging
            if current is not None and math.isfinite(current):
                out[_PRESENT_CURRENT] = max(0.0, -current)
        return out

    def check_setting(self, key: str, value: Value, current: Mapping[str, Value]) -> None:
        if key == _DISCHARGE_LIMIT:
            present = current.get(_PRESENT_CURRENT)
            if present is None:
                raise ValueError(f"{key}: present discharge current is not known")
            if value < present:
                raise ValueError(
                    f"{key}: must not be below the present discharge current of "
                    f"{present:.1f} A, got {value} A"
                )
            return
        if key not in _HIGH_TRIPS and key not in _LOW_TRIPS and key != _CUTOFF:
            return
        setting = next(s for s in _SETTINGS if s.key == key)
        recover = current.get(f"{key}_recover")
        if recover is None:
            raise ValueError(f"{key}: present recover value is not known")
        if key in _HIGH_TRIPS:
            ok, rule = value > recover, "above"
        elif key in _LOW_TRIPS:
            ok, rule = value <= recover, "at or below"
        else:
            ok, rule = value < recover, "below"
        if not ok:
            raise ValueError(
                f"{key}: must be {rule} its recover value of {setting.show(recover)}, "
                f"got {setting.show(value)}"
            )
        # check_cold_limits refuses a wider gap, which would end charge control
        if key == "charge_low_temp" and recover - value > _MAX_RECOVER_GAP_C:
            raise ValueError(
                f"{key}: must not be more than {_MAX_RECOVER_GAP_C:g} C below its recover "
                f"value of {setting.show(recover)}, got {setting.show(value)}"
            )

    async def write_setting(self, key: str, value: Value) -> None:
        setting = next((s for s in _SETTINGS if s.key == key), None)
        if setting is None:
            raise DriverError(f"battery has no setting {key!r}")
        try:  # nothing outside the declared range reaches the battery
            writes = _writes(key, setting.parse(value))
        except ValueError as exc:
            raise DriverError(str(exc)) from exc

        async def work(client: Any) -> None:
            for dp, payload in writes:
                await _send_write(
                    client, build_write(dp, payload), write_ack(dp), f"{key} (DP {dp})"
                )

        await self._session(work)

    def describe_settings(self, settings: Mapping[int, bytes]) -> Rows:
        return decode_battery_settings(settings)


# --- raw settings in words, for `snapshot --full` ------------------------------
# Known items get a name and a unit; everything else is shown as raw hex.
# Nothing here raises on odd input.

def _word(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 2], "big")


def _temp(raw: int) -> str:
    return f"{(raw - 2730) / 10:.1f} C"


def _dp1(b: bytes) -> Rows:
    names = ["charge high temperature", "charge low temperature",
             "discharge high temperature", "discharge low temperature",
             "MOS high temperature"]
    rows: Rows = []
    for n, name in enumerate(names):
        off = n * 12
        if off + 12 > len(b):
            break
        rows.append((name, f"trip {_temp(_word(b, off))}, recover {_temp(_word(b, off + 6))}"))
    used = len(rows) * 12
    if used < len(b):
        rows.append((f"DP 1 from byte {used}", b[used:].hex()))
    return rows


def _dp70(b: bytes) -> Rows:
    items = [("cell over-voltage", 1000, 3), ("cell under-voltage", 1000, 3),
             ("pack over-voltage", 100, 2), ("pack under-voltage", 100, 2)]
    rows: Rows = []
    for n, (name, div, dec) in enumerate(items):
        off = n * 15
        if off + 15 > len(b):
            break
        v, r = _word(b, off), _word(b, off + 6)
        rows.append((name, f"trip {v / div:.{dec}f} V, recover {r / div:.{dec}f} V"))
    used = len(rows) * 15
    if used < len(b):
        rows.append((f"DP 70 from byte {used}", b[used:].hex()))
    return rows


def _dp146(b: bytes) -> Rows:
    parts = [p.strip() for p in re.split(rb"\x00+", b) if p.strip()]
    labels = ["firmware", "identity"]
    return [
        (labels[i] if i < len(labels) else f"product info {i + 1}",
         p.decode("ascii", "replace"))
        for i, p in enumerate(parts)
    ]


def decode_battery_settings(settings: Mapping[int, bytes]) -> Rows:
    rows: Rows = []
    for dp, data in settings.items():
        decoded: Rows = []
        try:
            if dp == 1:
                decoded = _dp1(data)
            elif dp == 70:
                decoded = _dp70(data)
            elif dp == 146:
                decoded = _dp146(data)
        except Exception:  # unknown never raises
            decoded = []
        rows.extend(decoded if decoded else [(f"DP {dp}", data.hex())])
    return rows
