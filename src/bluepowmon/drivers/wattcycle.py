"""WattCycle battery driver (wraps the wattcycle_ble library).

Each call opens a connection, does its work and disconnects: the battery
accepts one connection at a time.  The library's send_command does not check
replies and parse_frame only logs a CRC mismatch, so every reply is validated
here before anything is parsed.
"""
from __future__ import annotations

import dataclasses
import logging
import struct
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from wattcycle_ble import WattcycleClient
from wattcycle_ble.models import AnalogQuantity, WarningInfo
from wattcycle_ble.protocol import (
    DP_ANALOG_QUANTITY,
    DP_WARNING_INFO,
    FRAME_HEAD,
    FRAME_HEAD_ALT,
    FRAME_TAIL,
    FUNC_READ,
    MIN_FRAME_SIZE,
    build_read_frame,
    modbus_crc16,
    parse_analog_quantity,
    parse_warning_info,
    verify_crc,
)

from bluepowmon.drivers import BATTERY_SETTINGS_DPS, BatteryDriver, DriverError
from bluepowmon.readings import BatteryReading, ColdLimits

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
    "dp_read_frame",
    "parse_cold_limits",
    "to_reading",
]

log = logging.getLogger(__name__)


class WriteRejected(DriverError):
    """The battery answered a write with a well-formed frame that is not the ack."""

T = TypeVar("T")

# The only frames this service ever writes to the battery.
CHARGE_MOS_OFF = bytes.fromhex("1e 00 01 06 00 82 00 01 00 1e b2 0d")
CHARGE_MOS_ON = bytes.fromhex("1e 00 01 06 00 82 00 01 01 de 73 0d")
WRITE_ACK = bytes.fromhex("7e 00 01 06 00 82 00 00 5a ef 0d")

# Library current sign is unverified; confirmed against the real battery in Task 9.
CURRENT_SIGN = 1

_FRAME_HEAD = 0x1E
_COLD_LIMITS_DP = 1
_COLD_LIMITS_READ = bytes.fromhex("1e 00 01 03 00 01 00 00 9a d4 0d")
_CHARGE_MOS_BIT = 0x02
_DISCHARGE_MOS_BIT = 0x04
_TEMP_MIN_C, _TEMP_MAX_C = -40.0, 100.0
_ITEM_SIZE = 12  # six big-endian uint16 values per DP1 item
_CHARGE_LOW_TEMP_ITEM = 1
_TRIP_RANGE_C = (-30.0, 10.0)  # plausible charge low-temperature trip values
_MAX_RECOVER_GAP_C = 10.0  # recover is at most this far above trip


def dp_read_frame(dp: int) -> bytes:
    """Function 0x03 read of one data point: the layout of _COLD_LIMITS_READ
    (head 0x1E, version 0, address 1, DP and a zero length big-endian, the
    library's CRC big-endian, tail 0x0D)."""
    body = struct.pack(">BBBBHH", _FRAME_HEAD, 0x00, 0x01, FUNC_READ, dp, 0)
    return body + struct.pack(">H", modbus_crc16(body)) + bytes([FRAME_TAIL])


def _normalise_current(raw: float) -> float:
    """Library current -> amps, positive into the battery."""
    return raw * CURRENT_SIGN


def _plausible(temp_c: float) -> float | None:
    return temp_c if _TEMP_MIN_C <= temp_c <= _TEMP_MAX_C else None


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
    if not _TRIP_RANGE_C[0] <= trip_c <= _TRIP_RANGE_C[1]:
        raise DriverError(f"implausible charge low-temperature trip {trip_c:.1f} C")
    if not trip_c <= recover_c <= trip_c + _MAX_RECOVER_GAP_C:
        raise DriverError(
            f"implausible charge low-temperature recover {recover_c:.1f} C (trip {trip_c:.1f} C)"
        )
    return ColdLimits(trip_c=trip_c, recover_c=recover_c)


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


class WattcycleBattery(BatteryDriver):
    def __init__(
        self,
        address: str,
        clock: Callable[[], float] = time.time,
        *,
        client_factory: Callable[[Any], Any] = WattcycleClient,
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
            await client.connect()
            return await work(client)
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"battery I/O failed: {exc!r}") from exc
        finally:
            try:
                await client.disconnect()
            except Exception:
                log.debug("disconnect failed", exc_info=True)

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
            return to_reading(aq, wi, self._clock(), raw)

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
            reply = await client.send_command(frame)
            if reply == WRITE_ACK:
                return
            if _well_formed(reply):
                raise WriteRejected(f"Charge MOS write rejected: {reply.hex(' ')}")
            raise DriverError("Charge MOS write not acknowledged")

        await self._session(work)
