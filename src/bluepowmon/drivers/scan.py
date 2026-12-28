"""One Bluetooth scan shared by all drivers.

BlueZ allows one scan at a time per program: a second one fails at once with
org.bluez.Error.InProgress, while connections to several devices at once are
fine (bench, 2026-12-23). Without sharing, waiting for a device that is away
would make every connection to the other one fail.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from bleak import BleakScanner

from bluepowmon.drivers import DeviceNotFound, ScanFailed, normal_address

log = logging.getLogger(__name__)

# A call takes at most this long to find the device and CONNECT_TIMEOUT_S to
# connect, which leaves 15 s for the exchange before the service's
# DRIVER_TIMEOUT_S. A weak battery signal needs more than bleak's 10 s scan.
FIND_TIMEOUT_S = 20.0
# After so many scans in a row that failed or heard no device at all, not even a foreign one,
# something may be wrong with the adapter. BlueZ before 5.88 can get into a state in which
# scans start but find nothing (bluez issue 807, see bleak's manager.py).
DEAF_SCANS = 3
CONNECT_TIMEOUT_S = 10.0  # for the drivers' BleakClient; bleak's default is 30 s


class SharedScanner:
    """Runs one scan for as long as anyone is waiting for a device."""

    def __init__(
        self,
        scanner_factory: Callable[[Callable[[Any, Any], None]], Any] = BleakScanner,
        timeout: float = FIND_TIMEOUT_S,
    ) -> None:
        self._factory = scanner_factory
        self._timeout = timeout
        self._waiting: dict[asyncio.Future, str] = {}
        self._scanner: Any = None
        self._switching = asyncio.Lock()  # held only while starting or stopping
        # told the address of whatever else is heard; no scan is started for this
        self.on_heard: Callable[[str], None] | None = None
        self._deaf = 0  # scans in a row that failed or heard nothing
        self._heard = False  # the present one has heard something
        self._failed = False  # the last one could not be started

    def _on_seen(self, device: Any, _advert: Any) -> None:
        self._heard, self._deaf = True, 0
        address = normal_address(device.address)
        for waiter, wanted in self._waiting.items():
            if wanted == address and not waiter.done():
                waiter.set_result(device)
        if self.on_heard is not None and address not in self._waiting.values():
            try:
                self.on_heard(address)
            except Exception:
                log.exception("a device was heard, but that could not be passed on")

    async def find(self, address: str) -> Any:
        """The device, as soon as it is heard. DeviceNotFound if it is not, ScanFailed if
        the scan cannot run."""
        waiter = asyncio.get_running_loop().create_future()
        self._waiting[waiter] = normal_address(address)
        try:
            async with asyncio.timeout(self._timeout):
                await self._start()
                return await waiter
        except TimeoutError:
            raise DeviceNotFound(f"device not found in {self._timeout:g} s") from None
        except Exception as exc:
            raise ScanFailed(f"scan failed: {exc!r}") from exc
        finally:
            del self._waiting[waiter]
            await self._stop_if_unused()

    def trouble(self) -> str | None:
        """What is wrong with the last scans; None if one of them heard anything."""
        if self._deaf < DEAF_SCANS:
            return None
        return "Bluetooth scans fail" if self._failed else "no Bluetooth device at all is heard"

    def _ended(self, failed: bool = False) -> None:
        self._failed = failed
        if not self._heard:
            self._deaf += 1

    async def _start(self) -> None:
        async with self._switching:
            if self._scanner is not None:
                return
            self._heard = False
            try:
                scanner = self._factory(self._on_seen)
                await scanner.start()
            except Exception:
                self._ended(failed=True)
                raise
            except asyncio.CancelledError:
                self._ended(failed=True)
                await self._stop(scanner)  # it may have got as far as scanning
                raise
            self._scanner = scanner

    async def _stop_if_unused(self) -> None:
        async with self._switching:
            if self._waiting or self._scanner is None:
                return
            scanner, self._scanner = self._scanner, None
            self._ended()
            await self._stop(scanner)

    async def _stop(self, scanner: Any) -> None:
        try:
            await scanner.stop()
        except Exception:
            log.debug("stopping the scan failed", exc_info=True)
