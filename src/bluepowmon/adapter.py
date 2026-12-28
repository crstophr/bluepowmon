"""The Bluetooth adapter itself, apart from the devices reached through it.

bleak connects and disconnects only what it has opened itself. When the service is killed,
BlueZ can keep a device connected; that device then does not advertise, so it is never found
again. Here such a connection is ended, over D-Bus. Not tried on hardware yet.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable, Collection
from typing import Any, Protocol

from bluepowmon.drivers import normal_address

log = logging.getLogger(__name__)

# For everything that is done over one connection to the bus. With the 20 s of the scan before
# it this is less than monitor.DRIVER_TIMEOUT_S, so it makes no poll longer than allowed for.
LIMIT_S = 15.0
POWER_OFF_S = 3.0
POWER_ON_S = 2.0  # until the adapter can be used again

_ADAPTER = "org.bluez.Adapter1"
_DEVICE = "org.bluez.Device1"


class Adapter(Protocol):
    """Neither call raises; what goes wrong is logged."""

    async def release(self, addresses: Collection[str]) -> list[str]:
        """Disconnect those of the devices that are connected; returns these. Only for
        addresses with which no session of this program is open."""

    async def cycle_power(self) -> None:
        """Switch Bluetooth off and on again. Ends all connections."""


class NoAdapter:
    """Where there is no BlueZ, and for tests and the demonstration."""

    async def release(self, addresses: Collection[str]) -> list[str]:
        return []

    async def cycle_power(self) -> None:
        return None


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
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._open_bus = open_bus or _SystemBus.open
        self._sleep = sleep

    async def _with_bus(self, what: str, work: Callable[[Any], Awaitable[None]]) -> None:
        """A connection of its own for each piece of work: they are rare, and one that is
        kept could be dead when it is needed."""
        try:
            async with asyncio.timeout(LIMIT_S):
                bus = await self._open_bus()
                try:
                    await work(bus)
                finally:
                    bus.close()
        except Exception as exc:
            log.warning("Bluetooth adapter: %s failed: %r", what, exc)

    async def release(self, addresses: Collection[str]) -> list[str]:
        wanted = {normal_address(a) for a in addresses}
        released: list[str] = []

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
                else:
                    released.append(address)

        if wanted:
            await self._with_bus("ending connections left over", work)
        if released:
            log.info("connections left over that were ended: %d", len(released))
        return released

    async def cycle_power(self) -> None:
        try:
            await self._power(False)
            await self._sleep(POWER_OFF_S)
        finally:  # whatever happened, also when cancelled
            await self._power(True)
        await self._sleep(POWER_ON_S)

    async def _power(self, on: bool) -> None:
        async def work(bus: Any) -> None:
            for path, interfaces in (await bus.managed()).items():
                if _ADAPTER not in interfaces:
                    continue
                try:
                    await bus.power(path, on)
                except Exception as exc:
                    log.warning("Bluetooth not switched %s: %r", "on" if on else "off", exc)

        await self._with_bus(f"switching it {'on' if on else 'off'}", work)


def system_adapter() -> Adapter:
    return BluezAdapter() if sys.platform == "linux" else NoAdapter()
