"""What the service offers to a control API: operations, polls on request, options
changed while running, and a shutdown that respects all of it.

Uses the fleet of test_multi.py: the real loops on virtual time.
"""
import asyncio
import json
import logging
import sqlite3
from dataclasses import replace

import pytest
from test_multi import STORAGE, Fleet, Recorder, bat, slow

from bluepowmon import monitor as monitor_module
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import ControlConfig
from bluepowmon.controller import Mode
from bluepowmon.drivers import DriverError
from bluepowmon.drivers.fake import FakeBattery
from bluepowmon.monitor import DeviceBusy
from bluepowmon.readings import ColdLimits
from bluepowmon.store import Store

DRY = replace(STORAGE, allow_writes=False)
OFF = {"charging": "off"}


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


@pytest.fixture
def fleet(store):
    return Fleet(store)


async def running(fleet, body, shutdown=True):
    """Run body(svc, stop) while the service runs, then stop it."""
    svc, stop = fleet.build(), asyncio.Event()

    async def whole():
        task = asyncio.create_task(svc.run(stop))
        await fleet.vt.sleep(0)
        try:
            await body(svc, stop)
        finally:
            stop.set()
            await task
            if shutdown:
                await svc.shutdown()

    await fleet.vt.drive(whole(), 100_000)
    return svc


async def hold(fleet, monitor, seconds, log=None):
    """An operation of one driver call."""
    async with monitor.operation():
        await monitor.call(fleet.traffic.call(monitor.device.config.address, seconds))
        if log is not None:
            log.append(monitor.name)


def events(store, key):
    return [e for e in store.events(0, 1000) if e["key"] == key]


# --- operations -----------------------------------------------------------------------

async def test_a_poll_and_an_operation_never_overlap(fleet):
    a, b = fleet.battery("a"), fleet.battery("b")
    done = []

    async def body(svc, stop):
        for _ in range(20):
            await hold(fleet, svc.devices["a"], 35, done)
            await fleet.vt.sleep(3)

    await running(fleet, body)
    assert len(done) == 20 and a.reads >= 10
    assert not fleet.traffic.shared_overlap
    assert b.reads >= 12  # 760 s: never held up


async def test_an_operation_on_one_device_does_not_hold_up_another(fleet):
    a, b = fleet.battery("a"), fleet.battery("b")

    async def body(svc, stop):
        await fleet.vt.sleep(20)
        work = asyncio.create_task(hold(fleet, svc.devices["a"], 300))
        await fleet.vt.sleep(1)
        async with svc.devices["b"].operation():
            pass
        await fleet.vt.sleep(250)
        assert a.reads == 1 and b.reads >= 5
        await work

    await running(fleet, body)


async def test_a_second_operation_is_refused_at_once(fleet):
    fleet.battery("b")
    m = fleet.build().devices["b"]

    async def refused():
        before = fleet.vt.now
        with pytest.raises(DeviceBusy):
            async with m.operation():
                pytest.fail("two operations at once")
        assert fleet.vt.now == before

    async def body():
        async with m.lock:  # a poll: the first operation waits
            first = asyncio.create_task(hold(fleet, m, 10))
            await fleet.vt.sleep(1)
            await refused()
        await fleet.vt.sleep(1)  # now the first one holds the device
        await refused()
        await first
        await hold(fleet, m, 1)  # free again

    await fleet.vt.drive(body())


async def test_an_operation_waiting_for_its_turn_is_dropped_when_stopping(fleet):
    fleet.battery("b")
    svc, entered = fleet.build(), []
    m = svc.devices["b"]

    async def body():
        async with m.lock:
            waiting = asyncio.create_task(hold(fleet, m, 1, entered))
            await fleet.vt.sleep(1)
            svc._rt.stop.set()
        with pytest.raises(DeviceBusy, match="stopping"):
            await waiting
        with pytest.raises(DeviceBusy, match="stopping"):
            await hold(fleet, m, 1, entered)

    await fleet.vt.drive(body())
    assert entered == [] and not m.lock.locked()


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("on_radio", [False, True])
async def test_an_operation_that_stops_waiting_leaves_everything_free(
        store, monkeypatch, cancel, on_radio):
    assert monitor_module.OP_WAIT_S == 60
    monkeypatch.setattr(monitor_module, "OP_WAIT_S", 10 if cancel else 0.02)
    fleet = Fleet(store, max_parallel=1)
    fleet.battery("a")
    fleet.battery("b")
    svc = fleet.build()
    m = svc.devices["b"]
    async with svc.devices["a" if on_radio else "b"].exclusive():
        waiting = asyncio.create_task(hold(fleet, m, 1))
        await asyncio.sleep(0.01)
        if cancel:
            waiting.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else DeviceBusy):
            await waiting
    async with asyncio.timeout(1):
        async with m.operation():
            pass


async def test_errors_leave_an_operation_unchanged_and_end_it(fleet):
    fleet.battery("b")
    m = fleet.build().devices["b"]
    for error in (DriverError("x"), TimeoutError("own")):
        with pytest.raises(type(error)) as caught:
            async with m.operation():
                raise error
        assert caught.value is error
    async with m.operation():
        pass


async def test_call_has_the_driver_time_limit(fleet):
    fleet.battery("b")
    svc = fleet.build()
    svc._rt.driver_timeout_s = 0.01
    with pytest.raises(DriverError, match="timed out"):
        async with svc.devices["b"].operation():
            await svc.devices["b"].call(asyncio.Event().wait())


@pytest.fixture
def short(monkeypatch):
    """Real time limits so short that a test can wait for them: 0.7 s an operation."""
    monkeypatch.setattr(monitor_module, "OP_SETTLE_S", 0.0)
    monkeypatch.setattr(monitor_module, "OP_MARGIN_S", 0.1, raising=False)
    build = Fleet.build

    def with_limit(self):
        svc = build(self)
        svc._rt.driver_timeout_s = 0.2
        return svc

    monkeypatch.setattr(Fleet, "build", with_limit)


async def test_a_hung_operation_is_ended_and_gives_everything_back(store, short):
    fleet = Fleet(store, max_parallel=1)
    fleet.battery("a")
    fleet.battery("b")
    svc = fleet.build()
    async with asyncio.timeout(3):
        with pytest.raises(monitor_module.OperationTimeout, match="b: .*took longer"):
            async with svc.devices["b"].operation():
                await asyncio.Event().wait()
        for m in svc.devices.values():
            async with m.operation():
                pass


async def test_the_operation_limit_cannot_cut_off_a_write(store, short):
    fleet = Fleet(store)
    fleet.battery("b")
    m = fleet.build().devices["b"]
    ends = []

    async def call(seconds):
        try:
            await asyncio.sleep(seconds)
            ends.append("done")
        except asyncio.CancelledError:
            ends.append("cut off")
            raise

    async with m.operation():  # the longest there is: every call nearly at its limit
        for _ in range(3):
            await m.call(call(0.17))
    assert ends == ["done"] * 3
    # one that dawdled elsewhere may not start a call that the limit could cut off
    with pytest.raises(DriverError, match="too late"):
        async with m.operation():
            await asyncio.sleep(0.5)
            await m.call(call(0))
    await asyncio.sleep(0)
    assert ends == ["done"] * 3


@pytest.mark.parametrize("hung", ["b", "c"])
async def test_a_hung_operation_does_not_keep_a_battery_from_being_made_safe(
        store, short, hung):
    fleet = Fleet(store, max_parallel=1)
    b = fleet.battery("b", [bat(55, on=False)], seconds=0)
    fleet.charger("c", seconds=0)

    async def hang(m):
        async with m.operation():
            await asyncio.Event().wait()  # not a driver call, so nothing else limits it

    async def body(svc, stop):
        await fleet.vt.sleep(5)
        svc.run_operation(hang(svc.devices[hung]))
        await fleet.vt.sleep(1)
        assert svc.devices[hung].lock.locked()

    async with asyncio.timeout(10):
        await running(fleet, body)
    assert b.writes == [True] and b.closes == 1


# --- request_poll ---------------------------------------------------------------------

async def test_request_poll_says_whether_there_is_a_new_reading(fleet):
    b = fleet.battery("b", [bat(), bat(), DriverError("away")])

    async def body(svc, stop):
        await fleet.vt.sleep(20)
        assert b.reads == 1
        assert await svc.devices["b"].request_poll() is True
        assert b.reads == 2 and svc.devices["b"].last_poll_ok is True
        await fleet.vt.sleep(1)
        assert b.reads == 2  # one poll, not two
        assert await svc.devices["b"].request_poll() is False
        assert b.reads == 3 and svc.devices["b"].last_poll_ok is False

    await running(fleet, body)


async def test_request_poll_does_not_count_a_poll_already_running(fleet):
    b = fleet.battery("b")

    async def body(svc, stop):
        await fleet.vt.sleep(2)  # within the first poll
        assert svc.devices["b"].lock.locked()
        both = await asyncio.gather(*(svc.devices["b"].request_poll() for _ in range(2)))
        assert both == [True, True] and b.reads == 2

    await running(fleet, body)


async def test_request_poll_gives_up(fleet):
    fleet.battery("b")
    m = fleet.build().devices["b"]  # its loop is not running
    assert await m.request_poll(0.01) is False
    assert m._poll_waiters == []


async def test_request_poll_ends_when_the_service_stops(fleet):
    fleet.battery("b")

    async def body(svc, stop):
        m = svc.devices["b"]
        await fleet.vt.sleep(2)
        asked = asyncio.create_task(m.request_poll())
        await fleet.vt.sleep(1)
        stop.set()
        async with asyncio.timeout(5):
            assert await asked is False
            assert await m.request_poll() is False

    await running(fleet, body)


# --- options --------------------------------------------------------------------------

async def test_an_option_reaches_every_copy_of_the_settings(fleet):
    fleet.battery("a")
    fleet.battery("b")

    async def body(svc, stop):
        await fleet.vt.sleep(20)
        a, b = svc.devices["a"], svc.devices["b"]
        polls = fleet.drivers["a"].reads
        svc.set_option("a", "high_soc", 90)
        svc.set_option("a", "low_soc", "70")
        svc.set_option("a", "mode", "travel")
        svc.set_option("a", "alert.soc_low", 27)
        svc.set_option("a", "charging", "on")
        in_config = next(d for d in svc.config.devices if d.name == "a")
        for control in (a.control, a.device.control, a.controller._cfg, in_config.control):
            assert (control.low_soc, control.high_soc, control.mode) == (70, 90, "travel")
            assert control.allow_writes
        assert a.mode is Mode.TRAVEL
        assert a.engine._th["soc_low"] == in_config.alerts["soc_low"] == 27
        assert a.charging == a.controller._charging == "on"
        assert b.control.low_soc == 50 and b.engine._th["soc_low"] == 25
        assert svc.option_overrides() == {"a": {
            "low_soc": 70, "high_soc": 90, "mode": "travel", "alert.soc_low": 27,
            "charging": "on"}}
        await fleet.vt.sleep(6)
        assert fleet.drivers["a"].reads == polls + 1  # woken

        svc.set_option("service", "poll_interval_s", 10)
        svc.set_option("service", "urgent_repeat_s", 600)
        assert svc.config.poll == svc._rt.poll and a.interval_s == 10
        assert svc.config.poll.verify_interval_s == 10
        assert svc.config.notify.urgent_repeat_s == svc._rt.urgent_repeat_s == 600
        assert a.engine._repeat_s == b.engine._repeat_s == 600
        assert a.engine._th["soc_low"] == 27 and a.control.low_soc == 70
        assert svc.config.devices[0].control.low_soc == 70

        for key in ("low_soc", "high_soc", "mode", "alert.soc_low", "charging"):
            svc.set_option("a", key, None)
        svc.set_option("service", "poll_interval_s", None)
        svc.set_option("service", "urgent_repeat_s", None)
        assert svc.option_overrides() == {}
        assert svc.config == svc._file
        assert a.controller._cfg == STORAGE and a.engine._th["soc_low"] == 25

    await running(fleet, body)


async def test_options_survive_a_restart_per_device(store, caplog):
    caplog.set_level(logging.INFO)
    store.set_state("options", json.dumps({"gone": {"low_soc": 1}, "c": {"low_soc": 3}}))
    first = Fleet(store)
    first.battery("a")
    first.battery("b")
    svc = first.build()
    svc.set_option("a", "low_soc", 40)
    svc.set_option("service", "poll_interval_s", 30)
    second = Fleet(store)
    second.battery("a")
    second.battery("b")
    second.charger("c")
    svc = second.build()
    assert svc.devices["a"].control.low_soc == svc.config.devices[0].control.low_soc == 40
    assert svc.devices["b"].control.low_soc == 50
    assert svc._rt.poll.interval_s == 30
    assert svc.option_overrides() == {"service": {"poll_interval_s": 30}, "a": {"low_soc": 40}}
    assert "gone" in caplog.text and "a: options changed" in caplog.text
    svc.set_option("a", "low_soc", None)
    # kept for a device that may come back; what "c", a charger, cannot use is not
    assert json.loads(store.get_state("options")) == {
        "service": {"poll_interval_s": 30}, "gone": {"low_soc": 1}}


@pytest.mark.parametrize("text", ["{", "[]", "3", '{"b": 7, "service": []}',
                                  '{"b": {"low_soc": 99, "nonsense": 1, "charging": []}}'])
async def test_unusable_saved_options_do_not_stop_the_start(store, text):
    store.set_state("options", text)
    fleet = Fleet(store)
    fleet.battery("b")
    svc = fleet.build()
    assert svc.option_overrides() == {} and svc.config == svc._file


@pytest.mark.parametrize(("target", "key", "value"), [
    ("b", "low_soc", 60), ("b", "low_soc", "x"), ("b", "nonsense", 1), ("b", "nonsense", None),
    ("b", "allow_writes", True), ("b", "charging", "maybe"), ("b", "poll_interval_s", 30),
    ("b", "alert.cell_high_sustained", 3.5), ("service", "low_soc", 40),
    ("service", "poll_interval_s", 4), ("c", "charging", "on"), ("gone", "low_soc", 40)])
async def test_a_refused_option_changes_nothing(fleet, store, target, key, value):
    fleet.battery("b")
    fleet.charger("c")
    svc = fleet.build()
    svc.set_option("b", "alert.soc_low", 27)
    before = (svc.config, store.get_state("options"), svc.option_overrides())
    svc.devices["b"].wake.clear()
    with pytest.raises(ValueError):
        svc.set_option(target, key, value)
    assert (svc.config, store.get_state("options"), svc.option_overrides()) == before
    assert not svc.devices["b"].wake.is_set()


async def test_removing_an_option_another_one_needs_is_refused(fleet):
    fleet.battery("b")
    svc = fleet.build()
    svc.set_option("b", "high_soc", 90)
    svc.set_option("b", "low_soc", 80)
    with pytest.raises(ValueError):
        svc.set_option("b", "high_soc", None)
    assert svc.devices["b"].control.high_soc == 90


async def test_an_option_that_cannot_be_saved_changes_nothing(fleet, store, monkeypatch):
    fleet.battery("b")

    async def body(svc, stop):
        await fleet.vt.sleep(20)
        m = svc.devices["b"]
        before = svc.config

        def broken(key, value, **_how):
            raise sqlite3.OperationalError("disk I/O error")

        with monkeypatch.context() as patch:
            patch.setattr(store, "set_state", broken)
            for target, key, value in (("b", "charging", "off"), ("b", "low_soc", 40),
                                       ("service", "poll_interval_s", 30)):
                with pytest.raises(sqlite3.Error):
                    svc.set_option(target, key, value)
        assert svc.config is before and svc.option_overrides() == {}
        assert m.charging == m.controller._charging == "auto"
        assert m.controller._cfg.low_soc == 50 and svc._rt.poll.interval_s == 60

    await running(fleet, body)


def test_a_state_whose_commit_failed_is_not_saved_later(tmp_path):
    path = str(tmp_path / "db")
    store, other = Store(path), sqlite3.connect(path, isolation_level=None)

    # a deferred foreign key makes a real COMMIT fail while its transaction stays open
    store._db.executescript(
        "PRAGMA foreign_keys=ON; CREATE TABLE p (id INTEGER PRIMARY KEY);"
        "CREATE TABLE c (id INTEGER REFERENCES p DEFERRABLE INITIALLY DEFERRED);"
        "CREATE TRIGGER t AFTER INSERT ON state WHEN new.key = 'options' "
        "BEGIN INSERT INTO c VALUES (1); END;")
    with pytest.raises(sqlite3.Error):
        store.set_state("options", "{}")
    store.set_state("alerts", "{}")
    assert other.execute("SELECT key FROM state").fetchall() == [("alerts",)]
    other.close()
    store.close()


async def test_options_know_the_drivers_own_alert_defaults(store):
    class Own(slow(FakeBattery)):
        alert_defaults = {"cell_spread": 0.080, "cell_spread_clear": 0.060}

    def build():
        fleet = Fleet(store)
        fleet.battery("b")
        fleet.drivers["b"] = Own([bat()])
        return fleet.build()

    svc = build()
    # fine against the general clear value of 0.040, but not against this driver's
    with pytest.raises(ValueError, match="cell_spread"):
        svc.set_option("b", "alert.cell_spread", 0.055)
    svc.set_option("b", "alert.cell_spread", 0.070)
    svc.set_option("service", "urgent_repeat_s", 600)
    for s in (svc, build()):
        assert s.devices["b"].engine._th["cell_spread"] == 0.070
        assert s.devices["b"].engine._th["cell_spread_clear"] == 0.060
    store.set_state("options", json.dumps({"b": {"alert.cell_spread": 0.055}}))
    assert build().option_overrides() == {}


async def test_a_new_poll_interval_applies_at_once(fleet):
    b = fleet.battery("b")

    async def body(svc, stop):
        await fleet.vt.sleep(20)
        svc.set_option("service", "poll_interval_s", 10)
        await fleet.vt.sleep(27)  # still within the old interval
        assert b.reads >= 3

    await running(fleet, body)


# --- the charging option --------------------------------------------------------------

async def test_charging_is_refused_in_a_dry_run(store):
    fleet = Fleet(store)
    fleet.battery("dry", control=DRY)
    svc = fleet.build()
    for value in ("on", "off"):
        with pytest.raises(ValueError, match="allow_writes"):
            svc.set_option("dry", "charging", value)
    svc.set_option("dry", "charging", "auto")
    store.set_state("options", json.dumps({"dry": OFF}))  # from before it became one
    assert fleet.build().devices["dry"].charging == "auto"


async def test_restart_with_charging_off_never_sends_on(store):
    # below low_soc is where auto would charge; low_soc 50 -> off ends at 50
    store.set_state("options", json.dumps({"b": OFF}))
    fleet = Fleet(store)
    b = fleet.battery("b", [bat(55, on=False)], replace(STORAGE, mode="travel"),
                      limit_failures=3)
    await fleet.run(900, shutdown=False)
    assert b.limit_reads > 3 and b.reads > 10
    assert b.writes == []


async def test_charging_on_still_obeys_the_cold_rule(fleet):
    b = fleet.battery("b", [bat(55, on=False, temp=1.0)], limits=ColdLimits(2.0, 4.0))

    async def body(svc, stop):
        svc.set_option("b", "charging", "on")
        await fleet.vt.sleep(600)

    await running(fleet, body)
    assert b.reads > 5 and b.writes == []


@pytest.mark.parametrize(("low_soc", "ends_at"), [(50, 50), (10, 20)])
async def test_charging_off_returns_to_auto_when_low(store, low_soc, ends_at):
    fleet = Fleet(store)
    control = replace(STORAGE, mode="travel", low_soc=low_soc)
    b = fleet.battery("b", [bat(ends_at + 1), bat(ends_at + 1), bat(ends_at)], control)

    async def body(svc, stop):
        svc.set_option("b", "charging", "off")
        await fleet.vt.sleep(14)  # first poll and the verifying one are far apart
        assert b.writes == [False]
        await fleet.vt.sleep(300)
        assert b.writes == [False, True]
        assert svc.devices["b"].charging == "auto" and svc.option_overrides() == {}

    await running(fleet, body)
    assert json.loads(store.get_state("options")) == {}
    [note] = events(store, "charging_resumed")
    assert (note["tier"], note["kind"], note["device"]) == ("warning", "note", "b")


async def test_return_to_auto_survives_a_database_that_cannot_be_written(store, monkeypatch):
    fleet = Fleet(store)
    b = fleet.battery("b", [bat(40, on=False)])
    store.set_state("options", json.dumps({"b": OFF}))
    real, failing = store.set_state, [True]

    def set_state(key, value, **how):
        if key == "options" and failing[0]:
            raise sqlite3.OperationalError("disk full")
        real(key, value, **how)

    monkeypatch.setattr(store, "set_state", set_state)

    async def body(svc, stop):
        await fleet.vt.sleep(130)
        assert svc.devices["b"].charging == "auto" and b.writes == [True]
        assert json.loads(store.get_state("options")) == {"b": OFF}
        assert svc.devices["b"].stages.failures.get("poll", 0) == 0
        failing[0] = False
        await fleet.vt.sleep(70)
        assert json.loads(store.get_state("options")) == {}

    await running(fleet, body)
    assert len(events(store, "charging_resumed")) == 1


async def test_an_old_reading_does_not_end_charging_off(fleet):
    fleet.battery("b", [bat(40), DriverError("away")])

    async def body(svc, stop):
        await fleet.vt.sleep(20)
        svc.set_option("b", "charging", "off")
        await fleet.vt.sleep(120)
        assert svc.devices["b"].charging == "off"

    await running(fleet, body)


async def test_shutdown_switches_charging_on_although_the_option_is_off(fleet):
    b = fleet.battery("b", [bat(55)])

    async def body(svc, stop):
        svc.set_option("b", "charging", "off")
        await fleet.vt.sleep(100)
        assert b.writes == [False]

    await running(fleet, body)
    assert b.writes == [False, True]


# --- cold limits changed --------------------------------------------------------------

async def test_forgotten_limits_are_read_again_at_every_poll_until_it_works(fleet):
    b = fleet.battery("b", [bat(55)])

    async def body(svc, stop):
        m = svc.devices["b"]
        await fleet.vt.sleep(20)
        b._limit_failures = 1000
        m._limits_at -= monitor_module.LIMITS_REFRESH_S
        assert await m.request_poll()  # the daily re-read fails: an hour until the next
        assert await m.request_poll()
        assert b.limit_reads == 2
        m.forget_cold_limits()
        assert m.limits == m.controller._limits == ColdLimits(0.0, 2.0)
        await m.request_poll()
        await m.request_poll()
        assert b.limit_reads == 4
        b._limit_failures, b._limits = 0, ColdLimits(5.0, 7.0)
        await m.request_poll()
        await m.request_poll()
        assert b.limit_reads == 5
        assert m.limits == m.controller._limits == ColdLimits(5.0, 7.0)

    await running(fleet, body)


@pytest.mark.parametrize(("temp", "sent"), [(3.0, []), (12.0, [True])])
async def test_no_charge_on_by_limits_known_to_be_old(fleet, temp, sent):
    # raised to 5 C, but the battery does not answer the re-read
    b = fleet.battery("b", [bat(55, on=False, temp=temp)], replace(STORAGE, mode="travel"))
    svc = fleet.build()
    m = svc.devices["b"]

    async def body():
        m.limits = ColdLimits(0.0, 2.0)
        m._limits_at = fleet.vt.now
        m.controller = monitor_module.ChargeController(m.control, m.limits)
        m.forget_cold_limits()
        b._limit_failures = 1000
        await m.poll()
        assert b.writes == sent
        b.writes.clear()
        b._charge_on = False
        await svc.shutdown()
        assert b.writes == sent

    await fleet.vt.drive(body())


async def test_shutdown_right_after_a_change_uses_the_new_limits(fleet):
    b = fleet.battery("b", [bat(55, on=False, temp=3.0)])
    svc = fleet.build()

    async def body():
        await svc.poll_once()
        b._limits = ColdLimits(5.0, 7.0)
        svc.devices["b"].forget_cold_limits()
        await svc.shutdown()

    await fleet.vt.drive(body())
    assert b.writes == [] and svc.devices["b"].controller._limits.trip_c == 5.0


@pytest.mark.parametrize(("failures", "limits", "writes"), [
    (2, ColdLimits(0.0, 2.0), [True]),  # 5 C is warm enough for these
    (2, ColdLimits(6.0, 8.0), []),
    (99, ColdLimits(0.0, 2.0), [])])
async def test_shutdown_tries_again_to_read_changed_limits(fleet, failures, limits, writes):
    b = fleet.battery("b", [bat(55, on=False, temp=5.0)])
    svc = fleet.build()

    async def body():
        await svc.poll_once()
        b._limits, b._limit_failures = limits, b.limit_reads + failures
        svc.devices["b"].forget_cold_limits()
        before = b.limit_reads
        await svc.shutdown()
        assert b.limit_reads == before + 3

    await fleet.vt.drive(body())
    assert b.writes == writes


async def test_waiting_for_changed_limits_is_reported_as_what_it_is(fleet, store):
    b = fleet.battery("b", [bat(55, on=False, temp=5.0)], replace(STORAGE, mode="travel"))

    async def body(svc, stop):
        m = svc.devices["b"]
        async with m.operation():
            b._limit_failures = 1000
            m.forget_cold_limits()
        await fleet.vt.sleep(3000)
        assert b.writes == []
        found = {e["key"]: e for e in store.events(0, 1000)}
        assert not {"charge_on_sent", "unrequested_mos_off", "write_undelivered",
                    "write_failed", "no_charge_current"} & found.keys()
        [note] = events(store, "cold_limit_unread")
        assert note["device"] == "b" and "10 C" in note["message"]
        assert svc.devices["b"].status()["decision"].cold_blocked

        # it answers again: "on" goes out in the first poll that can judge it
        b._limit_failures = 0
        since = b.limit_reads
        while b.limit_reads == since:
            await fleet.vt.sleep(1)
        await fleet.vt.sleep(6)
        assert b.writes == [True]
        assert len(events(store, "charge_on_sent")) == 1

    # limits first read before the operation: the first poll must not send
    b._script._items.insert(0, bat(55, on=True, temp=5.0))
    await running(fleet, body)


async def test_sends_that_failed_before_the_re_read_do_not_delay_charging(fleet):
    # the link is down for writes and limits: retries have slowed to one in 600 s
    b = fleet.battery("b", [bat(55, on=False, temp=12.0)], replace(STORAGE, mode="travel"),
                      write_failures=1000)

    async def body(svc, stop):
        m = svc.devices["b"]
        await fleet.vt.sleep(20)
        async with m.operation():
            b._limit_failures = 1000
            m.forget_cold_limits()
        await fleet.vt.sleep(900)
        assert m.decision.write_undelivered
        b.writes.clear()
        b._limit_failures = b._write_failures = 0
        await fleet.vt.sleep(70)
        assert b.writes == [True]

    await running(fleet, body)


async def test_a_dip_below_the_new_limit_counts_although_it_was_not_known_yet(fleet):
    # raised to 5/7 C; 4 C while it could not be read, 6 C when it could: recovering
    b = fleet.battery("b", [bat(55, on=False, temp=t) for t in (4.0, 6.0, 6.0, 7.0)])
    svc = fleet.build()
    m = svc.devices["b"]
    svc.set_option("b", "mode", "travel")

    async def body():
        m.limits, m._limits_at = ColdLimits(0.0, 2.0), fleet.vt.now
        m.controller = monitor_module.ChargeController(m.control, m.limits)
        m.forget_cold_limits()
        b._limits, b._limit_failures = ColdLimits(5.0, 7.0), 1
        for writes in ([], [], [], [True]):
            await m.poll()
            assert b.writes == writes

    await fleet.vt.drive(body())


@pytest.mark.parametrize("answer", [1, 2])  # the first read, or the one after a change
async def test_limits_read_while_they_are_being_forgotten_do_not_count(fleet, answer):
    b = fleet.battery("b", [bat(55, on=False, temp=3.0)], replace(STORAGE, mode="travel"))
    m = fleet.build().devices["b"]
    b._script._items.insert(0, bat(55, on=True, temp=3.0))
    read = b.read_cold_limits

    async def read_cold_limits():
        old = await read()
        if b.limit_reads == answer:
            m.forget_cold_limits()  # changed after this answer
            b._limits = ColdLimits(5.0, 7.0)
        return old

    b.read_cold_limits = read_cold_limits

    async def body():
        await m.poll()
        if answer == 2:
            m.forget_cold_limits()
        for _ in range(3):
            await m.poll()

    await fleet.vt.drive(body())
    assert b.writes == [] and m.limits == ColdLimits(5.0, 7.0)


# --- alerts and events ----------------------------------------------------------------

async def test_no_alert_when_discharge_was_switched_off_on_purpose(fleet):
    off = replace(bat(), discharge_mos_on=False)
    fleet.battery("b", [bat()] + [off] * 10 + [bat()] + [off])

    async def body(svc, stop):
        m = svc.devices["b"]
        await fleet.vt.sleep(20)
        m.discharge_off_requested = True
        await fleet.vt.sleep(500)
        assert m.discharge_off_requested
        assert fleet.raised("unrequested_mos_off") == []
        await fleet.vt.sleep(600)  # on again in between: this time nobody asked
        assert not m.discharge_off_requested
        assert len(fleet.raised("unrequested_mos_off")) == 1

    await running(fleet, body)


@pytest.mark.parametrize("every", [None, 5, 20, 29])
@pytest.mark.parametrize(("per_minute", "raised"), [(2.0, 1), (0.5, 0)])
async def test_polls_on_request_do_not_hide_a_rising_temperature(
        store, every, per_minute, raised):
    class Warming(slow(FakeBattery)):
        async def read(self):
            r = await super().read()
            return replace(r, cell_temp_c=20 + per_minute * (self.traffic.vt.now - 1000) / 60)

    fleet = Fleet(store)
    fleet.battery("b")
    fleet.drivers["b"] = b = Warming([bat()])
    b.traffic, b.address, b.seconds = fleet.traffic, "b", 1.0

    async def body(svc, stop):
        for _ in range(600 // (every or 600)):
            await fleet.vt.sleep(every or 600)
            if every:
                await svc.devices["b"].request_poll()

    await running(fleet, body)
    assert len(fleet.raised("temp_rising")) == raised


async def test_events_are_stored_once_although_delivery_is_retried(store, monkeypatch):
    class Refusing(Recorder):
        async def send(self, event):
            await super().send(event)
            return len(self.events) > 5

    fleet = Fleet(store, notifier=Refusing())
    fleet.battery("b", [bat(10)])
    real, calls = store.outbox_add, []

    def outbox_add(text):
        calls.append(text)
        if len(calls) < 4:
            raise sqlite3.OperationalError("disk full")
        return real(text)

    monkeypatch.setattr(store, "outbox_add", outbox_add)
    await fleet.run(900)
    assert len([e for e in fleet.rec.events if e.key == "soc_urgent"]) > 1
    [event] = events(store, "soc_urgent")
    assert (event["device"], event["tier"], event["kind"]) == ("b", "urgent", "raised")


async def test_an_event_that_cannot_be_stored_is_still_delivered(fleet, store, monkeypatch):
    def broken(*a):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(store, "add_event", broken)
    b = fleet.battery("b", [bat(10)])
    await fleet.run(300)
    assert len(fleet.raised("soc_urgent")) == 1 and fleet.raised("internal_error") == []
    assert b.reads >= 4


async def test_post_queues_and_never_raises(fleet, store):
    fleet.battery("b")
    svc = fleet.build()
    event = AlertEvent(1.0, "setting_changed", Tier.WARNING, "note", "text", device="b")
    svc.post(event)
    assert store.outbox_count() == 1 and len(events(store, "setting_changed")) == 1
    broken = Store(":memory:")
    broken.close()
    svc.delivery._store = svc._dispatcher._store = broken
    svc.post(event)


async def test_snapshot(store):
    fleet = Fleet(store)
    fleet.control = ControlConfig(allow_writes=True)
    fleet.battery("b", [bat(10)])
    fleet.battery("dry", control=DRY)
    fleet.charger("c", [DriverError("away")])

    async def body(svc, stop):
        first = {name: m.status() for name, m in svc.devices.items()}
        assert first["b"]["last_poll_ok"] is first["b"]["age_s"] is first["b"]["decision"] is None
        await fleet.vt.sleep(100)
        now = {name: m.status() for name, m in svc.devices.items()}
        assert list(now) == ["b", "dry", "c"]
        b = now["b"]
        assert b["reading"].soc == 10 and 0 <= b["age_s"] <= 60
        assert b["limits"] == ColdLimits(0.0, 2.0) and b["decision"].wanted_on
        assert (b["mode"], b["charging"], b["allow_writes"]) == ("storage", "auto", True)
        assert "soc_urgent" in [a["key"] for a in b["alerts"]]
        assert now["dry"]["allow_writes"] is False
        assert now["c"]["kind"] == "charger" and now["c"]["allow_writes"] is True
        assert now["c"]["reading"] is None and now["c"]["last_poll_ok"] is False

    await running(fleet, body)


async def test_a_charger_may_not_be_written_without_control_allow_writes(fleet):
    fleet.battery("b")  # its own allow_writes is true
    fleet.charger("c")
    assert fleet.build().devices["c"].allow_writes is False


# --- shutdown -------------------------------------------------------------------------

async def test_shutdown_waits_for_a_charger_operation_and_its_record(fleet):
    b = fleet.battery("b", [bat(55, on=False)])
    c = fleet.charger("c")
    order = []

    async def work(svc):
        m = svc.devices["c"]
        async with m.operation():
            for _ in range(3):
                await m.call(fleet.traffic.call("c", 44))
            await fleet.vt.sleep(3)
        await fleet.vt.sleep(5)
        svc.post(AlertEvent(fleet.vt.wall(), "setting_changed", Tier.WARNING, "note", "done"))
        order.append((c.closes, svc._tasks["c"].cancelled(), list(b.writes)))

    async def body(svc, stop):
        await fleet.vt.sleep(20)
        svc.run_operation(work(svc))
        await fleet.vt.sleep(1)

    await running(fleet, body)
    assert order == [(0, False, [True])]  # the battery did not wait for the charger
    assert c.closes == 1
    assert [e.key for e in fleet.rec.events].count("setting_changed") == 1


async def test_shutdown_does_not_wait_for_ever_and_cancels_no_operation(fleet, monkeypatch):
    b = fleet.battery("b", [bat(55, on=False)])
    svc = fleet.build()
    monkeypatch.setattr(monitor_module, "OP_DRIVER_CALLS", 0)
    monkeypatch.setattr(monitor_module, "OP_SETTLE_S", 0.0)
    monkeypatch.setattr(monitor_module, "OP_MARGIN_S", 0.02, raising=False)
    task = svc.run_operation(asyncio.Event().wait())
    await fleet.vt.drive(svc.poll_once())
    async with asyncio.timeout(5):
        await fleet.vt.drive(svc.shutdown())
    assert not task.done() and task.cancelling() == 0
    assert b.writes == [True] and b.closes == 1
    task.cancel()


async def test_no_operation_starts_once_stopping(fleet):
    fleet.battery("b")

    async def body(svc, stop):
        assert svc.stopping is False
        stop.set()
        assert svc.stopping is True
        with pytest.raises(DeviceBusy):
            svc.run_operation(hold(fleet, svc.devices["b"], 1))

    await running(fleet, body)


async def test_shutdown_refuses_operations_before_anything_else(fleet):
    fleet.battery("b")
    svc = fleet.build()  # not run(): nothing else has set the stop event
    m = svc.devices["b"]

    async def body():
        async with m.lock:
            ending = asyncio.create_task(svc.shutdown())
            await fleet.vt.sleep(1)
            assert svc.stopping
            with pytest.raises(DeviceBusy, match="stopping"):
                async with m.operation():
                    pass
        await ending

    await fleet.vt.drive(body())


async def test_stopping_with_one_connection_still_makes_every_warm_battery_safe(store):
    fleet = Fleet(store, max_parallel=1)
    warm = [fleet.battery(f"b{i}", [bat(55, on=False)]) for i in range(4)]
    cold = fleet.battery("cold", [bat(55, on=False, temp=-5.0)])
    fleet.charger("c")
    finished, tasks = [], {}

    async def body(svc, stop):
        await fleet.vt.sleep(40)  # the first polls are over
        for name, seconds in (("b0", 40), ("b1", 1), ("c", 1)):
            tasks[name] = svc.run_operation(hold(fleet, svc.devices[name], seconds, finished))
            await fleet.vt.sleep(1)
        assert not any(t.done() for t in tasks.values())

    await running(fleet, body)
    assert finished == ["b0"] and tasks["b0"].exception() is None
    assert all(isinstance(tasks[n].exception(), DeviceBusy) for n in ("b1", "c"))
    assert all(b.writes == [True] for b in warm) and cold.writes == []
    assert fleet.traffic.most == 1
    assert all(d.closes == 1 for d in fleet.drivers.values())


# --- the watchdog ---------------------------------------------------------------------

@pytest.mark.parametrize("max_parallel", [1, 2])
async def test_stall_limit_holds_with_an_operation_ahead_of_every_poll(
        store, caplog, max_parallel):
    fleet = Fleet(store, max_parallel=max_parallel)

    class Hung(slow(FakeBattery)):
        async def _hang(self, *a):
            await self.traffic.call(self.address, 45.0)
            raise DriverError("timed out")

        read = read_cold_limits = read_settings = set_charge_mos = _hang

    for i in range(5):
        fleet.battery(f"b{i}")
        fleet.drivers[f"b{i}"] = hung = Hung([bat()])
        hung.traffic, hung.address = fleet.traffic, f"b{i}"
    longest, operations = [0.0], []

    async def operate(m):
        while True:  # the next one is asked for as soon as the last has ended
            async with m.operation():
                for _ in range(3):
                    await fleet.traffic.call(m.name, 45.0)
                await fleet.vt.sleep(3)
            operations.append(m.name)
            await fleet.vt.sleep(0)

    async def body(svc, stop):
        # each call's 45 s are virtual, so that the waiting limit does not end them
        busy = [asyncio.create_task(operate(m)) for m in svc.devices.values()]
        for _ in range(2000):
            await fleet.vt.sleep(10)
            longest[0] = max(longest[0], *(
                fleet.vt.now - m.progress_at for m in svc.devices.values()))
        assert longest[0] <= svc.stall_after_s()
        for t in busy:
            t.cancel()
        await asyncio.gather(*busy, return_exceptions=True)

    svc = await running(fleet, body, shutdown=False)
    assert len(operations) > 20 and "not running" not in caplog.text
    turns = {1: 5, 2: 3}[max_parallel]
    assert svc.stall_after_s() == 60 + turns * (5 * 45 + 3 * 45 + 3 + 10) + 60
