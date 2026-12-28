import asyncio
import contextlib
import gc
import itertools
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from dataclasses import replace

import httpx
import pytest
from test_renogy import held_charger

from bluepowmon import backup, cli, control_api, delivery, keeper, monitor
from bluepowmon import store as store_module
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import (
    Config,
    ControlConfig,
    Device,
    DeviceConfig,
    NotifyConfig,
)
from bluepowmon.controller import ColdLimits
from bluepowmon.drivers import DeviceNotFound, DriverError, WriteRejected
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.drivers.renogy import RenogyConfig
from bluepowmon.notify import Dispatcher
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.service import Service, build_dispatcher, sd_notify
from bluepowmon.store import Store

NTFY = "https://ntfy.example/test-topic"
DEADMAN = "https://deadman.example/ping"
WALL0 = 1_800_000_000.0  # readings stamped near the fake wall clock (not pruned)


class Clock:
    def __init__(self) -> None:
        self.mono_t = 1000.0
        self.wall_t = WALL0

    def mono(self) -> float:
        return self.mono_t

    def wall(self) -> float:
        return self.wall_t

    def advance(self, s: float) -> None:
        self.mono_t += s
        self.wall_t += s


def bat(soc=55, on=True, temp=20.0, current=0.0, warnings=()):
    return BatteryReading(
        ts=WALL0, soc=soc, voltage=13.2, current=current,
        cell_voltages=(3.3, 3.3, 3.3, 3.3), cell_temp_c=temp,
        mos_temp_c=25.0, pcb_temp_c=25.0, remaining_ah=55.0, full_ah=100.0,
        design_ah=100.0, cycles=7, charge_mos_on=on, discharge_mos_on=True,
        protections=(), faults=(), warnings=tuple(warnings),
    )


def chg(volts=13.2):
    return ChargerReading(
        ts=WALL0, battery_voltage=volts, charge_current=0.0, controller_temp_c=25,
        battery_temp_c=20, alternator_voltage=0.0, alternator_current=0.0,
        pv_voltage=0.0, pv_current=0.0, charging_state=0, fault_bits=0, model="TEST-MODEL",
    )


def config(mode="storage", allow_writes=True, charger=False, **notify):
    control = ControlConfig(mode=mode, allow_writes=allow_writes)
    return Config(
        devices=(
            Device("battery", "battery",
                   DeviceConfig("AA:BB:CC:DD:EE:01", driver="wattcycle"), control),
            Device("charger", "charger",
                   RenogyConfig("AA:BB:CC:DD:EE:02", enabled=charger, driver="renogy"),
                   battery="battery"),
        ),
        control=control,
        notify=NotifyConfig(**notify),
        db_path=":memory:",
    )


class Recorder:
    name = "rec"

    def __init__(self) -> None:
        self.events = []

    async def send(self, event) -> bool:
        self.events.append(event)
        return True


def mock_http(requests, status=lambda req: 200):
    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return httpx.Response(status(req))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


class Rig:
    """A Service wired to fakes, a recording notifier and a mock HTTP client."""

    def __init__(self, clock, store, cfg, battery, charger=None, notifiers=None, status=None,
                 driver_timeout_s=monitor.DRIVER_TIMEOUT_S, **service):
        self.clock, self.store, self.battery = clock, store, battery
        self.requests = []
        self.http = mock_http(self.requests, status or (lambda req: 200))
        self.rec = Recorder()
        if notifiers is None:
            dispatcher = Dispatcher(store, [self.rec], wall=clock.wall)
        else:
            dispatcher = build_dispatcher(cfg, store, self.http, wall=clock.wall,
                                          mono=clock.mono)
        drivers = {"battery": battery}
        if charger is not None:
            drivers["charger"] = charger
        service.setdefault("boot_id", lambda: "boot-1")
        self.svc = Service(cfg, drivers, store, dispatcher, mono=clock.mono,
                           wall=clock.wall, sleep=self.fake_sleep, http=self.http,
                           driver_timeout_s=driver_timeout_s, **service)
        self.sleeps = []
        self.bat = self.svc.devices["battery"]

    async def fake_sleep(self, s):
        self.sleeps.append(s)
        self.clock.advance(s)
        await asyncio.sleep(0)  # a loop that only sleeps must let the others run

    async def polls(self, n, every=60.0):
        for i in range(n):
            if i:
                self.clock.advance(every)
            await self.svc.poll_once()

    def raised(self, key=None):
        return [e for e in self.rec.events
                if e.kind == "raised" and (key is None or e.key == key)]


class CountingStore:
    """Wraps a Store and counts calls to the named methods."""

    def __init__(self, inner, *names):
        self._inner = inner
        self.calls = {n: 0 for n in names}

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name not in self.calls:
            return attr

        def counted(*a, **kw):
            self.calls[name] += 1
            return attr(*a, **kw)

        return counted


# --- storage cycle and writes ------------------------------------------------

async def test_storage_cycle_end_to_end(clock, store):
    b = FakeBattery([bat(61), bat(58), bat(55), bat(52), bat(50), bat(52), bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(7, every=15)
    assert b.writes == [False, True]


async def test_allow_writes_false_sends_nothing(clock, store, caplog):
    caplog.set_level(logging.INFO)
    b = FakeBattery([bat(61)])
    rig = Rig(clock, store, config(allow_writes=False), b)
    await rig.polls(20, every=15)  # well past write_attempts * write_retry_s
    assert b.writes == []
    assert "would send" in caplog.text
    assert rig.raised("write_failed") == []  # ruling 2: dry run never raises write_failed


async def test_dry_run_notes_once_what_it_would_send(clock, store):
    # off wanted, retried and given up; on; off again
    b = FakeBattery([bat(61)] * 20 + [bat(50, on=False)] * 20 + [bat(61)] * 20)
    rig = Rig(clock, store, config(allow_writes=False), b)
    await rig.polls(60, every=15)
    assert b.writes == []
    notes = [(e.key, e.message) for e in rig.rec.events if e.kind == "note"]
    off = ("would_charge_off",
           "Would switch charging off; nothing was sent because allow_writes is false")
    on = ("would_charge_on",
          "Would switch charging on; nothing was sent because allow_writes is false")
    assert notes == [off, on, off]


async def test_real_writes_note_every_send_and_the_failure(clock, store):
    b = FakeBattery([bat(61)], ignore_writes=True)
    rig = Rig(clock, store, config(), b)
    await rig.polls(20, every=15)
    notes = [e.key for e in rig.rec.events if e.kind == "note"]
    assert notes == ["charge_off_sent"] * 3 + ["write_failed"]


async def test_dry_run_shutdown_sends_nothing(clock, store):
    b = FakeBattery([bat(55, on=False)])
    rig = Rig(clock, store, config(allow_writes=False), b)
    await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert b.writes == []


async def test_no_resend_from_pre_command_reading(clock, store):
    # ruling 4: reads fail after the send; the stale pre-send reading must not re-send
    err = DriverError("phone app connected")
    b = FakeBattery([bat(61), err, err, err, err, bat(58)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(6, every=15)
    assert b.writes == [False]


async def test_undelivered_write_keeps_retrying_without_write_failed(clock, store):
    # C1: a write that raises never reached the battery: it consumes no attempt
    b = FakeBattery([bat(61)], write_error=DriverError("no ack"))
    rig = Rig(clock, store, config(), b)
    await rig.polls(20, every=15)
    assert b.writes == [False] * 20
    assert rig.raised("write_failed") == []


async def test_undelivered_write_alerts_after_10_min(clock, store):
    b = FakeBattery([bat(61)], write_error=DriverError("timeout"))
    rig = Rig(clock, store, config(), b)
    await rig.polls(10, every=60)  # polls at 0 .. 540 s
    assert rig.raised("write_undelivered") == []
    for _ in range(2):  # 600 s and 660 s
        clock.advance(60)
        await rig.svc.poll_once()
    [ev] = rig.raised("write_undelivered")
    assert ev.tier is Tier.URGENT
    assert 600 <= ev.wall - WALL0 <= 660
    before = len(b.writes)
    await rig.polls(60, every=60)  # the following hour
    assert len(b.writes) - before < 10
    assert rig.raised("write_failed") == []


async def test_acked_write_battery_ignores_gives_3_attempts_then_write_failed(clock, store):
    b = FakeBattery([bat(61)], ignore_writes=True)
    rig = Rig(clock, store, config(), b)
    await rig.polls(20, every=15)
    assert b.writes == [False, False, False]
    assert len(rig.raised("write_failed")) == 1


async def test_rejected_write_counts_as_attempt_then_on_retry_backs_off(clock, store):
    # fix round 2: the battery answers every write with an error frame
    b = FakeBattery([bat(50, on=False)], write_error=WriteRejected("error frame"))
    rig = Rig(clock, store, config(), b)
    times = []
    for i in range(127):  # 0 .. 1890 s, a poll every 15 s
        if i:
            clock.advance(15)
        before = len(b.writes)
        await rig.svc.poll_once()
        if len(b.writes) > before:
            times.append(clock.mono_t - 1000.0)
    assert b.writes == [True] * 5
    assert times == [0, 15, 30, 630, 1830]  # re-send gaps 600, 1200
    [ev] = rig.raised("write_failed")
    assert ev.tier is Tier.URGENT and ev.wall - WALL0 == 45


async def test_phone_app_blocks_writes_for_10_min_then_on_is_sent(clock, store):
    # C1 / Review Focus 1: storage, low end of the band, charge off; the link is
    # busy for 9 min (just under write_undelivered_s). ON goes out once it
    # returns and nothing urgent fires.
    b = FakeBattery([bat(50, on=False)], write_failures=9)
    rig = Rig(clock, store, config(), b)
    await rig.polls(31)  # 0 .. 30 min, one poll a minute
    assert b.writes == [True] * 10
    assert store.latest_battery("battery").charge_mos_on is True
    assert rig.raised("write_failed") == []
    assert [e for e in rig.rec.events if e.tier is Tier.URGENT] == []


async def test_no_step_until_cold_limits_read(clock, store):
    b = FakeBattery([bat(61)], limit_failures=2)
    rig = Rig(clock, store, config(), b)
    await rig.polls(2, every=15)
    assert b.writes == []
    await rig.polls(1)
    assert b.limit_reads == 3
    assert b.writes == [False]


async def test_cold_limits_reread_daily(clock, store):
    b = FakeBattery([bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert b.limit_reads == 1
    assert rig.bat.controller._limits == ColdLimits(0.0, 2.0)
    b._limits = ColdLimits(trip_c=-5.0, recover_c=-3.0)
    clock.advance(monitor.LIMITS_REFRESH_S - 180)  # 2 min polled so far: 60 s short
    await rig.svc.poll_once()
    assert b.limit_reads == 1
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.limit_reads == 2
    assert rig.bat.controller._limits == ColdLimits(-5.0, -3.0)


async def test_cold_limits_reread_failure_keeps_old_limits(clock, store):
    b = FakeBattery([bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    b._limit_failures = 10_000  # every further read fails
    b._limits = ColdLimits(trip_c=-5.0, recover_c=-3.0)
    clock.advance(monitor.LIMITS_REFRESH_S)
    await rig.svc.poll_once()
    assert b.limit_reads == 2
    assert rig.bat.controller._limits == ColdLimits(0.0, 2.0)
    assert b.reads == 3  # the poll carried on
    assert rig.raised("internal_error") == []
    assert rig.bat.stages.failures.get("controller", 0) == 0


async def test_cold_limits_reread_failure_is_retried_hourly(clock, store):
    b = FakeBattery([bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    b._limit_failures = 10_000  # every further read fails
    clock.advance(monitor.LIMITS_REFRESH_S)
    await rig.svc.poll_once()
    assert b.limit_reads == 2
    await rig.polls(60)  # 59 more minutes, one poll a minute: no retry yet
    assert b.limit_reads == 2
    clock.advance(60)  # an hour after the failed re-read
    await rig.svc.poll_once()
    assert b.limit_reads == 3
    assert monitor.LIMITS_RETRY_S == 3600
    b._limit_failures = 0
    b._limits = ColdLimits(trip_c=-5.0, recover_c=-3.0)
    clock.advance(monitor.LIMITS_RETRY_S)
    await rig.svc.poll_once()
    assert b.limit_reads == 4
    assert rig.bat.controller._limits == ColdLimits(-5.0, -3.0)
    clock.advance(monitor.LIMITS_RETRY_S)  # good read: next one is a day later
    await rig.svc.poll_once()
    assert b.limit_reads == 4


# --- unreachable devices -----------------------------------------------------

async def test_battery_unreachable_keeps_running_no_alert_before_30_min(clock, store):
    b = FakeBattery([DriverError("not advertising")], limit_failures=10_000)
    rig = Rig(clock, store, config(), b)
    await rig.polls(29)  # 0 .. 28 min
    assert b.reads == 29
    assert [e for e in rig.rec.events if e.tier is not Tier.INFO] == []
    assert b.writes == []


async def test_battery_unreachable_warns_at_30_min(clock, store):
    b = FakeBattery([DriverError("not advertising")], limit_failures=10_000)
    rig = Rig(clock, store, config(), b)
    await rig.polls(31)  # 0 .. 30 min
    [ev] = rig.raised("battery_silent")
    assert ev.tier is Tier.WARNING
    assert rig.raised("battery_silent_urgent") == []


async def test_frozen_reading_raises_no_sustained_alert(clock, store):
    frozen = replace(bat(), cell_voltages=(3.66, 3.3, 3.3, 3.3))
    b = FakeBattery([frozen, DriverError("busy")])
    rig = Rig(clock, store, config(), b)
    await rig.polls(13, every=60)
    assert [e for e in rig.rec.events if e.key in ("cell_high", "cell_spread")] == []


async def test_hold_does_not_advance_on_unrefreshed_reading(clock, store):
    high = replace(bat(), cell_voltages=(3.66, 3.3, 3.3, 3.3))
    b = FakeBattery([high, DriverError("busy"), DriverError("busy"), DriverError("busy"),
                     DriverError("busy"), high])
    rig = Rig(clock, store, config(), b)
    # fresh at 0 s, silent 60..240 s (the timer pauses; those 240 s are not evidence),
    # fresh again from 300 s: the 600 s hold completes at 840 s, not 600 s
    await rig.polls(14, every=60)  # to 780 s
    assert rig.raised("cell_high") == []  # an old sample must not have run the timer
    await rig.polls(2, every=60)  # on to 840 s
    assert len(rig.raised("cell_high")) == 1


async def test_shutdown_and_verify_polls_unaffected(clock, store):
    b = FakeBattery([bat(61), bat(58)])
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    clock.advance(15)
    seen = []
    orig = rig.bat.engine.evaluate
    rig.bat.engine.evaluate = lambda ctx: (seen.append(ctx), orig(ctx))[1]
    await rig.svc.poll_once()  # a verify poll: fresh reading obtained, so passed on
    assert seen[-1].battery is not None and seen[-1].battery.soc == 58


async def test_stale_charger_reading_gives_no_voltage_mismatch(clock, store):
    b = FakeBattery([bat(), replace(bat(), voltage=13.7)])
    c = FakeCharger([chg(13.2), DriverError("charger away")])
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(16, every=60)  # 15 minutes
    assert rig.raised("voltage_mismatch") == []
    await rig.polls(18, every=60)  # on past 30 minutes
    assert rig.raised("voltage_mismatch") == []
    assert len(rig.raised("charger_silent")) == 1


async def test_battery_silent_still_raises_with_stale_reading_hidden(clock, store):
    b = FakeBattery([bat(), DriverError("not advertising")])
    rig = Rig(clock, store, config(), b)
    await rig.polls(31, every=60)  # 30 min
    assert len(rig.raised("battery_silent")) == 1
    assert rig.raised("battery_silent_urgent") == []
    await rig.polls(95, every=60)  # on past 2 h
    assert len(rig.raised("battery_silent_urgent")) == 1


async def test_silence_after_a_restart_does_not_read_as_a_short_one(clock, store):
    away = [DriverError("not advertising")]
    old = Rig(clock, store, config(charger=True), FakeBattery([bat(), *away]),
              charger=FakeCharger([chg(), *away]))
    await old.polls(181)  # 3 h
    rig = Rig(clock, store, config(charger=True), FakeBattery(away), charger=FakeCharger(away))

    def texts(kind):
        return {a["key"]: a["message"] for a in rig.svc.devices[kind].engine.active()}
    await rig.polls(2)
    assert texts("battery") == {"battery_silent": "No battery data for 3 hours",
                                "battery_silent_urgent": "No battery data for 3 hours"}
    assert texts("charger") == {"charger_silent": "No charger data for 3 hours"}
    clock.advance(60)
    await rig.polls(30)
    [ev] = [e for e in rig.rec.events if e.kind == "repeat"]
    assert ev.message == "Still active: No battery data for 3 hours"
    assert rig.raised() == []


async def test_silence_from_the_first_start_says_since_when(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([DriverError("not advertising")]))
    await rig.polls(31)
    [ev] = rig.raised("battery_silent")
    assert ev.message == ("No battery data since the service started 30 min ago, "
                          "possibly longer")


async def test_charger_error_does_not_block_battery_logic(clock, store):
    b = FakeBattery([bat(61)])
    c = FakeCharger([DriverError("charger away")])
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(2, every=15)
    assert c.reads == 2
    assert b.writes == [False]
    assert store.latest_battery("battery") is not None


async def test_charger_reading_is_stored(clock, store):
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat(55)]),
              charger=FakeCharger([chg()]))
    await rig.polls(1)
    assert store.latest_charger("charger") is not None


# --- asked less often --------------------------------------------------------

AWAY = DeviceNotFound("device not found in 20 s")


async def gaps(rig, name, polls):
    """Run the loop of a device for so many polls; the times between them."""
    m, stop, asked = rig.svc.devices[name], asyncio.Event(), []
    read = m.driver.read

    async def counted():
        asked.append(rig.clock.mono_t)
        if len(asked) == polls:
            stop.set()
        return await read()

    m.driver.read = counted
    await m.loop(stop)
    return [b - a for a, b in itertools.pairwise(asked)]


async def test_a_silent_charger_is_asked_less_often(clock, store):
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat()]),
              charger=FakeCharger([AWAY]))
    assert await gaps(rig, "charger", 11) == [
        60, 60, 60, 60, 120, 240, 480, 900, 900, 900]
    assert max(rig.sleeps) <= 60 and min(rig.sleeps) >= 60  # looks at its alerts meanwhile


async def test_a_long_interval_is_not_made_shorter_and_years_do_no_harm(clock, store):
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat()]),
              charger=FakeCharger([AWAY]))
    m = rig.svc.devices["charger"]
    m.failures = 10**7
    assert m.interval_s == monitor.BACKOFF_MAX_S == 900
    m._rt.poll = replace(m._rt.poll, interval_s=5)
    assert m.interval_s == 900
    m.failures = monitor.BACKOFF_AFTER
    assert m.interval_s == 10


async def test_a_reading_ends_the_back_off(clock, store):
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat()]),
              charger=FakeCharger([*[AWAY] * 7, chg(), AWAY]))
    assert await gaps(rig, "charger", 14) == [
        60, 60, 60, 60, 120, 240, 480, 60, 60, 60, 60, 60, 120]


async def test_a_battery_that_charges_is_asked_less_often_too(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([bat(on=True), AWAY]))
    assert await gaps(rig, "battery", 9) == [60, 60, 60, 60, 60, 120, 240, 480]


async def test_a_battery_with_charging_off_is_asked_as_often_as_ever(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([bat(on=False), AWAY]))
    assert await gaps(rig, "battery", 12) == [60] * 11


async def test_a_battery_that_has_not_been_read_is_asked_as_often_as_ever(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([AWAY]))
    assert await gaps(rig, "battery", 12) == [60] * 11


async def test_a_battery_is_asked_as_often_as_ever_until_a_command_is_seen(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([bat(61), AWAY]))
    # the first poll gave a reading; from the 5th failure on, no faster than usual
    assert await gaps(rig, "battery", 15) == [15] * 5 + [60] * 9
    assert rig.battery.writes == [False]
    # The trap: "off" was acknowledged, but the last reading is from before it and says that
    # charging is on. By that alone the battery would be asked only every 15 minutes.
    m = rig.bat
    assert m.reading.charge_mos_on and m._may_back_off and m._awaiting is False
    assert m.failures >= 10 and m.interval_s == 60 and not m.backed_off


async def test_a_battery_that_vanishes_with_on_awaited_is_asked_as_often_as_usual(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([bat(45, on=False), AWAY]))
    assert await gaps(rig, "battery", 15) == [15] * 5 + [60] * 9
    assert rig.battery.writes == [True] and rig.bat._awaiting is True


@pytest.mark.parametrize("saved", [False, True])
async def test_a_battery_that_is_not_found_is_looked_for_once_in_a_poll(clock, store, saved):
    """Not again for the reading when the cold limits were not to be had for that reason."""
    if saved:  # the limits of an earlier run: they are read again at every poll
        store.set_state("limits", '{"trip_c": 0.0, "recover_c": 2.0}')
    b, order = FakeBattery([bat(45, on=False)]), []
    rig, limits, away = Rig(clock, store, config(), b, adapter=Releases(order)), \
        b.read_cold_limits, [True]

    async def read_cold_limits():
        if away[0]:
            b.limit_reads += 1
            raise AWAY
        return await limits()

    b.read_cold_limits = read_cold_limits
    await rig.polls(6)
    # with saved limits the first poll has them only after its try, so nothing differs
    assert (b.limit_reads, b.reads) == (6, 0)
    assert len(order) == 6 and rig.bat.failures == 6 and rig.bat.not_found
    assert rig.bat.last_error == "device not found in 20 s" and rig.bat.last_poll_ok is False
    assert rig.bat.interval_s == 60 and b.writes == []
    away[0] = False
    await rig.polls(1)
    assert b.reads == 1 and b.writes == [True] and rig.bat.last_error is None


async def test_the_reading_is_tried_when_the_limits_fail_for_another_reason(clock, store):
    b = FakeBattery([bat()], limit_failures=1)
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    assert b.reads == 1 and rig.bat.failures == 0


@pytest.mark.parametrize("text", [
    "Device with address AA:BB:CC:DD:EE:01 was not found.",
    "no reply from aa-bb-cc-dd-ee-01",
    "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01/service0021 failed",
    "/org/bluez/hci1/dev_aa_bb_cc_dd_ee_01",
])
@pytest.mark.parametrize("kind", [DriverError, RuntimeError])
async def test_the_last_error_has_no_address_in_it(clock, store, caplog, text, kind):
    b = FakeBattery([bat()])
    rig = Rig(clock, store, config(), b)

    async def read():
        raise kind(text)

    b.read = read
    await rig.polls(1)
    shown = rig.svc.devices["battery"].status()["last_error"]
    assert "(address)" in shown and not re.search("bb.cc", shown, re.I)
    assert text in caplog.text  # the log has all of it


async def test_status_says_that_a_device_is_asked_less_often_and_why(clock, store):
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat()]),
              charger=FakeCharger([*[AWAY] * 6, DriverError("cell voltage 1.2 V refused"), chg()]))
    m, seen = rig.svc.devices["charger"], []

    async def sleep(s):
        seen.append(rig.svc.devices["charger"].status())
        await rig.fake_sleep(s)

    m._rt.sleep = sleep
    first = rig.svc.devices["charger"].status()
    keys = ("failures", "interval_s", "asked_less_for_s", "next_poll_s", "last_error")
    assert [first[k] for k in keys] == [0, 60, None, None, None]
    await gaps(rig, "charger", 8)
    after = [tuple(s[k] for k in keys) for s in seen]
    text = "device not found in 20 s"
    assert after[0] == (1, 60, None, 60, text)
    assert after[4:6] == [(5, 120, 0, 120, text), (5, 120, 60, 60, text)]
    assert after[6] == (6, 240, 120, 240, text)
    assert after[10] == (7, 480, 360, 480, "cell voltage 1.2 V refused")
    last = rig.svc.devices["charger"].status()
    assert [last[k] for k in keys] == [0, 60, None, None, None]


async def test_a_held_connection_works_as_before_after_a_back_off(clock, store):
    charger, stubs = held_charger()
    calls, order = [], []

    async def find(address):
        calls.append(address)
        if len(calls) <= 7 or len(calls) == 9:
            raise AWAY
        return address

    charger._find = find
    cfg = config(charger=True)
    rig = Rig(clock, store, cfg, FakeBattery([bat()]), charger=charger, adapter=Releases(order))
    assert await gaps(rig, "charger", 10) == [60, 60, 60, 60, 120, 240, 480, 60, 60]
    assert len(calls) == 8 and len(stubs) == 1 and stubs[0].connects == 1  # one for three reads
    assert len(order) == 7  # none while the connection is held
    stubs[0].is_connected = False  # lost
    m = rig.svc.devices["charger"]
    await m.poll()
    assert m.failures == 1 and len(order) == 8
    await m.poll()
    assert m.failures == 0 and len(stubs) == 2 and stubs[1].is_connected


async def test_settings_are_not_read_from_a_device_that_gave_no_reading(clock, store):
    b, c = FakeBattery([AWAY, bat()]), FakeCharger([AWAY, chg()])
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(1)
    assert b.settings_reads == c.settings_reads == 0
    await rig.polls(1)
    assert b.settings_reads == c.settings_reads == 1


class Releases:
    """An adapter that notes what it is asked to release, and when."""

    def __init__(self, order, fails=False):
        self.order, self.fails = order, fails

    async def release(self, addresses):
        self.order.append(sorted(addresses))
        if self.fails:
            raise RuntimeError("boom")
        return []

    async def switch_on(self):
        return True


async def test_a_device_that_is_not_found_is_released(clock, store):
    order = []
    b = FakeBattery([AWAY, DriverError("no reply"), bat(), AWAY])
    rig = Rig(clock, store, config(), b, adapter=Releases(order))
    await rig.polls(1)
    assert order == [["AA:BB:CC:DD:EE:01"]]
    await rig.polls(2)
    assert len(order) == 1
    await rig.polls(1)
    assert len(order) == 2


async def test_a_fault_in_the_release_does_not_matter(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([AWAY]), adapter=Releases([], fails=True))
    await rig.polls(4)
    assert rig.raised("internal_error") == [] and rig.bat.failures == 4


@pytest.mark.parametrize("fails", [False, True])
async def test_connections_left_over_are_released_before_the_first_poll(clock, store, fails):
    order, stop = [], asyncio.Event()

    class Battery(FakeBattery):
        async def read(self):
            order.append("read")
            stop.set()
            return await super().read()

    rig = Rig(clock, store, config(charger=True), Battery([bat()]), charger=FakeCharger([chg()]),
              adapter=Releases(order, fails))
    await rig.svc.run(stop)
    await rig.svc.shutdown()
    assert order[:2] == [["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"], "read"]


# --- notifications -----------------------------------------------------------

async def test_ntfy_down_alerts_queue_and_deliver_later(clock, store):
    up = {"ok": False}
    cfg = config(mode="travel", ntfy_url=NTFY)
    b = FakeBattery([bat(10)])
    rig = Rig(clock, store, cfg, b, notifiers="real",
              status=lambda req: 200 if up["ok"] else 503)
    await rig.polls(2)  # soc_urgent raised after its 60 s hold; ntfy refuses
    assert any(r.method == "POST" for r in rig.requests)
    assert store.outbox_pending() != []
    up["ok"] = True
    rig.requests.clear()
    await rig.polls(1)
    posted = [r.content.decode() for r in rig.requests if r.method == "POST"]
    assert any("State of charge 10%" in p for p in posted)
    assert store.outbox_pending() == []


async def test_a_recurring_urgent_alert_does_not_fill_the_outbox_in_an_outage(clock, store):
    """Very low for 40 minutes of each hour, without a network for a day."""
    up = {"ok": False}
    b = FakeBattery([replace(bat(10 if n % 60 < 40 else 55), ts=WALL0 + 60 * n)
                     for n in range(24 * 60 + 11)])
    rig = Rig(clock, store, config(mode="travel", ntfy_url=NTFY), b, notifiers="real",
              status=lambda req: 200 if up["ok"] else 503)

    def queued():
        events = [json.loads(text) for _, text in store.outbox_pending()]
        return [e for e in events if e["key"] == "soc_urgent"]

    most = 0
    for _ in range(24 * 60 + 10):  # to the 10th minute of a return
        await rig.polls(1)
        most = max(most, len(queued()))
        clock.advance(60)
    # the first three raises, two clears, the newest return and the newest repeat
    assert most == 7
    kinds = [e["kind"] for e in queued()]
    assert kinds[:5] == ["raised", "cleared", "raised", "cleared", "raised"]
    [back] = [e for e in queued() if e["kind"] == "returned"]
    assert back["wall"] == WALL0 + 60 * (24 * 60 + 1)  # after its hold time of 60 s
    up["ok"] = True
    rig.requests.clear()
    await rig.polls(1)
    assert store.outbox_pending() == []
    posted = [r.content.decode() for r in rig.requests if r.method == "POST"]
    assert [back["message"] in p for p in posted].count(True) == 1


async def test_deadman_not_called_when_url_empty(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    await rig.polls(11)
    assert rig.requests == []


async def test_deadman_called_every_300_s(clock, store):
    rig = Rig(clock, store, config(deadman_url=DEADMAN), FakeBattery([bat(55)]))
    await rig.polls(11)  # 0 .. 600 s
    pings = [r for r in rig.requests if str(r.url) == DEADMAN]
    assert len(pings) == 3  # at 0, 300 and 600 s


async def test_deadman_pings_even_when_battery_unreachable(clock, store):
    b = FakeBattery([DriverError("away")], limit_failures=10_000)
    rig = Rig(clock, store, config(deadman_url=DEADMAN), b)
    await rig.polls(1)
    assert len(rig.requests) == 1


# --- restart and persistence -------------------------------------------------

async def test_restart_with_charge_off_sends_nothing(clock, tmp_path):
    db = str(tmp_path / "bluepowmon.db")
    s1 = Store(db)
    b1 = FakeBattery([bat(61), bat(60)])
    rig1 = Rig(clock, s1, config(), b1)
    await rig1.polls(2, every=15)
    assert b1.writes == [False]
    assert json.loads(s1.get_state("controller"))["storage_on"] == "0"
    await rig1.http.aclose()
    s1.close()

    s2 = Store(db)
    try:
        b2 = FakeBattery([bat(55, on=False)])
        rig2 = Rig(clock, s2, config(), b2)
        await rig2.polls(5, every=15)
        assert b2.writes == []
        await rig2.http.aclose()
    finally:
        s2.close()


# --- saved options ---------------------------------------------------------------

@pytest.mark.parametrize(("in_file", "chosen"), [("travel", "storage"), ("storage", "travel")])
async def test_the_mode_survives_without_a_clean_close(clock, tmp_path, in_file, chosen):
    db, copy = tmp_path / "x.db", tmp_path / "after the power cut"
    copy.mkdir()
    s1 = Store(str(db))
    try:
        rig1 = Rig(clock, s1, config(mode=in_file), FakeBattery([bat(55)]))
        rig1.svc.set_option("battery", "mode", chosen)
        for suffix in ("", "-wal", "-shm"):
            shutil.copy(f"{db}{suffix}", copy)
    finally:
        s1.close()
    s2 = Store(str(copy / "x.db"))
    try:
        rig2 = Rig(clock, s2, config(mode=in_file), FakeBattery([bat(55)]))
        assert rig2.bat.mode.value == rig2.bat.control.mode == chosen
    finally:
        s2.close()


async def test_a_changed_option_is_synced_to_the_disk(clock, tmp_path):
    s = Store(str(tmp_path / "x.db"))
    try:
        rig = Rig(clock, s, config(), FakeBattery([bat(55)]))
        seen = []
        s._db.set_trace_callback(seen.append)
        rig.svc.set_option("battery", "mode", "travel")
        s._db.set_trace_callback(None)
        assert seen[0] == "PRAGMA synchronous=FULL" and "COMMIT" in seen
    finally:
        s.close()


SAVED = {"battery": {"mode": "travel", "low_soc": 40}, "service": {"poll_interval_s": 30},
         "gone": {"low_soc": 1}}


def fail_reading_options(store, times):
    """The next ``times`` reads of the saved options fail."""
    real, left = store.get_state, [times]

    def get_state(key):
        if key == "options" and left[0]:
            left[0] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(key)

    store.get_state = get_state


def options_unread(rig):
    return [e for e in rig.rec.events if e.key == "options_unread"]


async def test_saved_options_are_read_at_the_second_attempt(clock, store):
    store.set_state("options", json.dumps(SAVED))
    fail_reading_options(store, 1)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    assert rig.bat.mode.value == "travel" and rig.svc.config.poll.interval_s == 30
    await rig.polls(1)
    assert options_unread(rig) == []


async def test_options_that_could_not_be_read_are_not_overwritten(clock, store):
    store.set_state("options", json.dumps(SAVED))
    fail_reading_options(store, 3)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    assert rig.bat.mode.value == "storage" and rig.svc.option_overrides() == {}
    await rig.polls(2)
    [note] = options_unread(rig)
    assert (note.tier, note.kind, note.device) == (Tier.WARNING, "note", "")
    assert note.message == ("The saved options, such as the mode, could not be read; "
                            "the values of the config file apply")

    with pytest.raises(ValueError, match="nothing was changed"):  # the third failure
        rig.svc.set_option("battery", "high_soc", 70)
    assert rig.svc.option_overrides() == {} and rig.bat.control.high_soc == 60
    assert json.loads(store.get_state("options")) == SAVED

    rig.svc.set_option("battery", "high_soc", 70)
    # what was saved applies after the next start, also when more is changed before that
    assert rig.svc.option_overrides() == {"battery": {"high_soc": 70}}
    rig.svc.set_option("service", "urgent_repeat_s", 600)
    rig.svc.set_option("battery", "low_soc", 45)
    assert json.loads(store.get_state("options")) == {
        "battery": {"mode": "travel", "low_soc": 45, "high_soc": 70},
        "service": {"poll_interval_s": 30, "urgent_repeat_s": 600}, "gone": {"low_soc": 1}}
    again = Rig(clock, store, config(), FakeBattery([bat(55)]))
    assert again.bat.mode.value == "travel"
    assert (again.bat.control.low_soc, again.bat.control.high_soc) == (45, 70)


async def test_an_unread_option_can_be_removed(clock, store):
    store.set_state("options", json.dumps(SAVED))
    fail_reading_options(store, 2)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    rig.svc.set_option("battery", "mode", None)
    assert json.loads(store.get_state("options")) == {**SAVED, "battery": {"low_soc": 40}}


async def test_a_new_option_wins_over_an_unread_one_that_contradicts_it(clock, store):
    store.set_state("options", json.dumps({"battery": {"low_soc": 55}}))
    fail_reading_options(store, 2)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    rig.svc.set_option("battery", "high_soc", 54)
    again = Rig(clock, store, config(), FakeBattery([bat(55)]))
    assert again.svc.option_overrides() == {"battery": {"high_soc": 54}}


async def test_a_change_that_is_not_saved_leaves_the_options_unread(clock, store, monkeypatch):
    store.set_state("options", json.dumps(SAVED))
    fail_reading_options(store, 2)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(store, "set_state", broken)
        with pytest.raises(sqlite3.Error):
            rig.svc.set_option("battery", "mode", None)  # must not remove it later
    rig.svc.set_option("battery", "high_soc", 70)
    assert json.loads(store.get_state("options"))["battery"] == {
        "mode": "travel", "low_soc": 40, "high_soc": 70}


@pytest.mark.parametrize("text", ["", "{", "[]", '{"battery": 7}',
                                  '{"battery": {"mode": "trovel"}}', '{"battery": {"mode": []}}'])
async def test_a_saved_mode_that_makes_no_sense_is_told_and_can_be_set(clock, store, text):
    store.set_state("options", text)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    await rig.polls(1)
    [note] = options_unread(rig)
    assert (note.tier, note.kind) == (Tier.WARNING, "note")
    assert note.message == (
        "The saved mode of battery is damaged or gone, so that of the config file applies. Set "
        "the mode, also if it is right, and check the other options")
    assert rig.svc.mode_may_differ("battery")
    rig.svc.set_option("battery", "mode", "travel")
    assert json.loads(store.get_state("options")) == {"battery": {"mode": "travel"}}
    assert not rig.svc.mode_may_differ("battery") and rig.svc.options_lost is None
    again = Rig(clock, store, config(), FakeBattery([bat(55)]))
    await again.polls(1)
    assert options_unread(again) == []


@pytest.mark.parametrize(("changes", "told"), [
    ([], False), ([("battery", "charge_voltage_limit", "confirmed")], False),
    ([("battery", "mode", "applied")], True), ([("service", "poll_interval_s", "applied")], True)])
async def test_options_that_have_gone_are_told_if_any_were_ever_set(clock, store, changes, told):
    for target, key, result in changes:
        store.add_change(1.0, target, key, "a", "b", result, "")
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    await rig.polls(1)
    assert len(options_unread(rig)) == told == rig.svc.mode_may_differ("battery")


async def test_options_that_were_all_removed_have_not_gone(clock, store):
    store.add_change(1.0, "battery", "mode", "storage", "travel", "applied", "")
    store.set_state("options", "{}")
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    await rig.polls(1)
    assert options_unread(rig) == [] and not rig.svc.mode_may_differ("battery")


async def test_lost_options_without_a_battery_that_has_a_mode(clock, store):
    store.set_state("options", "{")
    b = FakeBattery([bat(55)])
    b.controls_charge = False
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    [note] = options_unread(rig)
    assert note.message == ("The saved options are damaged or gone, so those of the config file "
                            "apply: check them. This stays until the service is restarted")
    assert rig.svc.options_lost == note.message and rig.svc.mode_unsure == set()


async def test_active_alert_survives_restart(clock, store):
    rig1 = Rig(clock, store, config(mode="travel"), FakeBattery([bat(10)]))
    await rig1.polls(2)
    assert len(rig1.raised("soc_urgent")) == 1
    rig2 = Rig(clock, store, config(mode="travel"), FakeBattery([bat(10)]))
    await rig2.polls(2)
    assert rig2.raised("soc_urgent") == []  # restored as active, not raised again


async def test_temp_rise_is_per_minute(clock, store):
    # 1.0 C over 120 s is 0.5 C/min: below the 1.0 C/min threshold
    b = FakeBattery([bat(55, temp=20.0), bat(55, temp=21.0)] + [bat(55, temp=21.0)] * 5)
    rig = Rig(clock, store, config(mode="travel"), b)
    await rig.polls(2, every=120)
    assert rig.bat._context(clock.mono(), clock.wall(), rig.bat._held_decision()) \
        .cell_temp_rise_per_min == pytest.approx(0.5)
    await rig.polls(4, every=120)
    assert rig.raised("temp_rising") == []


async def test_temp_rising_raises_when_sustained(clock, store):
    # 2.5 C a minute, held for temp_rising_hold_s = 120 s: the third rate raises it
    temps = [20.0, 22.5, 25.0, 27.5]
    b = FakeBattery([bat(55, temp=t) for t in temps])
    rig = Rig(clock, store, config(mode="travel"), b)
    await rig.polls(3, every=60)  # rates at t=60 s and t=120 s: held 60 s so far
    assert rig.raised("temp_rising") == []
    clock.advance(60)
    await rig.svc.poll_once()  # rate at t=180 s: held 120 s
    assert len(rig.raised("temp_rising")) == 1


async def test_single_temperature_spike_does_not_raise(clock, store):
    temps = [20.0, 22.5] + [22.5] * 5
    b = FakeBattery([bat(55, temp=t) for t in temps])
    rig = Rig(clock, store, config(mode="travel"), b)
    await rig.polls(len(temps), every=60)
    assert rig.raised("temp_rising") == []


async def test_temp_rising_ignores_reading_15_s_ago(clock, store):
    b = FakeBattery([bat(55, temp=20.0), bat(55, temp=22.0)])
    rig = Rig(clock, store, config(mode="travel"), b)
    await rig.polls(2, every=15)
    ctx = rig.bat._context(clock.mono(), clock.wall(), rig.bat._held_decision())
    assert ctx.cell_temp_rise_per_min is None


async def test_temp_rise_spike_is_not_recounted_while_battery_unreadable(clock, store):
    err = DriverError("not advertising")
    b = FakeBattery([bat(55, temp=20.0), bat(55, temp=22.5), err, err, err],
                    limit_failures=0)
    rig = Rig(clock, store, config(mode="travel"), b)
    await rig.polls(2, every=60)  # one 2.5 C/min rate
    await rig.polls(3, every=60)  # three failed reads (~120 s later and beyond)
    assert rig.raised("temp_rising") == []


# --- isolation ---------------------------------------------------------------

async def test_failing_notifier_flush_does_not_stop_poll(clock, store):
    class Broken:
        name = "broken"

        async def send(self, event):
            raise RuntimeError("boom")

    b = FakeBattery([bat(61)])
    cfg = config()
    svc = Service(cfg, {"battery": b}, store, Dispatcher(store, [Broken()], wall=clock.wall),
                  mono=clock.mono, wall=clock.wall, http=mock_http([]))
    for _ in range(3):
        await svc.poll_once()
        clock.advance(60)
    assert b.writes == [False]
    await svc.shutdown()


# --- shutdown ----------------------------------------------------------------

async def test_shutdown_turns_charge_on_when_warm(clock, store):
    b = FakeBattery([bat(55, on=False)])
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    assert b.writes == []
    await rig.svc.shutdown()
    assert b.writes == [True]
    assert rig.http.is_closed


async def test_shutdown_leaves_off_when_cold(clock, store):
    b = FakeBattery([bat(55, on=False, temp=-5.0)])
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert b.writes == []


async def test_shutdown_after_acked_off_with_failing_read_turns_charge_on(clock, store):
    # I1: self._bat is the pre-send reading (charge on); the shutdown read fails
    b = FakeBattery([bat(61), DriverError("phone app connected")])
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    assert b.writes == [False]
    await rig.svc.shutdown()
    assert b.writes == [False, True]


async def test_shutdown_on_is_retried_after_driver_error(clock, store):
    b = FakeBattery([bat(55, on=False)], write_failures=1)
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert b.writes == [True, True]
    assert rig.sleeps == [5.0]


async def test_shutdown_on_gives_up_after_3_tries(clock, store):
    b = FakeBattery([bat(55, on=False)], write_error=DriverError("busy"))
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert b.writes == [True, True, True]
    assert rig.sleeps == [5.0, 5.0]
    assert rig.http.is_closed


# --- run loop and systemd notify ----------------------------------------------

async def test_loop_uses_verify_interval_until_confirmed(clock, store):
    b = FakeBattery([bat(61), bat(58)])
    rig = Rig(clock, store, config(), b)
    stop = asyncio.Event()

    async def sleep(s):
        await rig.fake_sleep(s)
        if len(rig.sleeps) == 2:
            stop.set()

    rig.svc._rt.sleep = sleep
    await rig.bat.loop(stop)
    assert rig.sleeps == [15, 60]  # verifying the off command, then normal cadence
    assert b.writes == [False]


async def test_run_returns_promptly_when_stopped(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    stop = asyncio.Event()

    async def never(s):
        await asyncio.Event().wait()

    rig.svc._sleep = never
    task = asyncio.create_task(rig.svc.run(stop))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    stop.set()
    await asyncio.wait_for(task, 1.0)


def test_sd_notify_abstract_socket():
    calls = []
    assert sd_notify("READY=1", env={"NOTIFY_SOCKET": "@sd/notify"},
                     send=lambda addr, data: calls.append((addr, data)))
    assert calls == [("\0sd/notify", b"READY=1")]


def test_sd_notify_path_socket():
    calls = []
    sd_notify("WATCHDOG=1", env={"NOTIFY_SOCKET": "/run/systemd/notify"},
              send=lambda addr, data: calls.append((addr, data)))
    assert calls == [("/run/systemd/notify", b"WATCHDOG=1")]


def test_sd_notify_no_socket_is_noop():
    calls = []
    assert not sd_notify("READY=1", env={}, send=lambda a, d: calls.append(a))
    assert calls == []


def test_sd_notify_send_error_is_swallowed():
    def boom(addr, data):
        raise OSError("no such socket")

    assert not sd_notify("READY=1", env={"NOTIFY_SOCKET": "/nope"}, send=boom)


# --- CLI ---------------------------------------------------------------------

def write_config(tmp_path, extra=""):
    """MCP and the web page are off: these tests must not open a port."""
    path = tmp_path / "config.toml"
    path.write_text(
        f'db_path = "{(tmp_path / "x.db").as_posix()}"\n'
        '[battery]\naddress = "AA:BB:CC:DD:EE:01"\n'
        '[charger]\naddress = "AA:BB:CC:DD:EE:02"\n'
        '[control]\nallow_writes = true\nmode = "storage"\n[mcp]\nenabled = false\n'
        '[web]\nenabled = false\n' + extra
    )
    return str(path)


def test_cli_snapshot_is_read_only(tmp_path, monkeypatch, capsys):
    b = FakeBattery([bat(61)])
    c = FakeCharger([chg()])
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {"battery": b, "charger": c})
    assert cli.main(["snapshot", "--config", write_config(tmp_path)]) == 0
    assert b.writes == [] and b.limit_reads == 0
    assert b.reads == 1 and c.reads == 1
    out = capsys.readouterr().out
    assert "soc" in out and "TEST-MODEL" in out
    assert not (tmp_path / "x.db").exists()  # snapshot does not touch the database


def test_cli_snapshot_read_failure_exits_1(tmp_path, monkeypatch):
    b = FakeBattery([DriverError("away")])
    drivers = {"battery": b, "charger": FakeCharger([chg()])}
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: drivers)
    assert cli.main(["snapshot", "--config", write_config(tmp_path)]) == 1


def test_config_error_exits_78(tmp_path, capsys):
    path = tmp_path / "config.toml"
    path.write_text("nonsense = 1\n")
    assert cli.main(["run", "--config", str(path)]) == cli.EXIT_CONFIG == 78
    assert "nonsense" in capsys.readouterr().err


def test_unknown_alert_key_exits_78(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {"battery": FakeBattery([bat()])})
    path = write_config(tmp_path, "[alerts]\nno_such_alert = 3.0\n")
    assert cli.main(["run", "--config", path]) == 78
    assert "no_such_alert" in capsys.readouterr().err


def test_battery_disabled_exits_78(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {"battery": FakeBattery([bat()])})
    path = tmp_path / "config.toml"
    path.write_text(
        f'db_path = "{(tmp_path / "x.db").as_posix()}"\n'
        '[battery]\naddress = "AA:BB:CC:DD:EE:01"\nenabled = false\n'
        '[charger]\naddress = "AA:BB:CC:DD:EE:02"\n'
    )
    assert cli.main(["run", "--config", str(path)]) == 78
    assert "battery.enabled" in capsys.readouterr().err


def test_the_service_runs_without_its_database(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    b = FakeBattery([bat(61, on=False, temp=1.0)])  # between trip and recover
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {
        "battery": b, "charger": FakeCharger([chg()])})
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)
    tries, open_store, seen = [], cli.open_store, []
    monkeypatch.setattr(cli, "open_store",
                        lambda *args, **kwargs: tries.append(args) or open_store(*args, **kwargs))

    async def run_once(self, stop):
        seen.extend(json.loads(text) for _, text in self._store.outbox_pending())
        await self.poll_once()
        seen.append(self._store.latest_battery("battery").soc)

    monkeypatch.setattr(Service, "run", run_once)
    path = write_config(tmp_path)
    missing = tmp_path / "no" / "x.db"
    text = open(path).read().replace((tmp_path / "x.db").as_posix(), missing.as_posix())
    with open(path, "w") as f:
        f.write(text)
    assert cli.main(["run", "--config", path]) == 0
    assert len(tries) == 2
    alert, not_kept, soc = seen
    assert (not_kept["key"], not_kept["tier"]) == ("state_not_kept", "warning")
    assert (alert["key"], alert["tier"], alert["kind"], alert["device"]) == (
        "database_unavailable", "urgent", "raised", "")
    assert alert["message"] == (
        "History is not being saved: the database cannot be opened (unable to open database "
        "file). The mode and the other options are those of the config file")
    assert soc == 61
    assert "mode storage (config file, the saved mode could not be read)" in caplog.text
    assert b.writes == []  # also not at the end: a cold latch may have been saved
    assert not missing.parent.exists()


def run_once(tmp_path, monkeypatch, battery, during=None):
    """`bluepowmon run` with one poll in place of the loops."""
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {
        "battery": battery, "charger": FakeCharger([chg()])})

    async def once(self, stop):
        await self.poll_once()
        if during is not None:
            during(self)

    monkeypatch.setattr(Service, "run", once)
    assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
    return battery.writes


GARBAGE = b"not a database\n" * 200


def run_until_replaced(tmp_path, monkeypatch, battery, polls=1):
    """`bluepowmon run` until the database is back in its place, then some polls."""
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {
        "battery": battery, "charger": FakeCharger([chg()])})
    seen = []

    async def once(self, stop):
        await self.poll_once()
        async with asyncio.timeout(20):
            while self.database_error is not None:
                await asyncio.sleep(0.001)
        for _ in range(polls):
            await self.poll_once()
        seen.append((self.devices["battery"].mode.value, self.backup))

    monkeypatch.setattr(Service, "run", once)
    assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
    return seen[0]


def between():
    """A cell between trip and recover: charging must be on already, or must wait."""
    return FakeBattery([bat(45, on=False, temp=1.0)])


def make_backup(tmp_path, options=None):
    """A backup from a warm day, in which nothing speaks against charging."""
    source = Store(str(tmp_path / "source.db"))
    source.put({
        "controller": json.dumps({"cold_latched": "0", "mode": "storage"}), "cold_seen": "none",
        "limits": json.dumps({"trip_c": -5.0, "recover_c": -3.0}), "limits_refused": "none",
        **({} if options is None else {"options": json.dumps(options)})})
    source.close()
    path = backup.make(str(tmp_path / "source.db"), tmp_path / "backups", WALL0 - 86400,
                       lambda: False)
    (tmp_path / "source.db").unlink()
    return path


@pytest.mark.parametrize("with_backup", [True, False])
def test_with_a_damaged_database_a_cell_counts_as_cold(tmp_path, monkeypatch, with_backup):
    (tmp_path / "x.db").write_bytes(GARBAGE)
    if with_backup:
        make_backup(tmp_path)
    cold = between()
    run_until_replaced(tmp_path, monkeypatch, cold, polls=3)
    assert cold.writes == []
    assert run_once(tmp_path, monkeypatch, between()) == []
    assert run_once(tmp_path, monkeypatch, FakeBattery([bat(45, on=False, temp=2.0)])) == [True]


def test_a_cold_state_read_from_a_damaged_database_is_not_trusted(tmp_path, monkeypatch):
    """What can be read says that all is warm, and that is no proof."""
    make_backup(tmp_path).rename(tmp_path / "x.db")
    store = Store(str(tmp_path / "x.db"))
    store.add_battery("battery", replace(bat(), details={"x": "NEWEST"}))
    store.close()
    data = (tmp_path / "x.db").read_bytes()
    at = data.index(b"NEWEST") // 4096 * 4096
    (tmp_path / "x.db").write_bytes(data[:at] + b"\xa5" * 4096 + data[at + 4096:])
    assert backup.salvage(tmp_path / "x.db").state["cold_seen"] == "none"
    cold = between()
    run_until_replaced(tmp_path, monkeypatch, cold, polls=3)
    assert cold.writes == []
    assert run_once(tmp_path, monkeypatch, between()) == []


@pytest.mark.parametrize("fault", ["limits", "config"])
def test_a_damaged_database_is_not_forgotten_before_there_is_a_controller(
        tmp_path, monkeypatch, fault):
    (tmp_path / "x.db").write_bytes(GARBAGE)
    if fault != "config":
        away = FakeBattery([bat(45, on=False, temp=20.0)], limit_failures=1000)
        run_until_replaced(tmp_path, monkeypatch, away)
        assert away.writes == []
    else:
        monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {"battery": FakeBattery([bat()])})
        path = write_config(tmp_path, "[alerts]\nno_such_alert = 3.0\n")
        assert cli.main(["run", "--config", path]) == 78
    assert run_once(tmp_path, monkeypatch, between()) == []


def fail_at(patch, step, error, db):
    """``error`` while the replacement of the database is made."""
    real = {"put": Store.put, "replace": os.replace}

    def put(self, *args, **kwargs):
        if not self.in_memory:
            raise error
        real["put"](self, *args, **kwargs)

    def replace(source, target):
        if os.path.normpath(target) == str(db):
            raise error
        real["replace"](source, target)

    if step == "create":
        patch.setattr(Store, "put", put)
    else:
        patch.setattr(os, "replace", replace)


@pytest.mark.parametrize("with_backup", [True, False])
@pytest.mark.parametrize("step", ["create", "swap"])
def test_a_replacement_that_fails_leaves_no_file_without_the_cold_mark(
        tmp_path, monkeypatch, step, with_backup):
    """With a full disk, and again at each try; then a run that has space."""
    db = tmp_path / "x.db"
    db.write_bytes(GARBAGE)
    if with_backup:
        make_backup(tmp_path)
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)
    monkeypatch.setattr(keeper, "ROUND_S", 0)
    alerts = []

    async def once(self, stop):
        async with asyncio.timeout(20):
            while not self.alerts.active():
                await self.poll_once()
                await asyncio.sleep(0.001)
        await self.poll_once()
        alerts.extend(self.alerts.active())

    for _ in range(2):
        cold = between()
        with monkeypatch.context() as patch:
            fail_at(patch, step, sqlite3.OperationalError("database or disk is full"), db)
            patch.setattr(cli, "build_drivers", lambda cfg, *_, cold=cold: {
                "battery": cold, "charger": FakeCharger([chg()])})
            patch.setattr(Service, "run", once)
            assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
        assert cold.writes == []
        assert "disk is full" in alerts[-1]["message"]
        if step == "create":
            assert db.read_bytes() == GARBAGE
        else:
            assert not db.exists()
    cold = between()
    run_until_replaced(tmp_path, monkeypatch, cold, polls=3)
    assert cold.writes == [] and run_once(tmp_path, monkeypatch, between()) == []
    [aside] = tmp_path.glob("x.db.corrupt-*")
    assert aside.read_bytes() == GARBAGE


@pytest.mark.parametrize("with_backup", [True, False])
@pytest.mark.parametrize("step", ["create", "swap", "attach"])
def test_a_process_that_ends_during_the_replacement_loses_no_cold_state(
        tmp_path, monkeypatch, step, with_backup):
    """The files as they are at that moment, and the next start with them."""
    db, copy = tmp_path / "x.db", tmp_path / "power cut"
    db.write_bytes(GARBAGE)
    if with_backup:
        make_backup(tmp_path)
    copy.mkdir()

    def freeze(*_args, **_kwargs):
        if not list(copy.iterdir()):
            for path in tmp_path.iterdir():
                if path.is_file() and path.suffix != ".toml":
                    shutil.copy(path, copy)
            if with_backup:
                shutil.copytree(tmp_path / "backups", copy / "backups")
        raise sqlite3.OperationalError("cut")

    real = os.replace
    with monkeypatch.context() as patch:
        if step == "create":
            patch.setattr(Store, "put", lambda self, *a, _put=Store.put, **k: (
                _put(self, *a, **k) if self.in_memory else freeze()))
        elif step == "swap":
            patch.setattr(os, "replace", lambda a, b: (
                freeze() if os.path.normpath(b) == str(db) else real(a, b)))
        else:
            patch.setattr(Store, "add_rows_of", freeze)
        patch.setattr(keeper, "ROUND_S", 0)

        async def once(self, stop):
            async with asyncio.timeout(20):
                while not list(copy.iterdir()) or not self.alerts.active():
                    await asyncio.sleep(0.001)

        first = between()
        patch.setattr(cli, "build_drivers", lambda cfg, *_: {
            "battery": first, "charger": FakeCharger([chg()])})
        patch.setattr(Service, "run", once)
        assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
        assert first.writes == []
    assert (copy / "x.db").exists() == (step != "swap")
    assert (copy / "x.db.partial").exists() == (step != "attach")
    monkeypatch.setattr(keeper, "CUT_OFF_WAIT_S", 0)
    for _ in range(2):
        cold = between()
        run_until_replaced(copy, monkeypatch, cold, polls=3)
        assert cold.writes == []
    db = sqlite3.connect(copy / "x.db")
    try:
        told = [k for k, in db.execute("SELECT key FROM events") if k == "database_repaired"]
    finally:
        db.close()
    assert len(told) == 1


def test_the_file_has_the_cold_latch_as_soon_as_the_cold_mark_has_gone(tmp_path, monkeypatch):
    """The power fails right after what was in memory was written into the replacement."""
    copy, polled = tmp_path / "power cut", threading.Event()
    (tmp_path / "x.db").write_bytes(GARBAGE)
    make_backup(tmp_path)
    copy.mkdir()
    real_restore, real_add = backup.restore, Store.add_rows_of

    def restore(*args, **kwargs):
        assert polled.wait(20)
        return real_restore(*args, **kwargs)

    def add_rows_of(self, *args, **kwargs):
        real_add(self, *args, **kwargs)
        for path in tmp_path.glob("x.db*"):
            shutil.copy(path, copy)

    async def once(self, stop):
        await self.poll_once()
        assert self.devices["battery"].controller.cold_latched
        polled.set()
        async with asyncio.timeout(20):
            while self.database_error is not None:
                await asyncio.sleep(0.001)

    with monkeypatch.context() as patch:
        patch.setattr(backup, "restore", restore)
        patch.setattr(Store, "add_rows_of", add_rows_of)
        patch.setattr(cli, "build_drivers", lambda cfg, *_: {
            "battery": between(), "charger": FakeCharger([chg()])})
        patch.setattr(Service, "run", once)
        assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
    assert (copy / "x.db").exists()
    assert run_once(copy, monkeypatch, between()) == []


def test_a_repair_that_the_power_cut_off_waits_for_an_hour(tmp_path, monkeypatch):
    (tmp_path / "x.db").write_bytes(GARBAGE)
    (tmp_path / "x.db.partial").write_bytes(b"")
    monkeypatch.setattr(keeper, "ROUND_S", 0)
    notes = []

    async def once(self, stop):
        async with asyncio.timeout(20):
            while not self.alerts.active():
                await asyncio.sleep(0.001)
        notes.extend(self.alerts.active())

    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {
        "battery": between(), "charger": FakeCharger([chg()])})
    monkeypatch.setattr(Service, "run", once)
    assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
    assert "an hour after the start" in notes[0]["message"]
    assert (tmp_path / "x.db").read_bytes() == GARBAGE


def test_a_new_database_begins_with_the_cold_mark(tmp_path, monkeypatch):
    """There is no way to tell a first start from a file that was lost."""
    assert run_once(tmp_path, monkeypatch, between()) == []
    assert run_once(tmp_path, monkeypatch, FakeBattery([bat(45, on=False, temp=2.0)])) == [True]


def test_a_first_start_tells_nothing(tmp_path, monkeypatch, caplog):
    seen = []

    def look(svc):
        api = control_api.ControlApi(svc, svc._store, svc._file.db_path)
        seen.append(api.status()["service"]["faults"])
        seen.append([e["key"] for e in svc._store.events(0)])

    run_once(tmp_path, monkeypatch, FakeBattery([bat(55)]), look)
    assert seen == [[], []] and "missing" not in caplog.text


def test_the_mode_after_the_database_file_was_lost(tmp_path, monkeypatch):
    taken = make_backup(tmp_path, {"battery": {"mode": "travel"}})
    cold = between()
    mode, facts = run_until_replaced(tmp_path, monkeypatch, cold)
    assert mode == "travel" and cold.writes == []
    assert facts["restored"] == {
        "at": facts["restored"]["at"], "backup": backup.taken_at(taken), "kept": None,
        "options": True, "from_backup": True}
    with contextlib.closing(sqlite3.connect(tmp_path / "x.db")) as db:
        [(told,)] = db.execute("SELECT message FROM events WHERE key = 'database_repaired'")
    assert "file was missing" in told and "mode of battery: travel" in told


@pytest.mark.parametrize("readable", [True, False])
def test_the_mode_after_a_damaged_database(tmp_path, monkeypatch, caplog, readable):
    """The latest one if it can be read, otherwise that of the backup."""
    caplog.set_level(logging.INFO)
    taken = make_backup(tmp_path, {"battery": {"mode": "travel"}})
    store = Store(str(tmp_path / "x.db"))
    store.set_state("options", json.dumps({"battery": {"mode": "travel", "low_soc": 44}}))
    store.add_battery("battery", replace(bat(), details={"x": "NEWEST"}))
    store.close()
    if readable:
        data = (tmp_path / "x.db").read_bytes()
        at = data.index(b"NEWEST") // 4096 * 4096
        (tmp_path / "x.db").write_bytes(data[:at] + b"\xa5" * 4096 + data[at + 4096:])
    else:
        (tmp_path / "x.db").write_bytes(GARBAGE)
    mode, facts = run_until_replaced(tmp_path, monkeypatch, FakeBattery([bat(55)]))
    assert mode == "travel"
    assert facts["restored"]["backup"] == backup.taken_at(taken)
    assert facts["restored"]["options"] is not readable
    db = sqlite3.connect(tmp_path / "x.db")
    try:
        [(options,)] = db.execute("SELECT value FROM state WHERE key = 'options'")
        [(told,)] = db.execute("SELECT message FROM events WHERE key = 'database_repaired'")
    finally:
        db.close()
    assert ("low_soc" in options) == readable
    from_backup = "The mode and the other options are those of the backup of "
    assert (from_backup in told) == (not readable)
    assert (from_backup in caplog.text) == (not readable)
    assert ("mode travel (saved option)" in caplog.text) == readable
    if not readable:
        assert "battery battery: mode travel, as in the backup" in caplog.text


def test_the_end_of_the_service_saves_what_was_in_memory(tmp_path, monkeypatch):
    real, tries = cli.open_store, []

    def open_store(*args, **kwargs):
        tries.append(args)
        if len(tries) <= 2:
            raise sqlite3.OperationalError("unable to open database file")
        return real(*args, **kwargs)

    for module in (cli, keeper):
        monkeypatch.setattr(module, "open_store", open_store)
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)
    cold = FakeBattery([bat(45, on=False, temp=-1.0)])
    assert run_once(tmp_path, monkeypatch, cold,
                    lambda svc: svc.set_option("battery", "mode", "travel")) == []
    modes = []
    warmer = FakeBattery([bat(45, on=False, temp=1.0)])
    assert run_once(tmp_path, monkeypatch, warmer,
                    lambda svc: modes.append(svc.devices["battery"].mode.value)) == []
    assert modes == ["travel"]


def test_a_failed_conversion_is_not_tried_twice_at_the_start(tmp_path, monkeypatch):
    db = sqlite3.connect(tmp_path / "x.db")
    db.execute("CREATE TABLE battery (ts REAL PRIMARY KEY)")
    db.close()
    tries = []

    def full(table):
        tries.append(table)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store_module, "_columns_of", full)
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)
    monkeypatch.setattr(keeper, "ROUND_S", 0)
    keepers, init = [], keeper.Keeper.__init__

    def noted(self, *args, **kwargs):
        init(self, *args, **kwargs)
        keepers.append(self)

    monkeypatch.setattr(keeper.Keeper, "__init__", noted)
    notes = []

    async def once(self, stop):
        await keepers[0].round()
        notes.append(self.database_note)

    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {
        "battery": FakeBattery([bat()]), "charger": FakeCharger([chg()])})
    monkeypatch.setattr(Service, "run", once)
    assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
    assert len(tries) == 1 and "conversion" in notes[0]


@pytest.mark.parametrize("lost", [
    {"database_error": "gone"}, {"database_error": "damaged", "being_replaced": True}])
async def test_without_the_saved_state_a_cell_counts_as_cold(clock, store, lost):
    b = FakeBattery([bat(45, on=False, temp=t) for t in (1.0, 1.9, None, 2.0)])
    rig = Rig(clock, store, config(), b, **lost)
    await rig.polls(3)
    assert b.writes == []
    clock.advance(60)
    await rig.polls(1)
    assert b.writes == [True]


async def test_a_dry_run_without_the_database_sends_nothing(clock, store):
    b = FakeBattery([bat(45, on=False)])
    rig = Rig(clock, store, config(allow_writes=False), b, database_error="gone")
    await rig.polls(3)
    await rig.svc.shutdown()
    assert b.writes == []


def test_build_drivers_passes_charger_device_id():
    battery, charger = config(charger=True).devices
    charger = replace(charger, config=replace(charger.config, device_id=17))
    drivers = cli.build_drivers(replace(config(), devices=(battery, charger)))
    assert list(drivers) == ["battery", "charger"]
    assert drivers["charger"]._device_id == 17


def test_cli_run_stops_and_shuts_down(tmp_path, monkeypatch):
    b = FakeBattery([bat(55, on=False)])
    drivers = {"battery": b, "charger": FakeCharger([chg()])}
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: drivers)

    async def run_once(self, stop):
        await self.poll_once()

    monkeypatch.setattr(Service, "run", run_once)
    assert cli.main(["run", "--config", write_config(tmp_path)]) == 0
    assert b.writes == [True]  # shutdown turned charging on (warm, storage, charge off)


def test_the_start_logs_the_mode_in_force_and_its_source(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    store = Store(str(tmp_path / "x.db"))
    store.set_state("options", json.dumps({"house": {"mode": "travel"},
                                           "trailer": {"low_soc": 40}}))
    store.close()
    path = tmp_path / "config.toml"
    path.write_text(f'''db_path = "{(tmp_path / "x.db").as_posix()}"
[control]
mode = "storage"
[batteries.house]
address = "AA:BB:CC:DD:EE:01"
[batteries.trailer]
address = "AA:BB:CC:DD:EE:02"
[mcp]
enabled = false
[web]
enabled = false
''')
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: {
        "house": FakeBattery([bat(55)]), "trailer": FakeBattery([bat(55)])})

    async def run_once(self, stop):
        await self.poll_once()

    monkeypatch.setattr(Service, "run", run_once)
    assert cli.main(["run", "--config", str(path)]) == 0
    lines = [r.getMessage() for r in caplog.records if ": mode " in r.getMessage()]
    assert lines == [
        "battery house (wattcycle): mode travel (saved option), allow_writes False",
        "battery trailer (wattcycle): mode storage (config file), allow_writes False"]

    # the database opens, but what was saved in it cannot be read
    caplog.clear()
    get_state = Store.get_state

    def broken(self, key):
        if key == "options":
            raise sqlite3.OperationalError("disk I/O error")
        return get_state(self, key)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "get_state", broken)
        assert cli.main(["run", "--config", str(path)]) == 0
    unread = "config file, the saved mode could not be read"
    assert [m for r in caplog.records if (m := r.getMessage()).startswith("battery ")] == [
        f"battery house (wattcycle): mode storage ({unread}), allow_writes False",
        f"battery trailer (wattcycle): mode storage ({unread}), allow_writes False"]

    # nor can the file with what was changed while there was no database
    caplog.clear()
    (tmp_path / "x.db.safety").write_bytes(b"")
    assert cli.main(["run", "--config", str(path)]) == 0
    lost = "a later change of the mode could not be read"
    assert [m for r in caplog.records if (m := r.getMessage()).startswith("battery ")] == [
        f"battery house (wattcycle): mode travel (saved option, {lost}), allow_writes False",
        f"battery trailer (wattcycle): mode storage (config file, {lost}), allow_writes False"]


def test_cli_run_with_corrupt_database_starts_and_alerts(tmp_path, monkeypatch, caplog):
    # I4: a garbage database must not cause a restart loop
    caplog.set_level(logging.INFO)
    (tmp_path / "x.db").write_bytes(GARBAGE)
    b = FakeBattery([bat(55)])
    run_until_replaced(tmp_path, monkeypatch, b)
    [moved] = tmp_path.glob("x.db.corrupt-*")
    assert moved.read_bytes() == GARBAGE
    assert b.reads >= 1  # the service ran, first in memory and then on a fresh database
    assert "alert [urgent] database_repaired" in caplog.text
    assert "alert [urgent] database_unavailable" not in caplog.text


async def test_skipped_poll_keeps_last_decision_for_alerts(clock, store):
    # guard engages, CHARGE_ON acked, next read fails: the guard alert must not flap
    load = bat(55, on=False, current=-10.0)
    b = FakeBattery([load, load, DriverError("phone app connected"), load])
    rig = Rig(clock, store, config(), b)
    await rig.polls(4, every=30)
    assert b.writes == [True]
    guard = [e for e in rig.rec.events if e.key == "discharge_guard" and e.tier is not Tier.INFO]
    assert [e.kind for e in guard] == ["raised"]


async def cycling_load(clock, store, pause_min, pause_a):
    """A day in storage mode with a load of 6 A for 12 minutes, then a pause."""
    b = FakeBattery([
        replace(bat(58, on=False, current=-6.0 if n % (12 + pause_min) < 12 else pause_a),
                ts=WALL0 + 60 * n)
        for n in range(24 * 60)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(24 * 60)
    return rig


async def test_a_cycling_load_gives_one_discharge_guard_message_a_day(clock, store):
    rig = await cycling_load(clock, store, 18, -0.3)  # a fridge, no charger
    assert rig.battery.writes == [True]
    # every message of the day, notes included
    assert sorted(e.key for e in rig.rec.events) == [
        "charge_on_sent", "discharge_guard", "guard_on"]
    [guard] = [e for e in rig.rec.events if e.key == "discharge_guard"]
    assert guard.kind == "raised" and guard.message == (
        "Discharge guard: a load drew a large current while charging was off. To protect the "
        "battery's charge switch, charging is allowed when such a load comes and for some "
        "time after it")


async def test_a_cycling_load_on_weak_solar_gives_few_messages_a_day(clock, store):
    rig = await cycling_load(clock, store, 15, 2.0)
    alerts = [(e.key, e.kind) for e in rig.rec.events if e.kind != "note"]
    assert len(alerts) <= 12, len(alerts)
    assert len(rig.rec.events) <= 36, len(rig.rec.events)  # with the notes


async def test_weak_solar_below_the_band_reports_no_charge_current_as_one_alert(clock, store):
    """At or below low_soc charging is wanted, so there is no discharge guard: each load
    of 12 minutes raises no_charge_current and each sunny pause of 15 minutes clears it."""
    spy = SpyStore(store)
    b = FakeBattery([
        replace(bat(45, current=-6.0 if n % 27 < 12 else 2.0), ts=WALL0 + 60 * n)
        for n in range(24 * 60)])
    rig = Rig(clock, spy, config(), b)
    seen = {}
    for n in range(24 * 60):
        await rig.polls(1)
        seen[n] = {a["key"]: a["message"] for a in rig.svc.devices["battery"].status()["alerts"]}
        clock.advance(60)
    key = "no_charge_current"
    # all alert keys: two normal raises and clears, and the third raise
    assert [(e.key, e.kind) for e in rig.rec.events if e.tier is not Tier.INFO] == [
        (key, "raised"), (key, "cleared"), (key, "raised"), (key, "cleared"), (key, "raised")]
    again = (". This keeps coming back, so it is reported as one alert until it has stayed "
             "away for 6 hours")
    for n in range(3 * 27, 24 * 60):
        if n % 27 < 10:  # within the hold time of 600 s
            text = "No charge current: present again, but not yet long enough to count"
        elif n % 27 < 12:
            text = "Charging wanted but current is -6.0 A"
        else:
            text = "No charge current: cleared for now"
        assert seen[n] == {key: text + again}, n
    # the alert state is written once at the start and with each of the five
    assert len([c for c in spy.calls if c == ("set_state", "alerts")]) == 6


class CyclingBattery(FakeBattery):
    """Read once a minute. The state of charge follows the current, and there is
    no charge current while the Charge MOS is off."""

    def __init__(self, soc, current, capacity_ah):
        super().__init__([bat(int(soc), on=False)])
        self.capacity_ah = capacity_ah
        self.soc = self.peak = soc
        self._current, self._minute = current, 0

    async def read(self):
        r = await super().read()
        amps = self._current(self._minute)
        if not r.charge_mos_on or self.soc >= 100:
            amps = min(amps, 0.0)
        self.soc = min(100.0, self.soc + amps / 60 / self.capacity_ah * 100)
        self.peak = max(self.peak, self.soc)
        r = replace(r, soc=int(self.soc), current=amps, ts=WALL0 + 60 * self._minute)
        self._minute += 1
        return r


@pytest.mark.parametrize("current,soc,capacity_ah,writes", [
    # large enough to stay in the band all day
    pytest.param(lambda m: -6.0 if m % 30 < 12 else -0.3, 58, 800, 1, id="fridge"),
    pytest.param(lambda m: -6.0 if m % 27 < 12 else 2.0, 58, 800, 9, id="weak solar"),
    # above the band; the patterns (i) to (iii) of test_controller.py
    pytest.param(lambda m: -6.0 if m < 5 or 30 <= m < 35 else 2.0 if m < 35 else 60.0,
                 61, 100, 4, id="solar, then strong"),
    pytest.param(lambda m: -6.0 if m % 30 < 3 else 20.0, 65, 100, 8, id="strong, with loads"),
    pytest.param(lambda m: -6.0 if m < 5 else 0.0 if m % 9 == 0 else 60.0,
                 65, 100, 2, id="strong, with gaps"),
])
async def test_messages_and_writes_of_a_day_with_loads(
        clock, store, current, soc, capacity_ah, writes):
    b = CyclingBattery(soc, current, capacity_ah)
    rig = Rig(clock, store, config(), b)
    await rig.polls(24 * 60)
    assert len(b.writes) <= writes, len(b.writes)
    # all alert keys; the notes are in the log and the history but are not sent out
    sent = [(e.key, e.kind) for e in rig.rec.events if e.tier is not Tier.INFO]
    assert len(sent) <= 4, sent
    assert sent.count(("discharge_guard", "raised")) == 1


async def test_loads_above_the_band_stay_reported_for_days(clock, store):
    # 8 hours of sun a day, and a load all day and night: each night the battery comes
    # back into the band, and each day it charges far above it
    def current(m):
        return -10.0 if m % 30 < 12 else 30.0 if m % 1440 < 480 else -2.0

    b = CyclingBattery(58, current, 200)
    rig = Rig(clock, store, config(), b)
    days_above, back_in_band = set(), False
    for minute in range(3 * 1440):
        clock.advance(60)
        await rig.polls(1)
        shown = [a["message"] for a in rig.bat.engine.active() if a["key"] == "guard_above_band"]
        if b.soc >= 65:
            days_above.add(minute // 1440)
            assert shown, (minute, b.soc)
        elif days_above and b.soc < 60:
            back_in_band = True
            assert f"State of charge now {int(b.soc)}%" in shown[0]
    assert days_above == {0, 1, 2} and back_in_band
    assert [e.kind for e in rig.rec.events if e.key == "guard_above_band"] == ["raised"]


# --- a low cell --------------------------------------------------------------

def low_cell(n, **kw):
    """Reading n of a battery with a low cell."""
    return replace(bat(**kw), ts=WALL0 + 60 * n, cell_voltages=(3.3, 3.05, 3.3, 3.3))


@pytest.mark.parametrize("mode", ["travel", "storage"])
async def test_a_low_cell_ends_charging_off(clock, store, mode):
    store.set_state("options", json.dumps({"battery": {"charging": "off"}}))
    b = FakeBattery([low_cell(n, on=False) for n in range(6)])
    rig = Rig(clock, store, config(mode=mode), b)
    await rig.polls(2)
    assert rig.bat.charging == "off" and b.writes == []
    await rig.polls(1)
    # saved in the same poll, so also if the power fails now
    assert rig.bat.charging == "auto" and json.loads(store.get_state("options")) == {}
    clock.advance(60)
    await rig.polls(3)
    assert b.writes == [True]
    [note] = [e for e in rig.rec.events if e.key == "charging_resumed"]
    assert note.tier is Tier.WARNING
    assert note.message == (
        'Charging option returned from "off" to "auto" because a cell was low and the '
        "battery is to be charged until it is full")
    [low] = [e for e in rig.rec.events if e.key == "low_cell_on"]
    assert low.tier is Tier.WARNING and low.message.startswith("A cell is low")


async def test_a_low_cell_sends_nothing_without_allow_writes(clock, store):
    b = FakeBattery([low_cell(n, on=False) for n in range(6)])
    rig = Rig(clock, store, config(allow_writes=False), b)
    await rig.polls(6)
    assert rig.bat.controller.low_cell and rig.bat.decision.wanted_on
    await rig.svc.shutdown()
    assert b.writes == []


async def test_a_low_cell_in_the_cold_sends_nothing(clock, store):
    b = FakeBattery([low_cell(n, on=False, temp=-1.0) for n in range(6)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(6)
    assert rig.bat.controller.low_cell and rig.bat.decision.cold_blocked
    await rig.svc.shutdown()
    assert b.writes == []


# --- a clock that cannot be trusted --------------------------------------------

def calibrated(store, days_ago):
    """Saved state of a battery in storage mode whose charging is off."""
    store.set_state("controller", json.dumps({
        "mode": "storage", "storage_on": "0",
        "last_calibration": repr(WALL0 - days_ago * 86400)}))


async def test_a_boot_with_a_wrong_clock_starts_no_calibration(clock, store):
    calibrated(store, days_ago=10)
    clock.wall_t += 200 * 86400
    b = FakeBattery([bat(on=False)] * 30)
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    clock.wall_t -= 200 * 86400  # network time
    clock.advance(60)
    await rig.polls(20)
    assert b.writes == [] and not rig.bat.decision.calibrating
    saved = json.loads(store.get_state("controller"))
    assert saved["last_calibration"] == repr(WALL0 - 10 * 86400)


@pytest.mark.parametrize("temp, writes", [(20.0, [True]), (-1.0, []), (None, [])])
async def test_a_due_calibration_starts_once_the_clock_is_trusted(clock, store, temp, writes):
    calibrated(store, days_ago=121)
    b = FakeBattery([bat(on=False, temp=temp)] * 7)
    rig = Rig(clock, store, config(), b)
    await rig.polls(5)
    assert b.writes == [] and not rig.bat.decision.calibrating
    clock.advance(60)
    await rig.polls(1)
    assert b.writes == writes and rig.bat.decision.calibrating is bool(writes)


async def test_the_heartbeat_looks_at_the_clock_too(clock, store):
    rig = Rig(clock, store, config(), FakeBattery([bat()]))
    stop = asyncio.Event()

    async def sleep(s):
        clock.advance(s)
        if len(rig.sleeps) == 10:
            stop.set()
        rig.sleeps.append(s)

    rig.svc._sleep = sleep
    await rig.svc._heartbeat(stop)
    assert rig.svc._rt.clock.trusted


# --- internal failures ---------------------------------------------------------

class SpyStore:
    """Wraps a Store: records write calls; raises from writes while broken."""

    WRITES = {"add_battery", "add_charger", "prune", "set_state", "set_cold_state",
              "outbox_add", "outbox_done", "outbox_replace", "outbox_done_many"}

    def __init__(self, inner):
        self.inner = inner
        self.broken = False
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name not in self.WRITES:
            return attr

        def write(*args, **kwargs):
            self.calls.append((name, args[0] if name == "set_state" else None))
            if self.broken:
                raise sqlite3.OperationalError("disk I/O error")
            return attr(*args, **kwargs)

        return write


def internal(rig, kind=None):
    return [e for e in rig.rec.events
            if e.key == "internal_error" and (kind is None or e.kind == kind)]


def break_controller(monkeypatch):
    def boom(self, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(monitor.ChargeController, "step", boom)


async def test_controller_exception_raises_internal_error_after_3_polls(
        clock, store, monkeypatch):
    break_controller(monkeypatch)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    await rig.polls(2)
    assert internal(rig) == []
    await rig.polls(1)
    [ev] = internal(rig)
    assert ev.kind == "raised" and ev.tier is Tier.URGENT
    # what the error says can hold anything, a serial number too, so it is only in the log
    assert ev.message == "Internal error in controller: RuntimeError; see the service log"
    await rig.polls(3)
    assert len(internal(rig)) == 1  # no repeat before urgent_repeat_s


async def test_internal_error_repeats_while_failing(clock, store, monkeypatch):
    break_controller(monkeypatch)
    rig = Rig(clock, store, config(urgent_repeat_s=600), FakeBattery([bat(55)]))
    await rig.polls(3)
    clock.advance(600)
    await rig.svc.poll_once()
    assert [e.kind for e in internal(rig)] == ["raised", "repeat"]
    assert internal(rig, "repeat")[0].tier is Tier.URGENT


async def test_internal_error_clears_when_stage_recovers(clock, store, monkeypatch):
    break_controller(monkeypatch)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    await rig.polls(4)
    monkeypatch.undo()
    clock.advance(60)
    await rig.svc.poll_once()
    assert [e.kind for e in internal(rig)] == ["raised", "cleared"]
    [cleared] = internal(rig, "cleared")
    assert cleared.message == "Cleared: internal error"
    await rig.polls(3)
    assert len(internal(rig)) == 2


async def test_one_off_stage_failure_is_only_logged(clock, store, monkeypatch, caplog):
    rig = Rig(clock, store, config(), FakeBattery([bat(55)]))
    real = monitor.ChargeController.step
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] % 3 == 1:  # fails on polls 1, 4, 7: never 3 in a row
            raise RuntimeError("once")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(monitor.ChargeController, "step", flaky)
    await rig.polls(8)
    assert internal(rig) == []
    assert "controller failed" in caplog.text


async def test_alert_reaches_notifier_when_store_is_broken(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(mode="travel"), FakeBattery([bat(10)]))
    await rig.polls(1)
    spy.broken = True
    await rig.polls(4, every=60)  # the first of these is not advanced: advance by hand
    clock.advance(60)
    await rig.svc.poll_once()
    [soc] = rig.raised("soc_urgent")
    assert soc.tier is Tier.URGENT
    assert store.outbox_pending() == []  # it never reached the outbox: sent directly
    assert [e.kind for e in internal(rig)] == ["raised"]
    assert all(e.key != "soc_urgent" for e in rig.svc.delivery._unqueued)  # delivered: not kept


def refuse(rig, key):
    """Make the rig's recorder refuse (but record) events with this key."""
    rec = rig.rec

    async def send(event):
        rec.events.append(event)
        return event.key != key

    rec.send = send


async def test_unqueued_events_are_queued_when_store_recovers(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(mode="travel"), FakeBattery([bat(10)]))
    await rig.polls(1)
    refuse(rig, "soc_urgent")  # the direct send fails: the event must be kept
    note = AlertEvent(wall=WALL0, key="a_note", tier=Tier.INFO, kind="note", message="n")
    rig.svc.delivery._unqueued = [note]  # INFO: never sent directly, always kept
    spy.broken = True
    clock.advance(60)
    await rig.svc.poll_once()  # soc_urgent raised; enqueue fails; direct send refused
    held = [(e.key, e.kind) for e in rig.svc.delivery._unqueued]
    assert held[0] == ("a_note", "note")
    assert ("soc_urgent", "raised") in held
    assert ("soc_low", "raised") in held  # over the one-per-poll budget: kept
    spy.broken = False
    rig.rec.send = Recorder.send.__get__(rig.rec)
    queued = []
    real_add = store.outbox_add
    store.outbox_add = lambda text: queued.append(json.loads(text)) or real_add(text)
    clock.advance(60)
    await rig.svc.poll_once()
    assert [(q["key"], q["kind"]) for q in queued] == held  # queued once each, in order
    assert rig.svc.delivery._unqueued == []
    assert store.outbox_pending() == []  # and delivered by the flush


async def test_event_sent_directly_is_not_delivered_again_after_recovery(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(mode="travel"), FakeBattery([bat(10)]))
    await rig.polls(1)
    spy.broken = True
    clock.advance(60)
    await rig.svc.poll_once()  # soc_urgent raised and sent directly
    assert len(rig.raised("soc_urgent")) == 1
    assert [e.key for e in rig.svc.delivery._unqueued] == ["soc_low"]  # over the budget: kept
    spy.broken = False
    await rig.polls(4)
    assert len(rig.raised("soc_urgent")) == 1
    assert len(rig.raised("soc_low")) == 1  # queued on recovery, delivered once


async def test_internal_error_sent_directly_is_not_kept(clock, store, monkeypatch):
    break_controller(monkeypatch)
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(), FakeBattery([bat(55)]))
    await rig.polls(1)
    spy.broken = True
    await rig.polls(4)
    assert [e.kind for e in internal(rig)] == ["raised"]
    assert all(e.key != "internal_error" for e in rig.svc.delivery._unqueued)
    spy.broken = False
    await rig.polls(2)
    assert [e.kind for e in internal(rig)] == ["raised"]  # not delivered a second time


async def test_unqueued_events_are_capped(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(mode="travel"), FakeBattery([bat(55)]))
    old = [AlertEvent(wall=WALL0, key=f"k{i}", tier=Tier.INFO, kind="note", message="x")
           for i in range(250)]
    rig.svc.delivery._unqueued = list(old)
    spy.broken = True
    await rig.svc.poll_once()
    assert len(rig.svc.delivery._unqueued) == delivery.UNQUEUED_MAX == 200
    assert rig.svc.delivery._unqueued[0].key == "k50"  # oldest dropped


def _ev(key, tier):
    return AlertEvent(wall=WALL0, key=key, tier=tier, kind="raised", message=key)


async def test_one_direct_send_per_poll_urgent_first_then_oldest(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(), FakeBattery([bat(55)]))
    await rig.polls(1)
    assert delivery.DIRECT_SENDS_PER_ROUND == 1
    w1, note, u1 = _ev("w1", Tier.WARNING), _ev("note", Tier.INFO), _ev("u1", Tier.URGENT)
    w2, u2 = _ev("w2", Tier.WARNING), _ev("u2", Tier.URGENT)
    rig.svc.delivery._unqueued = [w1, note, u1, w2, u2]  # held from earlier polls: eligible
    spy.broken = True
    sent = []
    real = rig.svc.delivery._dispatcher.send_now

    async def send_now(event):
        sent.append(event.key)
        return await real(event)

    rig.svc.delivery._dispatcher.send_now = send_now
    expected = [
        ["u1"],
        ["u1", "u2"],
        # internal_error is raised this poll (3rd failed enqueue) after w1 used
        # the budget: it is held, and goes first next poll (urgent)
        ["u1", "u2", "w1"],
        ["u1", "u2", "w1", "internal_error"],
        ["u1", "u2", "w1", "internal_error", "w2"],
        ["u1", "u2", "w1", "internal_error", "w2"],  # only INFO left: never sent
    ]
    for want in expected:
        clock.advance(60)
        await rig.svc.poll_once()
        assert sent == want
    assert [e.key for e in rig.svc.delivery._unqueued] == ["note"]


async def test_refused_direct_send_is_retried_next_poll(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(), FakeBattery([bat(55)]))
    await rig.polls(1)
    u1, w1 = _ev("u1", Tier.URGENT), _ev("w1", Tier.WARNING)
    rig.svc.delivery._unqueued = [u1, w1]
    refuse(rig, "u1")
    spy.broken = True
    clock.advance(60)
    await rig.svc.poll_once()
    assert [e.key for e in rig.rec.events] == ["u1"]  # refused: w1 waits its turn
    assert [e.key for e in rig.svc.delivery._unqueued] == ["u1", "w1"]
    rig.rec.send = Recorder.send.__get__(rig.rec)
    clock.advance(60)
    await rig.svc.poll_once()
    assert [e.key for e in rig.rec.events] == ["u1", "u1"]
    assert [e.key for e in rig.svc.delivery._unqueued] == ["w1"]


async def test_events_are_queued_before_alert_state_is_saved(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(mode="travel"), FakeBattery([bat(10)]))
    await rig.polls(2)
    assert rig.raised("soc_urgent")
    names = [c for c in spy.calls if c[0] in ("outbox_add", "set_state")]
    last_add = max(i for i, c in enumerate(names) if c[0] == "outbox_add")
    assert names[last_add + 1] == ("set_state", "alerts")


# --- driver time limits ------------------------------------------------------

TIMEOUT = 0.05  # driver_timeout_s for these tests: a hang costs 50 ms


class Hang:
    """Awaitable stand-in for a hung BlueZ call. With hang_cleanup the
    coroutine's finally: block hangs too after it is cancelled, until release
    is set (tests set it at the end so no task is left pending)."""

    def __init__(self, hang_cleanup: bool = False) -> None:
        self.hang_cleanup = hang_cleanup
        self.release = asyncio.Event()
        self.calls = 0
        self.tasks = []  # the task running each call

    async def __call__(self, *args, **kwargs):
        self.calls += 1
        self.tasks.append(asyncio.current_task())
        try:
            await asyncio.Event().wait()  # never set
        finally:
            if self.hang_cleanup:
                await self.release.wait()

    async def settle(self) -> None:
        self.release.set()
        for _ in range(5):
            await asyncio.sleep(0)


def timed_rig(clock, store, cfg, battery, charger=None):
    return Rig(clock, store, cfg, battery, charger=charger, driver_timeout_s=TIMEOUT)


def test_driver_timeout_default_and_keyword(clock, store):
    assert monitor.DRIVER_TIMEOUT_S == 45.0
    svc = Service(config(), {"battery": FakeBattery([bat()])}, store,
                  Dispatcher(store, [], wall=clock.wall), mono=clock.mono,
                  wall=clock.wall, driver_timeout_s=1.5)
    assert svc._rt.driver_timeout_s == 1.5


async def test_hung_battery_read_times_out_and_poll_continues(clock, store):
    async def body():
        b = FakeBattery([bat(55)])
        c = FakeCharger([chg()])
        rig = timed_rig(clock, store, config(charger=True), b, charger=c)
        hang = Hang()
        real_read = b.read
        b.read = hang
        await rig.svc.poll_once()  # returns despite the hung battery read
        assert hang.calls == 1
        assert c.reads == 1  # the charger is still read
        assert store.latest_battery("battery") is None
        b.read = real_read
        clock.advance(60)
        await rig.svc.poll_once()
        assert store.latest_battery("battery") is not None
        await hang.settle()

    await asyncio.wait_for(body(), 2)


async def test_hung_cold_limits_read_times_out_and_is_retried(clock, store):
    async def body():
        b = FakeBattery([bat(61)])
        rig = timed_rig(clock, store, config(), b)
        hang = Hang()
        real_limits = b.read_cold_limits
        b.read_cold_limits = hang
        await rig.svc.poll_once()
        assert hang.calls == 1
        assert rig.bat.controller is None
        assert store.latest_battery("battery") is not None  # the reading is still stored
        b.read_cold_limits = real_limits
        clock.advance(60)
        await rig.svc.poll_once()
        assert rig.bat.controller is not None
        await hang.settle()

    await asyncio.wait_for(body(), 2)


async def test_hung_charger_read_does_not_block_battery_logic(clock, store):
    async def body():
        b = FakeBattery([bat(61)])
        c = FakeCharger([chg()])
        hang = Hang()
        c.read = hang
        rig = timed_rig(clock, store, config(charger=True), b, charger=c)
        await rig.polls(2, every=15)
        assert hang.calls == 2
        assert b.writes == [False]
        assert store.latest_battery("battery") is not None
        await hang.settle()

    await asyncio.wait_for(body(), 2)


async def test_hung_write_counts_as_undelivered(clock, store, monkeypatch):
    async def body():
        from bluepowmon.controller import ChargeController

        seen = []
        real_confirm = ChargeController.confirm_sent

        def spy(self, mono, command, ok, delivered=True):
            seen.append((command.name, ok, delivered))
            return real_confirm(self, mono, command, ok, delivered=delivered)

        monkeypatch.setattr(ChargeController, "confirm_sent", spy)
        b = FakeBattery([bat(61)])
        hang = Hang()
        b.set_charge_mos = hang
        rig = timed_rig(clock, store, config(), b)
        await rig.polls(4, every=15)
        assert hang.calls == 4  # retried every poll: no attempt used up
        assert seen == [("CHARGE_OFF", False, False)] * 4
        assert rig.raised("write_failed") == []
        await hang.settle()

    await asyncio.wait_for(body(), 2)


async def test_hung_shutdown_write_gives_up(clock, store):
    async def body():
        b = FakeBattery([bat(55, on=False)])
        rig = timed_rig(clock, store, config(), b)
        await rig.svc.poll_once()
        hang = Hang()
        b.set_charge_mos = hang
        await rig.svc.shutdown()
        assert hang.calls == monitor.SHUTDOWN_WRITE_ATTEMPTS
        assert rig.sleeps == [monitor.SHUTDOWN_RETRY_S] * (monitor.SHUTDOWN_WRITE_ATTEMPTS - 1)
        assert rig.http.is_closed
        await hang.settle()

    await asyncio.wait_for(body(), 2)


async def test_hung_cleanup_does_not_block(clock, store):
    async def body():
        b = FakeBattery([bat(55)])
        hang = Hang(hang_cleanup=True)
        rig = timed_rig(clock, store, config(), b)
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(DriverError, match=r"timed out after 0\.05 s"):
            await rig.bat._bounded(hang())
        assert loop.time() - started < 1.0
        await rig.svc.poll_once()  # the loop carries on meanwhile
        assert store.latest_battery("battery") is not None
        await hang.settle()  # now let the abandoned cleanup finish

    await asyncio.wait_for(body(), 2)


async def test_abandoned_call_is_not_garbage_collected(clock, store, caplog):
    # asyncio keeps only weak references to tasks: a timed-out call parked on a
    # future reachable only from its own frame must still be kept alive
    async def hung_private():
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.Event().wait()  # cleanup hangs on a frame-local Event

    async def body():
        rig = timed_rig(clock, store, config(), FakeBattery([bat()]))
        with pytest.raises(DriverError):
            await rig.bat._bounded(hung_private())
        for _ in range(3):
            await asyncio.sleep(0)  # let the cancellation reach the finally: block
        gc.collect()
        assert "destroyed but it is pending" not in caplog.text
        [task] = rig.bat._abandoned
        task.cancel()  # interrupt the hung cleanup so nothing is left pending
        for _ in range(3):
            await asyncio.sleep(0)
        assert rig.bat._abandoned == set()

    caplog.set_level(logging.ERROR, logger="asyncio")
    await asyncio.wait_for(body(), 2)


async def test_cancelling_caller_of_bounded_cancels_driver_call(clock, store):
    async def body():
        rig = Rig(clock, store, config(), FakeBattery([bat()]))  # 45 s limit: no timeout
        hang = Hang()
        caller = asyncio.ensure_future(rig.bat._bounded(hang()))
        for _ in range(3):
            await asyncio.sleep(0)
        assert hang.calls == 1
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        for _ in range(3):
            await asyncio.sleep(0)
        [inner] = hang.tasks
        assert inner.cancelled()

    await asyncio.wait_for(body(), 2)


async def test_soc_falling_not_raised_after_long_gap(clock, store):
    old = replace(bat(soc=60, on=False), ts=WALL0 - 30 * 86400)
    store.add_battery("battery", old)
    rig = Rig(clock, store, config(mode="storage"), FakeBattery([bat(soc=55, on=False)]))
    await rig.polls(3)
    assert rig.raised("soc_falling") == []


async def test_max_full_ah_queried_once(clock, store):
    spy = CountingStore(store, "max_full_ah")
    battery = FakeBattery([bat()] * 5 + [replace(bat(), full_ah=104.0)])
    rig = Rig(clock, spy, config(), battery)
    await rig.polls(5)
    assert spy.calls["max_full_ah"] == 1
    assert rig.bat._max_full_ah == 100.0
    await rig.polls(1)
    assert spy.calls["max_full_ah"] == 1
    assert rig.bat._max_full_ah == 104.0
    assert rig.bat._context(clock.mono(), clock.wall(), monitor.NO_DECISION).max_full_ah == 104.0


# --- Task 8: stuck alerts fail the dead-man check -----------------------------

def _deadman_urls(rig):
    return [str(r.url) for r in rig.requests if str(r.url).startswith(DEADMAN)]


async def test_deadman_fail_url_pinged_when_outbox_stuck_for_an_hour(clock, store):
    up = {"ok": False}
    cfg = config(mode="travel", ntfy_url=NTFY, deadman_url=DEADMAN)
    rig = Rig(clock, store, cfg, FakeBattery([bat(10)]), notifiers="real",
              status=lambda req: 200 if (up["ok"] or str(req.url).startswith(DEADMAN)) else 500)
    await rig.polls(60)  # 0 .. 3540 s: backlog younger than an hour
    assert set(_deadman_urls(rig)) == {DEADMAN}
    await rig.polls(12)  # up to 4260 s
    urls = _deadman_urls(rig)
    assert urls[-1] == DEADMAN + "/fail"
    up["ok"] = True
    rig.requests.clear()
    await rig.polls(7)
    assert store.outbox_count() == 0
    assert _deadman_urls(rig)[-1] == DEADMAN


async def test_deadman_fail_disabled_when_suffix_empty(clock, store):
    cfg = config(mode="travel", ntfy_url=NTFY, deadman_url=DEADMAN, deadman_fail_suffix="")
    rig = Rig(clock, store, cfg, FakeBattery([bat(10)]), notifiers="real",
              status=lambda req: 200 if str(req.url).startswith(DEADMAN) else 500)
    await rig.polls(80)
    assert set(_deadman_urls(rig)) == {DEADMAN}


async def test_state_written_only_on_change(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(), FakeBattery([bat(55)]))
    await rig.polls(5)
    keys = [c[1] for c in spy.calls if c[0] == "set_state"]
    # with the limits, in one transaction
    assert spy.calls.count(("set_cold_state", None)) == 1 and "controller" not in keys
    assert keys.count("alerts") == 1


async def test_failed_state_write_is_retried_next_poll(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(), FakeBattery([bat(55)]))
    spy.broken = True
    await rig.polls(1)
    spy.broken = False
    await rig.polls(2)
    assert store.get_state("controller") is not None
    assert store.get_state("alerts") is not None


# --- final review: lost alerts fail the dead-man check; history read failure --

async def test_deadman_fail_after_permanent_drop_until_fail_after_passes(clock, store):
    ntfy = {"status": 403}
    cfg = config(mode="travel", ntfy_url=NTFY, deadman_url=DEADMAN)
    rig = Rig(clock, store, cfg, FakeBattery([bat(10)]), notifiers="real",
              status=lambda req: 200 if str(req.url).startswith(DEADMAN) else ntfy["status"])
    await rig.polls(2)  # soc_urgent raised at t=60 and dropped with 403
    assert rig.svc.delivery._dispatcher.last_drop_at == clock.mono()
    assert store.outbox_count() == 0  # the outbox is empty: backlog alone would not fail
    assert _deadman_urls(rig) == [DEADMAN]  # t=0 ping came before the drop
    ntfy["status"] = 200
    rig.requests.clear()
    clock.advance(60)
    await rig.polls(59)  # 120 .. 3600 s: within an hour of the drop
    assert _deadman_urls(rig) == [DEADMAN + "/fail"] * 12  # 300 .. 3600 s
    rig.requests.clear()
    clock.advance(60)
    await rig.polls(6)  # 3660 .. 3960 s: the drop is an hour old by the 3900 s ping
    assert _deadman_urls(rig) == [DEADMAN]


async def test_deadman_permanent_drop_ignored_when_suffix_empty(clock, store):
    cfg = config(mode="travel", ntfy_url=NTFY, deadman_url=DEADMAN, deadman_fail_suffix="")
    rig = Rig(clock, store, cfg, FakeBattery([bat(10)]), notifiers="real",
              status=lambda req: 200 if str(req.url).startswith(DEADMAN) else 403)
    await rig.polls(10)
    assert set(_deadman_urls(rig)) == {DEADMAN}


def _hold_unqueued(rig, spy):
    """Make soc_urgent stay in _unqueued: outbox unwritable, direct send refused."""
    refuse(rig, "soc_urgent")
    spy.broken = True


async def test_deadman_fail_when_non_info_event_held_unqueued(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(mode="travel", deadman_url=DEADMAN), FakeBattery([bat(10)]))
    _hold_unqueued(rig, spy)
    await rig.polls(60)  # 0 .. 3540 s: held for less than an hour
    assert any(e.key == "soc_urgent" for e in rig.svc.delivery._unqueued)
    assert set(_deadman_urls(rig)) == {DEADMAN}
    rig.requests.clear()
    clock.advance(60)
    await rig.polls(12)  # up to 4260 s
    assert _deadman_urls(rig)[-1] == DEADMAN + "/fail"
    spy.broken = False  # outbox writable again: held events are queued and delivered
    rig.rec.send = Recorder.send.__get__(rig.rec)
    rig.requests.clear()
    clock.advance(60)
    await rig.polls(6)
    assert rig.svc.delivery._unqueued == []
    assert _deadman_urls(rig)[-1] == DEADMAN


async def test_deadman_held_info_events_do_not_fail(clock, store):
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(deadman_url=DEADMAN), FakeBattery([bat(55)]))
    note = AlertEvent(wall=WALL0, key="a_note", tier=Tier.INFO, kind="note", message="n")
    rig.svc.delivery._unqueued = [note]
    spy.broken = True
    await rig.polls(80)
    assert any(e.key == "a_note" for e in rig.svc.delivery._unqueued)
    assert set(_deadman_urls(rig)) == {DEADMAN}


async def test_deadman_held_unqueued_ignored_when_suffix_empty(clock, store):
    spy = SpyStore(store)
    cfg = config(mode="travel", deadman_url=DEADMAN, deadman_fail_suffix="")
    rig = Rig(clock, spy, cfg, FakeBattery([bat(10)]))
    _hold_unqueued(rig, spy)
    await rig.polls(80)
    assert any(e.key == "soc_urgent" for e in rig.svc.delivery._unqueued)
    assert set(_deadman_urls(rig)) == {DEADMAN}


async def test_alerts_still_run_when_history_read_fails(clock, store, caplog):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    store.soc_at_or_before = broken
    rig = Rig(clock, store, config(mode="travel"), FakeBattery([bat(10)]))
    await rig.polls(2)  # soc_urgent has a 60 s hold
    assert len(rig.raised("soc_urgent")) == 1
    assert rig.bat.stages.failures.get("alerts") == 0
    assert "SoC of 24 h ago" in caplog.text


# --- daily settings snapshots ---------------------------------------------------

def settings_notes(rig):
    return [e for e in rig.rec.events if e.key == "settings_changed"]


async def test_settings_read_at_start_and_daily(clock, store):
    b, c = FakeBattery([bat(55)]), FakeCharger([chg()])
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(1)
    assert b.settings_reads == 1 and c.settings_reads == 1
    assert set(store.latest_settings("battery")) == set(b.raw_settings)
    assert set(store.latest_settings("charger")) == set(c.raw_settings)
    clock.advance(3600)
    await rig.svc.poll_once()
    assert b.settings_reads == 1 and c.settings_reads == 1
    clock.advance(monitor.SETTINGS_REFRESH_S - 3600)
    await rig.svc.poll_once()
    assert b.settings_reads == 2 and c.settings_reads == 2
    assert monitor.SETTINGS_REFRESH_S == 86400 and monitor.SETTINGS_RETRY_S == 3600


async def test_settings_not_read_from_disabled_charger(clock, store):
    c = FakeCharger([chg()])
    rig = Rig(clock, store, config(charger=False), FakeBattery([bat(55)]))
    await rig.polls(1)
    assert c.settings_reads == 0
    assert store.latest_settings("charger") == {}


def record_calls(fake, names, order):
    for name in names:
        real = getattr(fake, name)

        def wrap(*a, real=real, name=name, **kw):
            order.append(name)
            return real(*a, **kw)

        setattr(fake, name, wrap)


async def test_settings_read_after_battery_read_and_controller(clock, store):
    order = []
    b = FakeBattery([bat(61)])
    c = FakeCharger([chg()])
    record_calls(b, ("read_cold_limits", "read_settings", "read", "set_charge_mos"), order)
    record_calls(c, ("read",), order)
    c_settings = c.read_settings

    async def charger_settings():
        order.append("charger read_settings")
        return await c_settings()

    c.read_settings = charger_settings
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(1)
    # each device's settings come last in that device's own poll
    assert order == ["read", "charger read_settings",
                     "read_cold_limits", "read", "set_charge_mos", "read_settings"]


async def test_failing_settings_read_does_not_delay_control_in_that_poll(clock, store):
    b = FakeBattery([bat(61)], settings_failures=1)
    c = FakeCharger([chg()], settings_failures=1)
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(1)
    assert b.settings_reads == 1 and c.settings_reads == 1
    assert b.writes == [False]  # the controller sent in the same poll
    assert store.latest_battery("battery") is not None
    assert store.latest_charger("charger") is not None
    assert internal(rig) == []


async def test_hung_settings_read_does_not_delay_control_in_that_poll(clock, store):
    async def body():
        b = FakeBattery([bat(61)])
        hang = Hang()
        b.read_settings = hang
        rig = timed_rig(clock, store, config(), b)
        await rig.svc.poll_once()
        assert hang.calls == 1
        assert b.writes == [False]
        assert store.latest_battery("battery") is not None
        assert internal(rig) == []
        await hang.settle()

    await asyncio.wait_for(body(), 2)


async def test_first_settings_read_raises_no_note(clock, store):
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat(55)]),
              charger=FakeCharger([chg()]))
    await rig.polls(1)
    assert settings_notes(rig) == []


async def test_changed_setting_raises_info_note(clock, store):
    b = FakeBattery([bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    b.raw_settings = {**b.raw_settings, 70: b"\x99\x98"}
    clock.advance(monitor.SETTINGS_REFRESH_S)
    await rig.svc.poll_once()
    [note] = settings_notes(rig)
    assert note.tier is Tier.INFO and note.kind == "note"
    assert "battery" in note.message and "0x0046" in note.message
    assert store.latest_settings("battery")[70] == "9998"


async def test_settings_change_seen_after_restart(clock, store):
    b = FakeBattery([bat(55)])
    await Rig(clock, store, config(), b).polls(1)
    b.raw_settings = {**b.raw_settings, 1: b"\x01\x02\x03"}
    clock.advance(60)
    rig = Rig(clock, store, config(), b)  # a new service on the same database
    await rig.polls(1)
    [note] = settings_notes(rig)
    assert note.message == "battery setting 0x0001 changed"


async def test_charger_clock_change_is_not_a_settings_change(clock, store):
    c = FakeCharger([chg()])
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat(55)]), charger=c)
    await rig.polls(1)
    block = bytearray(c.raw_settings[0xE001])
    block[33 * 2:39 * 2] = bytes(range(100, 112))
    c.raw_settings = {**c.raw_settings, 0xE001: bytes(block)}
    clock.advance(monitor.SETTINGS_REFRESH_S)
    await rig.svc.poll_once()
    assert settings_notes(rig) == []
    stored = store.latest_settings("charger")[0xE001]
    assert stored == block.hex()  # stored as read
    block[33 * 2 - 1] += 1  # just outside the clock
    c.raw_settings = {**c.raw_settings, 0xE001: bytes(block)}
    clock.advance(monitor.SETTINGS_REFRESH_S)
    await rig.svc.poll_once()
    [note] = settings_notes(rig)
    assert note.message == "charger setting 0xe001 changed"


async def test_unwatched_change_is_stored_without_note(clock, store):
    b = FakeBattery([bat(55)])
    c = FakeCharger([chg()])
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(1)
    b.raw_settings = {**b.raw_settings, 50: b"\x50\x51", 30: b"\x30", 146: b"\x92"}
    c.raw_settings = {**c.raw_settings, 0x001F: b"\x00\x09" * 9}
    clock.advance(monitor.SETTINGS_REFRESH_S)
    await rig.svc.poll_once()
    assert settings_notes(rig) == []
    assert store.latest_settings("battery")[50] == "5051"
    assert store.latest_settings("charger")[0x001F] == "0009" * 9


async def test_settings_failure_does_not_block_control_or_count(clock, store):
    b = FakeBattery([bat(61)], settings_failures=5)
    rig = Rig(clock, store, config(), b)
    await rig.polls(5)
    assert b.limit_reads == 1
    assert b.settings_reads == 1  # not retried every poll
    assert b.writes == [False]  # the controller stepped (61 % in storage: charge off)
    assert internal(rig) == []
    assert store.latest_settings("battery") == {}
    clock.advance(monitor.SETTINGS_RETRY_S - 4 * 60 - 1)
    await rig.svc.poll_once()
    assert b.settings_reads == 1
    clock.advance(1)
    await rig.svc.poll_once()
    assert b.settings_reads == 2


async def test_charger_settings_failure_does_not_stop_battery_settings(clock, store):
    b = FakeBattery([bat(55)])
    c = FakeCharger([chg()], settings_failures=1)
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(1)
    assert store.latest_settings("battery") != {}
    assert store.latest_settings("charger") == {}
    assert c.reads == 1
    clock.advance(monitor.SETTINGS_RETRY_S)
    await rig.svc.poll_once()
    assert c.settings_reads == 2 and b.settings_reads == 1
    assert store.latest_settings("charger") != {}


async def test_settings_store_failure_is_logged_and_retried(clock, store, caplog):
    b = FakeBattery([bat(61)])
    rig = Rig(clock, store, config(), b)
    real = store.add_settings

    def broken(*a, **kw):
        raise sqlite3.OperationalError("disk I/O error")

    store.add_settings = broken
    await rig.polls(1)
    assert b.writes == [False] and store.latest_battery("battery") is not None
    assert internal(rig) == []
    assert "settings" in caplog.text
    store.add_settings = real
    clock.advance(monitor.SETTINGS_RETRY_S)
    await rig.svc.poll_once()
    assert b.settings_reads == 2
    assert store.latest_settings("battery") != {}


async def test_shutdown_closes_the_charger_connection(clock, store):
    c = FakeCharger([chg()])
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat(55)]), c)
    await rig.svc.poll_once()
    assert c.closes == 0
    await rig.svc.shutdown()
    assert c.closes == 1


async def test_shutdown_survives_a_failing_charger_close(clock, store):
    class BadClose(FakeCharger):
        async def close(self):
            raise OSError("adapter gone")

    rig = Rig(clock, store, config(charger=True), FakeBattery([bat(55)]), BadClose([chg()]))
    await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert rig.http.is_closed


# --- cold limits that cannot be read ------------------------------------------

NEVER = 10_000  # as limit_failures: no read of the limits works


async def limits_saved(clock, store, limits=None):
    """A run of the service that read the battery's limits, before a restart."""
    rig = Rig(clock, store, config(), FakeBattery([bat(55, on=False)], limits=limits))
    await rig.svc.poll_once()
    assert rig.battery.writes == []
    clock.advance(60)


def unread(rig, key="limits_unread"):
    return [e for e in rig.rec.events if e.key == key]


@pytest.mark.parametrize(("temp", "sent"), [
    (12.0, True), (10.0, True), (9.9, False), (8.0, False), (0.0, False), (-5.0, False),
    (None, False), (-273.0, False), (150.0, False)])
async def test_saved_limits_are_used_after_a_restart(clock, store, temp, sent):
    await limits_saved(clock, store)  # trip 0 C
    b = FakeBattery([bat(45, on=False, temp=temp)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    assert b.writes == [True] * sent
    assert rig.bat.limits == ColdLimits(0.0, 2.0)
    if not sent:
        await rig.polls(60)
        assert b.writes == [] and rig.raised("write_undelivered") == []


async def test_saved_limits_and_a_stale_temperature_send_nothing(clock, store):
    await limits_saved(clock, store)
    b = FakeBattery([bat(55, on=False), DriverError("away")], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    rig.svc.set_option("battery", "mode", "travel")  # "on" is wanted from now on
    clock.advance(301)
    await rig.polls(20)
    assert b.writes == []


@pytest.mark.parametrize("failures", [0, NEVER])
async def test_a_reading_that_gets_too_old_while_the_limits_are_read_sends_nothing(
        clock, store, failures):
    b = FakeBattery([bat(55, on=False), bat(45, on=False)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    b._limit_failures, read = failures, b.read_cold_limits

    async def slow():
        clock.advance(301)
        return await read()

    b.read_cold_limits = slow
    clock.advance(7200)
    await rig.svc.poll_once()
    assert b.limit_reads == 2 and b.writes == []


async def test_a_saved_cold_latch_holds_with_saved_limits(clock, store):
    # trip 9 C, recover 13 C: it was cold before the restart, and 11 C is recovering
    first = FakeBattery([bat(45, on=False, temp=8.0)], limits=ColdLimits(9.0, 13.0))
    await Rig(clock, store, config(), first).polls(1)
    b = FakeBattery([bat(45, on=False, temp=t) for t in (11.0, 13.0)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    assert b.writes == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


async def test_fresh_limits_end_the_doubt(clock, store):
    await limits_saved(clock, store)
    b = FakeBattery([bat(45, on=False, temp=8.0)], limit_failures=2)
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    assert b.writes == [] and b.limit_reads == 2  # tried at every poll
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True] and b.limit_reads == 3


async def test_fresh_limits_replace_lower_saved_ones(clock, store):
    # Review Focus 3: 0 C is saved, but the battery has 8 C now
    await limits_saved(clock, store)
    b = FakeBattery([bat(45, on=False, temp=t) for t in (5.0, 5.0, 5.0, 9.0, 10.0)],
                    limits=ColdLimits(8.0, 10.0), limit_failures=1)
    rig = Rig(clock, store, config(), b)
    await rig.polls(4)
    assert b.writes == []  # at 9 C it is recovering
    assert rig.bat.limits == rig.bat.controller._limits == ColdLimits(8.0, 10.0)
    assert json.loads(store.get_state("limits")) == {"trip_c": 8.0, "recover_c": 10.0}
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


@pytest.mark.parametrize("text", [
    "", "nonsense", "[]", "{}", '{"trip_c": 0.0}', '{"trip_c": null, "recover_c": 2.0}',
    '{"trip_c": "x", "recover_c": 2.0}', '{"trip_c": [], "recover_c": 2.0}',
    '{"trip_c": NaN, "recover_c": NaN}', '{"trip_c": -100.0, "recover_c": -99.0}',
    '{"trip_c": 11.0, "recover_c": 12.0}', '{"trip_c": 5.0, "recover_c": 2.0}'])
async def test_saved_nonsense_is_ignored(clock, store, text):
    store.set_state("limits", text)
    b = FakeBattery([bat(45, on=False)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert rig.bat.controller is None and rig.bat.limits is None and b.writes == []
    assert b.reads == 3 and store.latest_battery("battery") is not None


async def test_limits_are_saved_on_a_change_only(clock, store):
    b = FakeBattery([bat(55)])
    rig = Rig(clock, store, config(), b)
    written = state_writes(store, "limits")
    await rig.polls(5)
    assert len(written) == 1
    clock.advance(monitor.LIMITS_REFRESH_S)
    await rig.svc.poll_once()
    assert b.limit_reads == 2 and len(written) == 1
    b._limits = ColdLimits(4.0, 6.0)
    clock.advance(monitor.LIMITS_REFRESH_S)
    await rig.svc.poll_once()
    assert len(written) == 2


async def test_limits_that_cannot_be_saved_do_not_stop_control(clock, store):
    b = FakeBattery([bat(61)])
    rig = Rig(clock, store, config(), b)
    both = store.set_cold_state

    def broken(*rows):
        raise sqlite3.OperationalError("disk I/O error")

    store.set_cold_state = broken
    await rig.polls(1)
    assert b.writes == [False]
    store.set_cold_state = both
    clock.advance(60)
    await rig.svc.poll_once()
    assert store.get_state("limits") is not None  # tried again


@pytest.mark.parametrize("saved", [False, True])
async def test_unread_limits_warn_after_30_minutes_and_are_urgent_after_6_hours(
        clock, store, saved):
    if saved:
        await limits_saved(clock, store)
    rig = Rig(clock, store, config(), FakeBattery([bat(55)], limit_failures=NEVER))
    await rig.polls(30)  # 0 .. 29 min
    assert unread(rig) == []
    clock.advance(60)
    await rig.svc.poll_once()
    [ev] = unread(rig)
    assert (ev.kind, ev.tier) == ("raised", Tier.WARNING)
    assert ev.message == "The battery's charge low-temperature limit cannot be read, so " + (
        "charging is switched on only at 10 C or warmer" if saved
        else "charging is not controlled")
    clock.advance(60)
    await rig.polls(329)  # .. 359 min
    assert unread(rig, "limits_unread_urgent") == []
    clock.advance(60)
    await rig.svc.poll_once()
    [ev] = unread(rig, "limits_unread_urgent")
    assert (ev.kind, ev.tier) == ("raised", Tier.URGENT)


async def test_a_silent_battery_does_not_count(clock, store):
    away = DriverError("away")
    b = FakeBattery([bat(55)] * 11 + [away] * 500 + [bat(55)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(511 + 19)
    assert unread(rig) == [] and len(rig.raised("battery_silent")) == 1
    await rig.polls(1)  # no time has passed
    assert unread(rig) == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert len(unread(rig)) == 1


async def test_the_alerts_clear_with_a_fresh_read(clock, store):
    b = FakeBattery([bat(55)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(361)
    assert len(unread(rig)) == len(rig.raised("limits_unread_urgent")) == 1
    # a restart does not end them, with or without saved limits
    store.set_state("limits", '{"trip_c": 0.0, "recover_c": 2.0}')
    clock.advance(60)
    b = FakeBattery([bat(55)], limit_failures=3)
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert unread(rig) == [] and unread(rig, "limits_unread_urgent") == []
    active = {a["key"]: a["message"] for a in rig.bat.engine.active()}
    assert "only at 10 C" in active["limits_unread"]
    assert "only at 10 C" in active["limits_unread_urgent"]
    clock.advance(60)
    await rig.svc.poll_once()
    for key in ("limits_unread", "limits_unread_urgent"):
        assert [e.kind for e in unread(rig, key)] == ["cleared"]


async def test_a_driver_that_does_not_control_charging_has_no_unread_limits(clock, store):
    class MonitorOnly(FakeBattery):
        controls_charge = False

    b = MonitorOnly([bat(55)])
    rig = Rig(clock, store, config(allow_writes=False), b)
    await rig.polls(40)
    assert unread(rig) == [] and b.limit_reads == 0


async def waiting_to_charge(clock, store, temp, allow_writes=True):
    """Limits were read 2 h ago, and the next poll wants to switch charging on."""
    b = FakeBattery([bat(55, on=False, temp=temp), bat(45, on=False, temp=temp)])
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.polls(1)
    clock.advance(7200)
    return rig, b


async def test_old_limits_are_read_again_before_on(clock, store):
    rig, b = await waiting_to_charge(clock, store, 7.9)
    b._limits = ColdLimits(8.0, 10.0)  # were 0 and 2 C
    # below the new trip once, so it has to reach the new recover value
    b._script._items[:] = [bat(45, on=False, temp=t) for t in (7.9, 8.1, 9.9, 9.9, 10.0)]
    await rig.svc.poll_once()
    assert b.limit_reads == 2 and b.writes == []
    assert rig.bat.status()["decision"].cold_blocked
    assert [e for e in rig.rec.events if e.key == "charge_on_sent"] == []
    for _ in range(3):
        clock.advance(60)
        await rig.svc.poll_once()
        assert b.writes == []
    assert rig.raised("write_undelivered") == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


@pytest.mark.parametrize("restart", [False, True])
async def test_a_latch_that_ended_by_old_limits_holds_until_the_new_recover_value(
        clock, store, restart):
    b = FakeBattery([bat(55, on=False, temp=t) for t in (2.0, 4.9, 5.0)],
                    limits=ColdLimits(5.0, 5.0))
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert not rig.bat.controller.cold_latched
    if restart:
        await rig.svc.shutdown()  # saves that it has ended
        assert json.loads(store.get_state("controller"))["cold_latched"] == "0"
        b = FakeBattery([bat(45, on=False)])
        rig = Rig(clock, store, config(), b)
    b._limits = ColdLimits(0.0, 8.0)
    b._script._items[:] = [bat(45, on=False, temp=t) for t in (5.0, 7.9, 8.0)]
    clock.advance(7200)
    await rig.polls(2)
    assert b.writes == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


async def test_a_cold_latch_saved_without_the_limits_is_not_known_to_have_ended(clock, store):
    """As an older version left it: which limits ended it, nobody knows."""
    store.set_state("controller", json.dumps({"cold_latched": "0"}))
    b = FakeBattery([bat(45, on=False, temp=t) for t in (3.0, 7.9, 8.0)],
                    limits=ColdLimits(0.0, 8.0))
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    assert b.writes == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


async def test_old_limits_that_have_not_changed_let_on_go_out(clock, store):
    rig, b = await waiting_to_charge(clock, store, 5.0)
    await rig.svc.poll_once()
    assert b.limit_reads == 2 and b.writes == [True]


async def test_limits_read_within_the_hour_are_not_read_again_before_on(clock, store):
    rig, b = await waiting_to_charge(clock, store, 5.0)
    clock.advance(-3600)
    await rig.svc.poll_once()
    assert b.limit_reads == 1 and b.writes == [True]


@pytest.mark.parametrize(("temp", "writes"), [(9.9, []), (10.0, [True])])
async def test_on_with_a_failed_read_needs_ten_degrees(clock, store, temp, writes):
    rig, b = await waiting_to_charge(clock, store, temp)
    b._limit_failures = NEVER
    await rig.svc.poll_once()
    assert b.limit_reads == 2 and b.writes == writes
    if writes:
        return
    clock.advance(60)
    await rig.polls(40)
    assert b.writes == []
    # reported as what it is, not as a command that does not get through
    assert len(unread(rig)) == 1 and "only at 10 C" in unread(rig)[0].message
    assert rig.raised("write_undelivered") == rig.raised("write_failed") == []
    assert [e for e in rig.rec.events if e.key == "charge_on_sent"] == []
    # no attempt was used up: it goes out in the first poll that can read them
    b._limit_failures = 0
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


async def test_a_dry_run_reads_no_extra_limits(clock, store):
    rig, b = await waiting_to_charge(clock, store, 5.0, allow_writes=False)
    await rig.svc.poll_once()
    assert b.limit_reads == 1 and b.writes == []


@pytest.mark.parametrize(("failures", "limits", "writes"), [
    (NEVER, ColdLimits(0.0, 2.0), []),  # 5 C is below the 10 C that doubt needs
    (3, ColdLimits(0.0, 2.0), [True]),
    (3, ColdLimits(6.0, 8.0), [])])
async def test_shutdown_after_a_restart_reads_the_limits_again(
        clock, store, failures, limits, writes):
    await limits_saved(clock, store)
    b = FakeBattery([bat(55, on=False, temp=5.0)], limits=limits, limit_failures=failures)
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert b.limit_reads == 4 and b.writes == writes
    if failures == 3:
        assert json.loads(store.get_state("limits"))["trip_c"] == limits.trip_c


async def stopping_with_old_limits(clock, store, temp, limits, failures=0, allow_writes=True,
                                   age=7200):
    """Shut down with Charge MOS off, by limits (0 and 2 C) read ``age`` seconds ago."""
    b = FakeBattery([bat(55, on=False, temp=temp)])
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.svc.poll_once()
    assert b.limit_reads == 1 and b.writes == []
    clock.advance(age)
    b._limits, b._limit_failures = limits, 1 + failures
    await rig.svc.shutdown()
    return rig, b


@pytest.mark.parametrize(("temp", "limits", "failures", "reads", "writes"), [
    (3.0, ColdLimits(5.0, 7.0), 0, 2, []),  # the trip was raised since
    (3.0, ColdLimits(5.0, 7.0), NEVER, 4, []),
    (9.9, ColdLimits(0.0, 2.0), NEVER, 4, []),
    (12.0, ColdLimits(5.0, 7.0), NEVER, 4, [True]),
    (3.0, ColdLimits(0.0, 2.0), 0, 2, [True]),
    (3.0, ColdLimits(0.0, 2.0), 2, 4, [True]),  # the third try works
    (3.0, ColdLimits(5.0, 7.0), 2, 4, []),
])
async def test_shutdown_reads_old_limits_again_before_on(
        clock, store, temp, limits, failures, reads, writes):
    rig, b = await stopping_with_old_limits(clock, store, temp, limits, failures)
    assert b.limit_reads == reads and b.writes == writes
    if failures < NEVER:
        assert json.loads(store.get_state("limits"))["trip_c"] == limits.trip_c


async def test_shutdown_with_fresh_limits_reads_them_only_once(clock, store):
    rig, b = await stopping_with_old_limits(clock, store, 3.0, ColdLimits(0.0, 2.0), age=3600)
    assert b.limit_reads == 1 and b.writes == [True] and rig.sleeps == []


async def test_shutdown_reads_no_limits_when_nothing_is_to_be_sent(clock, store):
    b = FakeBattery([bat(55, on=True)])
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    clock.advance(7200)
    await rig.svc.shutdown()
    assert b.limit_reads == 1 and b.writes == []


async def test_a_dry_run_shutdown_reads_no_extra_limits_and_sends_nothing(clock, store):
    rig, b = await stopping_with_old_limits(
        clock, store, 12.0, ColdLimits(0.0, 2.0), allow_writes=False)
    assert b.limit_reads == 1 and b.writes == []


@pytest.mark.parametrize(("slow", "writes"), [("limits", []), ("write", [True])])
async def test_shutdown_sends_nothing_by_a_reading_that_got_too_old(
        clock, store, slow, writes):
    b = FakeBattery([bat(55, on=False)], write_error=DriverError("no ack"))
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    clock.advance(7200)
    name = {"limits": "read_cold_limits", "write": "set_charge_mos"}[slow]
    real = getattr(b, name)

    async def takes_long(*a):
        clock.advance(301)
        return await real(*a)

    setattr(b, name, takes_long)
    await rig.svc.shutdown()
    assert b.writes == writes  # no second try


@pytest.mark.parametrize("restart", [False, True])
async def test_a_cell_seen_below_a_raised_trip_must_recover_when_the_daily_read_finds_it(
        clock, store, restart):
    # 7.9 C seen by the old limits of 0 and 2 C; the next poll reads 8 and 10 C first
    b = FakeBattery([bat(55, on=False, temp=7.9)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    b = FakeBattery([bat(45, on=False, temp=t) for t in (8.1, 10.0)],
                    limits=ColdLimits(8.0, 10.0))
    if restart:
        rig = Rig(clock, store, config(), b)
    else:
        rig.bat.driver = b
    clock.advance(monitor.LIMITS_REFRESH_S)
    await rig.svc.poll_once()
    assert b.limit_reads == 1 and b.writes == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


async def test_shutdown_remembers_a_cell_below_the_raised_trip(clock, store):
    b = FakeBattery([bat(55, on=False, temp=t) for t in (7.9, 8.1)])
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    clock.advance(7200)
    b._limits = ColdLimits(8.0, 10.0)
    await rig.svc.shutdown()
    assert b.limit_reads == 2 and b.writes == []
    # and so does the next run, also by saved limits
    clock.advance(60)
    b = FakeBattery([bat(45, on=False, temp=t) for t in (9.9, 10.0)],
                    limits=ColdLimits(8.0, 10.0))
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    assert b.writes == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


async def test_a_cell_below_the_trip_before_the_first_read_of_the_limits_must_recover(
        clock, store):
    b = FakeBattery([bat(45, on=False, temp=t) for t in (-1.0, 1.0, 2.0)], limit_failures=1)
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    assert rig.bat.controller is not None and b.writes == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]


# --- cold limits that the battery reports but that are refused ---

REFUSED = ColdLimits(15.0, 17.0)  # above the highest trip that is accepted


async def test_refused_limits_after_a_restart_send_nothing(clock, store):
    await limits_saved(clock, store)
    b = FakeBattery([bat(45, on=False, temp=12.0)], limits=REFUSED)
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    # losing the connection does not end it
    b._limit_failures = NEVER
    clock.advance(60)
    await rig.polls(20)
    assert b.writes == []
    b._limit_failures, b._limits = 0, ColdLimits(0.0, 2.0)
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == [True]  # accepted: control resumes


WANTS_ON = {
    "band": {}, "travel": {"mode": "travel"}, "option": {"charging": "on"},
    "low cell": {"cells": (2.9, 3.3, 3.3, 3.3)}, "guard": {"current": -80.0},
}


@pytest.mark.parametrize("why", WANTS_ON)
@pytest.mark.parametrize("temp", [5.0, 12.0, 25.0])
async def test_refused_limits_stop_every_reason_to_charge(clock, store, why, temp):
    want = dict(WANTS_ON[why])
    r = replace(bat(45 if why == "band" else 55, on=False, temp=temp,
                    current=want.pop("current", 0.0)),
                cell_voltages=want.pop("cells", (3.3,) * 4))
    b = FakeBattery([bat(55, on=False, temp=temp), r], clock=clock.wall)
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    for key, value in want.items():
        rig.svc.set_option("battery", key, value)
    clock.advance(7200)
    b._limits = REFUSED
    await rig.polls(40)
    assert rig.bat.decision.wanted_on and rig.bat.decision.cold_blocked
    assert b.writes == []
    await rig.svc.shutdown()
    assert b.writes == []


async def test_refused_limits_stop_re_sends_after_write_failed(clock, store):
    b = FakeBattery([bat(45, on=False)], ignore_writes=True)
    rig = Rig(clock, store, config(), b)
    await rig.polls(10)
    assert len(rig.raised("write_failed")) == 1
    before = len(b.writes)
    b._limits = REFUSED
    clock.advance(7200)
    await rig.polls(100)
    assert len(b.writes) == before


@pytest.mark.parametrize("polled", [False, True])
@pytest.mark.parametrize("first_run", [False, True])
async def test_refused_limits_at_shutdown_send_nothing(clock, store, polled, first_run):
    if first_run:
        await limits_saved(clock, store)
    b = FakeBattery([bat(55, on=False, temp=25.0)], limits=REFUSED if first_run else None)
    rig = Rig(clock, store, config(), b)
    if polled or not first_run:
        await rig.svc.poll_once()
    b._limits = REFUSED
    clock.advance(7200)
    if polled:
        await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert b.writes == []


async def refused_before(clock, store, allow_writes=True):
    """Runs of the service that read limits of 0 and 2 C, and after a restart had
    others refused."""
    await limits_saved(clock, store)
    b = FakeBattery([bat(45, on=False, temp=12.0)], limits=REFUSED)
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.polls(2)
    assert b.writes == [] and len(rig.raised("limits_refused")) == 1
    clock.advance(60)


@pytest.mark.parametrize("soc", [45, 61])  # "on" and "off" are wanted
@pytest.mark.parametrize("allow_writes", [False, True])
async def test_refused_limits_stay_refused_after_restarts(clock, store, soc, allow_writes):
    await refused_before(clock, store, allow_writes)
    for _ in range(2):
        b = FakeBattery([bat(soc, on=soc == 61, temp=25.0)], limit_failures=NEVER)
        rig = Rig(clock, store, config(allow_writes=allow_writes), b)
        await rig.polls(30)
        [alert] = [a for a in rig.bat.status()["alerts"] if a["key"] == "limits_refused"]
        assert "before the service restarted" in alert["message"]
        assert "15.0 C" in alert["message"] and "17.0 C" in alert["message"]
        assert "not been read since" in alert["message"]
        assert unread(rig, "limits_refused") == unread(rig) == []  # it just goes on
        await rig.svc.shutdown()
        assert b.writes == []
        clock.advance(60)
    # refused again: the text is about the present
    b = FakeBattery([bat(soc, on=soc == 61, temp=25.0)], limits=ColdLimits(16.0, 18.0))
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.polls(1)
    [alert] = [a for a in rig.bat.status()["alerts"] if a["key"] == "limits_refused"]
    assert "the battery reports" in alert["message"] and "16.0 C" in alert["message"]
    assert b.writes == [] and unread(rig, "limits_refused") == []
    # accepted: control resumes, and the next run knows nothing of it
    b._limits = ColdLimits(0.0, 2.0)
    clock.advance(60)
    await rig.polls(1)
    assert b.writes == ([soc == 45] if allow_writes else [])
    assert [e.kind for e in unread(rig, "limits_refused")] == ["cleared"]
    clock.advance(60)
    b = FakeBattery([bat(45, on=False, temp=12.0)], limit_failures=NEVER)
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.polls(1)
    assert rig.bat.limits_refused is None
    assert b.writes == ([True] if allow_writes else [])


async def test_a_shutdown_before_the_first_poll_keeps_refused_limits(clock, store):
    await refused_before(clock, store)
    b = FakeBattery([bat(45, on=False, temp=25.0)])
    await Rig(clock, store, config(), b).svc.shutdown()
    assert b.writes == []
    b = FakeBattery([bat(45, on=False, temp=25.0)], limit_failures=NEVER)
    await Rig(clock, store, config(), b).polls(3)
    assert b.writes == []


async def test_limits_refused_at_shutdown_are_refused_in_the_next_run(clock, store):
    rig, b = await stopping_with_old_limits(clock, store, 12.0, REFUSED)
    assert b.writes == []
    b = FakeBattery([bat(45, on=False, temp=12.0)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert b.writes == [] and len(rig.raised("limits_refused")) == 1


@pytest.mark.parametrize("text", ["", "nonsense", "[]", "{}", "null", '{"trip_c": null}'])
async def test_an_unreadable_saved_refusal_counts_as_refused(clock, store, text):
    await limits_saved(clock, store)
    store.set_state("limits_refused", text)
    b = FakeBattery([bat(45, on=False, temp=25.0)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert b.writes == []
    [ev] = rig.raised("limits_refused")
    assert "nan" not in ev.message
    b._limit_failures = 0
    clock.advance(60)
    await rig.polls(1)
    assert b.writes == [True] and store.get_state("limits_refused") == monitor.ENDED


async def test_the_refusal_is_written_when_it_begins_and_when_it_ends(clock, store):
    written = state_writes(store, "limits_refused")
    b = FakeBattery([bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert written == []
    clock.advance(monitor.LIMITS_REFRESH_S)
    for i in range(10):
        b._limits = ColdLimits(15.0 + i, 40.0)  # other values are not written
        await rig.polls(1)
        clock.advance(60)
    assert written == [{"durable": True}]
    b._limits = ColdLimits(0.0, 2.0)
    await rig.polls(3)
    assert len(written) == 2


async def test_a_refusal_that_cannot_be_saved_is_tried_again(clock, store):
    b = FakeBattery([bat(55)], limits=REFUSED)
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(), b)
    spy.broken = True
    await rig.polls(1)
    spy.broken, b._limit_failures = False, NEVER
    await rig.polls(1)
    assert json.loads(store.get_state("limits_refused")) == {"trip_c": 15.0, "recover_c": 17.0}


async def test_a_driver_that_no_longer_controls_charging_has_no_refused_limits(clock, store):
    class MonitorOnly(FakeBattery):
        controls_charge = False

    await refused_before(clock, store)
    rig = Rig(clock, store, config(allow_writes=False), MonitorOnly([bat(55, temp=-5.0)]))
    await rig.polls(2)
    assert [e.kind for e in unread(rig, "limits_refused")] == ["cleared"]
    assert store.get_state("cold_seen") is None


# --- a cell seen cold while there is no controller ---

def state_writes(store, key):
    """The keyword arguments of each write of this state from now on."""
    written, set_state, both = [], store.set_state, store.set_cold_state

    def recording(k, *a, **kw):
        if k == key:
            written.append(kw)
        set_state(k, *a, **kw)

    def recording_both(*rows):
        written.extend({"durable": True} for k, _ in rows if k == key)
        both(*rows)

    store.set_state, store.set_cold_state = recording, recording_both
    return written


async def next_run_waits_for_recovery(clock, store, allow_writes=True):
    """The battery has limits of 0 and 2 C: nothing at 1 C or without a good temperature,
    "on" at 2 C."""
    temps = (1.0, None, -273.0, 150.0, 1.9)
    b = FakeBattery([bat(45, on=False, temp=t) for t in temps])
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.polls(len(temps))
    assert b.writes == []
    b._script._items[:] = [DriverError("away")]
    clock.advance(301)
    await rig.polls(3)
    assert b.writes == []  # stale
    b._script._items[:] = [bat(45, on=False, temp=2.0)]
    clock.advance(60)
    await rig.polls(1)
    assert b.writes == ([True] if allow_writes else [])


async def cold_and_refused(clock, store, temp=-5.0):
    b = FakeBattery([bat(45, on=False, temp=temp)], limits=REFUSED)
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert rig.bat.controller is None and b.writes == []
    clock.advance(60)


@pytest.mark.parametrize("allow_writes", [False, True])
@pytest.mark.parametrize("runs", [1, 2])
@pytest.mark.parametrize("known", [False, True])
async def test_a_cell_seen_cold_while_limits_were_refused_must_recover_after_a_restart(
        clock, store, known, runs, allow_writes):
    if known:
        await limits_saved(clock, store)
    await cold_and_refused(clock, store)
    if runs == 2:  # not cold any more, but that run cannot know what is cold
        await cold_and_refused(clock, store, temp=1.0)
    await next_run_waits_for_recovery(clock, store, allow_writes)


@pytest.mark.parametrize("known", [False, True])
async def test_a_cell_seen_cold_without_any_answer_must_recover_after_restarts(
        clock, store, known):
    if known:
        await limits_saved(clock, store)
    # stopped before the first poll: the reading of the shutdown finds it
    b = FakeBattery([bat(45, on=False, temp=-5.0)])
    await Rig(clock, store, config(), b).svc.shutdown()
    assert b.writes == []
    clock.advance(60)
    await next_run_waits_for_recovery(clock, store)


async def test_a_cold_cell_is_handed_to_the_controller_and_saved_by_it(clock, store):
    await limits_saved(clock, store)
    await cold_and_refused(clock, store)
    assert store.get_state("cold_seen") == "-5"
    b = FakeBattery([bat(45, on=False, temp=1.0)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    assert store.get_state("cold_seen") == monitor.ENDED
    assert json.loads(store.get_state("controller"))["cold_latched"] == "1"
    clock.advance(60)
    await next_run_waits_for_recovery(clock, store)
    # recovered, and stopped cleanly: it is not cold once more after the next restart
    clock.advance(60)
    warm = Rig(clock, store, config(), FakeBattery([bat(55, on=False, temp=5.0)]))
    await warm.polls(1)
    await warm.svc.shutdown()
    clock.advance(60)
    b = FakeBattery([bat(45, on=False, temp=1.0)])
    await Rig(clock, store, config(), b).polls(1)
    assert b.writes == [True]


@pytest.mark.parametrize("known", [False, True])
async def test_a_cold_cell_is_kept_until_the_controller_and_limits_are_saved(
        clock, store, known):
    if known:  # then only the controller is written
        await limits_saved(clock, store)
    await cold_and_refused(clock, store)
    set_state, both = store.set_state, store.set_cold_state

    def broken(k, *a, **kw):
        if k == "controller":
            raise sqlite3.OperationalError("disk I/O error")
        set_state(k, *a, **kw)

    def both_broken(*rows):
        raise sqlite3.OperationalError("disk I/O error")

    store.set_state, store.set_cold_state = broken, both_broken
    b = FakeBattery([bat(45, on=False, temp=1.0)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    assert b.writes == [] and store.get_state("cold_seen") == "-5"
    store.set_state, store.set_cold_state = set_state, both
    await rig.polls(1)
    assert store.get_state("cold_seen") == monitor.ENDED


@pytest.mark.parametrize("text", ["", "nonsense", "[]", "null", "nan", "inf", "-273", "20"])
async def test_an_unreadable_saved_cold_value_counts_as_cold(clock, store, text):
    await limits_saved(clock, store)
    store.set_state("cold_seen", text)
    await cold_and_refused(clock, store, temp=1.0)  # a run without a controller keeps it
    await next_run_waits_for_recovery(clock, store)


async def test_how_cold_it_was_is_written_once_per_degree_below_ten(clock, store):
    written = state_writes(store, "cold_seen")
    b = FakeBattery([bat(45, on=False, temp=t) for t in (
        20.0, 10.0, None, -273.0, 9.9, 9.1, 9.5, 12.0, 8.9, 8.0, -0.1, -0.1, 3.0)],
        limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(4)
    assert written == []
    seen = []
    for _ in range(9):
        clock.advance(60)
        await rig.polls(1)
        seen.append(store.get_state("cold_seen"))
    # rounded down, so that -0.1 C is still below a trip of 0 C
    assert seen == ["9"] * 4 + ["8"] * 2 + ["-1"] * 3
    assert written == [{"durable": True}] * 3


async def test_refused_limits_in_a_dry_run_send_nothing(clock, store):
    b = FakeBattery([bat(45, on=False)], limits=REFUSED)
    rig = Rig(clock, store, config(allow_writes=False), b)
    await rig.polls(3)
    await rig.svc.shutdown()
    assert b.writes == [] and len(rig.raised("limits_refused")) == 1


async def test_refused_limits_are_reported_with_their_values(clock, store):
    b = FakeBattery([bat(45, on=False, temp=20.0)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    b._limits, b._charge_on = REFUSED, False  # the battery switched it off
    clock.advance(7200)
    await rig.svc.poll_once()
    [ev] = rig.raised("limits_refused")
    assert ev.tier is Tier.WARNING
    assert "15.0 C" in ev.message and "17.0 C" in ev.message
    assert "cannot be switched on, and is not switched off either" in ev.message
    assert ev.message in [a["message"] for a in rig.bat.status()["alerts"]]
    clock.advance(60)
    await rig.polls(359)
    assert rig.raised("limits_refused_urgent") == []
    clock.advance(60)
    await rig.svc.poll_once()
    [ev] = rig.raised("limits_refused_urgent")
    assert ev.tier is Tier.URGENT
    clock.advance(60)
    await rig.polls(1441)
    # neither of these would be true
    assert unread(rig) == [] and rig.raised("cold_blocked_long") == []
    assert [e for e in rig.rec.events if e.key == "cold_limit_unread"] == []
    b._limits = ColdLimits(0.0, 2.0)
    clock.advance(60)
    await rig.svc.poll_once()
    for key in ("limits_refused", "limits_refused_urgent"):
        assert unread(rig, key)[-1].kind == "cleared"


# --- the cold latch of the controller across a power cut and a damaged state ---

async def test_the_cold_latch_is_synced_to_the_disk_once_when_it_is_set(clock, store):
    await limits_saved(clock, store)  # a first start would count as cold
    clock.advance(60)
    written = state_writes(store, "controller")
    b = FakeBattery([bat(45, on=False, temp=None)], ignore_writes=True)
    rig = Rig(clock, store, config(), b)

    async def polls(temp, n=5):
        written.clear()
        b._script._items[:] = [bat(45, on=False, temp=temp)]
        clock.advance(60)
        await rig.polls(n)
        return [kw.get("durable", False) for kw in written]

    await rig.polls(20)  # until the clock is trusted, which dates the calibration
    assert await polls(None) == []
    for _ in range(2):
        b.writes.clear()
        assert await polls(-1.0) == [True]
        assert await polls(1.0) == [] and b.writes == []
        assert await polls(5.0) == [] and b.writes != []  # recovered
        assert await polls(5.0, n=60) == [False]  # for an hour: an ordinary write


async def test_a_latch_that_cannot_be_saved_is_synced_at_the_next_poll(clock, store):
    b = FakeBattery([bat(45, on=False, temp=t) for t in (-1.0, 1.0)])
    spy = SpyStore(store)
    rig = Rig(clock, spy, config(), b)
    spy.broken = True
    await rig.polls(1)
    spy.broken = False
    written = state_writes(store, "controller")
    clock.advance(60)
    await rig.polls(3)
    assert written == [{"durable": True}] and b.writes == []


async def test_the_latch_found_at_shutdown_is_synced(clock, store):
    b = FakeBattery([bat(55, on=False), bat(55, on=False, temp=-1.0)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    written = state_writes(store, "controller")
    await rig.svc.shutdown()
    assert written == [{"durable": True}] and b.writes == []


async def test_the_latch_is_on_the_disk_before_the_poll_ends(clock, tmp_path):
    s = Store(str(tmp_path / "x.db"))
    try:
        rig = Rig(clock, s, config(), FakeBattery([bat(55, on=False, temp=-1.0)]))
        seen = []
        s._db.set_trace_callback(seen.append)
        await rig.polls(1)
        s._db.set_trace_callback(None)
        write = next(i for i, q in enumerate(seen) if "INTO state" in q and "cold_latched" in q)
        before = [q for q in seen[:write] if "synchronous" in q]
        assert before[-1:] == ["PRAGMA synchronous=FULL"]
        assert "COMMIT" in seen[write:]
    finally:
        s.close()


DAMAGED = ["", "nonsense", "[]", "null", "1", "{}", '{"storage_on": "0"}',
           '{"cold_latched": 0, "storage_on": []}', '{"cold_latched": "x"}']


@pytest.mark.parametrize("allow_writes", [False, True])
@pytest.mark.parametrize("text", [*DAMAGED, sqlite3.OperationalError("disk I/O error")])
async def test_an_unreadable_controller_state_counts_as_cold(
        clock, store, caplog, text, allow_writes):
    await limits_saved(clock, store)
    get_state = store.get_state
    if isinstance(text, str):
        store.set_state("controller", text)
    else:
        def broken(key):
            if key == "controller":
                raise text
            return get_state(key)
        store.get_state = broken
    caplog.clear()
    b = FakeBattery([bat(45, on=False, temp=1.0)])
    await Rig(clock, store, config(allow_writes=allow_writes), b).polls(3)
    assert b.writes == []
    assert len([r for r in caplog.records if "held until" in r.getMessage()]) == 1
    # the latch has been saved, so the next run has it too
    store.get_state = get_state
    assert json.loads(store.get_state("controller"))["cold_latched"] == "1"
    clock.advance(60)
    await next_run_waits_for_recovery(clock, store, allow_writes)


async def test_an_unreadable_controller_state_with_saved_limits_in_doubt(clock, store):
    await limits_saved(clock, store, ColdLimits(9.0, 13.0))
    store.set_state("controller", "nonsense")
    b = FakeBattery([bat(45, on=False, temp=t) for t in (12.0, 13.0)], limit_failures=NEVER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    assert b.writes == []
    clock.advance(60)
    await rig.polls(1)
    assert b.writes == [True]


async def test_the_first_start_ever_waits_for_a_warm_reading(clock, store, caplog):
    """Nothing is known about how cold the battery was."""
    temps = (1.0, None, 1.9, 2.0)
    b = FakeBattery([bat(45, on=False, temp=t) for t in temps])
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert b.writes == []
    [warning] = [r.getMessage() for r in caplog.records if "held until" in r.getMessage()]
    assert "nothing is saved about this battery, as at its first start" in warning
    clock.advance(60)
    await rig.polls(1)
    assert b.writes == [True]


async def test_a_warm_battery_is_charged_from_the_first_reading_of_its_first_start(clock, store):
    b = FakeBattery([bat(45, on=False, temp=2.0)])
    await Rig(clock, store, config(), b).polls(1)
    assert b.writes == [True]


async def test_a_first_start_that_only_sees_a_cool_cell_does_not_end_the_wait(clock, store):
    """Its limits could not be read, so it could not judge the cell either."""
    b = FakeBattery([bat(45, on=False, temp=5.0)], limit_failures=NEVER)
    await Rig(clock, store, config(), b).polls(3)
    assert b.writes == []
    clock.advance(60)
    await next_run_waits_for_recovery(clock, store)


# --- cold limits and latch across a power cut, and a latch that comes and goes ---

async def test_accepted_limits_are_synced_at_the_first_read_and_on_a_change(clock, store):
    for _ in range(2):  # the second run finds the same limits saved, perhaps not synced
        written = state_writes(store, "limits")
        b = FakeBattery([bat(55)])
        rig = Rig(clock, store, config(), b)
        await rig.polls(5)
        assert written == [{"durable": True}]
        clock.advance(monitor.LIMITS_REFRESH_S)
        await rig.polls(3)
        assert b.limit_reads == 2 and len(written) == 1  # read again, but the same
    b._limits = ColdLimits(4.0, 6.0)
    clock.advance(monitor.LIMITS_REFRESH_S)
    await rig.polls(3)
    assert written == [{"durable": True}] * 2


@pytest.mark.parametrize("fails", [False, True])
async def test_limits_go_to_the_disk_with_the_latch_that_they_set(clock, store, fails):
    """A restart in between would find limits that have not changed, and no latch, or a latch
    that the old limits end too early."""
    b = FakeBattery([bat(55, on=False, temp=5.0)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    b._limits = ColdLimits(8.0, 12.0)
    rig.bat.forget_cold_limits()
    alone, both, real = [], [], store.set_cold_state
    store.set_state = lambda key, *a, **kw: alone.append(key)

    def recording(*rows):
        if fails:
            raise sqlite3.OperationalError("disk I/O error")
        both.append([key for key, _ in rows])
        real(*rows)

    store.set_cold_state = recording
    await rig.svc.shutdown()  # reads the limits, then the battery, which can take long
    assert not {"controller", "limits"} & set(alone)
    assert both == ([] if fails else [["controller", "limits"]])
    assert b.writes == [] and rig.bat.safety_unsaved == fails


async def test_a_power_cut_between_two_writes_does_not_end_a_latch_too_early(clock, tmp_path):
    """The battery has got higher limits, whose recover value is above 10 C, and they cannot
    be read after the restart."""
    path, seen = str(tmp_path / "x.db"), []
    s = Store(path)
    b = FakeBattery([bat(55, on=False, temp=5.0)])
    rig = Rig(clock, s, config(), b)
    await rig.polls(1)
    b._limits = ColdLimits(8.0, 12.0)
    rig.bat.forget_cold_limits()

    def look():
        """As a start after a power cut at this moment would find it."""
        with contextlib.closing(sqlite3.connect(path)) as db:
            rows = dict(db.execute("SELECT key, value FROM state"))
        if rows not in seen:
            seen.append(rows)

    looks = []
    # before each statement, also those within a method of the store
    s._db.set_trace_callback(lambda sql: (look(), looks.append(sql)))
    clock.advance(60)
    await rig.polls(1)
    s._db.set_trace_callback(None)
    look()
    s.close()
    assert sum("state" in sql for sql in looks) >= 2 and "COMMIT" in looks
    latched = [json.loads(rows["controller"])["cold_latched"] for rows in seen]
    assert "0" in latched and "1" in latched
    old, new = seen[0]["limits"], seen[-1]["limits"]
    assert old != new
    assert [rows for rows, latch in zip(seen, latched, strict=True)
            if (latch, rows["limits"]) == ("1", old)] == []
    for rows, latch in zip(seen, latched, strict=True):
        with contextlib.closing(Store(":memory:")) as after:
            after.put(rows)
            battery = FakeBattery([bat(45, on=False, temp=10.5)], limit_failures=NEVER)
            await Rig(clock, after, config(), battery).polls(2)
            assert battery.writes == ([] if latch == "1" else [True]), rows


DAMAGED_LIMITS = [
    "", "nonsense", "[]", "null", "{}", '{"trip_c": 0.0}', '{"trip_c": [], "recover_c": 2.0}',
    '{"trip_c": NaN, "recover_c": NaN}', '{"trip_c": 11.0, "recover_c": 12.0}',
    '{"trip_c": 5.0, "recover_c": 2.0}']


@pytest.mark.parametrize("allow_writes", [False, True])
@pytest.mark.parametrize("text", [*DAMAGED_LIMITS, sqlite3.OperationalError("disk I/O error")])
async def test_unusable_saved_limits_count_as_cold(clock, store, caplog, text, allow_writes):
    await limits_saved(clock, store)
    get_state = store.get_state
    if isinstance(text, str):
        store.set_state("limits", text)
    else:
        def broken(key):
            if key == "limits":
                raise text
            return get_state(key)
        store.get_state = broken
    caplog.clear()
    b = FakeBattery([bat(45, on=False, temp=1.0)], limit_failures=3)
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.polls(3)
    assert rig.bat.controller is None
    clock.advance(60)
    await rig.polls(3)
    assert rig.bat.limits == ColdLimits(0.0, 2.0) and b.writes == []
    # first there is no control at all, and then charging is held
    first, second = [r for r in caplog.records if "cannot be used" in r.getMessage()]
    assert first.levelno == second.levelno == logging.WARNING
    assert "is not controlled until the battery's are read" in first.getMessage()
    assert "is held until the battery is seen warm" in second.getMessage()
    assert "ignoring unreadable" not in caplog.text
    store.get_state = get_state
    clock.advance(60)
    await next_run_waits_for_recovery(clock, store, allow_writes)


FLICKER = ColdLimits(0.0, 0.0)  # check_cold_limits allows trip = recover


async def test_a_latch_that_flickers_is_synced_once(clock, store):
    b = FakeBattery([bat(55, on=False)], limits=FLICKER)
    rig = Rig(clock, store, config(), b)
    await rig.polls(20)  # until the clock is trusted, which dates the calibration
    written = state_writes(store, "controller")
    for i in range(300):
        temp = 0.0 if i % 2 else -0.1
        b._script._items[:] = [bat(55, on=False, temp=temp)]
        clock.advance(60)
        await rig.polls(1)
        # in memory, where commands are decided, it comes and goes
        assert rig.bat.controller.cold_latched == (temp < 0)
        assert json.loads(store.get_state("controller"))["cold_latched"] == "1"
    assert written == [{"durable": True}]


async def test_a_cleared_latch_is_saved_after_an_hour(clock, store):
    b = FakeBattery([bat(55, on=False, temp=-1.0), bat(55, on=False, temp=5.0)])
    rig = Rig(clock, store, config(), b)
    saved = lambda: json.loads(store.get_state("controller"))["cold_latched"]  # noqa: E731
    await rig.polls(2)  # clear since the second one
    assert not rig.bat.controller.cold_latched
    clock.advance(60)
    await rig.polls(59)
    assert saved() == "1"
    b._script._items[:] = [bat(55, on=False, temp=-1.0), bat(55, on=False, temp=5.0)]
    clock.advance(30)
    await rig.polls(2, every=30)  # cold again: the hour starts afresh
    clock.advance(60)
    await rig.polls(59)
    assert saved() == "1"
    clock.advance(60)
    await rig.polls(1)
    assert saved() == "0"


async def test_other_state_is_saved_while_a_cleared_latch_is_not(clock, store):
    b = FakeBattery([bat(45, on=False, temp=-1.0), bat(45, on=False, temp=5.0)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    assert b.writes == [True]  # what is on the disk holds nothing back in this run
    rig.svc.set_option("battery", "mode", "travel")
    clock.advance(60)
    await rig.polls(1)
    saved = json.loads(store.get_state("controller"))
    assert saved["cold_latched"] == "1" and saved["mode"] == "travel"


@pytest.mark.parametrize("clean", [False, True])
async def test_a_restart_within_the_hour_is_latched_unless_it_was_clean(clock, store, clean):
    b = FakeBattery([bat(55, on=False, temp=-1.0), bat(55, on=False, temp=5.0)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(2)
    if clean:
        await rig.svc.shutdown()
    clock.advance(60)
    b = FakeBattery([bat(45, on=False, temp=1.0)])
    await Rig(clock, store, config(), b).polls(1)
    assert b.writes == [True] * clean


@pytest.mark.parametrize(("text", "cause"), [
    ("nonsense", "damaged content"), ('{"cold_latched": "x"}', "damaged content"),
    (sqlite3.OperationalError("disk I/O error"), "database error: disk I/O error")])
async def test_the_warning_says_why_the_controller_state_is_unreadable(
        clock, store, caplog, text, cause):
    if isinstance(text, str):
        store.set_state("controller", text)
    else:
        get_state = store.get_state

        def broken(key):
            if key == "controller":
                raise text
            return get_state(key)
        store.get_state = broken
    await Rig(clock, store, config(), FakeBattery([bat(55)])).polls(3)
    [warning] = [r for r in caplog.records if "held until" in r.getMessage()]
    assert warning.levelno == logging.WARNING and cause in warning.getMessage()


# --- just before "on" is written ---

async def test_a_doubt_that_ends_just_before_on_gives_no_extra_attempt(clock, store):
    await limits_saved(clock, store)
    # the read at the start of the poll fails, the one before "on" works
    b = FakeBattery([bat(45, on=False, temp=12.0)], limit_failures=1, ignore_writes=True)
    rig = Rig(clock, store, config(), b)
    await rig.polls(10, every=15)
    assert b.limit_reads == 2 and b.writes == [True] * 3
    assert len(rig.raised("write_failed")) == 1


@pytest.mark.parametrize(("key", "value"), [("charging", "off"), ("high_soc", 45)])
async def test_on_that_is_no_longer_wanted_after_the_read_is_not_sent(
        clock, store, key, value):
    rig, b = await waiting_to_charge(clock, store, 20.0)
    if key == "high_soc":
        rig.svc.set_option("battery", "low_soc", 45)
    read = b.read_cold_limits

    async def changed_meanwhile():
        rig.svc.set_option("battery", "low_soc", 40)
        rig.svc.set_option("battery", key, value)
        return await read()

    b.read_cold_limits = changed_meanwhile
    await rig.svc.poll_once()
    assert b.limit_reads == 2 and b.writes == []
    assert [e for e in rig.rec.events if e.key == "charge_on_sent"] == []
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == []


@pytest.mark.parametrize(("limits", "failures", "temp", "slow", "text"), [
    (ColdLimits(8.0, 10.0), 0, 5.0, 0, "below the trip"),
    (None, NEVER, 5.0, 0, "not known for certain"),
    (REFUSED, 0, 5.0, 0, "refused"),
    (None, 0, 5.0, 301, "too old")])
@pytest.mark.parametrize("shutdown", [False, True])
async def test_the_log_says_why_on_was_not_sent(
        clock, store, caplog, limits, failures, temp, slow, text, shutdown):
    caplog.set_level(logging.INFO)
    rig, b = await waiting_to_charge(clock, store, temp)
    if limits is not None:
        b._limits = limits
    b._limit_failures, read = failures, b.read_cold_limits

    async def slowly():
        clock.advance(slow)
        return await read()

    b.read_cold_limits = slowly
    if shutdown:
        await rig.svc.shutdown()
    else:
        await rig.svc.poll_once()
    assert b.writes == []
    [line] = [r.getMessage() for r in caplog.records if "CHARGE_ON not sent" in r.getMessage()]
    trip = 8.0 if text == "below the trip" else 0.0
    assert text in line and f"trip {trip} C" in line
    assert "cell 5.0 C" in line and " s old" in line


# --- refused cold limits: no "off" either ---

@pytest.mark.parametrize(("option", "allow_writes"), [
    (False, True), (True, True), (False, False)])  # the option needs allow_writes
async def test_refused_limits_stop_off_until_others_are_accepted(
        clock, store, caplog, option, allow_writes):
    # "off" is wanted at the top of the band, or because the user chose it
    caplog.set_level(logging.INFO)
    b = FakeBattery([bat(55)] * 2 + [bat(55 if option else 61)])
    rig = Rig(clock, store, config(allow_writes=allow_writes), b)
    await rig.svc.poll_once()
    b._limits = REFUSED
    clock.advance(monitor.LIMITS_REFRESH_S)
    await rig.svc.poll_once()
    if option:
        rig.svc.set_option("battery", "charging", "off")
    clock.advance(60)
    await rig.polls(30)
    assert b.writes == [] and "would send" not in caplog.text
    assert rig.bat.decision.wanted_on is False
    assert rig.bat.charging == ("off" if option else "auto")
    assert rig.raised("write_failed") == rig.raised("write_undelivered") == []
    assert [e for e in rig.rec.events if e.key == "charge_off_sent"] == []
    b._limits = ColdLimits(0.0, 2.0)
    clock.advance(60)
    await rig.svc.poll_once()
    assert b.writes == ([False] if allow_writes else [])
    assert ("would send CHARGE_OFF" in caplog.text) is not allow_writes


async def test_shutdown_sends_no_off(clock, store):
    b = FakeBattery([bat(55), bat(61)])
    rig = Rig(clock, store, config(), b)
    await rig.svc.poll_once()
    await rig.svc.shutdown()
    assert b.writes == []


@pytest.mark.parametrize("opened", [True, False])
async def test_without_the_database_the_number_of_reboots_is_taken_as_high(
        clock, store, opened):
    rig = Rig(clock, store, config(), FakeBattery([bat()]), adapter=Releases([]),
              database_error=None if opened else "no such disk")
    assert rig.svc._restarter._recovery.snapshot() == ("0" if opened else "10")


async def test_a_number_of_reboots_that_cannot_be_read_is_taken_as_high(
        clock, store, monkeypatch):
    get_state = store.get_state

    def broken(key):
        if key == "recovery":
            raise sqlite3.OperationalError("disk I/O error")
        return get_state(key)

    monkeypatch.setattr(store, "get_state", broken)
    rig = Rig(clock, store, config(), FakeBattery([bat()]), adapter=Releases([]))
    assert rig.svc._restarter._recovery.snapshot() == "10"


async def test_a_look_that_fails_later_says_nothing_about_charging(clock, store, caplog):
    """The limits are looked up again to end the cold mark, when they decide nothing."""
    store.set_state("cold_seen", "-1")
    b = FakeBattery([bat(55, temp=20.0)])
    rig = Rig(clock, store, config(), b)
    real = store.get_state

    def broken(key):
        if key == "limits" and rig.bat.controller is not None:
            raise sqlite3.OperationalError("disk I/O error")
        return real(key)

    store.get_state = broken
    await rig.polls(2)
    assert not [r for r in caplog.records if "cold limits cannot be used" in r.getMessage()]


async def test_a_stage_that_fails_twice_in_a_poll_counts_once(clock, store, monkeypatch):
    """internal_error is for three polls in a row."""
    b = FakeBattery([bat(55, on=True)], limits=ColdLimits(95.0, 99.0))
    rig = Rig(clock, store, config(), b)
    set_state = store.set_state

    def broken(key, *a, **kw):
        if key == "limits_refused":
            raise sqlite3.OperationalError("disk I/O error")
        set_state(key, *a, **kw)

    store.set_state = broken
    for count in (1, 2, 3):
        await rig.polls(1)
        assert rig.bat.stages.failures["persist cold limits"] == count
        assert (rig.svc.failing() is not None) == (count == 3)
        clock.advance(60)
    store.set_state = set_state
    await rig.polls(1)
    assert rig.svc.failing() is None


@pytest.mark.parametrize("boot_id, messages", [("boot-1", 24), (None, 288)])
async def test_a_service_that_restarts_all_day_does_not_send_an_alert_each_time(
        clock, store, boot_id, messages):
    """Without a boot id each run could be that of a new boot, and then a message too many is
    better than none."""
    store.set_state("alerts", json.dumps({
        "active": {"soc_urgent": "urgent"}, "recurring": ["soc_urgent"]}))

    async def run(polls):
        rig = Rig(clock, store, config(mode="travel"), FakeBattery([bat(14)]),
                  boot_id=lambda: asked.append(1) or boot_id)
        await rig.polls(polls)
        clock.advance(60)
        return [e.kind for e in rig.rec.events if e.key == "soc_urgent"]

    asked = []
    sent = [await run(5) for _ in range(288)]
    assert sent[0] == ["returned"] and sum(map(len, sent)) == messages
    assert len(asked) == 288  # once in each run
    clock.advance(3 * 3600)
    assert await run(1) == ["returned"]


@pytest.mark.parametrize("first", [45, 600, 3600])
async def test_a_reboot_with_the_same_restored_clock_sends_the_alert(store, first):
    """The first reading of the battery comes ``first`` seconds after the boot."""
    store.set_state("alerts", json.dumps({
        "active": {"soc_urgent": "urgent"}, "recurring": ["soc_urgent"]}))
    sent = []
    for boot, at in (("boot-1", 45), ("boot-2", first)):
        clock = Clock()
        clock.mono_t = 20.0
        b = FakeBattery([DriverError("away")])
        rig = Rig(clock, store, config(mode="travel"), b, boot_id=lambda boot=boot: boot)
        while clock.mono_t < at:
            await rig.svc.poll_once()
            clock.advance(min(60, at - clock.mono_t))
        b._script._items[:] = [bat(14)]
        await rig.svc.poll_once()
        sent.append([(e.kind, clock.mono_t) for e in rig.rec.events if e.key == "soc_urgent"])
    assert sent[0] == [("returned", 45)] and sent[1][-1] == ("returned", first)
    # without a reading it is also repeated, 30 minutes after a start
    assert [kind for kind, _ in sent[1][:-1]] == (["repeat"] if first == 3600 else [])


async def test_a_pi_that_keeps_rebooting_sends_the_alert_at_each_boot(store):
    """Without network the clock begins each time at the same saved time, a few minutes after
    the first message. The first reading comes after 6 minutes, when a steady clock is trusted,
    and the Pi reboots before the next repeat."""
    store.set_state("alerts", json.dumps({
        "active": {"soc_urgent": "urgent"}, "recurring": ["soc_urgent"]}))

    async def boot(name, wall, first):
        clock = Clock()
        clock.mono_t, clock.wall_t = 20.0, wall
        b = FakeBattery([DriverError("away")])
        rig = Rig(clock, store, config(mode="travel"), b, boot_id=lambda: name)
        while clock.mono_t < first:
            await rig.svc.poll_once()
            clock.advance(min(60, first - clock.mono_t))
        b._script._items[:] = [bat(14)]
        await rig.polls(3)
        assert rig.svc.clock_trusted
        return [e.kind for e in rig.rec.events if e.key == "soc_urgent"]

    assert await boot("first", WALL0, 400) == ["returned"]
    sent = [await boot(f"boot-{n}", WALL0 + 400 + 180, 360) for n in range(300)]
    assert sent == [["returned"]] * 300


def test_no_test_reads_the_boot_id_of_this_computer(clock, store):
    """See conftest.py."""
    svc = Service(config(), {"battery": FakeBattery([bat()])}, store, Dispatcher(store, []),
                  mono=clock.mono, wall=clock.wall)
    assert svc._rt.boot_id == "made-up-boot"
