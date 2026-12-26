"""One device being offline or hung must not hold up anything of the other's."""
import asyncio
import json
from dataclasses import replace

from test_service import Rig, bat, chg, clock, config, store  # noqa: F401

from bluepowmon.alerts import Tier
from bluepowmon.drivers import DriverError
from bluepowmon.drivers.fake import FakeBattery, FakeCharger


class HungBattery(FakeBattery):
    """Every call hangs until the driver time limit, like a stuck connection."""

    async def _hang(self, *_a):
        await asyncio.Event().wait()

    read = read_cold_limits = read_settings = set_charge_mos = _hang


class HungCharger(FakeCharger):
    async def _hang(self):
        await asyncio.Event().wait()

    read = read_settings = _hang


HANG_S = 1.5  # how long a hung call lasts


async def run_until(rig, done, limit=1.0):  # well before the hung call ends
    stop = asyncio.Event()
    task = asyncio.create_task(rig.svc.run(stop))
    try:
        async with asyncio.timeout(limit):
            while not done():
                await asyncio.sleep(0.001)
    finally:
        rig.svc._rt.driver_timeout_s = 0.01  # let the hung call end quickly
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await rig.svc.shutdown()


async def test_hung_charger_does_not_hold_up_battery(clock, store):  # noqa: F811
    b = FakeBattery([bat(61), bat(58), bat(10)])
    rig = Rig(clock, store, config(charger=True), b, charger=HungCharger([chg()]),
              driver_timeout_s=HANG_S)
    # polling, control and a delivered alert, all while the first charger read hangs
    await run_until(rig, lambda: b.reads >= 5 and rig.raised("soc_urgent"))
    assert b.writes[0] is False  # the controller acted too


async def test_hung_battery_does_not_hold_up_charger(clock, store):  # noqa: F811
    c = FakeCharger([replace(chg(), fault_bits=4)])
    rig = Rig(clock, store, config(charger=True), HungBattery([bat()]), charger=c,
              driver_timeout_s=HANG_S)
    await run_until(rig, lambda: c.reads >= 5 and rig.raised("charger_fault"))
    assert c.settings_reads == 1


async def test_each_silence_alert_while_the_other_device_is_fine(clock, store):  # noqa: F811
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat()]),
              charger=FakeCharger([DriverError("hung")]))
    await rig.polls(32)
    assert [e.tier for e in rig.raised("charger_silent")] == [Tier.WARNING]
    assert rig.raised("battery_silent") == []


async def test_battery_silence_alert_while_charger_is_fine(clock, store):  # noqa: F811
    rig = Rig(clock, store, config(charger=True), FakeBattery([DriverError("away")]),
              charger=FakeCharger([chg()]))
    await rig.polls(32)
    assert [e.tier for e in rig.raised("battery_silent")] == [Tier.WARNING]
    assert rig.raised("charger_silent") == []


async def test_alert_state_saved_by_the_old_version_is_kept(clock, store):  # noqa: F811
    store.set_state("alerts", json.dumps(
        {"active": {"charger_silent": "warning", "soc_low": "warning"}, "notes": []}))
    rig = Rig(clock, store, config(charger=True), FakeBattery([bat(60)]),
              charger=FakeCharger([chg()]))
    await rig.polls(2)
    cleared = [e.key for e in rig.rec.events if e.kind == "cleared"]
    assert sorted(cleared) == ["charger_silent", "soc_low"]
    assert rig.raised() == []
