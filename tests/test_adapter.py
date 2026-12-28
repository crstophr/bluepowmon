"""The adapter itself: connections left over, and its power. A made-up bus stands in for
the system's; nothing here has been tried with BlueZ."""
import asyncio

import pytest

from bluepowmon import adapter
from bluepowmon.adapter import BluezAdapter, NoAdapter, system_adapter

ONE, TWO, THREE = (f"AA:BB:CC:DD:EE:0{n}" for n in (1, 2, 3))


def device(address, connected=True):
    return {"org.bluez.Device1": {"Address": address, "Connected": connected}}


def path(address):
    return "/org/bluez/hci0/dev_" + address.replace(":", "_")


class Bus:
    """BlueZ as far as the adapter uses it. fail: (path, what) that raise; hang: that never
    answer."""

    def __init__(self, *devices, adapters=("/org/bluez/hci0",), fail=(), hang=()):
        self.objects = {"/org/bluez": {"org.bluez.AgentManager1": {}},
                        **{a: {"org.bluez.Adapter1": {"Powered": True}} for a in adapters},
                        **{path(d["org.bluez.Device1"]["Address"]): d for d in devices}}
        self.fail, self.hang = set(fail), set(hang)
        self.done, self.opened, self.closed = [], 0, 0

    async def open(self):
        self.opened += 1
        return self

    def close(self):
        self.closed += 1

    async def _do(self, where, what):
        self.done.append((where, what))
        if (where, what) in self.hang:
            await asyncio.Event().wait()
        if (where, what) in self.fail:
            raise RuntimeError("org.bluez.Error.Failed")

    async def managed(self):
        if ("/", "managed") in self.fail | self.hang:
            await self._do("/", "managed")
        return self.objects

    async def disconnect(self, where):
        await self._do(where, "disconnect")

    async def power(self, where, on):
        await self._do(where, on)


def made(bus, slept=None):
    async def sleep(s):
        (bus.done if slept is None else slept).append(s)

    return BluezAdapter(open_bus=bus.open, sleep=sleep)


async def test_only_connected_devices_that_are_wanted_are_released():
    bus = Bus(device(ONE), device(TWO, connected=False), device(THREE))
    assert await made(bus).release([ONE.lower().replace(":", "-"), TWO]) == [ONE]
    assert bus.done == [(path(ONE), "disconnect")]
    assert bus.opened == bus.closed == 1


async def test_without_addresses_the_bus_is_not_opened():
    bus = Bus(device(ONE))
    assert await made(bus).release([]) == []
    assert bus.opened == 0


async def test_a_device_that_cannot_be_released_does_not_stop_the_next(caplog):
    bus = Bus(device(ONE), device(TWO), fail=[(path(ONE), "disconnect")])
    assert await made(bus).release([ONE, TWO]) == [TWO]
    assert bus.closed == 1 and "org.bluez.Error.Failed" in caplog.text


@pytest.mark.parametrize("how", ["fail", "hang"])
async def test_the_bus_is_closed_after_an_error_and_nothing_is_raised(how, monkeypatch, caplog):
    monkeypatch.setattr(adapter, "LIMIT_S", 0.01)
    bus = Bus(device(ONE), **{how: [("/", "managed")]})
    assert await made(bus).release([ONE]) == []
    assert bus.opened == bus.closed == 1 and caplog.text


async def test_a_bus_that_cannot_be_reached_raises_nothing(caplog):
    async def no_bus():
        raise FileNotFoundError("no system bus")

    assert await BluezAdapter(open_bus=no_bus).release([ONE]) == []
    assert "no system bus" in caplog.text


async def test_power_is_switched_off_and_on_for_every_adapter():
    bus = Bus(adapters=("/org/bluez/hci0", "/org/bluez/hci1"))
    assert await made(bus).cycle_power() is True
    assert bus.done == [
        ("/org/bluez/hci0", False), ("/org/bluez/hci1", False), 3.0,
        ("/org/bluez/hci0", True), ("/org/bluez/hci1", True), 2.0]
    assert bus.opened == bus.closed


@pytest.mark.parametrize("how", ["fail", "hang"])
async def test_power_comes_back_on_after_an_error(how, monkeypatch):
    monkeypatch.setattr(adapter, "LIMIT_S", 0.01)
    hci0, hci1 = "/org/bluez/hci0", "/org/bluez/hci1"
    bus = Bus(adapters=(hci0, hci1), **{how: [(hci0, False)]})
    await made(bus).cycle_power()
    assert (hci0, True) in bus.done and (hci1, True) in bus.done
    assert bus.opened == bus.closed


async def test_power_comes_back_on_when_cancelled():
    bus = Bus()

    async def sleep(_s):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await BluezAdapter(open_bus=bus.open, sleep=sleep).cycle_power()
    assert bus.done[-1] == ("/org/bluez/hci0", True)


@pytest.mark.parametrize(("platform", "kind"), [
    ("win32", NoAdapter), ("darwin", NoAdapter), ("linux", BluezAdapter)])
def test_the_adapter_of_the_system(monkeypatch, platform, kind):
    monkeypatch.setattr(adapter.sys, "platform", platform)
    assert type(system_adapter()) is kind


async def test_no_adapter_does_nothing():
    assert await NoAdapter().release([ONE]) == []
    assert await NoAdapter().cycle_power() is False


async def test_switching_on_is_tried_again_and_a_failure_is_told():
    hci0 = "/org/bluez/hci0"
    bus = Bus(fail=[(hci0, True)])
    assert await made(bus).cycle_power() is False
    assert bus.done == [(hci0, False), 3.0, (hci0, True), 3.0, (hci0, True), 3.0, (hci0, True),
                        2.0]


async def test_without_an_adapter_nothing_was_switched(caplog):
    assert await made(Bus(adapters=())).cycle_power() is False
    assert "there is no Bluetooth adapter" in caplog.text


async def test_a_release_that_failed_is_remembered_until_it_works():
    bus = Bus(device(ONE), device(TWO), fail=[(path(ONE), "disconnect")])
    a = made(bus)
    assert not a.release_failed
    await a.release([ONE])
    await a.release([TWO])
    assert a.release_failed
    bus.fail.clear()
    await a.release([ONE])
    assert not a.release_failed
    bus.fail.add(("/", "managed"))
    await a.release([TWO])
    assert a.release_failed
