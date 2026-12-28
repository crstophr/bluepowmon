"""Many batteries and chargers at once: scaling, isolation, control per battery.

Runs the real service loops on virtual time, so hours of polling take a moment.
"""
import asyncio
import heapq
import itertools
import json
import sqlite3
from collections import defaultdict
from dataclasses import replace

import httpx
import pytest

from bluepowmon import notify, service
from bluepowmon.adapter import NoAdapter
from bluepowmon.alerts import Tier
from bluepowmon.config import (
    BluetoothConfig,
    Config,
    ControlConfig,
    Device,
    NotifyConfig,
    PollConfig,
)
from bluepowmon.drivers import (
    DeviceConfig,
    DeviceNotFound,
    DriverError,
    ScanFailed,
    normal_address,
)
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.notify import Dispatcher
from bluepowmon.radio import Radio
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.service import Service
from bluepowmon.store import Store

WALL0 = 1_800_000_000.0
DEAF = "no Bluetooth device at all is heard"


class VirtualTime:
    """A clock that jumps to the next sleeper once everything else has run."""

    def __init__(self):
        self.now = 1000.0
        self._sleepers = []
        self._n = itertools.count()

    def mono(self):
        return self.now

    def wall(self):
        return WALL0 + self.now

    async def sleep(self, s):
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self.now + s, next(self._n), future))
        await future

    async def drive(self, work, limit_s=1e9):
        """Run ``work`` to its end, advancing the clock; fail after limit_s."""
        task, end = asyncio.ensure_future(work), self.now + limit_s
        while not task.done():
            for _ in range(40):
                await asyncio.sleep(0)
            while self._sleepers and self._sleepers[0][2].done():
                heapq.heappop(self._sleepers)
            if task.done() or not self._sleepers:
                continue
            at, _, future = heapq.heappop(self._sleepers)
            assert at <= end, "took too long"
            self.now = max(self.now, at)
            future.set_result(None)
        return task.result()


class Traffic:
    """What the fake devices are doing with the adapter."""

    def __init__(self, vt):
        self.vt = vt
        self.busy = 0
        self.most = 0
        self.per_address = defaultdict(int)
        self.shared_overlap = False

    async def call(self, address, seconds):
        address = normal_address(address)
        self.busy += 1
        self.per_address[address] += 1
        self.most = max(self.most, self.busy)
        self.shared_overlap |= self.per_address[address] > 1
        try:
            await self.vt.sleep(seconds)
        finally:
            self.busy -= 1
            self.per_address[address] -= 1


def slow(base):
    class Slow(base):
        traffic, address, seconds = None, "", 5.0

        async def read(self):
            await self.traffic.call(self.address, self.seconds)
            return await super().read()

    return Slow


SlowBattery, SlowCharger = slow(FakeBattery), slow(FakeCharger)


def bat(soc=55, on=True, temp=20.0, volts=13.2):
    return BatteryReading(
        ts=0.0, soc=soc, voltage=volts, current=0.0, cell_voltages=(3.3,) * 4, cell_temp_c=temp,
        mos_temp_c=25.0, pcb_temp_c=25.0, remaining_ah=55.0, full_ah=100.0, design_ah=100.0,
        cycles=7, charge_mos_on=on, discharge_mos_on=True, protections=(), faults=(),
        warnings=())


def chg(volts=13.2):
    return ChargerReading(
        ts=0.0, battery_voltage=volts, charge_current=0.0, controller_temp_c=25,
        battery_temp_c=20, alternator_voltage=0.0, alternator_current=0.0, pv_voltage=0.0,
        pv_current=0.0, charging_state=0, fault_bits=0, model="M")


STORAGE = ControlConfig(mode="storage", allow_writes=True)


class Recorder:
    name = "rec"

    def __init__(self):
        self.events = []

    async def send(self, event):
        self.events.append(event)
        return True


class Fleet:
    def __init__(self, store, *, max_parallel=4, notifier=None, **notify):
        self.vt = VirtualTime()
        self.traffic = Traffic(self.vt)
        self.store = store
        self.poll = PollConfig(max_parallel=max_parallel)
        self.notify = NotifyConfig(**notify)
        self.control = ControlConfig()
        self.rec = notifier or Recorder()
        self.requests = []
        self.devices, self.drivers = [], {}
        self.adapter = NoAdapter()
        self.bluetooth = BluetoothConfig()
        self.boot = "boot-1"

    def battery(self, name, script=None, control=STORAGE, address=None, seconds=5.0, **kw):
        return self._add("battery", SlowBattery, name, script or [bat()], address, seconds,
                         kw, control=control)

    def charger(self, name, script=None, address=None, seconds=5.0, battery="", **kw):
        return self._add("charger", SlowCharger, name, script or [chg()], address, seconds,
                         kw, battery=battery)

    def _add(self, kind, cls, name, script, address, seconds, kw, **extra):
        driver = cls(script, clock=self.vt.wall, **kw)
        driver.traffic, driver.address, driver.seconds = self.traffic, address or name, seconds
        self.devices.append(Device(name, kind, DeviceConfig(address or name), **extra))
        self.drivers[name] = driver
        return driver

    def build(self):
        def answer(request):
            self.requests.append(request)
            return httpx.Response(200)

        cfg = Config(devices=tuple(self.devices), poll=self.poll, notify=self.notify,
                     control=self.control, bluetooth=self.bluetooth)
        self.svc = Service(
            cfg, self.drivers, self.store,
            Dispatcher(self.store, [self.rec], wall=self.vt.wall, mono=self.vt.mono),
            mono=self.vt.mono, wall=self.vt.wall, sleep=self.vt.sleep,
            http=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
            adapter=self.adapter, boot_id=lambda: self.boot)
        return self.svc

    async def run(self, seconds, shutdown=True):
        svc, stop = self.build(), asyncio.Event()

        async def body():
            task = asyncio.create_task(svc.run(stop))
            await self.vt.sleep(seconds)
            stop.set()
            await task
            if shutdown:
                await svc.shutdown()

        await self.vt.drive(body(), limit_s=seconds + 3600)

    def raised(self, key):
        return [e for e in self.rec.events if e.key == key and e.kind == "raised"]


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


@pytest.fixture
def fleet(store):
    return Fleet(store)


def rows(store, kind, device):
    return store._db.execute(
        f"SELECT COUNT(*) FROM {kind} WHERE device = ?", (device,)).fetchone()[0]


# --- scaling ------------------------------------------------------------------------

async def test_twenty_devices_keep_the_interval_within_the_connection_limit(fleet, store):
    for i in range(12):
        fleet.battery(f"b{i}")
    for i in range(8):
        fleet.charger(f"c{i}")
    await fleet.run(600)
    # 20 devices x 5 s over 4 connections = 25 s a round: one poll a minute fits
    for name, driver in fleet.drivers.items():
        assert driver.reads >= 10, name
        assert rows(store, "battery" if name[0] == "b" else "charger", name) == driver.reads
    assert fleet.traffic.most == 4


async def test_away_devices_do_not_starve_the_rest(fleet):
    away = [fleet.battery(f"away{i}", [DriverError("not found")], seconds=20.0)
            for i in range(3)]
    here = [fleet.battery(f"here{i}") for i in range(5)] + [fleet.charger("c")]
    await fleet.run(1800)
    assert all(d.reads >= 29 for d in here)
    assert all(d.reads >= 20 for d in away)


async def test_devices_behind_one_address_take_turns(fleet):
    for i, address in enumerate(("aa:01", "AA:01", "Aa-01")):  # one module
        fleet.charger(f"c{i}", address=address)
    fleet.battery("b")
    await fleet.run(600)
    assert not fleet.traffic.shared_overlap
    assert all(d.reads >= 10 for d in fleet.drivers.values())


async def test_slow_notifier_does_not_hold_up_polling(store):
    class Slow(Recorder):
        async def send(self, event):
            await fleet.vt.sleep(500)
            return await super().send(event)

    fleet = Fleet(store, notifier=Slow())
    fleet.battery("a", [bat(10)])
    fleet.battery("b", [bat(10)])
    await fleet.run(1800)
    assert all(d.reads >= 29 for d in fleet.drivers.values())
    assert fleet.rec.events


async def test_wake_polls_one_device_now(fleet):
    a, b = fleet.battery("a"), fleet.battery("b")
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(20)
        assert (a.reads, b.reads) == (1, 1)
        svc.devices["a"].wake.set()
        await fleet.vt.sleep(10)
        assert (a.reads, b.reads) == (2, 1)
        stop.set()
        await task
        await svc.shutdown()

    await fleet.vt.drive(body(), 600)


# --- each battery on its own ----------------------------------------------------------

async def test_every_battery_has_its_own_controller(fleet, store):
    full = fleet.battery("full", [bat(61)])
    low = fleet.battery("low", [bat(49, on=False)])
    cold = fleet.battery("cold", [bat(30, on=False, temp=-5.0)])
    travel = fleet.battery("travel", [bat(90)], replace(STORAGE, mode="travel"))
    dry = fleet.battery("dry", [bat(61)], replace(STORAGE, allow_writes=False))
    band = fleet.battery("band", [bat(61)], replace(STORAGE, low_soc=70, high_soc=80))
    await fleet.run(300, shutdown=False)
    assert full.writes == [False]
    assert low.writes == [True]
    assert cold.writes == travel.writes == dry.writes == []
    assert band.writes == []  # inside or below its own band and already charging
    assert store.get_state("controller:full") != store.get_state("controller:low")


async def test_alerts_name_the_device_only_when_there_are_several(store):
    several = Fleet(store)
    several.battery("house", [bat(10)])
    several.battery("winch")
    several.charger("solar", [replace(chg(), fault_bits=4)])
    await several.run(300)
    [event] = several.raised("soc_urgent")
    assert event.device == "house" and event.message.startswith("house: State of charge 10%")
    [row] = [e for e in store.events(0, 1000) if e["key"] == "soc_urgent"]
    assert row["device"] == "house"  # and not a second time in the message
    assert row["message"].startswith("State of charge 10%")
    [event] = several.raised("charger_fault")  # the only charger
    assert event.device == "solar" and event.message.startswith("Charger fault")


async def test_alert_state_is_kept_per_device_across_a_restart(store):
    first = Fleet(store)
    first.battery("a", [bat(10)])
    first.battery("b")
    await first.run(300)
    assert len(first.raised("soc_urgent")) == 1
    second = Fleet(store)
    second.battery("a", [bat(10)])
    second.battery("b", [bat(10)])
    await second.run(300)
    assert [e.device for e in second.raised("soc_urgent")] == ["b"]


async def test_voltage_is_compared_with_the_battery_the_charger_charges(fleet):
    fleet.battery("a", [bat(volts=13.2)])
    fleet.battery("b", [bat(volts=13.9)])
    fleet.charger("good", [chg(13.2)], battery="a")
    fleet.charger("bad", [chg(13.2)], battery="b")
    fleet.charger("unlinked", [chg(11.0)])
    await fleet.run(1800)
    assert [e.device for e in fleet.raised("voltage_mismatch")] == ["bad"]


async def test_mismatch_pauses_when_the_battery_goes_silent(fleet):
    # the difference is seen for 5 min only: less than the 10 min hold
    fleet.battery("a", [bat(volts=13.9)] * 5 + [DriverError("away")])
    fleet.charger("c", [chg(13.2)], battery="a")
    await fleet.run(3600)
    assert fleet.raised("voltage_mismatch") == []


async def test_one_failing_device_is_named_in_the_internal_error(fleet, monkeypatch):
    fleet.battery("a")
    fleet.battery("b")
    svc = fleet.build()

    def boom(ctx):
        raise RuntimeError("boom")

    svc.devices["b"].engine.evaluate = boom
    monkeypatch.setattr(fleet, "build", lambda: svc)
    await fleet.run(300)
    [event] = fleet.raised("internal_error")
    assert event.tier is Tier.URGENT and "in b alerts" in event.message
    assert fleet.drivers["a"].reads >= 5


# --- shutdown ---------------------------------------------------------------------------

async def test_shutdown_switches_charging_on_for_every_battery(fleet):
    drivers = [fleet.battery(f"b{i}", [bat(55, on=False)]) for i in range(10)]
    stuck = fleet.battery("stuck", [bat(55, on=False)], write_error=DriverError("busy"))
    cold = fleet.battery("cold", [bat(55, on=False, temp=-5.0)])
    await fleet.run(100)
    assert all(d.writes == [True] for d in drivers)
    assert stuck.writes == [True] * 3
    assert cold.writes == []
    assert all(d.closes == 1 for d in fleet.drivers.values())


async def test_shutdown_of_many_batteries_runs_in_parallel(fleet):
    drivers = [fleet.battery(f"b{i}", [bat(55, on=False)]) for i in range(8)]
    svc = fleet.build()

    async def body():
        await svc.poll_once()
        for d in drivers:
            d.writes.clear()
            d._charge_on = False
        started = fleet.vt.now
        await svc.shutdown()
        return fleet.vt.now - started

    assert await fleet.vt.drive(body()) <= 2 * 5 + 1  # 8 reads of 5 s, 4 at a time
    assert all(d.writes == [True] for d in drivers)


async def test_nothing_polls_a_device_held_for_other_work(fleet):
    b = fleet.battery("b")
    monitor = fleet.build().devices["b"]

    async def body():
        async with monitor.lock:
            poll = asyncio.create_task(monitor.poll())
            await fleet.vt.sleep(100)
            assert b.reads == 0
        await poll
        assert b.reads == 1

    await fleet.vt.drive(body())


async def test_shutdown_does_not_wait_for_queued_polls_or_deliveries(store):
    class Stuck(Recorder):
        async def send(self, event):
            await asyncio.Event().wait()

    fleet = Fleet(store, max_parallel=1, notifier=Stuck())
    b = fleet.battery("b", [bat(10, on=False)], replace(STORAGE, mode="travel"))
    for i in range(10):
        fleet.charger(f"c{i}", seconds=40.0)
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(100)
        b.writes.clear()
        b._charge_on = False
        stop.set()
        await task
        started = fleet.vt.now
        ending = asyncio.create_task(svc.shutdown())
        while not b.writes:
            await fleet.vt.sleep(1)
        assert fleet.vt.now - started <= 40 + 5 + 2  # one charger read, then its own
        ending.cancel()
        await asyncio.gather(ending, return_exceptions=True)
        for t in (svc._delivering, *svc._tasks.values()):
            t.cancel()

    await fleet.vt.drive(body(), 1000)
    assert b.writes == [True]


# --- systemd ----------------------------------------------------------------------------

@pytest.fixture
def notified(monkeypatch):
    sent = []
    monkeypatch.setattr(service, "sd_notify", sent.append)
    return sent


async def test_ready_after_every_battery_and_charger_was_polled_once(store, notified):
    fleet = Fleet(store, max_parallel=1)
    for i in range(10):
        fleet.battery(f"b{i}", seconds=40.0)
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(390)
        assert "READY=1" not in notified
        assert notified.count("EXTEND_TIMEOUT_USEC=180000000") >= 12
        await fleet.vt.sleep(60)
        assert notified.count("READY=1") == 1
        notified.clear()
        await fleet.vt.sleep(300)
        assert set(notified) == {"WATCHDOG=1"}  # more time is only asked for at start...
        stop.set()
        await task
        await svc.shutdown()
        assert "EXTEND_TIMEOUT_USEC=180000000" in notified  # ...and at the end

    await fleet.vt.drive(body(), 5000)


@pytest.mark.parametrize("ended", [False, True])
async def test_watchdog_and_dead_man_stop_when_a_loop_is_stuck(
        store, notified, monkeypatch, caplog, ended):
    fleet = Fleet(store, deadman_url="https://deadman.example/ping")
    fleet.battery("a")
    fleet.battery("b")
    svc = fleet.build()

    async def stuck(stop):
        if not ended:
            await stop.wait()

    svc.devices["b"].loop = stuck
    stop = asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        # a loop that has ended is noticed at once, a stuck one after the limit
        await fleet.vt.sleep(60 if ended else svc.stall_after_s() + 60)
        beats, pings = notified.count("WATCHDOG=1"), len(fleet.requests)
        await fleet.vt.sleep(1200)
        assert notified.count("WATCHDOG=1") == beats
        assert len(fleet.requests) == pings
        stop.set()
        await task
        await svc.shutdown()

    await fleet.vt.drive(body(), 5000)
    assert "not running: b" in caplog.text


@pytest.mark.parametrize("ended", [False, True])
async def test_watchdog_stops_when_alert_delivery_is_stuck(store, notified, caplog, ended):
    fleet = Fleet(store)
    fleet.battery("b")
    svc, stop = fleet.build(), asyncio.Event()

    async def stuck(stop):
        if not ended:
            await stop.wait()

    svc._delivery_loop = stuck

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(60 if ended else svc.stall_after_s() + 60)
        beats = notified.count("WATCHDOG=1")
        await fleet.vt.sleep(600)
        assert notified.count("WATCHDOG=1") == beats
        stop.set()
        await task
        await svc.shutdown()

    await fleet.vt.drive(body(), 5000)
    assert "not running: alert delivery" in caplog.text


async def test_a_send_that_never_ends_is_given_up(store, notified, monkeypatch):
    monkeypatch.setattr(notify, "SEND_LIMIT_S", 0.01)
    monkeypatch.setattr(service, "DELIVERY_END_S", 0.05)

    class Stuck(Recorder):
        async def send(self, event):
            self.events.append(event)
            await asyncio.Event().wait()

    fleet = Fleet(store, notifier=Stuck())
    fleet.battery("b", [bat(10)])
    svc = fleet.build()

    async def body():
        for _ in range(3):
            await fleet.vt.sleep(60)
            await svc.poll_once()
        await svc.shutdown()

    await fleet.vt.drive(body(), 5000)
    assert len(fleet.rec.events) >= 2  # tried, given up, tried again
    assert store.outbox_count() >= 1  # and kept for the next start


async def test_shutdown_does_not_wait_for_an_unbounded_flush(fleet, monkeypatch):
    monkeypatch.setattr(service, "DELIVERY_END_S", 0.05)
    b = fleet.battery("b", [bat(55, on=False)])
    svc = fleet.build()

    async def hang(mono):
        await asyncio.Event().wait()

    svc.delivery.flush = hang
    async with asyncio.timeout(5):
        await fleet.vt.drive(svc.shutdown())
    assert b.closes == 1


async def test_no_settings_copy_once_stopping(fleet):
    c = fleet.charger("c")
    monitor, stop, copies = fleet.build().devices["c"], asyncio.Event(), []

    async def copy():
        copies.append(1)
        return []

    monitor._copy_settings = copy

    async def body():
        poll = asyncio.create_task(monitor.poll(stop))
        await fleet.vt.sleep(2)
        stop.set()
        await poll

    await fleet.vt.drive(body())
    assert c.reads == 1 and copies == []


async def test_voltage_mismatch_moves_from_the_battery_state_once(store):
    store.set_state("alerts", '{"active": {"voltage_mismatch": "warning"}, "notes": []}')
    store.set_state("alerts_charger", '{"active": {}, "notes": []}')
    cleared = []
    for _ in range(2):  # the second start must not bring it back
        fleet = Fleet(store)
        fleet.battery("battery")
        fleet.charger("charger", battery="battery")
        await fleet.run(300)
        cleared.append(sum(e.key == "voltage_mismatch" for e in fleet.rec.events))
    assert cleared == [1, 0]


async def test_hung_devices_are_not_mistaken_for_a_stuck_loop(store, notified):
    fleet = Fleet(store, max_parallel=2)

    class AllHang(SlowBattery):
        """Every call takes the full time limit and fails."""

        async def _hang(self, *_a):
            await self.traffic.call(self.address, 45.0)
            raise DriverError("timed out")

        read = read_cold_limits = read_settings = set_charge_mos = _hang

    for i in range(9):
        name = f"b{i}"
        fleet.battery(name)
        hung = AllHang([bat()])
        hung.traffic, hung.address = fleet.traffic, name
        fleet.drivers[name] = hung
    await fleet.run(7200, shutdown=False)
    assert notified.count("WATCHDOG=1") >= 7200 / 30 - 1


# --- a device that does not answer ---------------------------------------------------------

AWAY = DeviceNotFound("device not found in 20 s")  # and nothing else is heard
OUT_OF_REACH = DeviceNotFound("device not found in 20 s", others_heard=True)
DAY = 86400


class Scripted:
    """Makes a fake answer or not as ``away`` says, and notes when it is asked."""

    def __init__(self, fleet, driver, away=True, seconds=20.0, error=AWAY):
        self.asked, self.good, self.away, self.error = [], [], away, error
        read = driver.read

        async def asked():
            self.asked.append(fleet.vt.now)
            driver.seconds = seconds if self.away else 5.0
            if self.away:
                await fleet.traffic.call(driver.address, seconds)
                raise self.error
            r = await read()
            self.good.append(fleet.vt.now)
            return r

        driver.read = asked

    def since(self, at):
        return [t for t in self.asked if t >= at]


async def test_back_off_does_not_look_like_a_stall(store, notified):
    fleet = Fleet(store, deadman_url="https://deadman.example/ping")
    fleet.battery("b")
    charger = Scripted(fleet, fleet.charger("c"))
    svc, stop, seen = fleet.build(), asyncio.Event(), []

    async def body():
        task = asyncio.create_task(svc.run(stop))
        for _ in range(DAY // 10):
            await fleet.vt.sleep(10)
            seen.append(svc._any_stalled())
        assert not any(seen)
        assert notified.count("WATCHDOG=1") >= DAY / 30 - 5
        assert len(fleet.requests) >= DAY / 360  # due every 300 s, looked at once a minute
        assert len(charger.asked) < 110  # once a minute would be 1440
        # its loop gets stuck meanwhile: that is found as soon as at any other time
        m = svc.devices["c"]
        assert m.interval_s == 900 and svc.stall_after_s() < 900

        async def stuck(_stop):
            await asyncio.Event().wait()

        m.poll = stuck
        m.wake.set()
        await fleet.vt.sleep(svc.stall_after_s() - 61)
        assert not svc._any_stalled()
        await fleet.vt.sleep(62)
        assert svc._any_stalled()
        svc._tasks["c"].cancel()
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY + 5000)


def test_devices_behind_one_module_wait_for_each_other_however_it_is_written(store):
    def limit(address):
        fleet = Fleet(store)
        fleet.charger("a", address="AA:BB:CC:DD:EE:01")
        fleet.charger("b", address=address)
        fleet.battery("c", address="AA:BB:CC:DD:EE:03")
        return fleet.build().stall_after_s()

    apart = limit("AA:BB:CC:DD:EE:02")
    assert limit("aa-bb-cc-dd-ee-01") == limit("AA:BB:CC:DD:EE:01") > apart + 60


async def test_silence_is_reported_on_time_though_the_device_is_asked_less_often(store):
    fleet = Fleet(store, urgent_repeat_s=3600)
    battery = Scripted(fleet, fleet.battery("b"), away=False)
    charger = Scripted(fleet, fleet.charger("c"), away=False)
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(200)
        battery.away = charger.away = True
        await fleet.vt.sleep(4 * 3600)
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY)
    for key, silent, after, device in (
            ("battery_silent", battery, 1800, "b"), ("charger_silent", charger, 1800, "c"),
            ("battery_silent_urgent", battery, 7200, "b")):
        text = {1800: "30 min", 7200: "2 hours"}[after]
        [event] = fleet.raised(key)
        late = event.wall - WALL0 - silent.good[-1] - after
        assert event.device == device and 0 <= late <= 90, key  # looked at once a minute, as ever
        assert event.message.endswith(f"data for {text}")
    urgent = [e for e in fleet.rec.events if e.key == "battery_silent_urgent"]
    assert [e.kind for e in urgent] == ["raised", "repeat"]
    assert 3600 <= urgent[1].wall - urgent[0].wall <= 3690
    assert len(battery.since(3600)) <= 13  # 3 hours of being asked every 15 minutes


async def test_nothing_is_written_to_the_disk_while_a_device_is_not_asked(store, monkeypatch):
    fleet = Fleet(store)
    battery = Scripted(fleet, fleet.battery("b"), away=False)
    written, set_state = [], store.set_state

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(100)
        battery.away = True
        await fleet.vt.sleep(3 * 3600)
        monkeypatch.setattr(store, "set_state",
                            lambda *a, **kw: written.append(a) or set_state(*a, **kw))
        await fleet.vt.sleep(6 * 3600)
        stop.set()
        await task

    svc, stop = fleet.build(), asyncio.Event()
    await fleet.vt.drive(body(), DAY)
    assert written == []


async def test_a_request_asks_at_once_and_a_failure_of_it_counts(fleet):
    fleet.battery("b")
    charger = Scripted(fleet, fleet.charger("c"))
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(2 * 3600)
        m = svc.devices["c"]
        before, failures = len(charger.asked), m.failures
        assert await m.request_poll() is False
        assert len(charger.asked) == before + 1 and m.failures == failures + 1
        await fleet.vt.sleep(800)
        assert len(charger.asked) == before + 1  # and it does not end the back-off
        charger.away = False
        assert await m.request_poll() is True
        assert m.failures == 0 and m.interval_s == 60
        await fleet.vt.sleep(300)
        assert len(charger.asked) >= before + 6
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY)


async def test_a_device_that_was_not_found_is_asked_as_soon_as_it_is_heard(fleet):
    fleet.battery("b")
    gone = Scripted(fleet, fleet.charger("gone", address="AA:BB:CC:DD:EE:02"))
    hung = Scripted(fleet, fleet.charger("hung", address="AA:BB:CC:DD:EE:03"), seconds=32.0,
                    error=DriverError("timed out waiting for reply"))
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(2 * 3600)
        svc.heard("AA:BB:CC:DD:EE:99")  # somebody else's
        asked = len(gone.asked), len(hung.asked)
        for at in list(range(0, 600, 5)):  # both are heard all the time
            svc.heard("aa-bb-cc-dd-ee-02")
            svc.heard("AA:BB:CC:DD:EE:03")
            await fleet.vt.sleep(5)
            if at == 0:
                assert len(gone.asked) == asked[0] + 1  # at once
        # being heard is no news of one that was found and then did not answer
        assert len(hung.asked) - asked[1] <= 1
        # one that is heard but not found is not asked more often than any device
        assert len(gone.asked) - asked[0] <= 11
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY)


async def test_a_device_that_answers_an_operation_is_polled_at_once(fleet):
    fleet.battery("b")
    charger = Scripted(fleet, fleet.charger("c"))
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(2 * 3600)
        m = svc.devices["c"]
        charger.away = False
        async with m.operation():
            await m.call(fleet.traffic.call("c", 1))
        await fleet.vt.sleep(6)
        assert m.failures == 0 and len(charger.good) == 1
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY)


async def test_a_battery_that_comes_back_is_controlled_in_the_same_poll(fleet):
    b = fleet.battery("b", [bat(55)])
    battery = Scripted(fleet, b, away=False)
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(100)
        battery.away = True
        await fleet.vt.sleep(2 * 3600)
        assert svc.devices["b"].interval_s == 900 and b.writes == []
        battery.away = False
        b._script._items[:] = [bat(61)]
        svc.heard("b")
        await fleet.vt.sleep(8)
        assert b.writes == [False]
        assert svc.devices["b"].interval_s == 15  # to see what the command did
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY)


async def test_shutdown_asks_a_battery_that_was_asked_less_often(fleet):
    b = fleet.battery("b", [bat(55)])
    battery = Scripted(fleet, b, away=False)
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(100)
        battery.away = True
        await fleet.vt.sleep(2 * 3600)
        battery.away = False
        b._charge_on = False  # switched off by the phone app
        stop.set()
        await task
        started = fleet.vt.now
        await svc.shutdown()
        assert fleet.vt.now - started <= 10

    await fleet.vt.drive(body(), DAY)
    assert b.writes == [True]


@pytest.mark.parametrize("max_parallel", [1, 4])
async def test_devices_that_do_not_answer_hardly_delay_one_that_does(store, max_parallel):
    fleet = Fleet(store, max_parallel=max_parallel)
    battery = Scripted(fleet, fleet.battery("b"), away=False)
    for i in range(3):
        Scripted(fleet, fleet.charger(f"away{i}"))
    await fleet.run(6 * 3600)
    late = [t for t in battery.asked if t > 3600 + 1000]
    gaps = [b - a for a, b in itertools.pairwise(late)]
    # with a single turn it can come behind the three, 20 s each
    assert max(gaps) <= (60 if max_parallel == 4 else 60 + 3 * 20)
    assert sum(g > 60 for g in gaps) <= 0.1 * len(gaps)


# --- Bluetooth that is stuck ---------------------------------------------------------------

class Stuck:
    """An adapter that takes ``seconds`` to be switched off and on. cures: that helps."""

    release_failed = False

    def __init__(self, fleet, cures=(), seconds=5.0):
        self.fleet, self.cures, self.seconds = fleet, cures, seconds
        self.cycles = []  # (begin, end), in seconds since the start
        self.works, self.off, self.tries = True, False, []  # to switch on; when tried alone

    async def release(self, addresses):
        return []

    async def cycle_power(self):
        vt, began = self.fleet.vt, self.fleet.vt.now - 1000
        assert self.fleet.traffic.busy == 0
        await vt.sleep(self.seconds)
        self.cycles.append((began, vt.now - 1000))
        self.off = not self.works
        if self.works:
            self.cure()
        return self.works

    def cure(self):
        for device in self.cures:
            device.away = False

    async def switch_on(self):
        self.tries.append(self.fleet.vt.now - 1000)
        if self.off and self.works:
            self.off = False
            self.cure()
        return not self.off


def stuck_fleet(store, cured, names=("a", "b", "c"), error=AWAY, **kw):
    fleet = Fleet(store, **kw)
    devices = [Scripted(fleet, fleet.charger(n) if n == "c" else fleet.battery(
        n, [bat(45, on=False)]), error=error) for n in names]
    fleet.adapter = Stuck(fleet, devices if cured else ())
    return fleet, devices


LASTS = 6 * 3600 + 300  # readings for so long end the alert


async def test_a_stuck_adapter_is_restarted_once_and_the_devices_are_asked_at_once(store):
    fleet, devices = stuck_fleet(store, cured=True)
    await fleet.run(8 * 3600, shutdown=False)
    [(began, ended)] = fleet.adapter.cycles
    # the second is the time that a poll in progress may still need
    assert 900 <= began <= 900 + 60 and ended == began + 5
    for d in devices:
        assert not [t for t in d.asked if began <= t - 1000 < ended]
        assert 0 <= d.good[0] - 1000 - ended <= 30
        assert len(d.good) > 90  # once a minute again
    alerts = [e for e in fleet.rec.events if e.key == "bluetooth_recovery"]
    assert [(e.tier, e.kind) for e in alerts] == [
        (Tier.WARNING, "raised"), (Tier.WARNING, "cleared")]
    notes = [e.message for e in fleet.rec.events if e.key == "bluetooth_restart"]
    assert notes == [
        f"No reading from any device for 15 min ({DEAF}): Bluetooth switched off and on",
        "Readings are back 0 min after the last step"]
    [raised] = fleet.raised("bluetooth_recovery")
    assert raised.message == (
        "No device has been heard for 15 min. Tried: Bluetooth switched off and on")
    status = fleet.svc.bluetooth
    assert (status["state"], status["reason"], status["count"]) == ("ok", None, 1)
    last = status["last"]
    assert last.pop("at") == pytest.approx(WALL0 + 1000 + began, abs=1)
    assert last == {"step": "power", "reason": DEAF, "error": None, "readings_back": True}
    # charging was wanted all the time, and is switched on only by a reading taken after that
    assert all(fleet.drivers[n].writes == [True] for n in ("a", "b"))


async def test_a_restart_that_does_not_help_is_repeated_less_and_less(store, notified):
    fleet, _ = stuck_fleet(store, cured=False)
    await fleet.run(DAY, shutdown=False)
    minutes = [round(b / 60) for b, _ in fleet.adapter.cycles]
    assert len(minutes) == 6 and minutes == pytest.approx([15, 75, 195, 435, 795, 1155], abs=6)
    alerts = [e for e in fleet.rec.events if e.key == "bluetooth_recovery"]
    assert [(e.tier, e.kind) for e in alerts] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised")]
    assert alerts[1].message.endswith("Tried: Bluetooth switched off and on (2 times)")
    last = fleet.svc.bluetooth
    assert last["state"] == "silent" and last["last"]["readings_back"] is False
    assert notified.count("WATCHDOG=1") >= DAY / 30 - 5


async def test_devices_that_are_away_do_not_restart_anything(store, monkeypatch, caplog):
    fleet, _ = stuck_fleet(store, cured=False, error=OUT_OF_REACH)

    def paused(_radio, _timeout_s):
        raise AssertionError("the radio was closed for nothing")

    monkeypatch.setattr(Radio, "paused", paused)
    await fleet.run(DAY, shutdown=False)
    assert "the check of Bluetooth failed" not in caplog.text
    assert fleet.adapter.cycles == [] and fleet.raised("bluetooth_recovery") == []
    status = fleet.svc.bluetooth
    assert (status["state"], status["reason"], status["last"]) == ("away", None, None)


@pytest.mark.parametrize(("error", "held", "reason"), [
    (DriverError("connect failed"), False, "a device is found but gives no reading"),
    (OUT_OF_REACH, True, "a connection left over cannot be ended"),
])
async def test_what_points_at_the_adapter_though_others_are_heard(store, error, held, reason):
    fleet = Fleet(store)
    Scripted(fleet, fleet.battery("a"), error=error)
    Scripted(fleet, fleet.battery("b"), error=OUT_OF_REACH)
    fleet.adapter = Stuck(fleet)
    fleet.adapter.release_failed = held
    await fleet.run(1200, shutdown=False)
    assert len(fleet.adapter.cycles) == 1
    assert fleet.svc.bluetooth["last"]["reason"] == reason
    [raised] = fleet.raised("bluetooth_recovery")
    assert raised.message.startswith("No device has answered for 15 min")


async def test_one_device_that_reads_is_enough(store):
    fleet, devices = stuck_fleet(store, cured=False)
    devices[1].away = False
    await fleet.run(DAY, shutdown=False)
    assert fleet.adapter.cycles == [] and fleet.svc.bluetooth["state"] == "ok"


async def test_a_device_that_does_what_an_operation_asks_is_enough(store):
    fleet, _ = stuck_fleet(store, cured=False, names=("a",))
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        m = svc.devices["a"]
        for _ in range(12):
            await fleet.vt.sleep(600)
            async with m.operation():
                await m.call(m.driver.read_settings())
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY)
    assert fleet.adapter.cycles == []


async def test_nothing_is_restarted_while_a_device_is_being_talked_to(store):
    fleet, _ = stuck_fleet(store, cured=False, names=("a",))
    svc, stop, held = fleet.build(), asyncio.Event(), []

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(850)
        async with svc._rt.radio.slot("other"):
            await fleet.vt.sleep(500)
            assert fleet.adapter.cycles == []
            held.append(fleet.vt.now - 1000)
        await fleet.vt.sleep(300)
        stop.set()
        await task

    await fleet.vt.drive(body(), DAY)
    [(began, _)] = fleet.adapter.cycles
    assert held[0] <= began <= held[0] + 180


async def test_sessions_are_ended_before_the_restart(store):
    fleet, _ = stuck_fleet(store, cured=False)
    closed = []
    for name, driver in fleet.drivers.items():
        async def close(name=name):
            assert fleet.adapter.cycles == []
            closed.append(name)
        driver.close = close
    await fleet.run(1000, shutdown=False)
    assert closed == ["a", "b", "c"] and len(fleet.adapter.cycles) == 1


async def test_the_pause_is_not_taken_for_a_stuck_loop_but_an_endless_one_is(store):
    fleet, _ = stuck_fleet(store, cured=False, names=("a",))
    fleet.adapter.seconds = 1e6
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        while not svc._restarter.pausing:
            await fleet.vt.sleep(10)
        await fleet.vt.sleep(svc.stall_after_s())
        assert not svc._any_stalled()
        await fleet.vt.sleep(400)
        assert svc._any_stalled()
        stop.set()  # ends the restart, too
        await task

    await fleet.vt.drive(body(), DAY)
    assert not svc._restarter.pausing


async def test_a_stop_during_the_restart_lets_the_batteries_go_first(store):
    fleet, devices = stuck_fleet(store, cured=False, names=("a",))
    fleet.adapter.seconds = 60
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        while not svc._restarter.pausing:
            await fleet.vt.sleep(1)
        await fleet.vt.sleep(30)
        devices[0].away, asked, began = False, len(devices[0].asked), fleet.vt.now
        stop.set()
        await task
        await svc.shutdown()
        assert len(devices[0].asked) == asked + 1 and fleet.vt.now - began <= 10

    await fleet.vt.drive(body(), DAY)
    assert fleet.adapter.cycles == []


async def test_it_can_be_switched_off(store):
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(recover=False, recovery_command=("x",))
    await fleet.run(7200, shutdown=False)
    assert fleet.adapter.cycles == [] and fleet.svc.bluetooth["enabled"] is False


async def test_without_an_adapter_there_is_nothing_to_do(store):
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.adapter = NoAdapter()
    await fleet.run(7200, shutdown=False)
    assert fleet.svc.bluetooth is None and fleet.raised("bluetooth_recovery") == []


class Process:
    """What a command does: ends with ``status``, or never if that is None."""

    def __init__(self, status, output=b""):
        self.returncode, self._status, self._output = None, status, output
        self.stdout, self.killed = self, False

    async def read(self, _n):
        output, self._output = self._output, b""
        return output

    async def wait(self):
        if self._status is None and not self.killed:
            await asyncio.Event().wait()
        self.returncode = self._status if not self.killed else -9

    def kill(self):
        self.killed = True


def commands(svc, vt, make):
    ran = []

    async def start(*command, **_kw):
        ran.append((round((vt.now - 1000) / 60), command, make()))
        return ran[-1][2]

    svc._restarter._start_process = start
    return ran


async def run_for(fleet, svc, seconds, *then):
    """then: (at, what to call)"""
    stop = asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        for at, what in then:
            await fleet.vt.sleep(at - (fleet.vt.now - 1000))
            what()
        await fleet.vt.sleep(seconds - (fleet.vt.now - 1000))
        stop.set()
        await task

    await fleet.vt.drive(body(), seconds + 3600)


def change(devices, error, away=True):
    for d in devices:
        d.error, d.away = error, away


ALL_STEPS = BluetoothConfig(recovery_command=("command",), reboot_command=("reboot",))
CONNECT_FAILED = DriverError("connect failed")


def file_store(tmp_path):
    return Store(str(tmp_path / "x.db"))


def for_one_poll(fleet, device, error):
    """What the next poll of the device gives; after it, what it gave before."""
    before, asked = device.error, len(device.asked)
    change([device], error)

    async def over():
        while len(device.asked) == asked:
            await fleet.vt.sleep(1)
        await fleet.vt.sleep(30)
        change([device], before)

    asyncio.get_running_loop().create_task(over())


async def test_a_failed_connect_now_and_then_is_no_evidence(tmp_path):
    """All are away for long, others are heard, and the charger is within reach for a moment."""
    store = file_store(tmp_path)
    fleet, devices = stuck_fleet(store, cured=False, error=OUT_OF_REACH)
    fleet.bluetooth = ALL_STEPS
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(0))

    def once():
        for_one_poll(fleet, devices[2], CONNECT_FAILED)

    await run_for(fleet, svc, 40 * 3600, *((h * 3600, once) for h in (10, 20, 30)))
    assert fleet.adapter.cycles == [] and ran == []
    assert svc.bluetooth["state"] == "away" and fleet.raised("bluetooth_recovery") == []
    store.close()


async def test_evidence_that_begins_after_a_long_absence_must_last(store):
    fleet, devices = stuck_fleet(store, cured=False, error=OUT_OF_REACH)
    svc, at = fleet.build(), 10 * 3600
    await run_for(fleet, svc, at + 3 * 3600,
                  (at, lambda: change(devices[2:], CONNECT_FAILED)))
    first = next(t for t in devices[2].since(1000 + at)) - 1000
    began = fleet.adapter.cycles[0][0]
    # three polls of the charger, 15 minutes apart
    assert first + 1800 <= began <= first + 1800 + 180


async def test_many_polls_in_a_short_time_are_no_evidence_either(store):
    """A battery that is still asked every minute: 10 minutes are too short, 15 are enough."""
    fleet, devices = stuck_fleet(store, cured=False, error=OUT_OF_REACH)
    svc, at = fleet.build(), 4 * 3600
    await run_for(fleet, svc, at + 2 * 3600,
                  (at, lambda: change(devices[:1], CONNECT_FAILED)),
                  (at + 600, lambda: change(devices[:1], OUT_OF_REACH)),
                  (at + 3600, lambda: change(devices[:1], CONNECT_FAILED)))
    assert len(devices[0].since(1000 + at)) > 60
    [(began, _)] = fleet.adapter.cycles
    assert at + 3600 + 900 <= began <= at + 3600 + 900 + 240


async def test_after_an_absence_the_round_starts_over_but_no_sooner(store):
    fleet, devices = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(recovery_command=("command",))
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(0))
    flips = [(1200 + n * 1800, lambda e=e: change(devices, e))
             for n, e in enumerate([OUT_OF_REACH, AWAY] * 5)]
    await run_for(fleet, svc, 6 * 3600, *flips)
    cycles = [b for b, _ in fleet.adapter.cycles]
    # the command is not due in the round that the absence ended
    assert not ran or ran[0][0] * 60 > cycles[1]
    # hearing something now and then does not make it more often than 1, 2, ... hours
    assert len(cycles) <= 3 and cycles[1] - cycles[0] >= 3600 and (
        len(cycles) < 3 or cycles[2] - cycles[1] >= 7200)


async def test_the_alert_is_lowered_when_the_devices_turn_out_to_be_away(store):
    fleet, devices = stuck_fleet(store, cured=False)
    svc = fleet.build()
    await run_for(fleet, svc, 3 * DAY + 600, (5000, lambda: change(devices, OUT_OF_REACH)))
    alerts = [e for e in fleet.rec.events if e.key == "bluetooth_recovery"]
    assert [(e.tier, e.kind) for e in alerts] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised")]
    [alert] = svc.alerts.active()
    assert alert["tier"] == "warning" and "out of range or off" in alert["message"]
    assert alert["message"].startswith("No reading from any device for 3 days")


async def test_one_failed_poll_does_not_raise_a_lowered_alert_again(store):
    """Also when the last urgent message is more than a day old. What lasts does."""
    fleet, devices = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(recovery_command=("command",))
    svc, seen = fleet.build(), []
    commands(svc, fleet.vt, lambda: Process(0))

    def once():
        for_one_poll(fleet, devices[2], CONNECT_FAILED)

    def look():
        seen.append((svc.alerts.active()[0]["tier"], svc.bluetooth["state"]))

    await run_for(
        fleet, svc, 7 * DAY, (2 * 3600, lambda: change(devices, OUT_OF_REACH)),
        *((d * DAY + s, what) for d in (3, 4, 5) for s, what in [(0, once), (1000, look)]),
        (6 * DAY, lambda: change(devices[2:], CONNECT_FAILED)))
    assert seen == [("warning", "away")] * 3
    urgent = [e.wall - WALL0 for e in fleet.rec.events
              if e.key == "bluetooth_recovery" and e.tier is Tier.URGENT]
    assert len(urgent) == 2 and urgent[0] < 2 * 3600 and 1800 <= urgent[1] - 6 * DAY <= 3600


async def test_the_alert_is_repeated_once_a_day_at_most(store):
    fleet, _ = stuck_fleet(store, cured=False, urgent_repeat_s=600)
    await fleet.run(3 * DAY, shutdown=False)
    alerts = [e for e in fleet.rec.events if e.key == "bluetooth_recovery"]
    assert [(e.tier, e.kind) for e in alerts] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised"),
        (Tier.URGENT, "returned"), (Tier.URGENT, "returned")]
    assert alerts[3].wall - alerts[2].wall >= DAY
    assert "for 2 days" in alerts[3].message


@pytest.mark.parametrize("errors", [
    (AWAY, AWAY, AWAY),
    (OUT_OF_REACH, OUT_OF_REACH, CONNECT_FAILED),
    (CONNECT_FAILED, CONNECT_FAILED, CONNECT_FAILED),
    (AWAY, AWAY, OUT_OF_REACH),
    (AWAY, AWAY, CONNECT_FAILED),
])
async def test_the_pi_is_not_rebooted_while_scans_hear_anything(tmp_path, errors):
    store, found = file_store(tmp_path), set(errors) != {AWAY}
    fleet, devices = stuck_fleet(store, cured=False)
    for device, error in zip(devices, errors, strict=True):
        change([device], error)
    fleet.bluetooth = ALL_STEPS
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(0))
    await run_for(fleet, svc, DAY)
    done = [c[0] for _, c, _ in ran]
    assert len(fleet.adapter.cycles) >= 5 and done.count("command") >= 5
    assert ("reboot" in done) is not found
    raised = fleet.raised("bluetooth_recovery")  # it is told all the same
    assert raised[0].message.startswith(
        "No device has answered for" if found else "No device has been heard for")
    store.close()


async def first_reboot(path, *then, seconds=DAY, error=AWAY, away=True):
    """When, in minutes; None if not at all. then: (at, what to do with the fleet and the
    devices)"""
    store = Store(str(path))
    fleet, devices = stuck_fleet(store, cured=False, error=error)
    change(devices, error, away)
    fleet.bluetooth = BluetoothConfig(reboot_command=("reboot",))
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(0))
    await run_for(fleet, svc, seconds, *(
        (at, lambda what=what: what(fleet, devices)) for at, what in then))
    store.close()
    return ran[0][0] if ran else None


async def test_the_pi_is_not_rebooted_within_2_hours_after_anything_was_heard(tmp_path):
    def heard(fleet, devices):  # the charger is not, but another device
        for_one_poll(fleet, devices[2], OUT_OF_REACH)

    at = await first_reboot(tmp_path / "0.db")
    lately = await first_reboot(tmp_path / "1.db", ((at - 90) * 60, heard))
    before = await first_reboot(tmp_path / "2.db", ((at - 180) * 60, heard))
    assert before == pytest.approx(at, abs=3) and lately > at + 60


async def test_a_reading_counts_as_heard(tmp_path):
    """So the reboot comes in the second round, not in the first."""
    at = await first_reboot(tmp_path / "x.db", (
        7 * 3600, lambda _fleet, devices: change(devices, AWAY)), away=False)
    assert at - 7 * 60 == pytest.approx(135, abs=6)


async def test_what_counts_is_the_last_that_was_heard(tmp_path):
    """The last reading is 2 hours old when the reboot is due, but others were heard lately."""
    def heard(fleet, devices):
        for_one_poll(fleet, devices[2], OUT_OF_REACH)

    def gone(_fleet, devices):
        change(devices, AWAY)

    at = await first_reboot(tmp_path / "0.db", (7 * 3600, gone), away=False)
    later = await first_reboot(
        tmp_path / "1.db", (7 * 3600, gone), ((at - 20) * 60, heard), away=False)
    assert later > at + 60


async def test_readings_that_last_make_the_next_problem_a_new_one(store):
    """It is urgent at its second step, though the last urgent message is not a day old."""
    fleet, devices = stuck_fleet(store, cured=False)
    svc = fleet.build()
    back, again = 3 * 3600, 11 * 3600
    await run_for(fleet, svc, 24 * 3600, (back, lambda: change(devices, AWAY, False)),
                  (again, lambda: change(devices, AWAY)))
    alerts = [e for e in fleet.rec.events if e.key == "bluetooth_recovery"]
    assert [(e.tier, e.kind) for e in alerts] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised"), (Tier.WARNING, "cleared"),
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised")]
    assert alerts[4].wall - WALL0 - 1000 == pytest.approx(again + 75 * 60, abs=600)


async def test_restarts_of_the_service_do_not_make_the_steps_more_frequent(tmp_path):
    """It ends every 40 minutes while Bluetooth is stuck, for 2 days."""
    store = file_store(tmp_path)
    fleet, devices = stuck_fleet(store, cured=False)
    for _ in range(2 * DAY // 2400):
        await fleet.run(2400, shutdown=False)
    began = [b for b, _ in fleet.adapter.cycles]
    assert 8 <= len(began) <= 10 and began[1] - began[0] >= 3600
    assert min(b - a for a, b in zip(began[3:], began[4:], strict=False)) >= 21600
    # readings that last, and the next silence is a new one
    change(devices, AWAY, away=False)
    await fleet.run(LASTS, shutdown=False)
    assert store.get_state("recovery") == "0"
    change(devices, AWAY)
    at = fleet.vt.now - 1000
    await fleet.run(2400, shutdown=False)
    assert fleet.adapter.cycles[-1][0] - at < 1200
    store.close()


def sticks_again(fleet, devices, after_s):
    """Each step helps, but only for so long."""
    def cure():
        change(devices, AWAY, away=False)

        async def later():
            await fleet.vt.sleep(after_s)
            change(devices, AWAY)

        asyncio.get_running_loop().create_task(later())

    fleet.adapter.cure = cure
    return cure


@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("minutes", [3, 20, 120, 300])
async def test_an_adapter_that_sticks_again_and_again_is_one_problem(store, minutes, command):
    fleet, devices = stuck_fleet(store, cured=False)
    cure = sticks_again(fleet, devices, minutes * 60)
    if command:
        fleet.bluetooth = BluetoothConfig(recovery_command=("command",))
    svc, done = fleet.build(), []

    def run():
        done.append(fleet.vt.now)
        cure()
        return Process(0)

    commands(svc, fleet.vt, run)
    await run_for(fleet, svc, 3 * DAY)
    # once a day, and never that it is over
    assert [tier for _, tier, _ in told(fleet)] == [Tier.WARNING, *[Tier.URGENT] * 3]
    assert {kind for _, _, kind in told(fleet)} <= {"raised", "returned"}
    cycles = len(fleet.adapter.cycles)
    assert abs(cycles - len(done)) <= 1 if command else not done
    # not more often than once an hour, and not later than needed where readings last longer
    assert cycles <= 3 * 24
    if minutes >= 120:
        assert cycles + len(done) >= 3 * DAY / (minutes * 60 + 20 * 60) - 1


async def test_a_relapse_shows_what_was_tried_and_readings_that_last_end_it(store):
    fleet, devices = stuck_fleet(store, cured=False)
    svc, seen = fleet.build(), []
    sticks_again(fleet, devices, 3600)

    def look():
        seen.append(svc.alerts.active()[0])

    def cure_for_good():
        fleet.adapter.cure = lambda: change(devices, AWAY, away=False)

    # stuck from the start, a step at 15 min, and again at 1:15, with a step at 1:30
    await run_for(fleet, svc, 9 * 3600, (1800, look), (4000, cure_for_good), (3 * 3600, look))
    assert len(fleet.adapter.cycles) == 2
    assert [a["tier"] for a in seen] == ["warning"] * 2
    assert "Readings are back, for 14 min so far" in seen[0]["message"]
    assert seen[1]["message"].endswith("Bluetooth switched off and on (2 times)")
    assert [(t, k) for _, t, k in told(fleet)] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised"), (Tier.WARNING, "cleared")]
    assert svc.alerts.active() == [] and store.get_state("recovery") in (None, "0")


async def test_a_restart_of_the_service_does_not_end_a_relapse(tmp_path):
    """Nor does it begin the time anew for which the readings must last."""
    store = file_store(tmp_path)
    fleet, devices = stuck_fleet(store, cured=True)
    await fleet.run(1800, shutdown=False)
    for _ in range(5):
        await fleet.run(3600, shutdown=False)
        assert len(told(fleet)) == 1 and fleet.svc.alerts.active()
    await fleet.run(3600, shutdown=False)
    assert [k for _, _, k in told(fleet)] == ["raised", "cleared"]
    store.close()


async def test_a_battery_that_is_away_does_not_end_the_round_while_another_one_reads(store):
    fleet, devices = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(recovery_command=("command",))
    sticks_again(fleet, devices[1:], 1800)
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(0))
    await run_for(fleet, svc, 2 * 3600,
                  (1100, lambda: change(devices[:1], OUT_OF_REACH)),
                  (2600, lambda: change(devices[:1], AWAY)))
    assert len(fleet.adapter.cycles) == 1 and len(ran) == 1


@pytest.mark.parametrize("minutes", [6, 12, 24])
async def test_a_service_that_restarts_often_still_restarts_a_stuck_adapter(tmp_path, minutes):
    store = file_store(tmp_path)
    fleet, devices = stuck_fleet(store, cured=False)
    change(devices, AWAY, away=False)
    await fleet.run(minutes * 60, shutdown=False)
    change(devices, AWAY)
    for _ in range(6 * 60 // minutes):
        await fleet.run(minutes * 60, shutdown=False)
    began = [round(b / 60) for b, _ in fleet.adapter.cycles]
    assert 15 <= began[0] - minutes <= 15 + 2 * minutes and 3 <= len(began) <= 4
    assert [(t, k) for _, t, k in told(fleet)] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised")]
    store.close()


@pytest.mark.parametrize("name", ["b", "c"])
@pytest.mark.parametrize("minutes", [6, 24])
async def test_a_service_that_restarts_often_still_tells_of_a_silent_device(
        tmp_path, name, minutes):
    store, writes = file_store(tmp_path), []
    fleet = Fleet(store)
    fleet.battery("a")
    device = Scripted(
        fleet, fleet.battery("b") if name == "b" else fleet.charger("c"), away=False)
    set_state = store.set_state

    def save(key, value, *, durable=False):
        if key.startswith("silent_since"):
            writes.append((key, value))
        set_state(key, value, durable=durable)

    store.set_state = save
    await fleet.run(minutes * 60, shutdown=False)
    writes.clear()  # the first readings ever
    device.away = True
    for _ in range(4 * 60 // minutes):
        await fleet.run(minutes * 60, shutdown=False)
    raised = [e for e in fleet.rec.events if e.kind == "raised" and "silent" in e.key]
    late = [round((e.wall - WALL0 - device.good[-1]) / 60) for e in raised]
    assert late[0] in (30, 31) and "data for 3" in raised[0].message
    if name == "b":
        assert late[1] in (120, 121) and "data for 2 hours" in raised[1].message
    assert len(writes) == 1  # one when it began
    device.away = False
    await fleet.run(900, shutdown=False)
    assert len(writes) == 2 and device.good
    events = len(fleet.rec.events)
    device.away = True  # the next silence is a new one
    await fleet.run(1500, shutdown=False)
    assert len(fleet.rec.events) == events
    fleet.boot = "boot-2"  # its clock says nothing about that of this one
    await fleet.run(1500, shutdown=False)
    assert len(fleet.rec.events) == events
    store.close()


@pytest.mark.parametrize("saved", [
    "x", "[]", '{"since": "x", "boot": "boot-1"}', '{"since": 1e9, "boot": "boot-1"}',
    '{"since": -5, "boot": "boot-1"}', '{"boot": "boot-1"}', "none"])
async def test_a_saved_silence_that_makes_no_sense_does_not_count(store, saved):
    store.set_state("silent_since:a", saved)
    fleet = Fleet(store)
    Scripted(fleet, fleet.battery("a"))
    await fleet.run(1500, shutdown=False)
    assert fleet.rec.events == []


def told(fleet):
    """(hours, tier, kind) of each message about it"""
    return [(round((e.wall - WALL0 - 1000) / 3600, 1), e.tier, e.kind)
            for e in fleet.rec.events if e.key == "bluetooth_recovery"]


async def shown(fleet, seconds):
    """The time in the next run at which the fault is on the page, with its tier."""
    svc, stop, seen = fleet.build(), asyncio.Event(), []

    async def body():
        task, began = asyncio.create_task(svc.run(stop)), fleet.vt.now
        for _ in range(seconds // 30):
            await fleet.vt.sleep(30)
            if not seen and (active := svc.alerts.active()):
                seen.append((fleet.vt.now - began, active[0]["key"], active[0]["tier"]))
        stop.set()
        await task

    await fleet.vt.drive(body())
    return seen


@pytest.mark.parametrize("command", [False, True])
async def test_a_restart_in_a_pause_does_not_hide_the_fault(tmp_path, command):
    """It is there again as soon as it is certain, as urgent as it was, without a message."""
    store = file_store(tmp_path)
    fleet, devices = stuck_fleet(store, cured=False)
    if command:
        fleet.bluetooth = BluetoothConfig(recovery_command=("no such program",))
    await fleet.run(9 * 3600, shutdown=False)
    before = told(fleet)
    assert [(t, k) for _, t, k in before] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised")]
    [(at, key, tier)] = await shown(fleet, 15 * 3600)
    assert 100 <= at <= 300 and (key, tier) == ("bluetooth_recovery", "urgent")
    assert told(fleet) == before  # the last message is less than a day old
    [alert] = fleet.svc.alerts.active()
    assert "for more than" in alert["message"]
    assert "before the service was restarted" in alert["message"]
    await shown(fleet, 3 * 3600)
    [again] = told(fleet)[2:]
    assert again[1] is Tier.URGENT and 24 <= again[0] - before[1][0] <= 25.5
    change(devices, AWAY, away=False)
    await fleet.run(300, shutdown=False)  # in a run that has not shown it yet
    [alert] = fleet.svc.alerts.active()
    assert alert["tier"] == "warning" and "Readings are back" in alert["message"]
    assert len(told(fleet)) == 3
    await fleet.run(LASTS, shutdown=False)
    assert told(fleet)[-1][1:] == (Tier.WARNING, "cleared") and len(told(fleet)) == 4
    await fleet.run(300, shutdown=False)
    assert len(told(fleet)) == 4
    store.close()


async def test_after_one_step_the_next_one_is_the_second_also_in_the_next_run(tmp_path):
    store = file_store(tmp_path)
    fleet, _ = stuck_fleet(store, cured=False)
    await fleet.run(1200, shutdown=False)
    [(at, _, tier)] = await shown(fleet, 1800)
    assert 100 <= at <= 300 and tier == "warning" and len(told(fleet)) == 1
    await fleet.run(3 * 3600, shutdown=False)
    assert [(t, k) for _, t, k in told(fleet)] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised")]
    store.close()


async def test_many_restarts_give_one_urgent_message_a_day(tmp_path):
    store = file_store(tmp_path)
    fleet, _ = stuck_fleet(store, cured=False)
    for _ in range(4 * DAY // (5 * 3600)):
        await fleet.run(5 * 3600, shutdown=False)
    urgent = [at for at, tier, _ in told(fleet) if tier is Tier.URGENT]
    assert len(urgent) == 4 and min(
        b - a for a, b in zip(urgent, urgent[1:], strict=False)) >= 23.9
    store.close()


async def test_a_restart_while_the_devices_are_away_shows_that_and_sends_nothing(tmp_path):
    store = file_store(tmp_path)
    fleet, devices = stuck_fleet(store, cured=False)
    await fleet.run(2 * 3600, shutdown=False)
    before = told(fleet)
    change(devices, OUT_OF_REACH)
    for _ in range(3):
        [(at, _, tier)] = await shown(fleet, 30 * 3600)
        assert at <= 120 and tier == "warning"
        assert "out of range or off" in fleet.svc.alerts.active()[0]["message"]
    assert told(fleet) == before
    store.close()


async def test_a_state_from_before_a_boot_does_not_count_later_in_that_boot(tmp_path):
    """The Pi was off, all worked, and the service restarts when it has been up for longer than
    it had been at the last step."""
    store = file_store(tmp_path)
    fleet, devices = stuck_fleet(store, cured=False)
    await fleet.run(20 * 3600, shutdown=False)
    began, up = len(fleet.adapter.cycles), fleet.vt.now
    fleet.boot, fleet.vt.now = "boot-2", 1000.0
    change(devices, AWAY, away=False)
    await fleet.run(600, shutdown=False)
    fleet.vt.now = up + 1800
    change(devices, AWAY)
    at = fleet.vt.now - 1000
    await fleet.run(1200, shutdown=False)
    assert 900 <= fleet.adapter.cycles[began][0] - at <= 1000
    store.close()


async def test_a_state_that_cannot_be_read_says_nothing_of_a_reboot(tmp_path):
    store = file_store(tmp_path)
    store.set_state("recovery", "nonsense")
    fleet, devices = stuck_fleet(store, cured=False)
    await fleet.run(1200, shutdown=False)
    assert [(t, k) for _, t, k in told(fleet)] == [(Tier.WARNING, "raised")]
    store.set_state("recovery", "nonsense")
    change(devices, AWAY, away=False)
    await fleet.run(300, shutdown=False)
    assert len(told(fleet)) == 1 and store.get_state("recovery") == "0"
    store.close()


async def polls(fleet, svc, *names):
    for name in names:
        await svc.devices[name].poll()


@pytest.mark.parametrize("read", [False, True])
async def test_a_reading_ends_the_evidence_from_before(store, read):
    fleet, (_, _, c) = stuck_fleet(store, cured=False, error=CONNECT_FAILED)
    c.error, c.away = OUT_OF_REACH, not read

    async def body():
        svc = fleet.build()
        for _ in range(3):
            await polls(fleet, svc, "a")
            await fleet.vt.sleep(300)
        await polls(fleet, svc, "c")
        await polls(fleet, svc, "a")
        await fleet.vt.sleep(1000)
        await svc._restarter.check()
        assert len(fleet.adapter.cycles) == (not read)

    await fleet.vt.drive(body())


async def test_an_absence_before_the_last_reading_does_not_count(store):
    """3 failed polls are enough again, as the silence is only as old as they are."""
    fleet, (a, _, c) = stuck_fleet(store, cured=False, error=OUT_OF_REACH)
    c.away = False

    async def body():
        svc = fleet.build()
        await polls(fleet, svc, "a", "c")
        a.error = CONNECT_FAILED
        for _ in range(3):
            await polls(fleet, svc, "a")
            await fleet.vt.sleep(200)
        await fleet.vt.sleep(400)
        await svc._restarter.check()
        assert len(fleet.adapter.cycles) == 1

    await fleet.vt.drive(body())


async def test_bluetooth_that_stayed_off_is_switched_on_every_minute_until_it_works(store):
    fleet, devices = stuck_fleet(store, cured=True)
    adapter = fleet.adapter
    adapter.works = False
    svc = fleet.build()
    await run_for(fleet, svc, 3000, (1500, lambda: setattr(adapter, "works", True)))
    assert len(adapter.cycles) == 1 and not adapter.off
    tries = [t for t in adapter.tries if t > adapter.cycles[0][1]]
    assert 9 <= len(tries) <= 11 and 1500 <= tries[-1] <= 1560  # and not after that
    assert all(d.good[0] - 1000 - tries[-1] <= 30 for d in devices)


@pytest.mark.parametrize(("recover", "fails"), [(True, False), (True, True), (False, False)])
async def test_bluetooth_left_off_by_an_earlier_run_is_switched_on_at_the_start(
        store, recover, fails):
    fleet, devices = stuck_fleet(store, cured=True)
    fleet.bluetooth, fleet.adapter.off = BluetoothConfig(recover=recover), True
    switch_on = fleet.adapter.switch_on

    async def first_fails():
        if not fleet.adapter.tries:
            fleet.adapter.tries.append(0)
            raise RuntimeError("boom")
        return await switch_on()

    if fails:
        fleet.adapter.switch_on = first_fails
    await fleet.run(600, shutdown=False)
    assert fleet.adapter.off is not recover
    assert len(fleet.adapter.tries) == recover + fails
    assert fleet.adapter.cycles == []
    if recover:
        assert devices[0].good[0] - 1000 <= (100 if fails else 10)


async def ready_to_restart(fleet):
    """The step is due, and no loop runs."""
    svc = fleet.build()
    for _ in range(4):
        for m in svc.devices.values():
            await m.poll()
        await fleet.vt.sleep(300)
    return svc


async def test_what_changes_while_the_radio_gets_free_counts(store):
    fleet, _ = stuck_fleet(store, cured=False)

    async def body():
        for what in ("a reading", "a stop", "nothing"):
            svc = await ready_to_restart(fleet)
            async with svc._rt.radio.slot("other"):
                check = asyncio.create_task(svc._restarter.check())
                await fleet.vt.sleep(10)
                assert svc._restarter.pausing
                if what == "a reading":
                    svc.devices["a"].answered_at = fleet.vt.now
                elif what == "a stop":
                    svc._rt.stop.set()
            await check
            assert len(fleet.adapter.cycles) == (what == "nothing"), what

    await fleet.vt.drive(body())


async def test_no_check_while_the_service_is_stopping(store, monkeypatch):
    fleet, _ = stuck_fleet(store, cured=False)

    async def body():
        svc = await ready_to_restart(fleet)
        svc._rt.stop.set()
        monkeypatch.setattr(Radio, "paused", None)  # nor is the radio closed
        await svc._restarter.check()

    await fleet.vt.drive(body())
    assert fleet.adapter.cycles == []


async def test_the_pause_counts_as_progress_only_as_long_as_it_was(store):
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.adapter.seconds = 200

    async def body():
        svc = await ready_to_restart(fleet)
        a, b = svc.devices["a"], svc.devices["b"]
        a.progress_at, b.progress_at = fleet.vt.now - 700, fleet.vt.now - 10
        await svc._restarter.check()
        assert (fleet.vt.now - a.progress_at, fleet.vt.now - b.progress_at) == (700, 10)

    await fleet.vt.drive(body())


@pytest.mark.parametrize("fails", [False, True])
async def test_the_reboot_needs_its_count_on_the_disk(tmp_path, monkeypatch, fails):
    store, saved = file_store(tmp_path), []
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(reboot_command=("reboot",))
    svc, set_state = fleet.build(), store.set_state

    def reboots():
        return [(json.loads(v)["reboots"], *rest) for v, *rest in saved if '"reboots": 1' in v]

    def save(key, value, *, durable=False):
        if key == "recovery":
            saved.append((value, durable, len(ran)))
            if fails:
                raise sqlite3.OperationalError("disk I/O error")
        set_state(key, value, durable=durable)

    monkeypatch.setattr(store, "set_state", save)
    ran = commands(svc, fleet.vt, lambda: Process(0))
    await run_for(fleet, svc, 12 * 3600)
    assert reboots()[0] == (1, True, 0)
    if fails:
        assert ran == []
    else:
        assert [c for _, c, _ in ran] == [("reboot",)]
    store.close()


async def test_one_message_after_each_reboot_that_did_not_help(tmp_path):
    store = file_store(tmp_path)
    store.set_state("recovery", "2")
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(reboot_command=("reboot",))
    await fleet.run(5 * 3600, shutdown=False)
    [alert] = [e for e in fleet.rec.events if e.key == "bluetooth_recovery"]
    assert (alert.tier, alert.kind) == (Tier.URGENT, "raised")
    store.close()


async def test_the_command_comes_second_and_says_so_when_it_is_not_allowed(store):
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(recovery_command=("systemctl", "restart", "bluetooth"))
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(
        1, b"Failed to restart: Interactive authentication required. AA:BB:CC:DD:EE:01"))
    await run_for(fleet, svc, DAY)
    assert len(ran) == 6 and len(fleet.adapter.cycles) == 6  # a day
    assert ran[0][0] == pytest.approx(30, abs=3)
    assert ran[0][1] == ("systemctl", "restart", "bluetooth")
    last = svc.bluetooth["last"]
    assert last["step"] == "command" and "polkit rule is not installed" in last["error"]
    second = fleet.raised("bluetooth_recovery")[1]
    assert second.tier is Tier.URGENT and second.message.endswith(
        "Tried: Bluetooth switched off and on, command failed")
    told = [e.message for e in fleet.rec.events if e.key.startswith("bluetooth")]
    assert any("polkit" in m for m in told) and not any("AA:BB" in m for m in told)


async def test_a_command_that_hangs_is_ended_and_the_service_goes_on(store):
    fleet, devices = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(recovery_command=("x",))
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(None))
    await run_for(fleet, svc, 2400)
    [(at, _, process)] = ran
    assert process.killed and svc.bluetooth["last"]["error"] == "it was ended after 60 s"
    assert devices[0].since(1000 + at * 60 + 60)


async def test_a_command_that_cannot_be_started_is_only_reported(store):
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(recovery_command=("no such program",))
    svc = fleet.build()

    async def start(*_command, **_kw):
        raise FileNotFoundError("no such program")

    svc._restarter._start_process = start
    await run_for(fleet, svc, 2400)
    assert "could not be started" in svc.bluetooth["last"]["error"]


async def test_reboots_are_counted_before_they_are_done(tmp_path):
    path, waits = str(tmp_path / "x.db"), []
    for _ in range(3):
        store = Store(path)
        fleet, _ = stuck_fleet(store, cured=False)
        fleet.vt.now = 1000.0  # the Pi has just booted
        fleet.bluetooth = BluetoothConfig(reboot_command=("systemctl", "reboot"))
        svc, seen = fleet.build(), []

        def make(store=store, fleet=fleet, seen=seen):
            seen.append((fleet.vt.now / 3600, json.loads(store.get_state("recovery"))))
            return Process(0)

        commands(svc, fleet.vt, make)
        await run_for(fleet, svc, 40 * 3600)
        waits.append(seen[0])
        store.close()
        # as if the reboot had happened at once
        with Store(path)._db as db:
            db.execute("UPDATE state SET value = ? WHERE key = 'recovery'",
                       (json.dumps(seen[0][1]),))
    assert [saved["reboots"] for _, saved in waits] == [1, 2, 3]
    assert waits[0][0] >= 6 and waits[1][0] >= 12 and waits[2][0] >= 24

    store = Store(path)  # and now it helps
    fleet, devices = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(reboot_command=("systemctl", "reboot"))
    for d in devices:
        d.away = False
    await fleet.run(LASTS, shutdown=False)
    assert store.get_state("recovery") == "0"
    assert [e.kind for e in fleet.rec.events if e.key == "bluetooth_recovery"] == ["cleared"]
    store.close()


async def test_no_reboot_if_its_count_cannot_be_saved(store):  # it is in memory
    fleet, _ = stuck_fleet(store, cured=False)
    fleet.bluetooth = BluetoothConfig(reboot_command=("systemctl", "reboot"))
    svc = fleet.build()
    ran = commands(svc, fleet.vt, lambda: Process(0))
    await run_for(fleet, svc, 12 * 3600)
    assert ran == [] and len(fleet.adapter.cycles) >= 4  # that needs no database
    assert svc.bluetooth["last"]["step"] in ("reboot", "power")
    assert "restart of the Pi left out" in fleet.svc.alerts.active()[-1]["message"]


async def test_the_radio_lets_nobody_in_while_it_is_paused():
    vt = VirtualTime()
    radio, order = Radio(2, vt.sleep), []

    async def use(name, seconds):
        async with radio.slot(name):
            order.append((name, vt.now - 1000))
            await vt.sleep(seconds)

    async def body():
        first = asyncio.create_task(use("a", 30))
        await vt.sleep(1)
        async with radio.paused(120) as free:
            assert free and vt.now == 1030
            second = asyncio.create_task(use("b", 200))
            await vt.sleep(50)
        await vt.sleep(1)
        async with radio.paused(120) as free:
            assert not free and vt.now == 1080 + 1 + 120
        await asyncio.gather(first, second)
        async with radio.paused(120) as free:
            assert free
        await use("c", 1)

    await vt.drive(body())
    assert order == [("a", 0), ("b", 80), ("c", 280)]


async def outage(fleet, scans_fail):
    """All devices away for an hour after they were read, then back. The devices, and how long
    after that each one gave its first reading."""
    error = ScanFailed("scan failed: org.bluez.Error.NotReady") if scans_fail else AWAY
    devices = {n: Scripted(fleet, fleet.battery(n) if n < "c" else fleet.charger(n), away=False,
                           seconds=0.1 if scans_fail else 20.0, error=error)
               for n in ("a", "b", "c", "d")}
    svc, stop = fleet.build(), asyncio.Event()

    def pass_on(name):  # a scan for one device hears the others
        read = fleet.drivers[name].read

        async def scanning():
            if not devices[name].away:
                for other in devices:
                    if other != name and not devices[other].away:
                        svc.heard(other)
            return await read()

        fleet.drivers[name].read = scanning

    for name in devices:
        pass_on(name)

    async def body():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(100)
        for d in devices.values():
            d.away = True
            await fleet.vt.sleep(200)  # so that they are not all asked at the same times
        await fleet.vt.sleep(3600)
        back = fleet.vt.now
        for d in devices.values():
            d.away = False
        await fleet.vt.sleep(1800)
        stop.set()
        await task
        return back

    back = await fleet.vt.drive(body(), DAY)
    return devices, sorted(next(t for t in d.good if t > back) - back for d in devices.values())


@pytest.mark.parametrize("scans_fail", [False, True])
async def test_after_an_outage_the_first_device_brings_the_others_back(store, scans_fail):
    devices, back = await outage(Fleet(store), scans_fail)
    assert back[-1] - back[0] <= 60 + 5
    assert all(len(d.good) > 15 for d in devices.values())


async def test_being_heard_and_a_restart_of_bluetooth_do_not_add_up(store):
    """All are woken by the restart; what is heard in the scans after it asks for no more."""
    fleet = Fleet(store)
    devices = [Scripted(fleet, fleet.charger(n), error=ScanFailed("scan failed: x"), seconds=0.1)
               for n in ("c", "d")]
    fleet.battery("b", seconds=0.1)
    Scripted(fleet, fleet.drivers["b"], error=ScanFailed("scan failed: x"), seconds=0.1)
    fleet.adapter = Stuck(fleet, devices)
    svc, stop = fleet.build(), asyncio.Event()

    async def body():
        task = asyncio.create_task(svc.run(stop))
        while not fleet.adapter.cycles:
            await fleet.vt.sleep(1)
        at = fleet.vt.now
        for _ in range(300):
            svc.heard("c")
            svc.heard("d")
            await fleet.vt.sleep(1)
        stop.set()
        await task
        for d in devices:
            assert 5 <= len(d.since(at - 2)) <= 6  # once at once, then once a minute

    await fleet.vt.drive(body(), DAY)


async def test_scans_that_failed_are_no_sign_that_a_device_was_found(store):
    """They were heard no more than one that is away; the adapter works again."""
    fleet = Fleet(store)
    devices = [Scripted(fleet, fleet.battery(name), error=ScanFailed("scan failed: x"))
               for name in ("a", "b")]
    fleet.adapter = Stuck(fleet)
    svc = fleet.build()
    await run_for(fleet, svc, 1200, (600, lambda: change(devices, OUT_OF_REACH)))
    assert fleet.adapter.cycles == [] and fleet.svc.bluetooth["state"] == "away"


# --- a battery that has not been read since the start ---------------------------------------

async def test_a_battery_never_read_is_asked_less_often_after_6_hours(store):
    fleet = Fleet(store)
    battery = Scripted(fleet, fleet.battery("b", [bat(45, on=False)]), error=OUT_OF_REACH)
    svc = fleet.build()
    found = DAY + 100
    await run_for(fleet, svc, DAY + 3600, (found, lambda: change([battery], None, away=False)))
    first = 1000 + 6 * 3600
    assert len([t for t in battery.asked if t < first]) >= 359
    assert len([t for t in battery.asked if first <= t < 1000 + DAY]) <= 18 * 4 + 1
    # it is found within 15 minutes, and then read and controlled in the same poll
    assert battery.good[0] - 1000 - found <= 900 + 5
    assert fleet.drivers["b"].writes == [True]
    assert battery.good[1] - battery.good[0] <= 60


async def test_a_battery_never_read_is_asked_as_soon_as_it_is_heard(store):
    fleet = Fleet(store)
    battery = Scripted(fleet, fleet.battery("b", [bat(45, on=False)]), error=OUT_OF_REACH)
    svc, heard = fleet.build(), []

    def back():
        # right after a poll, so that the next one is far away
        change([battery], None, away=False)
        heard.append(fleet.vt.now)
        svc.heard("b")

    def then():
        async def soon():
            count = len(battery.asked)
            while len(battery.asked) == count:
                await fleet.vt.sleep(1)
            await fleet.vt.sleep(120)
            back()
        asyncio.get_running_loop().create_task(soon())

    await run_for(fleet, svc, 9 * 3600, (8 * 3600, then))
    assert battery.good[0] - heard[0] <= 5
    assert fleet.drivers["b"].writes == [True]
