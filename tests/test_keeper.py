"""The service without its database, and how it takes the file back."""
import asyncio
import json
import os
import shutil
import sqlite3
import threading
from dataclasses import replace

import pytest
from test_service import WALL0, Clock, Rig, bat, chg, config

from bluepowmon import backup
from bluepowmon import keeper as keeper_module
from bluepowmon import store as store_module
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.backup import DAY_S, Damaged
from bluepowmon.config import BackupConfig
from bluepowmon.control_api import ApiError, ControlApi
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.keeper import MEMORY_KEEP_S, ROUND_S, Keeper
from bluepowmon.monitor import ENDED
from bluepowmon.readings import ColdLimits
from bluepowmon.store import Store

CONTROLLER = {"cold_latched": "0", "calibrating": "0", "calibration_retry": "0", "mode": "storage",
              "storage_on": "0", "last_calibration": repr(WALL0 - 5 * 86400)}
NEVER = 10**6


class System:
    """A service that started without its database. ``card()`` makes the file, with what
    earlier runs saved in it, available."""

    def __init__(self, tmp_path, battery, cfg=None, state=None, charger=None):
        self.clock = Clock()
        self.folder = tmp_path / "card"
        self.path = str(self.folder / "x.db")
        self.prepared = str(tmp_path / "prepared.db")
        saved = Store(self.prepared)
        for key, value in (state or {}).items():
            saved.set_state(key, value if isinstance(value, str) else json.dumps(value))
        saved.close()
        self.store = Store(":memory:")
        cfg = replace(cfg or config(mode="travel", charger=charger is not None),
                      db_path=self.path)
        self.battery = battery
        self.rig = Rig(self.clock, self.store, cfg, battery, charger=charger,
                       database_error="card gone")
        self.svc, self.bat = self.rig.svc, self.rig.bat
        self.keeper = Keeper(self.svc, self.store, cfg, mono=self.clock.mono)

    def card(self):
        self.folder.mkdir()
        shutil.copy(self.prepared, self.path)

    async def back(self):
        self.card()
        await self.keeper.round()
        assert not self.store.in_memory and self.svc.database_error is None

    async def polls(self, n=1):
        for _ in range(n):
            await self.svc.poll_once()
            self.clock.advance(60)

    def saved(self, key):
        """As another process sees it."""
        db = sqlite3.connect(self.path)
        try:
            row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        finally:
            db.close()
        return None if row is None else row[0]

    def events(self, key):
        return [e.kind for e in self.rig.rec.events if e.key == key]


@pytest.fixture
def system(tmp_path):
    made = []

    def make(battery, **kwargs):
        made.append(System(tmp_path, battery, **kwargs))
        return made[-1]

    yield make
    for s in made:
        s.store.close()


# --- the rows ----------------------------------------------------------------

async def test_the_file_is_taken_back_when_it_opens(system):
    s = system(FakeBattery([bat(55)]), charger=FakeCharger([chg()]))
    old = Store(s.prepared)
    old.add_battery("battery", replace(bat(33), ts=WALL0 - 99))
    old.outbox_add("{}")  # so that the ids differ
    old.outbox_done(1)
    old.close()
    await s.polls()
    s.store.add_change(WALL0, "service", "x", "1", "2", "applied", "")
    s.store.outbox_add('{"from": "memory"}')
    await s.back()
    file = Store(s.path)
    try:
        assert file.latest_battery("battery").soc == 55
        assert file.soc_at_or_before("battery", WALL0 - 1) == 33
        assert file.latest_charger("charger") == s.svc.devices["charger"].reading
        assert [e["kind"] for e in file.events(0) if e["key"] == "database_unavailable"] == [
            "cleared", "raised"]
        assert [c["key"] for c in file.changes()] == ["x"]
        assert file.outbox_pending()[0] == (2, '{"from": "memory"}')
    finally:
        file.close()
    await s.polls()
    assert s.events("database_unavailable") == ["raised", "cleared"]
    assert s.svc.alerts.active() == []
    assert s.rig.raised("internal_error") == []
    await s.keeper.round()  # nothing more to do
    assert not s.store.in_memory


async def test_a_failed_return_stays_in_memory(system, monkeypatch):
    s = system(FakeBattery([bat(55)]), state={"options": {"battery": {"mode": "storage"}}})
    await s.polls()
    await s.keeper.round()  # still no folder
    s.card()

    def fails(self, other):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "add_rows_of", fails)
        await s.keeper.round()
    assert s.store.in_memory and s.bat.mode.value == "travel"
    [alert] = s.svc.alerts.active()
    assert "(database or disk is full)" in alert["message"]
    assert s.store.latest_battery("battery").soc == 55
    os.replace(s.path, s.path + "2")  # the file was closed
    os.replace(s.path + "2", s.path)
    await s.keeper.round()
    assert not s.store.in_memory and s.bat.mode.value == "storage"


async def test_a_file_that_is_only_readable_is_not_taken_back(system):
    s = system(FakeBattery([bat(55)]))
    s.card()
    os.chmod(s.path, 0o444)
    try:
        if os.access(s.path, os.W_OK):
            pytest.skip("this user can write everything")
        s.store.trim(WALL0 + 1)  # nothing to copy but the alert, and not even that
        s.store.outbox_done(1)
        await s.keeper.round()
        assert s.store.in_memory and s.svc.database_error is not None
    finally:
        os.chmod(s.path, 0o644)


async def test_memory_is_trimmed(system):
    s = system(FakeBattery([bat(55)]))
    now = s.clock.wall()
    for age in (MEMORY_KEEP_S + 1, MEMORY_KEEP_S - 1):
        s.store.add_battery("battery", replace(bat(), ts=now - age))
        s.store.add_event(now - age, "", "old", "info", "note", "")
    await s.keeper.round()
    assert s.store.soc_at_or_before("battery", now - MEMORY_KEEP_S) is None
    assert s.store.soc_at_or_before("battery", now) == 55
    assert len([e for e in s.store.events(0) if e["key"] == "old"]) == 1


async def test_the_alert_is_repeated(system):
    s = system(FakeBattery([bat(55)]))
    for _ in range(int(s.svc.config.notify.urgent_repeat_s // ROUND_S)):
        await s.keeper.round()
        s.clock.advance(ROUND_S)
    await s.svc.deliver()
    assert s.events("database_unavailable") == ["raised"]
    await s.keeper.round()
    await s.svc.deliver()
    assert s.events("database_unavailable") == ["raised", "repeat"]


async def test_a_damaged_file_is_replaced_and_announced(system):
    s = system(FakeBattery([bat(45, on=False, temp=-1.0)]), cfg=config())
    await s.polls()
    s.folder.mkdir()
    with open(s.path, "wb") as f:
        f.write(b"not a database\n" * 200)
    await s.keeper.round()
    assert not s.store.in_memory
    assert len([e for e in s.store.events(0) if e["key"] == "database_reset"]) == 1
    assert json.loads(s.saved("controller"))["cold_latched"] == "1"


async def test_a_change_cut_off_before_the_start_is_reported(system):
    s = system(FakeBattery([bat(55)]))
    old = Store(s.prepared)
    old.add_change(WALL0, "battery", "discharge", "on", "off", "started", "")
    old.close()
    await s.back()
    assert [c["result"] for c in s.store.changes()] == ["unverified"]
    await s.svc.deliver()
    assert s.events("setting_changed") == ["note"]


# --- options -------------------------------------------------------------------

async def test_the_saved_mode_applies_again_when_the_database_returns(system):
    b = FakeBattery([bat(55)])
    options = {"battery": {"mode": "storage", "low_soc": 45}, "gone": {"low_soc": 1},
               "service": {"poll_interval_s": 30}}
    s = system(b, state={"options": options, "controller": CONTROLLER})
    await s.polls(3)
    assert s.bat.mode.value == "travel" and b.writes == []
    await s.back()
    assert s.bat.mode.value == "storage" and s.bat.control.low_soc == 45
    assert s.svc.config.poll.interval_s == s.svc._rt.poll.interval_s == 30
    assert json.loads(s.saved("options")) == options
    await s.polls()
    assert b.writes == [False]  # the band memory of the file: it was falling


async def test_a_mode_changed_meanwhile_wins(system):
    s = system(FakeBattery([bat(55)]), cfg=config(mode="storage"), state={
        "options": {"battery": {"mode": "storage", "charging": "off", "high_soc": 70,
                                "low_soc": "nonsense"}},
        "controller": CONTROLLER})
    s.svc.set_option("battery", "mode", "travel")
    s.svc.set_option("battery", "charging", "on")
    s.svc.set_option("battery", "charging", None)
    await s.polls()
    await s.back()
    assert s.svc.option_overrides() == {"battery": {"mode": "travel", "high_soc": 70}}
    assert json.loads(s.saved("options")) == s.svc.option_overrides()
    assert s.bat.mode.value == "travel" and s.bat.charging == "auto"


async def test_saved_options_that_cannot_be_read_do_not_undo_a_change(system, monkeypatch):
    s = system(FakeBattery([bat(55)]), state={
        "options": {"battery": {"mode": "storage", "low_soc": 40}}})
    s.svc.set_option("battery", "mode", "travel")
    s.svc.set_option("battery", "high_soc", 70)
    real, failures = Store.get_state, [2]

    def get_state(self, key):
        if key == "options" and failures[0] and not self.in_memory:
            failures[0] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, key)

    monkeypatch.setattr(Store, "get_state", get_state)
    await s.back()
    assert s.bat.mode.value == "travel"
    assert json.loads(s.saved("options"))["battery"] == {
        "mode": "travel", "high_soc": 70, "low_soc": 40}
    await s.svc.deliver()
    assert s.events("options_unread") == ["note"]


async def test_saved_options_are_read_at_a_later_round(system, monkeypatch):
    options = {"battery": {"mode": "storage", "low_soc": 40}}
    s = system(FakeBattery([bat(55)]), state={"options": options})
    s.svc.set_option("battery", "low_soc", 45)
    real, broken = Store.get_state, [True]

    def get_state(self, key):
        if key == "options" and broken[0] and not self.in_memory:
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, key)

    monkeypatch.setattr(Store, "get_state", get_state)
    await s.back()
    await s.keeper.round()
    assert s.bat.mode.value == "travel" and json.loads(s.saved("options")) == options
    broken[0] = False
    await s.keeper.round()
    assert s.bat.mode.value == "storage" and s.bat.control.low_soc == 45
    assert json.loads(s.saved("options")) == {"battery": {"mode": "storage", "low_soc": 45}}
    s.svc.set_option("battery", "mode", None)
    await s.keeper.round()  # not again
    assert s.bat.mode.value == "travel"
    await s.svc.deliver()
    assert s.events("options_unread") == ["note"]


async def test_a_change_after_the_return_wins_over_options_read_later(system, monkeypatch):
    s = system(FakeBattery([bat(55)]), state={
        "options": {"battery": {"mode": "storage", "low_soc": 40}}})
    real, failures = Store.get_state, [3]

    def get_state(self, key):
        if key == "options" and failures[0] and not self.in_memory:
            failures[0] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, key)

    monkeypatch.setattr(Store, "get_state", get_state)
    await s.back()
    s.svc.set_option("battery", "low_soc", 45)
    await s.keeper.round()
    assert s.bat.mode.value == "storage" and s.bat.control.low_soc == 45


async def test_saved_options_that_cannot_be_applied_are_kept(system, monkeypatch):
    options = {"battery": {"mode": "storage"}, "gone": {"low_soc": 1}}
    s = system(FakeBattery([bat(55)]), state={"options": options})

    def fault(*_args):
        raise RuntimeError("a fault")

    monkeypatch.setattr(s.svc, "_usable", fault)
    await s.back()
    assert json.loads(s.saved("options")) == options


async def test_options_that_could_not_be_saved_at_the_return_are_saved_later(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    s.svc.set_option("battery", "high_soc", 70)
    real = Store.set_state

    def fails(self, key, value, **kwargs):
        if key == "options":
            raise sqlite3.OperationalError("disk I/O error")
        real(self, key, value, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "set_state", fails)
        await s.back()
    assert s.saved("options") is None
    await s.polls()
    assert json.loads(s.saved("options")) == {"battery": {"high_soc": 70}}


# --- the state of the controller ---------------------------------------------------

async def test_the_calibration_date_of_the_file_is_kept(system):
    s = system(FakeBattery([bat(55)]), cfg=config(),
               state={"controller": {**CONTROLLER, "calibration_retry": "1"}})
    await s.polls(8)  # the clock is trusted by now, so this run counts from now
    assert json.loads(s.store.get_state("controller"))["last_calibration"] != (
        CONTROLLER["last_calibration"])
    await s.back()
    saved = json.loads(s.saved("controller"))
    assert saved["last_calibration"] == CONTROLLER["last_calibration"]
    assert saved["calibration_retry"] == "1"


async def test_a_calibration_that_ended_meanwhile_keeps_its_date(system):
    b = FakeBattery([bat(55)])
    s = system(b, cfg=config(), state={"controller": {**CONTROLLER, "calibration_retry": "1"}})
    await s.polls(8)
    s.clock.advance(400 * 86400)
    await s.polls(8)
    assert s.bat.decision.calibrating
    b._script._items = [bat(100)]
    await s.polls(2)
    own = json.loads(s.store.get_state("controller"))["last_calibration"]
    await s.back()
    saved = json.loads(s.saved("controller"))
    assert saved["last_calibration"] == own != CONTROLLER["last_calibration"]
    assert saved["calibration_retry"] == "0"


async def test_the_band_memory_of_this_run_is_newer(system):
    b = FakeBattery([bat(50), bat(55)])
    s = system(b, cfg=config(), state={"controller": CONTROLLER})
    await s.polls(2)
    await s.back()
    await s.polls()
    assert b.writes == [] and json.loads(s.saved("controller"))["storage_on"] == "1"


# --- the cold side -------------------------------------------------------------------

@pytest.mark.parametrize("saved", [
    {"controller": {**CONTROLLER, "cold_latched": "1"}}, {"controller": "nonsense"},
    {"cold_seen": "-3"}, {"cold_seen": "nonsense"},
    {"controller": CONTROLLER, "limits": "nonsense"}])
async def test_a_cold_cell_known_only_to_the_file_holds_charging(system, saved):
    b = FakeBattery([bat(61, on=True, temp=5.0), bat(45, on=False, temp=1.0)])
    s = system(b, cfg=config(mode="travel"), state=saved)
    await s.polls()  # warm: the latch of this run is gone
    assert not s.bat.controller._cold_latched
    await s.back()
    assert json.loads(s.saved("controller"))["cold_latched"] == "1"  # at once
    await s.polls(2)
    assert b.writes == []
    b._script._items = [bat(45, on=False, temp=2.0)]
    await s.polls()
    assert b.writes == [True]
    assert s.saved("cold_seen") in (None, ENDED)


async def test_a_latch_of_this_run_is_written_at_once_and_synced(system):
    s = system(FakeBattery([bat(45, on=False, temp=-1.0)]), state={"controller": CONTROLLER})
    await s.polls()
    written, real = [], Store.set_state

    def set_state(self, key, value, *, durable=False):
        written.append((key, durable))
        real(self, key, value, durable=durable)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Store, "set_state", set_state)
        await s.back()
    assert ("controller", True) in written
    assert json.loads(s.saved("controller"))["cold_latched"] == "1"


async def test_cold_seen_without_a_controller_is_written(system):
    b = FakeBattery([bat(45, on=False, temp=-4.5)], limit_failures=NEVER)
    s = system(b, state={"cold_seen": "-2", "controller": CONTROLLER})
    await s.polls()
    assert s.bat.controller is None
    await s.back()
    assert s.saved("cold_seen") == "-5"
    # the controller that starts now, with limits from the file or the battery, is latched
    b._limit_failures = 0
    b._script._items = [bat(45, on=False, temp=1.0)]
    await s.polls()
    assert s.bat.controller is not None and b.writes == []


async def test_a_controller_that_starts_after_the_return_reads_the_file(system):
    b = FakeBattery([bat(45, on=False, temp=1.0)], limit_failures=1)
    s = system(b, state={"controller": {**CONTROLLER, "cold_latched": "1"}})
    await s.polls()
    await s.back()
    await s.polls(2)
    assert s.bat.controller is not None and b.writes == []


async def test_cold_seen_in_the_file_counts_for_a_controller_that_starts_later(system):
    b = FakeBattery([bat(45, on=False, temp=1.0)], limit_failures=1)
    s = system(b, state={"controller": CONTROLLER, "cold_seen": "-3"})
    await s.polls()
    await s.back()
    await s.polls(2)
    assert s.bat.controller is not None and b.writes == []


REFUSED = {"trip_c": 40.0, "recover_c": 45.0}


async def test_a_refusal_known_only_to_the_file_holds(system):
    b = FakeBattery([bat(45, on=False)], limit_failures=NEVER)
    s = system(b, state={"limits_refused": REFUSED, "limits": {"trip_c": 0.0, "recover_c": 2.0}})
    await s.polls()
    await s.back()
    assert s.bat.limits_refused == ColdLimits(40.0, 45.0)
    await s.polls(2)
    assert b.writes == [] and s.bat.controller is None  # not by the saved limits
    b._limit_failures = 0
    await s.polls()
    assert b.writes == [True] and s.saved("limits_refused") == ENDED


async def test_limits_accepted_in_this_run_end_a_refusal_in_the_file(system):
    s = system(FakeBattery([bat(55)]), state={"limits_refused": REFUSED})
    await s.polls()
    await s.back()
    assert s.bat.limits_refused is None and s.saved("limits_refused") == ENDED
    assert json.loads(s.saved("limits")) == {"trip_c": 0.0, "recover_c": 2.0}


async def test_a_refusal_of_this_run_is_written(system):
    s = system(FakeBattery([bat(55)], limits=ColdLimits(40.0, 45.0)),
               state={"limits_refused": ENDED})
    await s.polls()
    assert s.bat.limits_refused is not None
    await s.back()
    assert json.loads(s.saved("limits_refused")) == REFUSED


async def test_state_that_cannot_be_read_at_the_return_counts_as_cold(system, monkeypatch):
    b = FakeBattery([bat(61, on=True, temp=5.0), bat(45, on=False, temp=1.0)])
    s = system(b, cfg=config(mode="travel"), state={"controller": CONTROLLER})
    await s.polls()
    real = Store.get_state

    def get_state(self, key):
        if not self.in_memory and key in ("cold_seen", "limits_refused"):
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, key)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "get_state", get_state)
        await s.back()
    await s.polls(2)
    assert b.writes == [] and s.bat.controller._cold_latched


async def test_a_return_while_on_is_being_prepared(system):
    """The file has a cold latch, and comes back during the read right before "on"."""
    b = FakeBattery([bat(45, on=True, temp=5.0), bat(45, on=False, temp=1.0)])
    s = system(b, cfg=config(mode="travel"),
               state={"controller": {**CONTROLLER, "cold_latched": "1"}})
    await s.polls()
    s.clock.advance(3700)  # so the limits are read again before "on"
    real = b.read_cold_limits

    async def read():
        await s.back()
        return await real()

    b.read_cold_limits = read
    await s.polls()
    assert not s.store.in_memory and b.writes == []


async def test_a_refusal_in_the_file_reaches_a_controller_that_runs(system):
    b = FakeBattery([bat(61), bat(45, on=False)])  # warm enough for any limits in doubt
    s = system(b, state={"limits_refused": REFUSED})
    await s.polls()
    b._limit_failures = NEVER
    s.bat.forget_cold_limits()  # so nothing newer than the refusal is known
    await s.back()
    assert s.bat.limits_refused == ColdLimits(40.0, 45.0)
    await s.polls(2)
    assert b.writes == []


async def next_start(s, temp=1.0):
    """What is written after a restart with the database, between trip and recover."""
    s.store.close()
    s.store = Store(s.path)
    b = FakeBattery([bat(45, on=False, temp=temp)])
    rig = Rig(s.clock, s.store, config(), b)
    await rig.polls(2)
    return b.writes


@pytest.mark.parametrize("damaged", [True, False])
async def test_a_lost_state_is_still_unknown_after_a_run_without_a_controller(system, damaged):
    s = system(FakeBattery([bat(45, on=False, temp=20.0)], limit_failures=NEVER))
    await s.polls()
    if damaged:
        s.folder.mkdir()
        with open(s.path, "wb") as f:
            f.write(b"not a database\n" * 200)
        await s.keeper.round()
    else:  # a file without any state
        await s.back()
    await s.polls()
    assert s.bat.controller is None and s.saved("cold_seen") == "unknown"
    assert await next_start(s) == []
    s.clock.advance(60)
    assert await next_start(s, 2.0) == [True]
    assert s.saved("cold_seen") == ENDED


async def test_a_file_replaced_before_the_exchange_failed_is_marked(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    s.folder.mkdir()
    with open(s.path, "wb") as f:
        f.write(b"not a database\n" * 200)

    def fails(self, other):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Store, "add_rows_of", fails)
    await s.keeper.round()
    assert s.store.in_memory and s.saved("cold_seen") == "unknown"
    assert await next_start(s) == []


async def test_a_good_controller_state_in_the_file_is_not_unknown(system):
    s = system(FakeBattery([bat(45, on=False, temp=20.0)], limit_failures=NEVER),
               state={"controller": CONTROLLER})
    await s.polls()
    await s.back()
    assert s.saved("cold_seen") is None
    assert await next_start(s) == [True]


# --- the end of the service ------------------------------------------------------------

async def test_no_round_takes_the_file_back_while_stopping(system):
    s = system(FakeBattery([bat(55)]))
    s.card()
    s.svc._rt.stop.set()
    await s.keeper.round()
    assert s.store.in_memory


async def test_the_last_try_saves_what_was_in_memory(system):
    b = FakeBattery([bat(45, on=False, temp=-1.0)])
    s = system(b, state={"controller": CONTROLLER})
    await s.polls()
    s.svc.set_option("battery", "high_soc", 70)
    s.card()
    await s.svc.shutdown()
    await s.keeper.last_try()
    assert not s.store.in_memory and b.writes == []
    assert json.loads(s.saved("controller"))["cold_latched"] == "1"
    assert json.loads(s.saved("options")) == {"battery": {"high_soc": 70}}
    assert s.store.latest_battery("battery").soc == 45
    assert await next_start(s) == []


async def test_the_last_try_does_not_hang_or_raise(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    await s.keeper.last_try()  # no folder
    s.card()
    monkeypatch.setattr(keeper_module, "LAST_TRY_S", 0.01)
    never = asyncio.Event()
    operation = s.svc.run_operation(never.wait())
    await s.keeper.last_try()
    assert s.store.in_memory
    os.replace(s.path, s.path + "2")  # the file was closed
    os.replace(s.path + "2", s.path)
    never.set()
    await operation

    def fault(*_args, **_kwargs):
        raise RuntimeError("a fault")

    monkeypatch.setattr(keeper_module, "open_store", fault)
    await s.keeper.last_try()


async def test_the_last_try_with_a_database_that_works_does_nothing(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    await s.back()
    monkeypatch.setattr(keeper_module, "open_store", None)
    await s.keeper.last_try()


# --- a database in the old format ---------------------------------------------------------

def old_format(path):
    db = sqlite3.connect(path)
    db.executescript("DROP TABLE charger; CREATE TABLE charger (ts REAL PRIMARY KEY);")
    db.close()


async def test_a_conversion_that_failed_is_not_tried_again(system, monkeypatch, caplog):
    s = system(FakeBattery([bat(55)]))
    old_format(s.prepared)
    s.card()
    columns_of, tries = store_module._columns_of, []

    def full(table):
        tries.append(table)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store_module, "_columns_of", full)
    for _ in range(3):
        await s.keeper.round()
    assert s.store.in_memory and len(tries) == 1
    assert caplog.text.count("conversion") == 1
    api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
    note = api.status()["database"]
    assert "conversion" in note and "disk is full" in note and "restart" in note
    # a file that needs none is still taken back
    monkeypatch.setattr(store_module, "_columns_of", columns_of)
    await s.keeper.round()
    assert s.store.in_memory
    os.remove(s.path)
    await s.keeper.round()
    assert not s.store.in_memory


async def test_the_last_try_does_not_convert(system):
    s = system(FakeBattery([bat(55)]))
    old_format(s.prepared)
    s.card()
    await s.keeper.last_try()
    assert s.store.in_memory
    await s.keeper.round()
    assert not s.store.in_memory


# --- nothing may hold ids of rows -----------------------------------------------------

async def test_the_exchange_waits_for_an_alert_being_sent(system):
    s = system(FakeBattery([bat(55)]))
    old = Store(s.prepared)
    old.outbox_add('{"wall": 1, "key": "old", "tier": "urgent", "kind": "raised", "message": ""}')
    old.close()
    s.card()
    sending, go = asyncio.Event(), asyncio.Event()

    async def send(event):
        s.rig.rec.events.append(event)
        sending.set()
        await go.wait()
        return True

    s.rig.rec.send = send
    flush = asyncio.create_task(s.svc.deliver())
    await sending.wait()
    back = asyncio.create_task(s.keeper.round())
    for _ in range(20):
        await asyncio.sleep(0)
    assert s.store.in_memory
    go.set()
    await asyncio.gather(flush, back)
    assert not s.store.in_memory
    # the row with the same id in the file is still there, the sent one is not
    assert [json.loads(t)["key"] for _, t in s.store.outbox_pending()] == [
        "old", "database_unavailable"]
    assert json.loads(s.store.outbox_pending()[1][1])["kind"] == "cleared"


async def test_a_repeat_after_the_return_removes_no_other_alert(system):
    s = system(FakeBattery([bat(55)]))
    old = Store(s.prepared)
    for key in ("one", "two"):
        old.outbox_add(json.dumps(
            {"wall": 1, "key": key, "tier": "urgent", "kind": "raised", "message": ""}))
    old.close()
    repeat = AlertEvent(WALL0, "soc_urgent", Tier.URGENT, "repeat", "")
    s.svc.post(repeat)  # row 2, as "two" in the file
    await s.back()
    s.svc.post(repeat)
    keys = [json.loads(t)["key"] for _, t in s.store.outbox_pending()]
    assert keys == ["one", "two", "database_unavailable", "database_unavailable", "soc_urgent"]


async def test_the_exchange_waits_for_an_operation(system):
    s = system(FakeBattery([bat(55)]))
    old = Store(s.prepared)
    old.add_change(1.0, "service", "old", "1", "2", "applied", "")
    old.close()
    s.card()
    go = asyncio.Event()

    async def change():
        row = s.store.add_change(WALL0, "battery", "new", "1", "2", "started", "")
        await go.wait()
        s.store.finish_change(row, "1", "confirmed", "")

    s.svc.run_operation(change())
    back = asyncio.create_task(s.keeper.round())
    for _ in range(20):
        await asyncio.sleep(0)
    assert s.store.in_memory
    go.set()
    await back
    assert [(c["key"], c["result"]) for c in s.store.changes()] == [
        ("new", "confirmed"), ("old", "applied")]


async def test_an_operation_that_begins_while_an_alert_is_sent_is_waited_for_too(system):
    s = system(FakeBattery([bat(55)]))
    s.card()
    sending, sent, go = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def send(_event):
        sending.set()
        await sent.wait()
        return True

    s.rig.rec.send = send
    flush = asyncio.create_task(s.svc.deliver())
    await sending.wait()
    back = asyncio.create_task(s.keeper.round())
    await asyncio.sleep(0)
    s.svc.run_operation(go.wait())
    sent.set()
    await flush
    for _ in range(20):
        await asyncio.sleep(0)
    assert s.store.in_memory
    go.set()
    await back
    assert not s.store.in_memory


async def test_the_best_capacity_in_the_file_counts(system):
    s = system(FakeBattery([bat(55)]))
    old = Store(s.prepared)
    old.add_battery("battery", replace(bat(), ts=WALL0 - 99, full_ah=120.0))
    old.close()
    await s.polls()
    assert s.bat._max_full_ah == 100.0
    await s.back()
    assert s.bat._max_full_ah == 120.0


# --- the loop ----------------------------------------------------------------------------

async def test_the_loop_survives_a_fault_and_ends_with_stop(system, caplog):
    s = system(FakeBattery([bat(55)]))
    stop, waits, rounds = asyncio.Event(), [], []

    async def sleep(seconds):
        waits.append(seconds)

    async def one_round():
        rounds.append(len(waits))
        if len(rounds) == 3:
            stop.set()
        raise RuntimeError("a fault")

    keeper = Keeper(s.svc, s.store, s.svc.config, sleep=sleep)
    keeper.round = one_round
    await keeper.run(stop)
    assert waits == [ROUND_S] * 3 and rounds == [1, 2, 3]
    assert caplog.text.count("the look after the database failed") == 3


async def test_no_round_with_a_database_that_works(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    await s.back()
    monkeypatch.setattr(keeper_module, "open_store", None)
    await s.keeper.round()


# --- backups ---------------------------------------------------------------------------------

class Backups(System):
    """With its database, up for an hour and with a clock that is trusted."""

    def __init__(self, tmp_path, **values):
        cfg = replace(config(mode="travel"), backup=BackupConfig(**values))
        super().__init__(tmp_path, FakeBattery([bat(55)]), cfg)
        self.dir = self.folder / "backups"

    async def start(self):
        await self.back()
        self.passes(3600)
        return self

    def passes(self, seconds):
        self.clock.advance(seconds)
        self.svc._rt.clock.observe()

    async def round(self):
        """What it told, by key and kind."""
        await self.keeper.round()
        await self.svc.deliver()
        told = [(e.key, e.kind) for e in self.rig.rec.events if e.key != "database_unavailable"]
        self.rig.rec.events.clear()
        return told

    def restart(self):
        """Another run of the program with the same file; its clock is not trusted yet."""
        self.rig = Rig(self.clock, self.store, self.svc.config, self.battery)
        self.svc, self.bat = self.rig.svc, self.rig.bat
        self.keeper = Keeper(self.svc, self.store, self.svc.config, mono=self.clock.mono)

    def files(self):
        return sorted(p.name for p in self.dir.iterdir()) if self.dir.exists() else []

    def earlier(self, days):
        """A backup made so many days ago."""
        self.dir.mkdir(exist_ok=True)
        path = self.dir / backup.file_name(self.clock.wall() - days * DAY_S)
        path.write_bytes(b"")
        return path.name


@pytest.fixture
async def filed(tmp_path):
    made = []

    async def make(**values):
        made.append(Backups(tmp_path, **values))
        return await made[-1].start()

    yield make
    for s in made:
        s.store.close()


def fail(monkeypatch, error):
    """backup.make fails; the calls."""
    calls = []

    def make(*args):
        calls.append(args)
        raise error

    monkeypatch.setattr(backup, "make", make)
    return calls


MADE, FAILED = ("backup_made", "note"), ("backup_failed", "raised")


async def test_the_first_backup_is_made_after_an_hour(filed):
    s = await filed()
    s.passes(-1)
    assert await s.round() == [] and s.files() == []
    s.passes(1)
    assert await s.round() == [MADE]
    assert s.files() == [backup.file_name(s.clock.wall())]
    assert await s.round() == []
    [event] = [e for e in s.store.events(0) if e["key"] == "backup_made"]
    assert event["tier"] == "info" and "MB" in event["message"]


async def test_a_backup_is_due_after_seven_days(filed):
    s = await filed()
    old = s.earlier(days=6.99)
    assert await s.round() == []
    s.passes(0.01 * DAY_S + 1)
    assert await s.round() == [MADE]
    assert len(s.files()) == 2 and old in s.files()


async def test_the_folder_and_the_number_of_backups_can_be_chosen(filed, tmp_path):
    s = await filed(dir=str(tmp_path / "stick"), every_days=1, keep=1)
    s.dir = tmp_path / "stick"
    for _ in range(3):
        assert await s.round() == [MADE]
        assert s.files() == [backup.file_name(s.clock.wall())]
        s.passes(DAY_S)


async def test_no_backups_with_every_days_0(filed):
    s = await filed(every_days=0)
    assert await s.round() == [] and s.files() == []


async def test_no_backup_while_the_clock_is_not_trusted(filed):
    s = await filed()
    s.clock.wall_t += 40 * DAY_S  # network time arrives
    s.passes(0)
    assert await s.round() == [] and s.files() == []
    s.passes(300)
    assert await s.round() == [MADE]


async def test_a_name_from_the_future_does_not_count(filed):
    s = await filed()
    s.earlier(days=-30)
    assert await s.round() == [MADE]
    assert await s.round() == []


async def test_nothing_is_copied_while_the_database_is_away(filed, monkeypatch):
    s = await filed()
    old = s.earlier(days=30)
    s.svc.database_unavailable("card gone")

    def open_store(*args, **kwargs):
        raise OSError("card gone")

    with monkeypatch.context() as patch:
        patch.setattr(keeper_module, "open_store", open_store)
        assert await s.round() == []
    assert s.files() == [old]
    s.svc.database_error = None
    s.store.in_memory = True
    assert await s.round() == []
    assert s.files() == [old] and s.keeper.last_backup is None


async def test_a_failure_warns_once_and_is_tried_a_day_later(filed, monkeypatch):
    s = await filed()
    old = [s.earlier(days=d) for d in (30, 20, 10)]
    with monkeypatch.context() as patch:
        calls = fail(patch, OSError("no space"))
        assert await s.round() == [FAILED]
        assert s.keeper.last_backup == (s.clock.wall(), False, "no space")
        assert s.svc.alerts.active()[0]["tier"] == "warning"
        s.passes(DAY_S - 1)
        assert await s.round() == [] and len(calls) == 1
        s.passes(1)
        assert await s.round() == [] and len(calls) == 2
        assert s.files() == sorted(old)  # a failure removes none
    s.passes(DAY_S)
    assert await s.round() == [("backup_failed", "cleared"), MADE]
    assert len(s.files()) == 2 and s.svc.alerts.active() == []


class Killed(BaseException):
    """The process is gone: nothing in it handles this."""


async def killed_during_a_backup(s, monkeypatch):
    def make(*args):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(backup, "make", make)
        with pytest.raises(Killed):
            await s.keeper.round()


async def test_a_backup_that_took_the_process_down_is_not_repeated_after_the_start(
        filed, monkeypatch):
    s = await filed()
    s.earlier(days=8)
    await killed_during_a_backup(s, monkeypatch)
    ended = s.clock.wall()
    for _ in range(3):  # also after further restarts
        s.passes(600)
        s.restart()
        assert await s.round() == [FAILED]
        assert s.keeper.last_backup[:2] == (ended, False)
        assert "ended during the backup" in s.svc.backup["error"]
        s.passes(600)
        assert await s.round() == []
    s.passes(DAY_S)
    assert await s.round() == [("backup_failed", "cleared"), MADE]
    s.restart()
    assert await s.round() == [] and s.keeper.last_backup[1] is True


async def test_after_a_kill_the_wait_is_a_day_of_monotonic_time(filed, monkeypatch):
    s = await filed()
    await killed_during_a_backup(s, monkeypatch)
    s.passes(3 * DAY_S)  # without power
    s.restart()
    s.passes(DAY_S - 1)
    assert await s.round() == [FAILED]
    s.passes(1)
    assert await s.round() == [("backup_failed", "cleared"), MADE]


async def test_the_marker_is_on_the_disk_before_the_copy_begins(filed, monkeypatch):
    s = await filed()
    seen, durable, set_state = [], [], Store.set_state

    def spy(self, key, value, **kwargs):
        durable.append((key, kwargs.get("durable")))
        set_state(self, key, value, **kwargs)

    def make(*args):
        seen.append((json.loads(s.saved("backup"))["started"], list(durable)))
        raise OSError("no space")

    monkeypatch.setattr(Store, "set_state", spy)
    monkeypatch.setattr(backup, "make", make)
    await s.keeper.round()
    assert seen == [(s.clock.wall(), [("backup", True)])]
    assert json.loads(s.saved("backup"))["started"] is None
    writes = len(durable)
    await s.keeper.round()
    assert len(durable) == writes  # nothing is written by a round without a backup


async def test_no_copy_is_begun_if_the_marker_cannot_be_saved(filed, monkeypatch):
    s = await filed()
    calls = fail(monkeypatch, OSError("no space"))

    def set_state(*args, **kwargs):
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setattr(s.store, "set_state", set_state)
    await s.keeper.round()
    assert calls == [] and s.keeper.last_backup == (s.clock.wall(), False, "disk is full")


async def test_a_failure_is_waited_out_across_a_restart(filed, monkeypatch):
    s = await filed()
    s.earlier(days=8)
    with monkeypatch.context() as patch:
        calls = fail(patch, OSError("no space"))
        assert await s.round() == [FAILED]
        s.passes(DAY_S - 900)
        s.restart()
        assert await s.round() == [FAILED] and len(calls) == 1  # the clock is not trusted yet
        s.passes(600)
        assert await s.round() == [] and len(calls) == 1
        s.passes(300)
        assert await s.round() == [] and len(calls) == 2
    s.passes(DAY_S)
    assert await s.round() == [("backup_failed", "cleared"), MADE]


async def test_a_failure_dated_in_the_future_is_waited_out_on_the_monotonic_clock(
        filed, monkeypatch):
    s = await filed()
    with monkeypatch.context() as patch:
        fail(patch, OSError("no space"))
        await s.round()
    s.clock.wall_t -= 30 * DAY_S
    s.restart()
    s.passes(DAY_S - 1)
    assert await s.round() == [FAILED]
    s.passes(1)
    assert await s.round() == [("backup_failed", "cleared"), MADE]


async def test_damage_is_told_again_after_a_restart(filed, monkeypatch):
    s = await filed()
    calls = fail(monkeypatch, Damaged("row 7 missing"))
    assert await s.round() == [("database_damaged", "raised")]
    s.restart()
    assert await s.round() == [("database_damaged", "raised")]
    s.passes(1800)
    assert await s.round() == [("database_damaged", "repeat")] and len(calls) == 1


async def test_cancelling_the_keeper_during_a_backup_is_no_failure(filed, monkeypatch):
    """The end of the service cancels it if the backup does not end in time."""
    s = await filed()
    begun, go = threading.Event(), threading.Event()

    def make(*args):
        begun.set()
        go.wait(20)
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(backup, "make", make)
    making = asyncio.create_task(s.keeper.round())
    try:
        async with asyncio.timeout(20):
            while not begun.is_set():
                await asyncio.sleep(0)
        assert json.loads(s.saved("backup"))["started"] is not None
        making.cancel()
        await asyncio.gather(making, return_exceptions=True)
    finally:
        go.set()
    assert json.loads(s.saved("backup"))["started"] is None
    s.restart()
    assert s.keeper.last_backup is None and s.svc.alerts.active() == []


async def test_an_unexpected_fault_counts_as_a_failure(filed, monkeypatch):
    s = await filed()
    calls = fail(monkeypatch, RuntimeError("a fault"))
    assert await s.round() == [FAILED]
    assert await s.round() == [] and len(calls) == 1


async def test_a_damaged_database_is_urgent_and_repeated(filed, monkeypatch, caplog):
    s = await filed()
    with monkeypatch.context() as patch:
        calls = fail(patch, Damaged("row 7 missing"))
        assert await s.round() == [("database_damaged", "raised")]
        [alert] = s.svc.alerts.active()
        assert alert["tier"] == "urgent"
        assert alert["message"].startswith("The database failed its check; row 7 missing")
        assert [r for r in caplog.records if r.levelname == "ERROR"]
        s.passes(1800)
        assert await s.round() == [("database_damaged", "repeat")]
        assert len(calls) == 1
    s.passes(DAY_S)
    assert await s.round() == [("database_damaged", "cleared"), MADE]


async def test_backups_that_cannot_be_thinned_are_still_good(filed, monkeypatch):
    s = await filed()

    def thin(*args):
        raise PermissionError("in use")

    monkeypatch.setattr(backup, "thin", thin)
    assert await s.round() == [MADE]
    assert s.keeper.last_backup[1] is True


async def test_the_loop_goes_on_during_a_slow_backup(filed, monkeypatch):
    s = await filed()
    begun, go = threading.Event(), threading.Event()
    real = backup.make

    def slow(*args):
        begun.set()
        assert go.wait(20)
        return real(*args)

    monkeypatch.setattr(backup, "make", slow)
    making = asyncio.create_task(s.keeper.round())
    try:
        async with asyncio.timeout(20):
            while not begun.is_set():
                await asyncio.sleep(0)
        await s.polls(3)
        assert not making.done() and s.files() == []
    finally:
        go.set()
    await making
    assert len(s.files()) == 1


async def test_the_end_of_the_service_ends_a_backup_without_an_alert(filed, monkeypatch):
    s = await filed()

    def make(db_path, folder, now, stop):
        assert not stop()
        s.svc._rt.stop.set()
        assert stop()
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(backup, "make", make)
    assert await s.round() == []
    assert s.keeper.last_backup is None and s.svc.alerts.active() == []
    monkeypatch.undo()
    s.restart()
    s.passes(3600)
    assert await s.round() == [MADE]


async def test_a_new_database_knows_the_backups_in_the_folder(filed, monkeypatch):
    s = await filed()
    s.earlier(days=-30)
    s.earlier(days=5)
    s.earlier(days=3)
    assert s.svc.backup["last_good"] is None
    assert await s.round() == []
    assert s.svc.backup == {"last_good": s.clock.wall() - 3 * DAY_S, "last_failed": None,
                            "error": None}
    api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
    monkeypatch.setattr(backup, "existing", None)  # a request does not look there
    assert api.status()["backup"]["last_good"] == "2027-01-12T09:00:00Z"


async def test_the_last_backup_is_known_after_a_restart_and_shown(filed, monkeypatch):
    s = await filed()

    def shown():
        api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
        return api.status()["backup"]

    def again():
        return Keeper(s.svc, s.store, s.svc.config, mono=s.clock.mono).last_backup

    assert shown() == {"last_good": None, "last_failed": None, "error": None}
    await s.round()
    good = {"last_good": "2027-01-15T09:00:00Z", "last_failed": None, "error": None}
    assert shown() == good and again() == s.keeper.last_backup
    s.passes(7 * DAY_S)
    fail(monkeypatch, OSError("no space"))
    await s.round()
    s.svc.backup = None
    assert again() == s.keeper.last_backup == (s.clock.wall(), False, "no space")
    assert shown() == {**good, "last_failed": "2027-01-22T09:00:00Z", "error": "no space"}


@pytest.mark.parametrize("text", ["{", "[]", "null", '{"last": [1, true]}',
                                  '{"last": ["x", true, "y"], "last_good": 1}'])
async def test_a_saved_backup_state_that_makes_no_sense_is_ignored(filed, text):
    s = await filed()
    s.store.set_state("backup", text)
    keeper = Keeper(s.svc, s.store, s.svc.config, mono=s.clock.mono)
    assert keeper.last_backup is None


async def test_what_the_file_knows_of_backups_is_there_after_its_return(tmp_path):
    s = Backups(tmp_path)
    saved = Store(s.prepared)
    saved.set_state("backup", json.dumps({"last": [WALL0 - 9, True, "x.db"],
                                          "last_good": WALL0 - 9}))
    saved.close()
    try:
        assert s.keeper.last_backup is None
        await s.back()
        assert s.keeper.last_backup == (WALL0 - 9, True, "x.db")
    finally:
        s.store.close()


# --- what a client sees --------------------------------------------------------------------

async def test_the_control_api_without_the_database(system):
    s = system(FakeBattery([bat(55)]))
    await s.polls()
    api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
    status = api.status()
    assert [a["key"] for a in status["alerts"]] == ["database_unavailable"]
    assert "saved mode and options could not be read" in status["database"]
    with pytest.raises(ApiError, match="history is not available: the database cannot be opened"):
        await api.history("battery", None, 1, 0, 10)
    assert "database_unavailable" in [e["key"] for e in api.events(1, 10)]
    proposal = await api.propose("battery", "mode", "storage")
    assert "kept in memory" in proposal["warnings"][-1]
    result = await api.apply(proposal["change_id"])
    assert result["result"] == "applied" and "kept in memory" in result["detail"]
    assert [c["key"] for c in api.changes(10)] == ["mode"]
    await s.keeper.round()
    assert s.svc.alerts.active()[0]["message"].endswith(
        "config file, except those changed since")
    await s.back()
    status = api.status()
    assert status["alerts"] == [] and status["database"] is None
    assert (await api.history("battery", None, 1, 0, 10))["points"]
    assert (await api.propose("battery", "low_soc", 40))["warnings"] == []
