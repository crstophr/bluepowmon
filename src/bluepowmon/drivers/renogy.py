"""Renogy DC-DC charger driver: a minimal Modbus-RTU-over-BLE client.

Only function 03 (read holding registers) is ever sent.  Every reply is fully
validated (device id, function, byte count, length, CRC) before any value is
decoded, so a corrupt reply never yields plausible-looking wrong numbers.
"""
from __future__ import annotations

import asyncio
import logging
import struct
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

from bleak import BleakClient

from bluepowmon.drivers import DriverError
from bluepowmon.readings import ChargerReading

__all__ = [
    "CHARGER_SETTINGS_BLOCKS",
    "ChargerDriver",
    "DriverError",
    "RenogyCharger",
    "build_read",
    "modbus_crc",
    "parse_read_reply",
    "to_charger_reading",
]

log = logging.getLogger(__name__)

T = TypeVar("T")

WRITE_CHAR = "0000ffd1-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR = "0000fff1-0000-1000-8000-00805f9b34fb"

_FUNC_READ = 0x03
_MODEL_REG, _MODEL_COUNT = 0x000C, 8
_LIVE_REG, _LIVE_COUNT = 0x0101, 37
_LIVE_MIN = 34  # the registers the decoded fields come from
_EXCEPTION_FRAME_LEN = 5
_TEMP_MIN_C, _TEMP_MAX_C = -40, 100  # outside this a charger temperature is nonsense
# (start register, count) read for the daily settings snapshot, all seen read
# by the phone app; 0xE003 x 27 lies inside 0xE001 x 47
CHARGER_SETTINGS_BLOCKS = ((0x000C, 8), (0x0014, 2), (0x001F, 9), (0xE001, 47), (0xE034, 5))


class ChargerDriver(Protocol):
    async def read(self) -> ChargerReading:
        """Raises DriverError."""
        ...

    async def read_settings(self) -> dict[int, list[int]]:
        """Registers per start register in CHARGER_SETTINGS_BLOCKS, over one
        connection. A block with no valid reply is left out; raises DriverError
        only if none answers."""
        ...

    async def close(self) -> None:
        """End a connection the driver is holding open, if any. Never raises."""
        ...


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
    def __init__(
        self,
        address: str,
        device_id: int = 0x60,
        clock: Callable[[], float] = time.time,
        *,
        client_factory: Callable[[Any], Any] = BleakClient,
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

    async def _request(self, client: Any, rx: _Rx, register: int, count: int) -> list[int]:
        expected = 3 + 2 * count + 2
        rx.expected = expected
        rx.buf.clear()
        rx.done.clear()
        await client.write_gatt_char(
            WRITE_CHAR, build_read(self._device_id, register, count), response=False
        )
        try:
            await asyncio.wait_for(rx.done.wait(), self._timeout)
        except TimeoutError:
            raise DriverError(
                f"timed out waiting for reply ({len(rx.buf)} of {expected} bytes)"
            ) from None
        return parse_read_reply(bytes(rx.buf), self._device_id, count)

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
        await client.connect()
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
            await client.stop_notify(NOTIFY_CHAR)
        except Exception:
            log.debug("stop_notify failed", exc_info=True)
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

    async def read_settings(self) -> dict[int, list[int]]:
        async def work(client: Any, rx: _Rx) -> dict[int, list[int]]:
            out: dict[int, list[int]] = {}
            # a late reply from a timed-out block can spoil the next block's reply;
            # validation rejects it, so that block is skipped for the day and
            # nothing wrong is stored
            for register, count in CHARGER_SETTINGS_BLOCKS:
                try:
                    out[register] = await self._request(client, rx, register, count)
                except DriverError as exc:
                    log.warning("charger settings block %#06x not read: %s", register, exc)
            if not out:
                raise DriverError("no charger settings block answered")
            return out

        return await self._session(work)
