"""The adapter itself: connections left over, and its power. A made-up bus stands in for
the system's; nothing here has been tried with BlueZ."""
import asyncio
import types

import pytest

from bluepowmon import adapter
from bluepowmon.adapter import BluezAdapter, NoAdapter, system_adapter

ONE, TWO, THREE = (f"AA:BB:CC:DD:EE:0{n}" for n in (1, 2, 3))


REAL_OPEN = vars(adapter._SystemBus)["open"]  # conftest.py replaces it in every test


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


# --- what is sent over the bus --------------------------------------------------------------

class Dbus:
    """Stands in for the package dbus_fast. ``replies`` by member: a body, an exception, an
    error reply (name, text), or None for no answer at all."""

    def __init__(self, replies=(), connect=None):
        self.replies = {"GetManagedObjects": [{}], **dict(replies)}
        self.connect_error = connect
        self.sent, self.buses, self.closed = [], [], 0
        dbus = self

        class Variant:
            def __init__(self, signature, value):
                self.signature, self.value = signature, value

        class MessageBus:
            def __init__(self, **kw):
                dbus.buses.append(kw)

            async def connect(self):
                if dbus.connect_error is not None:
                    raise dbus.connect_error
                return self

            def disconnect(self):
                dbus.closed += 1

            async def call(self, message):
                body = [(v.signature, v.value) if isinstance(v, Variant) else v
                        for v in message.pop("body")]
                dbus.sent.append((*message.values(), body))
                reply = dbus.replies.get(message["member"], [])
                if reply is None:
                    await asyncio.Event().wait()
                if isinstance(reply, tuple):
                    return types.SimpleNamespace(
                        message_type="error", error_name=reply[0], body=[reply[1]])
                return types.SimpleNamespace(message_type="return", error_name=None, body=reply)

        def message(*, destination, path, interface, member, signature, body):
            return {"destination": destination, "path": path, "interface": interface,
                    "member": member, "signature": signature, "body": body}

        def unpack(value):
            if isinstance(value, Variant):
                return value.value
            if isinstance(value, dict):
                return {k: unpack(v) for k, v in value.items()}
            return [unpack(v) for v in value] if isinstance(value, list) else value

        self.Variant = Variant
        self.package = types.ModuleType("dbus_fast")
        self.package.BusType = types.SimpleNamespace(SYSTEM="system", SESSION="session")
        self.package.MessageType = types.SimpleNamespace(ERROR="error")
        self.package.Message, self.package.Variant = message, Variant
        self.package.unpack_variants = unpack
        self.aio = types.ModuleType("dbus_fast.aio")
        self.aio.MessageBus = MessageBus

    def objects(self, connected=True):
        v = self.Variant
        self.replies["GetManagedObjects"] = [{
            "/org/bluez/hci0": {"org.bluez.Adapter1": {"Powered": v("b", True)}},
            path(ONE): {"org.bluez.Device1": {
                "Address": v("s", ONE), "Connected": v("b", connected)}}}]


@pytest.fixture
def dbus(monkeypatch):
    made = Dbus()
    monkeypatch.setitem(adapter.sys.modules, "dbus_fast", made.package)
    monkeypatch.setitem(adapter.sys.modules, "dbus_fast.aio", made.aio)
    monkeypatch.setattr(adapter._SystemBus, "open", REAL_OPEN)
    made.objects()
    return made


async def no_wait(_s):
    pass


MANAGED = ("org.bluez", "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects", "", [])


def set_power(on):
    return ("org.bluez", "/org/bluez/hci0", "org.freedesktop.DBus.Properties", "Set", "ssv",
            ["org.bluez.Adapter1", "Powered", ("b", on)])


async def test_what_is_sent_to_release_a_device(dbus):
    assert await BluezAdapter().release([ONE]) == [ONE]
    assert dbus.sent == [
        MANAGED, ("org.bluez", path(ONE), "org.bluez.Device1", "Disconnect", "", [])]
    assert dbus.buses == [{"bus_type": "system"}] and dbus.closed == 1


async def test_a_value_of_false_is_read_as_such(dbus):
    dbus.objects(connected=False)
    assert await BluezAdapter().release([ONE]) == []
    assert dbus.sent == [MANAGED]


async def test_what_is_sent_to_switch_the_power(dbus):
    assert await BluezAdapter(sleep=no_wait).cycle_power() is True
    assert dbus.sent == [MANAGED, set_power(False), MANAGED, set_power(True)]
    assert dbus.buses == [{"bus_type": "system"}] * 2 and dbus.closed == 2


async def test_an_error_reply_is_a_failure(dbus, caplog):
    dbus.replies |= {"Disconnect": ("org.bluez.Error.NotConnected", "gone"),
                     "Set": ("org.bluez.Error.Busy", "")}
    a = BluezAdapter(sleep=no_wait)
    assert await a.release([ONE]) == [] and a.release_failed
    assert "org.bluez.Error.NotConnected: ['gone']" in caplog.text
    assert await a.cycle_power() is False
    assert dbus.sent.count(set_power(True)) == adapter.POWER_ON_TRIES
    assert len(dbus.buses) == dbus.closed


async def test_a_call_without_an_answer_ends_and_the_bus_is_closed(dbus, monkeypatch):
    monkeypatch.setattr(adapter, "LIMIT_S", 0.01)
    dbus.replies["Disconnect"] = None
    a = BluezAdapter()
    async with asyncio.timeout(5):
        assert await a.release([ONE]) == []
    assert a.release_failed and dbus.closed == 1


async def test_a_bus_that_did_not_connect_is_closed_too(dbus):
    dbus.connect_error = OSError("refused")
    assert await BluezAdapter().release([ONE]) == []
    assert dbus.sent == [] and dbus.closed == 1


def switched(on):
    return {"org.bluez.Adapter1": {"Powered": on}}


async def test_only_what_is_off_is_switched_on():
    hci0, hci1 = "/org/bluez/hci0", "/org/bluez/hci1"
    bus = Bus(adapters=(hci0, hci1))
    assert await made(bus).switch_on() is True and bus.done == []
    bus.objects[hci1] = switched(False)
    assert await made(bus).switch_on() is True and bus.done == [(hci1, True)]
    bus.fail.add((hci1, True))
    assert await made(bus).switch_on() is False


@pytest.mark.parametrize("bus", [Bus(adapters=()), Bus(fail=[("/", "managed")])])
async def test_an_adapter_that_is_not_there_is_not_on(bus):
    assert await made(bus).switch_on() is False


async def test_what_is_sent_to_switch_on_an_adapter_that_is_off(dbus):
    dbus.replies["GetManagedObjects"][0]["/org/bluez/hci0"]["org.bluez.Adapter1"][
        "Powered"] = dbus.Variant("b", False)
    assert await BluezAdapter().switch_on() is True
    assert dbus.sent == [MANAGED, set_power(True)]


async def test_no_adapter_is_never_on():
    assert await NoAdapter().switch_on() is False


@pytest.mark.parametrize("bus", [Bus(adapters=()), Bus(fail=[("/", "managed")])])
async def test_an_adapter_that_stays_away_is_told_once_an_hour(bus, caplog):
    now, told = [1000.0], []
    a = BluezAdapter(bus.open, mono=lambda: now[0])
    for minute in range(121):
        caplog.clear()
        assert await a.switch_on() is False
        told += [minute for r in caplog.records if r.levelname == "WARNING"]
        now[0] += 60
    assert told == [0, 60, 120]
