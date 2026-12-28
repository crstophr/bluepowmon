"""Renogy DC-DC charger driver: a minimal Modbus-RTU-over-BLE client.

Reading uses function 03 (read holding registers).  Every reply is fully
validated (device id, function, byte count, length, CRC) before any value is
decoded, so a corrupt reply never yields plausible-looking wrong numbers.
Function 06 (write one register) is sent only by ``write_setting``, once, and
counts only if the charger echoes the frame.
"""
from __future__ import annotations

import asyncio
import logging
import math
import struct
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from bleak import BleakClient

from bluepowmon.drivers import (
    ChargerDriver,
    DeviceConfig,
    DriverError,
    Field,
    Find,
    Rows,
    WriteRejected,
    check_ble_address,
)
from bluepowmon.drivers.scan import CONNECT_TIMEOUT_S
from bluepowmon.readings import ChargerReading
from bluepowmon.settings import Limit, Setting, Value

__all__ = [
    "CHARGER_SETTINGS_BLOCKS",
    "ChargerDriver",
    "DriverError",
    "RenogyCharger",
    "RenogyConfig",
    "build_read",
    "build_write",
    "decode_charger_live",
    "decode_charger_settings",
    "modbus_crc",
    "parse_read_reply",
    "to_charger_reading",
]

log = logging.getLogger(__name__)

T = TypeVar("T")

WRITE_CHAR = "0000ffd1-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR = "0000fff1-0000-1000-8000-00805f9b34fb"

_FUNC_READ = 0x03
_FUNC_WRITE = 0x06
_MODEL_REG, _MODEL_COUNT = 0x000C, 8
_LIVE_REG, _LIVE_COUNT = 0x0101, 37
_LIVE_MIN = 34  # the registers the decoded fields come from
_EXCEPTION_FRAME_LEN = 5
_WRITE_FRAME_LEN = 8  # the request, and the echo that acknowledges it
_TEMP_MIN_C, _TEMP_MAX_C = -40, 100  # outside this a charger temperature is nonsense
# (start register, count) read for the daily settings snapshot, all seen read
# by the phone app; 0xE003 x 27 lies inside 0xE001 x 47
CHARGER_SETTINGS_BLOCKS = ((0x000C, 8), (0x0014, 2), (0x001F, 9), (0xE001, 47), (0xE034, 5))


# Settings changes worth a note: model, software version, the parameter blocks.
_WATCHED_BLOCKS = frozenset({0x000C, 0x0014, 0xE001, 0xE034})
# the charger's clock, registers 0xE022..0xE027, as bytes of the 0xE001 block
_CLOCK_BLOCK = 0xE001
_CLOCK_BYTES = slice(33 * 2, 39 * 2)

_BATTERY_TYPES = {0: "user", 1: "flooded", 2: "sealed", 3: "gel", 4: "lithium"}


@dataclass(frozen=True)
class _Writable:
    setting: Setting
    register: int
    scale: int = 1  # register value per unit
    types: tuple[str, ...] = ()  # battery types that allow it; empty = any


# It cannot charge a battery that is above the voltage it charges to.
_CHARGE_VOLTAGE = Limit(lambda r: r.battery_voltage, above=True, stops="charging")
# Without solar current there is nothing to stop.
_SOLAR_CURRENT = Limit(lambda r: r.pv_current if r.pv_current > 0 else math.inf,
                       above=False, stops="charging")


# shared by the voltages that have to stay in order (_ORDER)
_CHARGE_HELP = ("With battery type user, keep these in order, highest first: over voltage "
                "protection, equalization, boost, float.")
_LOW_HELP = "Keep these in order, highest first: recover, warning, disconnect."


def _volts(
    key: str, title: str, register: int, lo: float, hi: float,
    types: tuple[str, ...] = ("user",), limit: Limit | None = None, warning: str = "",
    help: str = _CHARGE_HELP,
) -> _Writable:
    setting = Setting(key=key, title=title, kind="number", unit="V", lo=lo, hi=hi, step=0.1,
                      limit=limit, warning=warning, help=help)
    return _Writable(setting, register, 10, types)


def _number(
    key: str, title: str, register: int, unit: str, lo: int, hi: int, step: int,
    scale: int = 1, types: tuple[str, ...] = (), limit: Limit | None = None, help: str = "",
) -> _Writable:
    setting = Setting(key=key, title=title, kind="number", unit=unit, lo=lo, hi=hi, step=step,
                      limit=limit, help=help)
    return _Writable(setting, register, scale, types)


# in register order; every write here was captured from the phone app
_WRITABLE = {item.setting.key: item for item in (
    _number("max_charging_current", "Max charging current", 0xE001, "A", 10, 30, 10, scale=100,
            help="The most current the charger puts into the battery."),
    _Writable(Setting(
        key="battery_type", title="Battery type", kind="choice", choices=("lithium", "user"),
        help="Loads the charger's preset voltages and times for that type. With user you can "
             "then change them, with lithium only the boost voltage.",
        warning="Choosing user loads the charger's presets, including 14.8 V equalization, "
                "which is above this battery's 14.6 V limit.",
        warning_value="user", dangerous=True,
    ), 0xE004),
    _volts("over_voltage_protection", "Over voltage protection", 0xE005, 14.0, 16.0,
           limit=_CHARGE_VOLTAGE),
    _volts("equalization_voltage", "Equalization voltage", 0xE007, 12.0, 14.6,
           limit=_CHARGE_VOLTAGE),
    _volts("boost_voltage", "Boost voltage", 0xE008, 12.0, 14.6, ("lithium", "user"),
           limit=_CHARGE_VOLTAGE,
           warning="With battery type lithium the charger moves other voltages along with "
                   "this one: over voltage protection, equalization, float and boost return."),
    _volts("float_voltage", "Float voltage", 0xE009, 12.0, 14.6, limit=_CHARGE_VOLTAGE),
    _volts("low_voltage_recover", "Low voltage recover", 0xE00B, 10.0, 13.5, help=_LOW_HELP),
    _volts("low_voltage_warning", "Low voltage warning", 0xE00C, 10.0, 13.5, help=_LOW_HELP),
    _volts("low_voltage_disconnect", "Low voltage disconnect", 0xE00D, 10.0, 13.5,
           help=_LOW_HELP),
    _number("equalization_duration", "Equalization duration", 0xE011, "min", 10, 180, 10,
            types=("user",)),
    _number("boost_duration", "Boost duration", 0xE012, "min", 10, 180, 10, types=("user",)),
    _number("equalization_interval", "Equalization interval", 0xE013, "days", 1, 30, 1,
            types=("user",)),
    _Writable(Setting(key="lithium_activation", title="Lithium activation", kind="switch"),
              0xE01B, types=("lithium",)),
    _number("low_solar_cutoff", "Low solar current shutdown (0 = off)", 0xE038, "A", 0, 10, 1,
            scale=100, limit=_SOLAR_CURRENT),
)}

# (higher, lower, may be equal): the order the charger's app keeps in user type
_ORDER = (
    ("over_voltage_protection", "equalization_voltage", False),
    ("equalization_voltage", "boost_voltage", True),
    ("boost_voltage", "float_voltage", True),
    ("low_voltage_recover", "low_voltage_warning", False),
    ("low_voltage_warning", "low_voltage_disconnect", False),
)


# The names are from the app's code (docs/app-commands.md); no bit has been seen set.
_FAULTS = tuple((1 << bit, name) for bit, name in (
    (1, "starter battery low voltage"), (2, "starter battery over-current"),
    (5, "over-current"), (8, "over-voltage"), (9, "starter battery reversed"),
    (10, "BMS over-voltage"), (11, "low temperature")))
_FAULTS_2 = tuple((1 << bit, name) for bit, name in (
    (0, "battery over-discharge"), (1, "battery over-voltage"),
    (2, "battery under-voltage warning"), (3, "battery reversed"),
    (6, "battery over-temperature"), (7, "solar overload"), (8, "fan alarm"),
    (9, "solar over-voltage"), (10, "load over-current"), (11, "load short circuit"),
    (12, "solar reversed")))


def _column(key: str, title: str, unit: str, group: str, **kw: Any) -> Field:
    return Field(key, title, unit, group, ("column", key), **kw)


def _product(key: str, title: str, group: str, a: str, b: str, **kw: bool) -> Field:
    return Field(key, title, "W", group, ("product", a, b), **kw)


# Live registers without a column of their own, as docs/protocols.md names them:
# index -> (key, title, unit, group). _REGISTER_SCALES has those whose stored number is
# not in the unit; _RAW_REGISTERS those that only repeat or make up another field. The
# registers in neither are not explained, and raw too.
_REGISTERS: dict[int, tuple[str, str, str, str]] = {
    8: ("solar_power_reported", "Solar power as reported", "W", "Solar"),
    10: ("min_battery_voltage_today", "Minimum battery voltage today", "V", "Today"),
    11: ("max_battery_voltage_today", "Maximum battery voltage today", "V", "Today"),
    12: ("max_charge_current_today", "Highest charge current today", "A", "Today"),
    14: ("max_power_today", "Highest power today", "W", "Today"),
    18: ("energy_today", "Energy today", "Wh", "Today"),
    20: ("working_days", "Working days", "days", "Totals"),
    27: ("total_energy_high", "Total energy, high word", "", "Totals"),
    28: ("total_energy_low", "Total energy, low word", "Wh", "Totals"),
    33: ("fault_bits_2", "Faults, second word", "", "Status"),
    35: ("charge_power_reported", "Charge power as reported", "W", "Charge"),
}
_RAW_REGISTERS = frozenset({8, 27, 28, 35})
_REGISTER_SCALES = {10: 0.1, 11: 0.1, 12: 0.01}
# decoded into columns (32 is fault_bits)
_COLUMN_REGISTERS = frozenset({0, 1, 2, 3, 4, 6, 7, 31, 32})


def _register(index: int) -> Field:
    key, title, unit, group = _REGISTERS.get(
        index, (f"register_{index}", f"Live register {index}", "", "Registers"))
    return Field(key, title, unit, group, ("json", "registers", f"$[{index}]"),
                 # 33 has flags; 36 reads 3 while charging and 0 otherwise
                 stepped=index in (33, 36), bits=_FAULTS_2 if index == 33 else (),
                 raw=index not in _REGISTERS or index in _RAW_REGISTERS,
                 scale=_REGISTER_SCALES.get(index, 1.0))


# 0, 2 and 4 have been seen; the rest are from the app's code (docs/app-commands.md)
_CHARGING_STATES = (
    (0, "Not charging"), (2, "MPPT"), (3, "Equalization"), (4, "Boost"), (5, "Float"),
    (6, "Output limited"), (8, "Alternator only"), (9, "Reverse charging"), (10, "Hybrid"))

_FIELDS = (
    _column("battery_voltage", "Battery voltage", "V", "Charge"),
    _column("charge_current", "Charge current", "A", "Charge", overview=True),
    _product("output_power", "Charge power", "Charge", "battery_voltage", "charge_current"),
    _column("charging_state", "Charging state", "", "Charge", stepped=True, overview=True,
            states=_CHARGING_STATES),
    _column("pv_voltage", "Solar voltage", "V", "Solar"),
    _column("pv_current", "Solar current", "A", "Solar"),
    _product("pv_power", "Solar power", "Solar", "pv_voltage", "pv_current", overview=True),
    _column("alternator_voltage", "Alternator voltage", "V", "Alternator"),
    _column("alternator_current", "Alternator current", "A", "Alternator"),
    _product("alternator_power", "Alternator power", "Alternator", "alternator_voltage",
             "alternator_current", overview=True),
    _column("controller_temp_c", "Controller temperature", "C", "Temperatures"),
    _column("battery_temp_c", "Battery temperature", "C", "Temperatures"),
    _column("fault_bits", "Faults", "", "Status", stepped=True, bits=_FAULTS),
    Field("total_energy", "Total energy", "Wh", "Totals",
          ("words", "total_energy_high", "total_energy_low")),
    *(_register(i) for i in range(_LIVE_COUNT) if i not in _COLUMN_REGISTERS),
)


@dataclass(frozen=True, kw_only=True)
class RenogyConfig(DeviceConfig):
    device_id: int = 96  # Modbus device id (0x60)
    hold_open: bool = False  # keep one connection open instead of one per poll

    def validate(self) -> None:
        check_ble_address(self.address)
        if not 1 <= self.device_id <= 255:
            raise ValueError(f"device_id: must be from 1 to 255, got {self.device_id}")

    @property
    def unit(self) -> int:
        return self.device_id

    @property
    def keeps_connection(self) -> bool:
        return self.hold_open


def modbus_crc(data: bytes) -> bytes:
    """CRC-16/MODBUS, two bytes, low byte first."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


def build_read(device_id: int, register: int, count: int) -> bytes:
    body = struct.pack(">BBHH", device_id, _FUNC_READ, register, count)
    return body + modbus_crc(body)


def build_write(device_id: int, register: int, value: int) -> bytes:
    body = struct.pack(">BBHH", device_id, _FUNC_WRITE, register, value)
    return body + modbus_crc(body)


def _check_write_reply(reply: bytes, frame: bytes) -> None:
    """Raise unless the reply to a write is its echo. The reply is not quoted in
    the message: a stray one could carry the serial number."""
    if reply == frame:
        return
    refusal = bytes([frame[0], _FUNC_WRITE | 0x80])
    if (len(reply) == _EXCEPTION_FRAME_LEN and reply[:2] == refusal
            and modbus_crc(reply[:-2]) == reply[-2:]):
        raise WriteRejected(f"charger refused the write: Modbus exception code 0x{reply[2]:02x}")
    raise DriverError(f"write not acknowledged: {len(reply)} bytes that are not the echo")


def parse_read_reply(frame: bytes, device_id: int, count: int) -> list[int]:
    """Validate a function-03 reply and return its register values."""
    if len(frame) < _EXCEPTION_FRAME_LEN:
        raise DriverError(f"short reply: {len(frame)} bytes")
    if modbus_crc(frame[:-2]) != frame[-2:]:
        raise DriverError("reply CRC mismatch")
    if frame[0] != device_id:
        raise DriverError(f"reply from device 0x{frame[0]:02x}, expected 0x{device_id:02x}")
    if frame[1] & 0x80:
        raise DriverError(
            f"Modbus exception reply: function 0x{frame[1]:02x} code 0x{frame[2]:02x}"
        )
    if frame[1] != _FUNC_READ:
        raise DriverError(f"unexpected function byte 0x{frame[1]:02x}")
    if frame[2] != 2 * count:
        raise DriverError(f"byte count {frame[2]}, expected {2 * count}")
    if len(frame) != 3 + 2 * count + 2:
        raise DriverError(f"reply length {len(frame)}, expected {3 + 2 * count + 2}")
    return list(struct.unpack(f">{count}H", frame[3:-2]))


def _signed_temp(byte: int) -> int | None:
    """Bit 7 = sign, low 7 bits = magnitude; None outside the plausible range."""
    value = -(byte & 0x7F) if byte & 0x80 else byte
    return value if _TEMP_MIN_C <= value <= _TEMP_MAX_C else None


def to_charger_reading(regs: list[int], model: str, ts: float) -> ChargerReading:
    if len(regs) < _LIVE_MIN:
        raise DriverError(f"live block has {len(regs)} registers, expected {_LIVE_MIN}")
    return ChargerReading(
        ts=ts,
        battery_voltage=round(regs[0] / 10, 1),
        # unverified until an input is connected
        charge_current=round(regs[1] / 100, 2),
        controller_temp_c=_signed_temp(regs[2] >> 8),
        battery_temp_c=_signed_temp(regs[2] & 0xFF),
        # unverified until an input is connected
        alternator_voltage=round(regs[3] / 10, 1),
        # unverified until an input is connected
        alternator_current=round(regs[4] / 100, 2),
        # unverified until an input is connected
        pv_voltage=round(regs[6] / 10, 1),
        # unverified until an input is connected
        pv_current=round(regs[7] / 100, 2),
        # unverified until an input is connected
        charging_state=regs[31] & 0xFF,
        # unverified until an input is connected
        fault_bits=regs[32],
        model=model,
        registers=tuple(regs),
    )


class _Rx:
    """Notification collector shared by all requests on one connection."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.expected = 0
        self.done = asyncio.Event()

    def on_notify(self, _sender: Any, data: bytearray) -> None:
        self.buf.extend(data)
        is_exception = len(self.buf) >= 2 and self.buf[1] & 0x80
        if len(self.buf) >= self.expected or (
            is_exception and len(self.buf) >= _EXCEPTION_FRAME_LEN
        ):
            self.done.set()


class RenogyCharger(ChargerDriver):
    config_type = RenogyConfig
    watched_settings = _WATCHED_BLOCKS
    settings = tuple(item.setting for item in _WRITABLE.values())
    private_settings = frozenset({0x001F})  # the serial number block
    fields = _FIELDS

    @classmethod
    def from_config(cls, cfg: RenogyConfig, find: Find) -> RenogyCharger:
        return cls(cfg.address, device_id=cfg.device_id, find=find, hold_open=cfg.hold_open)

    def __init__(
        self,
        address: str,
        device_id: int = 0x60,
        clock: Callable[[], float] = time.time,
        *,
        client_factory: Callable[[Any], Any] = lambda target: BleakClient(
            target, timeout=CONNECT_TIMEOUT_S
        ),
        timeout: float = 5.0,
        find: Callable[[str], Awaitable[Any]] | None = None,
        hold_open: bool = False,
    ):
        # find: how to look the device up before connecting (SharedScanner.find);
        # without it the client runs a scan of its own
        self._find = find
        self._address = address
        self._device_id = device_id
        self._clock = clock
        self._client_factory = client_factory
        self._timeout = timeout
        self._model: str | None = None  # read once: the model does not change
        # hold_open: keep one connection across reads, so BlueZ's service
        # discovery runs once per connection instead of on every poll (the BT-2
        # has hung inside it); any failure drops the link and the next read
        # connects afresh
        self._hold_open = hold_open
        self._link: tuple[Any, _Rx] | None = None

    async def _exchange(self, client: Any, rx: _Rx, frame: bytes, expected: int) -> bytes:
        """Send one frame and collect the reply."""
        rx.expected = expected
        rx.buf.clear()  # nothing left from an earlier exchange may answer this one
        rx.done.clear()
        await client.write_gatt_char(WRITE_CHAR, frame, response=False)
        try:
            await asyncio.wait_for(rx.done.wait(), self._timeout)
        except TimeoutError:
            raise DriverError(
                f"timed out waiting for reply ({len(rx.buf)} of {expected} bytes)"
            ) from None
        return bytes(rx.buf)

    async def _request(self, client: Any, rx: _Rx, register: int, count: int) -> list[int]:
        reply = await self._exchange(
            client, rx, build_read(self._device_id, register, count), 3 + 2 * count + 2
        )
        return parse_read_reply(reply, self._device_id, count)

    async def _open(self) -> tuple[Any, _Rx]:
        try:
            target = await self._find(self._address) if self._find else self._address
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"charger scan failed: {exc!r}") from exc
        client = self._client_factory(target)
        rx = _Rx()
        self._link = (client, rx)  # set before connecting, so a failure closes it
        started = time.monotonic()
        await client.connect()
        log.debug("%s: connected in %.1f s", self.name, time.monotonic() - started)
        await client.start_notify(NOTIFY_CHAR, rx.on_notify)
        if self._hold_open:
            log.info("charger connected; holding the connection open")
        return client, rx

    async def close(self) -> None:
        link, self._link = self._link, None
        if link is None:
            return
        client = link[0]
        try:
            try:
                await client.stop_notify(NOTIFY_CHAR)
            except Exception:
                log.debug("stop_notify failed", exc_info=True)
        finally:  # also when cancelled meanwhile: only this closes the D-Bus connection
            try:
                await client.disconnect()
            except Exception:
                log.debug("disconnect failed", exc_info=True)

    async def _session(self, work: Callable[[Any, _Rx], Awaitable[T]]) -> T:
        """Run work on a connection with notifications on. The connection is
        stopped and closed afterwards, unless hold_open is set and work succeeded."""
        keep = False
        try:
            link = self._link
            if link is not None and not link[0].is_connected:
                await self.close()  # the link was lost between reads
                link = None
            client, rx = link if link is not None else await self._open()
            result = await work(client, rx)
            keep = self._hold_open
            return result
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"charger I/O failed: {exc!r}") from exc
        finally:
            if not keep:
                await self.close()

    async def read(self) -> ChargerReading:
        async def work(client: Any, rx: _Rx) -> ChargerReading:
            if self._model is None:
                model_regs = await self._request(client, rx, _MODEL_REG, _MODEL_COUNT)
                model = b"".join(r.to_bytes(2, "big") for r in model_regs)
                self._model = model.decode("ascii", errors="replace").strip(" \x00")
            live = await self._request(client, rx, _LIVE_REG, _LIVE_COUNT)
            return to_charger_reading(live, self._model, self._clock())

        return await self._session(work)

    async def read_settings(self) -> dict[int, bytes]:
        """Register contents (big-endian) per start register in
        CHARGER_SETTINGS_BLOCKS, over one connection."""
        async def work(client: Any, rx: _Rx) -> dict[int, bytes]:
            out: dict[int, bytes] = {}
            # a late reply from a timed-out block can spoil the next block's reply;
            # validation rejects it, so that block is skipped for the day and
            # nothing wrong is stored
            for register, count in CHARGER_SETTINGS_BLOCKS:
                try:
                    regs = await self._request(client, rx, register, count)
                    out[register] = struct.pack(f">{count}H", *regs)
                except DriverError as exc:
                    log.warning("charger settings block %#06x not read: %s", register, exc)
            if not out:
                raise DriverError("no charger settings block answered")
            return out

        return await self._session(work)

    def comparable_setting(self, address: int, raw: bytes) -> bytes:
        if address != _CLOCK_BLOCK:
            return raw
        clock = raw[_CLOCK_BYTES]
        return raw[:_CLOCK_BYTES.start] + bytes(len(clock)) + raw[_CLOCK_BYTES.stop:]

    def describe_settings(self, settings: Mapping[int, bytes]) -> Rows:
        return decode_charger_settings({
            start: list(struct.unpack(f">{len(raw) // 2}H", raw[:len(raw) // 2 * 2]))
            for start, raw in settings.items()
        })

    def describe_live(self, reading: ChargerReading) -> Rows:
        return decode_charger_live(reading.registers)

    def setting_values(
        self, raw: Mapping[int, bytes], reading: ChargerReading | None = None
    ) -> dict[str, Value]:
        registers: dict[int, int] = {}
        for start in (0xE001, 0xE034):
            block = raw.get(start, b"")
            for i in range(len(block) // 2):
                registers[start + i] = int.from_bytes(block[2 * i:2 * i + 2], "big")
        values: dict[str, Value] = {}
        for key, item in _WRITABLE.items():
            word = registers.get(item.register)
            if word is None:
                continue
            if item.setting.kind == "choice":
                if word in _BATTERY_TYPES:
                    values[key] = _BATTERY_TYPES[word]
            elif item.setting.kind == "switch":
                if word in (0, 1):
                    values[key] = bool(word)
            else:
                values[key] = word / item.scale if item.scale > 1 else word
        return values

    def not_applicable(self, key: str, current: Mapping[str, Value]) -> str:
        item = _WRITABLE.get(key)
        battery_type = current.get("battery_type")
        if item is None or not item.types or battery_type in item.types:
            return ""
        return (f"can only be set with battery type {' or '.join(item.types)}; "
                f"it is {battery_type or 'unknown'}")

    def check_setting(self, key: str, value: Value, current: Mapping[str, Value]) -> None:
        reason = self.not_applicable(key, current)
        if reason:
            raise ValueError(f"{key}: {reason}")
        item = _WRITABLE.get(key)
        if item is None or not item.types or current.get("battery_type") != "user":
            return
        for higher, lower, may_equal in _ORDER:
            if key not in (higher, lower):
                continue
            other = lower if key == higher else higher
            present = current.get(other)
            if present is None:
                raise ValueError(f"{key}: cannot be checked, {other} is unknown")
            high, low = (value, present) if key == higher else (present, value)
            if high > low or (may_equal and high == low):
                continue
            side = "above" if key == higher else "below"
            relation = f"at or {side}" if may_equal else side
            shown = _WRITABLE[other].setting.show(present)
            raise ValueError(f"{key}: must be {relation} {other}, which is {shown}")

    async def write_setting(self, key: str, value: Value) -> None:
        item = _WRITABLE.get(key)
        if item is None:
            raise DriverError(f"the charger has no writable setting {key!r}")
        try:
            value = item.setting.parse(value)  # never send a value outside the range
        except ValueError as exc:
            raise DriverError(str(exc)) from exc
        if item.setting.kind == "choice":
            word = next(code for code, name in _BATTERY_TYPES.items() if name == value)
        else:
            word = round(value * item.scale)
        frame = build_write(self._device_id, item.register, word)

        async def work(client: Any, rx: _Rx) -> None:
            _check_write_reply(await self._exchange(client, rx, frame, _WRITE_FRAME_LEN), frame)

        await self._session(work)


# --- raw settings and live registers in words, for `snapshot --full` ----------
# Known items get a name and a unit; everything else is shown as raw hex.
# Nothing here raises on odd input.

# register offset from 0xE001 -> (label, kind); kinds: a = x0.01 A, v = x0.1 V,
# ah, s, min, days
_E001 = {
    0xE001: ("max charging current", "a"),
    0xE002: ("battery capacity", "ah"),
    0xE005: ("over voltage protection", "v"),
    0xE006: ("charge limit voltage", "v"),
    0xE007: ("equalization voltage", "v"),
    0xE008: ("boost voltage", "v"),
    0xE009: ("float voltage", "v"),
    0xE00A: ("boost return voltage", "v"),
    0xE00B: ("low voltage recover", "v"),
    0xE00C: ("low voltage warning", "v"),
    0xE00D: ("low voltage disconnect", "v"),
    0xE00E: ("discharge limit voltage", "v"),
    0xE010: ("over-discharge delay", "s"),
    0xE011: ("equalization duration", "min"),
    0xE012: ("boost duration", "min"),
    0xE013: ("equalization interval", "days"),
    0xE038: ("low solar current shutdown", "a"),
}
_CLOCK = 0xE022


def _fmt(value: int, kind: str) -> str:
    if kind == "a":
        return f"{value / 100:.2f} A"
    if kind == "v":
        return f"{value / 10:.1f} V"
    if kind == "ah":
        return f"{value} Ah"
    return f"{value} {kind}"


def _ascii(regs: list[int]) -> str:
    out = bytearray()
    for r in regs:
        out += bytes([(r >> 8) & 0xFF, r & 0xFF])
    return out.replace(b"\x00", b" ").decode("ascii", "replace").strip()


def _reg_row(reg: int, value: int) -> tuple[str, str]:
    return (f"register 0x{reg:04X}", f"0x{value & 0xFFFF:04X}")


def _decode_e001(start: int, regs: list[int]) -> Rows:
    rows: Rows = []
    skip: set[int] = set()
    clock = regs[_CLOCK - start:_CLOCK - start + 6] if start <= _CLOCK else []
    if len(clock) == 6 and clock[0] and all(isinstance(x, int) for x in clock):
        y, mo, d, h, mi, s = clock
        rows.append(("clock", f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"))
        skip = set(range(_CLOCK, _CLOCK + 6))
    for i, v in enumerate(regs):
        reg = start + i
        if reg in skip:
            continue
        if reg in _E001:
            label, kind = _E001[reg]
            rows.append((label, _fmt(v, kind)))
        elif reg == 0xE003:
            rows.append(("system voltage (assumed)", f"{v >> 8} V / {v & 0xFF} V"))
        elif reg == 0xE004:
            rows.append(("battery type", _BATTERY_TYPES.get(v, str(v))))
        elif reg == 0xE01B:
            rows.append(("lithium activation", {0: "off", 1: "on"}.get(v, str(v))))
        else:
            rows.append(_reg_row(reg, v))
    return rows


def decode_charger_settings(settings: dict[int, list[int]]) -> Rows:
    rows: Rows = []
    for start, regs in settings.items():
        try:
            if start == 0x000C:
                rows.append(("model", _ascii(regs)))
            elif start == 0x0014 and len(regs) >= 2:
                v = regs[1]
                rows.append(("software version", f"{regs[0]}.{v >> 8}.{v & 0xFF}"))
                rows.extend(_reg_row(start + i, r) for i, r in enumerate(regs[2:], 2))
            elif start == 0x001F:
                rows.append(("serial number", _ascii(regs)))
            elif start == 0xE001 or start == 0xE034:
                rows.extend(_decode_e001(start, regs))
            else:
                rows.extend(_reg_row(start + i, r) for i, r in enumerate(regs))
        except Exception:  # unknown never raises
            rows.extend(_reg_row(start + i, r) for i, r in enumerate(regs))
    return rows


def decode_charger_live(registers: tuple[int, ...]) -> Rows:
    named = {
        10: ("min battery voltage today", "v"),
        11: ("max battery voltage today", "v"),
    }
    rows: Rows = []
    for i, v in enumerate(registers):
        if i in named:
            rows.append((named[i][0], _fmt(v, "v")))
        elif i == 20:
            rows.append(("working days", str(v)))
        else:
            rows.append((f"live register {i}", f"0x{v & 0xFFFF:04X}"))
    return rows
