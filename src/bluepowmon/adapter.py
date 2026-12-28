"""The Bluetooth adapter itself, apart from the devices reached through it.

bleak connects and disconnects only what it has opened itself. When the service is killed,
BlueZ can keep a device connected; that device then does not advertise, so it is never found
again. Here such a connection is ended, over D-Bus. Not tried on hardware yet.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Collection
from typing import Any, Protocol

from bluepowmon.drivers import normal_address

log = logging.getLogger(__name__)

# For everything that is done over one connection to the bus. With the 20 s of the scan before
# it this is less than monitor.DRIVER_TIMEOUT_S, so it makes no poll longer than allowed for.
LIMIT_S = 15.0
POWER_OFF_S = 3.0
POWER_ON_S = 2.0  # until the adapter can be used again
TELL_S = 3600.0  # between two log lines that Bluetooth cannot be switched on
POWER_ON_TRIES = 3  # it must not stay off because of us

_ADAPTER = "org.bluez.Adapter1"
_DEVICE = "org.bluez.Device1"


class Adapter(Protocol):
    """Neither call raises; what goes wrong is logged."""

    @property
    def release_failed(self) -> bool:
        """The last try to release one of the devices failed."""

    async def release(self, addresses: Collection[str]) -> list[str]:
        """Disconnect those of the devices that are connected; returns these. Only for
        addresses with which no session of this program is open."""

    async def cycle_power(self) -> bool:
        """Switch Bluetooth off and on again. Ends all connections. Whether it worked."""

    async def switch_on(self) -> bool:
        """Switch on what is off. False if that did not work or there is no adapter."""


class NoAdapter:
    """Where there is no BlueZ, and for tests and the demonstration."""

    release_failed = False

    async def release(self, addresses: Collection[str]) -> list[str]:
        return []

    async def cycle_power(self) -> bool:
        return False

    async def switch_on(self) -> bool:
        return False


class _SystemBus:
    """The few calls to BlueZ that are needed here."""

    def __init__(self, bus: Any) -> None:
        self._bus = bus

    @classmethod
    async def open(cls) -> _SystemBus:
        # only on Linux; bleak depends on it there
        from dbus_fast import BusType
        from dbus_fast.aio import MessageBus

        bus = MessageBus(bus_type=BusType.SYSTEM)
        try:
            await bus.connect()
        except BaseException:
            bus.disconnect()  # else its file handles stay open
            raise
        return cls(bus)

    def close(self) -> None:
        self._bus.disconnect()

    async def _call(self, path: str, interface: str, member: str,
                    signature: str = "", body: tuple[Any, ...] = ()) -> list[Any]:
        from dbus_fast import Message, MessageType, unpack_variants

        reply = await self._bus.call(Message(
            destination="org.bluez", path=path, interface=interface, member=member,
            signature=signature, body=list(body)))
        if reply.message_type is MessageType.ERROR:
            raise RuntimeError(f"{reply.error_name}: {reply.body}")
        return unpack_variants(reply.body)

    async def managed(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Properties by object path and interface."""
        return (await self._call(
            "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"))[0]

    async def disconnect(self, path: str) -> None:
        await self._call(path, _DEVICE, "Disconnect")

    async def power(self, path: str, on: bool) -> None:
        from dbus_fast import Variant

        await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv",
                         (_ADAPTER, "Powered", Variant("b", on)))


class BluezAdapter:
    def __init__(self, open_bus: Callable[[], Awaitable[Any]] | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 mono: Callable[[], float] = time.monotonic) -> None:
        self._mono = mono
        self._told_at: float | None = None  # that switch_on fails; None: it did not
        self._open_bus = open_bus or _SystemBus.open
        self._sleep = sleep
        self._held: set[str] = set()  # addresses that could not be released

    @property
    def release_failed(self) -> bool:
        return bool(self._held)

    async def _with_bus(self, what: str, work: Callable[[Any], Awaitable[None]],
                        level: int = logging.WARNING) -> bool:
        """A connection of its own for each piece of work: they are rare, and one that is
        kept could be dead when it is needed. False if it failed."""
        try:
            async with asyncio.timeout(LIMIT_S):
                bus = await self._open_bus()
                try:
                    await work(bus)
                finally:
                    bus.close()
        except Exception as exc:
            log.log(level, "Bluetooth adapter: %s failed: %r", what, exc)
            return False
        return True

    async def release(self, addresses: Collection[str]) -> list[str]:
        wanted = {normal_address(a) for a in addresses}
        released: list[str] = []
        held: set[str] = set()

        async def work(bus: Any) -> None:
            for path, interfaces in (await bus.managed()).items():
                device = interfaces.get(_DEVICE, {})
                address = normal_address(device.get("Address", ""))
                if address not in wanted or not device.get("Connected"):
                    continue
                try:
                    await bus.disconnect(path)
                except Exception as exc:
                    log.warning("a connection left over could not be ended: %r", exc)
                    held.add(address)
                else:
                    released.append(address)

        if wanted:
            if not await self._with_bus("ending connections left over", work):
                held = wanted
            self._held = self._held - wanted | held
        if released:
            log.info("connections left over that were ended: %d", len(released))
        return released

    async def cycle_power(self) -> bool:
        on = False
        try:
            off = await self._power(False)
            await self._sleep(POWER_OFF_S)
        finally:  # whatever happened, also when cancelled
            for attempt in range(POWER_ON_TRIES):
                if attempt:
                    await self._sleep(POWER_OFF_S)
                if on := await self._power(True):
                    break
        await self._sleep(POWER_ON_S)
        return off and on

    async def switch_on(self) -> bool:
        now = self._mono()
        # it is tried every minute, which would fill the log
        tell = self._told_at is None or now - self._told_at >= TELL_S
        done = await self._power(True, only_if_off=True,
                                 level=logging.WARNING if tell else logging.DEBUG)
        if done:
            self._told_at = None
        elif tell:
            self._told_at = now
        return done

    async def _power(self, on: bool, only_if_off: bool = False,
                     level: int = logging.WARNING) -> bool:
        """Whether there is an adapter, and all took it."""
        results: list[bool] = []

        async def work(bus: Any) -> None:
            for path, interfaces in (await bus.managed()).items():
                if _ADAPTER not in interfaces:
                    continue
                if only_if_off and interfaces[_ADAPTER].get("Powered"):
                    results.append(True)
                    continue
                try:
                    await bus.power(path, on)
                except Exception as exc:
                    log.log(level, "Bluetooth not switched %s: %r", "on" if on else "off", exc)
                    results.append(False)
                else:
                    results.append(True)
            if not results:
                log.log(level, "there is no Bluetooth adapter to switch %s",
                        "on" if on else "off")

        reached = await self._with_bus(f"switching it {'on' if on else 'off'}", work, level)
        return reached and bool(results) and all(results)


def system_adapter() -> Adapter:
    return BluezAdapter() if sys.platform == "linux" else NoAdapter()
