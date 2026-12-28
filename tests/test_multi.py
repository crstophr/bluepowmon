"""Many batteries and chargers at once: scaling, isolation, control per battery.

Runs the real service loops on virtual time, so hours of polling take a moment.
"""
import asyncio
import heapq
import itertools
from collections import defaultdict
from dataclasses import replace

import httpx
import pytest

from bluepowmon import notify, service
from bluepowmon.adapter import NoAdapter
from bluepowmon.alerts import Tier
from bluepowmon.config import Config, ControlConfig, Device, NotifyConfig, PollConfig
from bluepowmon.drivers import DeviceConfig, DeviceNotFound, DriverError, normal_address
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.notify import Dispatcher
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.service import Service
from bluepowmon.store import Store

WALL0 = 1_800_000_000.0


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
                     control=self.control)
        self.svc = Service(
            cfg, self.drivers, self.store,
            Dispatcher(self.store, [self.rec], wall=self.vt.wall, mono=self.vt.mono),
            mono=self.vt.mono, wall=self.vt.wall, sleep=self.vt.sleep,
            http=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
            adapter=self.adapter)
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

AWAY = DeviceNotFound("device not found in 20 s")
DAY = 86400


class Scripted:
    """Makes a fake answer or not as ``away`` says, and notes when it is asked."""

    def __init__(self, fleet, driver, away=True, seconds=20.0, error=AWAY):
        self.asked, self.good, self.away = [], [], away
        read = driver.read

        async def asked():
            self.asked.append(fleet.vt.now)
            driver.seconds = seconds if self.away else 5.0
            if self.away:
                await fleet.traffic.call(driver.address, seconds)
                raise error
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
        [event] = fleet.raised(key)
        late = event.wall - WALL0 - silent.good[-1] - after
        assert event.device == device and 0 <= late <= 90, key  # looked at once a minute, as ever
        assert event.message.endswith(f"data for {after // 60} min")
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
