"""The service without its database, and how it takes the file back."""
import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_service import WALL0, Clock, Rig, bat, chg, config

from bluepowmon import backup, control_api, demo_data, rollup
from bluepowmon import keeper as keeper_module
from bluepowmon import service as service_module
from bluepowmon import store as store_module
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.backup import DAY_S, Damaged
from bluepowmon.config import BackupConfig
from bluepowmon.control_api import ApiError, ControlApi
from bluepowmon.drivers import Field
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.keeper import MEMORY_KEEP_S, ROUND_S, Keeper
from bluepowmon.monitor import ENDED, replaced_state
from bluepowmon.readings import ColdLimits
from bluepowmon.safety import Sidecar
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
        # the folder is missing, and that this cannot be written there is tested elsewhere
        self.keeper = Keeper(self.svc, self.store, cfg, mono=self.clock.mono,
                             sidecar=Sidecar(str(tmp_path / "beside")))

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

    def fails(self, other, **kwargs):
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
    assert len([e for e in s.store.events(0) if e["key"] == "database_repaired"]) == 1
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


@pytest.mark.parametrize("text", ["{", '{"battery": 7}', '{"battery": {"mode": "x"}}', None])
async def test_lost_options_in_the_file_are_told_when_it_is_back(system, text):
    s = system(FakeBattery([bat(55)]), state={} if text is None else {"options": text})
    with contextlib.closing(Store(s.prepared)) as store:
        store.add_change(1.0, "battery", "mode", "storage", "travel", "applied", "")
    await s.back()
    await s.polls()
    assert s.events("options_unread") == ["note"] and s.svc.mode_unsure == {"battery"}


@pytest.mark.parametrize("text", ["{", '{"battery": 7}', '{"battery": {"mode": "x"}}', None])
async def test_a_mode_set_meanwhile_is_not_lost_with_the_options_in_the_file(system, text):
    s = system(FakeBattery([bat(55)]), state={} if text is None else {"options": text})
    s.svc.set_option("battery", "mode", "storage")
    s.store.add_change(1.0, "battery", "mode", "travel", "storage", "applied", "")
    await s.back()
    await s.polls()
    assert s.svc.mode_unsure == set() and s.svc.options_lost is None
    assert s.events("options_unread") == []
    assert json.loads(s.saved("options")) == {"battery": {"mode": "storage"}}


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
    written, real, real_both = [], Store.set_state, Store.set_cold_state

    def set_state(self, key, value, *, durable=False):
        written.append((key, durable))
        real(self, key, value, durable=durable)

    def set_cold_state(self, *rows):  # with the limits, which this database does not have yet
        written.extend((key, True) for key, _ in rows)
        real_both(self, *rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Store, "set_state", set_state)
        patch.setattr(Store, "set_cold_state", set_cold_state)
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

    def fails(self, other, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Store, "add_rows_of", fails)
    await s.keeper.round()
    assert s.store.in_memory and s.saved("cold_seen") == "unknown"
    assert await next_start(s) == []


async def test_a_good_controller_state_in_the_file_is_not_unknown(system):
    s = system(FakeBattery([bat(45, on=False, temp=20.0)], limit_failures=NEVER),
               state={"controller": CONTROLLER, "limits": {"trip_c": 0.0, "recover_c": 2.0}})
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


async def test_a_long_conversion_asks_systemd_for_time(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    old_format(s.prepared)
    s.card()
    sent, asked, real = [], threading.Event(), keeper_module.open_store

    def notify(message):
        sent.append(message)
        if message.startswith("EXTEND"):
            asked.set()

    def slow(*args, **kwargs):
        assert asked.wait(10)  # while the event loop is blocked
        return real(*args, **kwargs)

    monkeypatch.setattr(service_module, "sd_notify", notify)
    monkeypatch.setattr(service_module, "HEARTBEAT_S", 0.01)
    monkeypatch.setattr(keeper_module, "open_store", slow)
    await s.keeper.round()
    assert not s.store.in_memory
    assert sent[:2] == ["WATCHDOG=1", "EXTEND_TIMEOUT_USEC=180000000"]
    assert not [t for t in threading.enumerate() if t.name == "still alive"]


async def test_a_conversion_that_the_disk_breaks_off_is_tried_three_times(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    old_format(s.prepared)
    s.card()
    tries = []

    def broken_off(table):
        tries.append(table)
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ
        raise error

    monkeypatch.setattr(store_module, "_columns_of", broken_off)
    await s.keeper.round()
    assert "disk I/O error" in s.svc.database_note and "restart of" not in s.svc.database_note
    for _ in range(5):
        await s.keeper.round()
    assert s.store.in_memory and len(tries) == 3
    note = s.svc.database_note
    assert "disk I/O error" in note and "3 times" in note and "after a restart" in note


async def test_a_repair_is_a_fault_of_the_service_from_its_beginning(broken, monkeypatch):
    s = await broken()
    notice(s)
    api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
    real, begun, go = backup.restore, threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        begun.set()
        assert go.wait(20)
        return real(*args, **kwargs)

    def faults():
        return [(f["key"], f["tier"]) for f in api.status()["service"]["faults"]
                if f["key"].startswith("database")]

    monkeypatch.setattr(backup, "restore", slow)
    repair = asyncio.create_task(s.keeper.round())
    try:
        async with asyncio.timeout(20):
            while not begun.is_set():
                await asyncio.sleep(0.001)
        assert s.svc.alerts.active() == []
        assert faults() == [("database_replacing", "urgent")]
    finally:
        go.set()
    await repair
    assert faults() == [("database_repaired", "warning")]
    s.passes(7 * DAY_S + 60)
    assert faults() == []


async def test_a_repair_that_takes_more_than_an_hour_is_told_once(broken, monkeypatch):
    s = await broken()
    notice(s)
    waits, real, begun, go = [], backup.restore, threading.Event(), threading.Event()

    async def sleep(seconds):
        waits.append(seconds)
        while not begun.is_set():
            await asyncio.sleep(0.001)

    def slow(*args, **kwargs):
        begun.set()
        assert go.wait(20)
        return real(*args, **kwargs)

    monkeypatch.setattr(backup, "restore", slow)
    s.keeper._sleep = sleep
    s.rig.rec.events.clear()
    repair = asyncio.create_task(s.keeper.round())
    try:
        async with asyncio.timeout(20):
            while not s.svc.alerts.active():
                await asyncio.sleep(0.001)
        [alert] = s.svc.alerts.active()
        assert alert["key"] == "database_unavailable" and "more than an hour" in alert["message"]
        assert waits == [3600]
    finally:
        go.set()
    await repair
    await s.svc.deliver()
    assert s.events("database_unavailable") == ["raised", "cleared"]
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
        self.svc.keep_in(Sidecar(self.path))  # there is a folder now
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
        """A backup of this database made so many days ago."""
        self.dir.mkdir(exist_ok=True)
        path = self.dir / backup.file_name(self.clock.wall() - days * DAY_S)
        path.write_bytes(b"")
        self.keeper._own.append(path.name)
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


NEW = '{"own": []}'  # what a new database has about backups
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
    assert await s.round() == [("clock_jumped", "raised"), MADE]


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
    for n in range(3):  # also after further restarts, but told only once a day
        s.passes(600)
        s.restart()
        assert await s.round() == ([] if n else [FAILED])
        assert [a["key"] for a in s.svc.alerts.active()] == ["backup_failed"]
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
        assert await s.round() == [] and len(calls) == 1  # the clock is not trusted yet
        s.passes(600)
        assert await s.round() == [] and len(calls) == 1
        s.passes(300)
        assert await s.round() == [] and len(calls) == 2
    s.passes(DAY_S)
    assert await s.round() == [("backup_failed", "cleared"), MADE]


async def test_a_failure_dated_in_the_future_does_not_hold_up_short_runs(filed, monkeypatch):
    s = await filed()
    s.earlier(days=40)
    with monkeypatch.context() as patch:
        fail(patch, OSError("no space"))
        await s.round()
        s.clock.wall_t -= 30 * DAY_S  # it was wrong
        for _ in range(2):
            s.restart()
            s.passes(300)
            assert await s.round() == [FAILED]  # tried again, and that has the right time
            s.restart()
            s.passes(300)
            assert await s.round() == []
            s.passes(DAY_S)
    assert await s.round() == [("backup_failed", "cleared"), MADE]


async def test_a_lasting_failure_is_told_once_a_day_whatever_the_restarts(filed, monkeypatch):
    s = await filed()
    s.earlier(days=8)
    fail(monkeypatch, OSError("no space"))
    told = []
    for _ in range(40):  # each 2 hours
        told += await s.round()
        s.passes(7200)
        s.restart()
    assert told == [FAILED] * 4


async def test_a_good_backup_whose_result_could_not_be_saved_is_no_failure(filed, monkeypatch):
    s = await filed()
    old, real = s.earlier(days=8), Store.set_state
    s.keeper._save_backup_state()

    def set_state(self, key, value, **kwargs):
        if key == "backup" and json.loads(value)["started"] is None:
            raise sqlite3.OperationalError("disk is full")
        real(self, key, value, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "set_state", set_state)
        assert await s.round() == [MADE]
    made = s.clock.wall()
    assert json.loads(s.saved("backup"))["started"] == made
    s.passes(60)
    s.restart()
    assert await s.round() == [] and s.svc.alerts.active() == []
    assert s.svc.backup["last_good"] == made and s.svc.backup["last_failed"] is None
    assert s.keeper._own == [old, backup.file_name(made)]
    assert json.loads(s.saved("backup"))["started"] is None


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


async def test_a_damaged_database_that_cannot_be_replaced_is_urgent_and_repeated(
        filed, monkeypatch, caplog):
    s = await filed()

    def restore(*args, **kwargs):
        raise OSError("read-only")

    def events():
        return [e for e in s.rig.rec.events if e.key == "database_unavailable"]

    with monkeypatch.context() as patch:
        calls = fail(patch, Damaged("row 7 missing"))
        patch.setattr(backup, "second_look", lambda *args: "row 7 missing")
        patch.setattr(backup, "restore", restore)
        await s.svc.deliver()
        s.rig.rec.events.clear()
        for kinds in (["raised"], ["raised", "repeat"]):
            await s.keeper.round()
            await s.svc.deliver()
            assert [e.kind for e in events()] == kinds
            s.passes(1800)
        [alert] = s.svc.alerts.active()
        assert alert["tier"] == "urgent"
        assert "it is damaged: row 7 missing; it could not be replaced: read-only" in (
            alert["message"])
        assert [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(calls) == 1 and kept(s) == []
    await s.keeper.round()
    await s.svc.deliver()
    assert [e.kind for e in events()] == ["raised", "repeat", "cleared"]
    assert not s.store.in_memory and len(kept(s)) == 1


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


async def test_a_database_that_was_never_told_finds_its_backups_in_the_folder(filed, monkeypatch):
    s = await filed()
    s.earlier(days=-30)
    s.earlier(days=5)
    s.earlier(days=3)
    assert s.svc.backup["last_good"] is None
    assert await s.round() == []
    assert s.svc.backup == {"last_good": s.clock.wall() - 3 * DAY_S, "last_failed": None,
                            "error": None, "restored": None}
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

    assert shown() == {
        "last_good": None, "last_failed": None, "error": None, "restored": None}
    await s.round()
    good = {"last_good": "2027-01-15T09:00:00Z", "last_failed": None, "error": None,
            "restored": None}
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


# --- a damaged database ------------------------------------------------------------------------

REPAIRED = ("database_repaired", "note")
MARK = "DAMAGE-HERE"


def lose_page(path, text):
    """Overwrite the page that holds this text, as a worn card does."""
    with open(path, "r+b") as f:
        at = f.read().index(text.encode()) // 4096 * 4096
        f.seek(at)
        f.write(b"\xa5" * 4096)


def damage_live(s):
    """In the page of some old readings. Nobody has noticed yet."""
    s.store.add_battery("other", replace(bat(), ts=5.0, details={"x": MARK * 100}))
    s.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    lose_page(s.path, MARK)
    s.store._db.execute("PRAGMA shrink_memory")


def notice(s):
    with pytest.raises(sqlite3.DatabaseError):
        s.store._db.execute("SELECT details FROM battery").fetchall()
    assert s.store.damaged is not None


def kept(s):
    return sorted(p for p in s.folder.iterdir() if ".corrupt-" in p.name and p.name[-1].isdigit())


@pytest.fixture
async def broken(filed):
    """With a backup of two days ago; what came after it is damaged."""
    async def make(before=None, damaged=True, **values):
        s = await filed(**values)
        await s.polls(2)
        if before is not None:
            before(s)
        if values.get("every_days") != 0:
            assert MADE in await s.round()
        s.passes(2 * DAY_S)
        await s.polls(2)
        if damaged:
            damage_live(s)
        return s

    return make


async def test_damage_while_running_restores_the_backup(broken):
    def queued(s, key):
        s.store.outbox_add(json.dumps(
            {"wall": s.clock.wall(), "key": key, "tier": "info", "kind": "note", "message": ""}))

    s = await broken(before=lambda s: queued(s, "then"), damaged=False)  # sent after the backup
    s.store.add_battery("battery", replace(bat(), ts=s.clock.wall() - 60))
    damage_live(s)
    s.svc.set_option("battery", "mode", "storage")
    s.store.add_change(s.clock.wall(), "battery", "mode", "travel", "storage", "applied", "")
    queued(s, "now")
    [name] = s.files()
    backed_up = backup.taken_at(s.dir / name)
    damaged_at = s.clock.wall()
    notice(s)
    generation = s.keeper.generation
    s.rig.rec.events.clear()
    await s.keeper.round()
    assert not s.store.in_memory and s.svc.database_error is None and s.store.damaged is None
    assert s.keeper.generation == generation + 2
    await s.polls()
    # the readings of the backup and the new ones, not those in between
    assert s.store.soc_at_or_before("battery", backed_up) is not None
    assert s.store._db.execute("SELECT COUNT(*) FROM battery WHERE ts > ? AND ts < ?",
                               (backed_up, damaged_at)).fetchone() == (0,)
    assert s.bat.mode.value == "storage"
    assert json.loads(s.saved("options")) == {"battery": {"mode": "storage"}}
    assert [c["new"] for c in s.store.changes()] == ["storage"]
    [aside] = kept(s)
    told = {e.key: e for e in s.rig.rec.events}
    assert len(told) == len(s.rig.rec.events) == 3  # nothing twice, nothing from the backup
    assert told.keys() == {"now", "mode_changed", "database_repaired"}
    event = told["database_repaired"]
    assert event.tier is Tier.URGENT and str(aside) in event.message
    assert "2027-01-15 09:0" in event.message and "(2.0 days)" in event.message
    assert "options" not in event.message
    assert s.svc.alerts.active() == []
    assert [e["key"] for e in s.store.events(0)].count("database_repaired") == 1
    assert s.files() == [name]
    s.rig.rec.events.clear()
    assert await s.round() == [] and s.keeper.last_backup[:2] == (backed_up, True)
    s.passes(5 * DAY_S)
    assert await s.round() == [MADE]  # the wait after a failure has ended with the repair


async def test_a_backup_ends_when_the_database_proves_damaged(broken, monkeypatch):
    """Not only after the long check: the damage was found by somebody else."""
    s = await broken()
    s.passes(7 * DAY_S)
    asked = []

    def make(path, folder, now, stop):
        asked.append(stop())
        s.store.damaged = sqlite3.DatabaseError("malformed")
        asked.append(stop())
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(backup, "make", make)
    assert await s.round() == [REPAIRED]  # in the same round, no failure
    assert asked == [False, True] and s.svc.backup["last_failed"] is None


async def test_the_readings_in_memory_are_added(broken, monkeypatch):
    s = await broken()
    notice(s)
    real, begun, go = backup.restore, threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        begun.set()
        assert go.wait(20)
        return real(*args, **kwargs)

    monkeypatch.setattr(backup, "restore", slow)
    repair = asyncio.create_task(s.keeper.round())
    try:
        async with asyncio.timeout(20):
            while not begun.is_set():
                await asyncio.sleep(0.001)
        assert s.store.in_memory
        s.battery._script._items = [replace(bat(44), ts=s.clock.wall())]
        polls = s.battery.reads
        await s.polls(3)  # polling goes on during a repair
        assert s.battery.reads == polls + 3
        s.svc.set_option("battery", "low_soc", 41)
        api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
        note = api.status()["database"]
        assert "being replaced" in note and "stay as they are" in note
        assert api.status()["alerts"] == []
    finally:
        go.set()
    await repair
    assert not s.store.in_memory and s.store.latest_battery("battery").soc == 44
    assert json.loads(s.saved("options")) == {"battery": {"low_soc": 41}}


async def test_without_a_backup_it_starts_again(broken):
    s = await broken(every_days=0)
    s.svc.set_option("battery", "mode", "storage")
    notice(s)
    assert await s.round() == [REPAIRED]
    [event] = [e for e in s.store.events(0) if e["key"] == "database_repaired"]
    assert "no good backup, so the history starts again" in event["message"]
    assert str(kept(s)[0]) in event["message"]
    assert s.store.latest_battery("battery") is None
    assert json.loads(s.saved("options")) == {"battery": {"mode": "storage"}}
    assert s.svc.backup["restored"]["from_backup"] is False


@pytest.mark.parametrize("name, text", [
    ("bluepowmon.db.before-restore-1800000000", "a backup of unknown date"),
    (backup.file_name(WALL0), "the backup of 2027-01-15 08:00 UTC")])
async def test_a_file_restored_by_hand_is_no_empty_database(tmp_path, name, text):
    s = Backups(tmp_path)
    store = Store(s.prepared)
    keeper_module.fill_restored(store, tmp_path / name, tmp_path / "aside", WALL0, ())
    store.close()
    await s.start()
    try:
        status = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall,
                            mono=s.clock.mono).status()
    finally:
        s.store.close()
    [found] = [f for f in status["service"]["faults"] if f["key"] == "database_repaired"]
    assert f"replaced by {text}, so readings" in found["message"]
    assert "no good backup" not in found["message"]
    assert status["backup"]["restored"]["from_backup"] is True


async def test_a_damaged_backup_is_skipped(broken):
    s = await broken()
    [good] = s.files()
    (s.dir / backup.file_name(s.clock.wall() - 99)).write_bytes(b"no database " * 1000)
    notice(s)
    assert await s.round() == [REPAIRED]
    assert s.svc.backup["restored"]["backup"] == backup.taken_at(s.dir / good)


async def test_a_fresh_database_does_not_push_out_the_old_backups(filed):
    s = await filed(keep=1)
    old = [s.earlier(days=d) for d in (9, 2)]  # cannot be used, but who knows
    damage_live(s)
    notice(s)
    assert await s.round() == [REPAIRED]
    assert s.svc.backup["last_good"] is None
    assert await s.round() == [MADE]  # not only 7 days after the old ones
    first = s.files()[-1]
    s.restart()
    s.passes(7 * DAY_S)
    assert await s.round() == [MADE]
    assert len(s.files()) == 3 and set(old) < set(s.files()) and first not in s.files()


class OnNewCard(Backups):
    """A card without a database, but with two backups of the one that was lost."""

    def __init__(self, tmp_path, file, **values):
        super().__init__(tmp_path, **values)
        self.file = file
        lost = tmp_path / "lost.db"
        demo_data.make(str(lost), 3, interval_s=600, end=self.clock.wall() - 9 * DAY_S)
        store = Store(str(lost))
        store.set_state("options", json.dumps({"battery": {"mode": "storage", "low_soc": 44}}))
        store._db.execute("PRAGMA journal_mode = DELETE").fetchall()  # as backup.make does
        store.close()
        self.dir.mkdir(parents=True)
        self.lost = [self.dir / backup.file_name(self.clock.wall() - days * DAY_S)
                     for days in (15, 8)]
        for path in self.lost:
            shutil.copy(lost, path)

    def card(self):
        if self.file == "empty":
            open(self.path, "wb").close()
        elif self.file is not None:  # a new one; "{}": of a version that kept no list
            store = Store(self.prepared)
            store.set_state("backup", self.file)
            store.close()
            shutil.copy(self.prepared, self.path)

    async def weeks(self, n):
        """Of use, each with a backup."""
        for _ in range(n):
            await self.polls(3)
            assert MADE in await self.round()
            self.passes(7 * DAY_S)

    def start_damaged(self):
        """Another run, as cli.py makes it if the database is found damaged at the start."""
        self.store.close()
        found, self.store = backup.salvage(self.path), Store(":memory:")
        self.store.put(replaced_state(self.svc.config.devices, found.state, found.state_complete),
                       found.changes, found.outbox)
        self.rig = Rig(self.clock, self.store, self.svc.config, self.battery,
                       database_error="damaged", being_replaced=True)
        self.svc, self.bat = self.rig.svc, self.rig.bat
        self.keeper = Keeper(self.svc, self.store, self.svc.config, mono=self.clock.mono,
                             damage="damaged", rescued=found)
        self.passes(3600)

    def repaired(self):
        [event] = [e for e in self.store.events(0) if e["key"] == "database_repaired"]
        return event["message"]


async def test_a_new_database_keeps_its_hands_off_older_backups(tmp_path):
    s = await OnNewCard(tmp_path, NEW, keep=1).start()  # as made by open_store
    try:
        assert s.keeper._own == [] and s.store.latest_battery("battery") is None
        await s.weeks(3)
        assert all(p.exists() for p in s.lost) and len(s.files()) == 3
        damage_live(s)
        notice(s)
        assert REPAIRED in await s.round()
        # the older ones were not in use before the damage either
        assert s.svc.backup["restored"]["backup"] == backup.taken_at(s.dir / s.files()[-1])
        assert "was not used" not in s.repaired() and s.bat.mode.value == "travel"
        await s.weeks(3)
        assert all(p.exists() for p in s.lost) and len(s.files()) == 3
    finally:
        s.store.close()


@pytest.mark.parametrize("newest_good", [True, False])
async def test_a_longer_history_comes_back_without_its_old_mode(tmp_path, newest_good):
    """The list of its own backups cannot be read, nor can the options."""
    s = await OnNewCard(tmp_path, NEW, keep=9).start()
    try:
        await s.weeks(1)
        s.svc.set_option("battery", "low_soc", 41)
        await s.weeks(2)
        made = s.files()[2:]
        if not newest_good:
            (s.dir / made[-1]).write_bytes(b"no database " * 1000)
        with open(s.path, "wb") as f:
            f.write(b"not a database\n" * 200)
        s.start_damaged()
        s.svc.config = replace(s.svc.config, backup=BackupConfig(keep=1))
        s.keeper._backups = s.svc.config.backup
        assert REPAIRED in await s.round()
        assert s.svc.backup["restored"]["backup"] == backup.taken_at(s.lost[1])
        assert s.bat.mode.value == "travel" and s.bat.control.low_soc == 41
        assert json.loads(s.saved("options")) == {"battery": {"low_soc": 41}}
        told = s.repaired()
        assert "was not used, because it has only " in told
        assert "less than a tenth of those of another" in told
        assert "it is still there" in told and "(mode of battery: travel (config file))" in told
        date = keeper_module.date_of(s.dir / made[-1 if newest_good else -2])
        assert f"those of the backup of {date}" in told
        await s.weeks(3)
        assert set(made) <= set(s.files()) and s.lost[0].exists()
        assert len(s.files()) == 1 + 3 + 1  # the restored one was its own, and has gone
    finally:
        s.store.close()


async def test_a_damaged_file_that_was_away_at_the_start_still_tells_its_own(tmp_path):
    s = await OnNewCard(tmp_path, NEW, keep=9).start()
    try:
        await s.weeks(1)
        damage_live(s)
        s.store.close()
        s.store = Store(":memory:")
        s.rig = Rig(s.clock, s.store, s.svc.config, s.battery, database_error="card gone")
        s.svc, s.bat = s.rig.svc, s.rig.bat
        s.keeper = Keeper(s.svc, s.store, s.svc.config, mono=s.clock.mono)
        s.passes(3600)
        s.keeper._damage = "damaged"
        assert REPAIRED in await s.round()
        assert s.svc.backup["restored"]["backup"] == backup.taken_at(s.dir / s.files()[-1])
    finally:
        s.store.close()


async def test_the_message_names_the_mode_that_a_backup_brings_back(tmp_path):
    s = await OnNewCard(tmp_path, "empty").start()
    try:
        assert "(mode of battery: storage)" in s.repaired() and s.bat.mode.value == "storage"
    finally:
        s.store.close()


async def test_options_that_were_never_changed_are_not_replaced_by_old_ones(tmp_path):
    """All of its state can be read, and there are no options in it."""
    s = await OnNewCard(tmp_path, "{}").start()
    try:
        await s.polls(3)
        s.store.put({"options": None, "backup": None})
        damage_live(s)
        s.start_damaged()
        assert s.keeper._rescued.state_complete
        assert REPAIRED in await s.round()
        assert s.svc.backup["restored"]["backup"] == backup.taken_at(s.lost[1])
        assert s.bat.mode.value == "travel" and "storage" not in s.saved("options")
    finally:
        s.store.close()


async def test_one_that_is_newer_than_the_restored_one_is_not_its_own(broken):
    """It has readings that the database does not have."""
    s = await broken(keep=1)
    [good] = s.files()
    newer = s.earlier(days=1)
    assert s.keeper._own == [good, newer]
    notice(s)
    assert await s.round() == [REPAIRED]
    assert s.keeper._own == [good]
    s.passes(7 * DAY_S)
    for _ in range(3):
        assert await s.round() == [MADE]
        s.passes(7 * DAY_S)
    assert newer in s.files() and len(s.files()) == 2


async def test_nor_after_the_command(tmp_path):
    source, newer, older = (tmp_path / backup.file_name(WALL0 + n * DAY_S) for n in (0, 1, -1))
    with contextlib.closing(Store(":memory:")) as store:
        store.set_state("backup", json.dumps({"own": [older.name, newer.name]}))
        keeper_module.fill_restored(store, source, tmp_path / "aside", WALL0, ())
        assert json.loads(store.get_state("backup"))["own"] == [older.name, source.name]


@pytest.mark.parametrize("state", ["{}", '{"own": null, "last_good": 1799000000.0}',
                                   '{"last": [1, false, "x"]}'])
async def test_a_database_without_a_list_removes_no_backup_that_it_did_not_make(tmp_path, state):
    s = await OnNewCard(tmp_path, state, keep=1).start()
    try:
        for _ in range(3):
            await s.round()
            s.passes(7 * DAY_S)
        assert all(p.exists() for p in s.lost) and len(s.files()) == 3
    finally:
        s.store.close()


async def test_an_empty_file_is_replaced_by_the_backup(tmp_path):
    s = await OnNewCard(tmp_path, "empty").start()
    try:
        assert s.store._db.execute("SELECT COUNT(*) FROM battery").fetchone()[0] > 100
        assert s.keeper._own == [s.lost[1].name]
    finally:
        s.store.close()


async def test_a_missing_file_is_replaced_by_the_backup(tmp_path):
    """The card comes back without it."""
    s = await OnNewCard(tmp_path, None).start()
    try:
        assert s.store._db.execute("SELECT COUNT(*) FROM battery").fetchone()[0] > 100
        assert s.keeper._own == [s.lost[1].name] and s.bat.mode.value == "storage"
        assert s.repaired().startswith("The database file was missing. It was replaced by the ")
        assert "(mode of battery: storage)" in s.repaired() and "kept as" not in s.repaired()
        assert s.svc.backup["restored"]["kept"] is None and kept(s) == []
    finally:
        s.store.close()


async def test_a_missing_file_without_a_good_backup_is_told_too(tmp_path):
    s = OnNewCard(tmp_path, None)
    for path in s.lost:
        path.write_bytes(b"no database " * 1000)
    await s.start()
    try:
        assert s.repaired() == (
            "The database file was missing. There was no good backup, so the history starts "
            f"again. Files in {s.dir} from before are not removed")
        [found] = [f for f in ControlApi(s.svc, s.store, s.path, wall=s.clock.wall,
                                         mono=s.clock.mono).status()["service"]["faults"]
                   if f["key"] == "database_repaired"]
        assert found["message"].startswith("The database file was missing and there was no good")
    finally:
        s.store.close()


async def test_a_backup_finished_just_before_a_power_cut_is_its_own(tmp_path):
    """Its name was not on the list yet, only when it was begun."""
    s = await OnNewCard(tmp_path, NEW, keep=9).start()
    try:
        await s.weeks(2)
        first, last = s.files()[-2:]
        s.store.set_state("backup", json.dumps(
            {"own": [first], "started": backup.taken_at(s.dir / last)}))
        damage_live(s)
        s.start_damaged()
        assert REPAIRED in await s.round()
        assert s.svc.backup["restored"]["backup"] == backup.taken_at(s.dir / last)
    finally:
        s.store.close()


@pytest.mark.parametrize("started", ["x", None, True, float("inf"), float("nan"), 1e300, [1]])
def test_a_start_of_a_backup_that_makes_no_sense_names_none(started):
    assert keeper_module._own_of({"own": ["a"], "started": started}) == ["a"]


@pytest.mark.parametrize("failures", [1, 2])
async def test_options_of_the_newest_backup_that_cannot_be_read_at_once(
        tmp_path, monkeypatch, failures):
    """One error passes. More of them must not bring an older mode back."""
    s = await OnNewCard(tmp_path, NEW, keep=9).start()
    try:
        await s.weeks(1)
        s.svc.set_option("battery", "low_soc", 41)
        await s.weeks(1)
        newest = s.dir / s.files()[-1]
        with open(s.path, "wb") as f:
            f.write(b"not a database\n" * 200)
        s.start_damaged()
        left, real = [failures], backup.saved_state

        def saved_state(path, key, stop):
            if path == newest and left[0]:
                left[0] -= 1
                raise sqlite3.OperationalError("disk I/O error")
            return real(path, key, stop)

        monkeypatch.setattr(backup, "saved_state", saved_state)
        told = await s.round()
        if failures == 2:
            assert REPAIRED not in told and s.store.in_memory
            assert "disk I/O error" in s.svc.database_error
            told = await s.round()
        assert REPAIRED in told
        assert s.bat.mode.value == "travel" and s.bat.control.low_soc == 41
    finally:
        s.store.close()


async def test_a_restored_backup_still_knows_which_are_its_own(broken):
    s = await broken(before=lambda s: s.earlier(days=30))
    old = s.files()[0]
    s.keeper._own = [s.files()[-1]]
    notice(s)
    assert await s.round() == [REPAIRED]
    s.passes(7 * DAY_S)
    for _ in range(3):
        assert await s.round() == [MADE]
        s.passes(7 * DAY_S)
    assert old in s.files() and len(s.files()) == 3


async def test_results_from_before_the_exchange_are_dropped(broken, monkeypatch):
    s = await broken()
    begun, go = threading.Event(), threading.Event()
    api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
    outcome = [None]

    def query_history(*args, stop):
        begun.set()
        assert go.wait(20)
        assert stop()
        if outcome[0] is not None:
            raise outcome[0]
        return {}

    monkeypatch.setattr(control_api, "query_history", query_history)
    malformed = sqlite3.DatabaseError("malformed")
    malformed.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    for outcome[0] in (None, malformed):
        begun.clear()
        go.clear()
        asked = asyncio.create_task(api.history("battery", None, 1, 0, 10))
        try:
            async with asyncio.timeout(20):
                while not begun.is_set():
                    await asyncio.sleep(0.001)
            if s.store.damaged is None and outcome[0] is None:
                notice(s)
                await s.keeper.round()
            else:
                other = Store(":memory:")
                s.store.attach(other)
        finally:
            go.set()
        with pytest.raises(ApiError, match="replaced meanwhile"):
            await asked
        assert s.store.damaged is None


async def test_damage_that_only_the_history_meets_is_noticed(broken):
    s = await broken()
    api = ControlApi(s.svc, s.store, s.path, wall=lambda: 10.0, mono=s.clock.mono)
    await api.history("battery", None, 1, 0, 10)
    assert s.store.damaged is None
    fields = s.bat.driver.fields
    with pytest.raises(sqlite3.DatabaseError):
        await api._query_history("other", "battery", fields[:1], fields, 0.0, 10.0, 10)
    assert s.store.damaged is not None


async def test_repairs_are_limited(broken):
    s = await broken()
    for _ in range(3):
        notice(s)
        assert REPAIRED in await s.round()
        assert not s.store.in_memory
        s.passes(60)
        await s.polls()
        damage_live(s)
    notice(s)
    assert await s.round() == []
    assert s.store.in_memory and len(kept(s)) == 3
    [alert] = s.svc.alerts.active()
    assert alert["key"] == "database_unavailable" and "card is probably failing" in alert["message"]
    assert "options stay as they are" in alert["message"]
    s.passes(DAY_S)
    await s.keeper.round()
    assert not s.store.in_memory and s.svc.alerts.active() == []


async def test_repairs_of_earlier_runs_count(broken):
    s = await broken()
    for age in (100, 200, 300):
        (s.folder / f"x.db.corrupt-{int(s.clock.wall() - age)}").write_bytes(b"")
    s.restart()
    notice(s)
    await s.keeper.round()
    assert s.store.in_memory and s.svc.alerts.active()


async def test_a_repair_that_ended_the_pi_is_not_repeated_at_once(broken):
    s = await broken()
    (s.folder / "x.db.partial").write_bytes(b"half a copy")
    s.restart()
    notice(s)
    await s.keeper.round()
    assert s.store.in_memory and "hour after the start" in s.svc.alerts.active()[0]["message"]
    s.passes(3600)
    await s.keeper.round()
    assert not s.store.in_memory and not (s.folder / "x.db.partial").exists()


async def test_damage_that_a_second_look_does_not_find_changes_nothing(filed, monkeypatch):
    s = await filed()
    s.svc.set_option("battery", "mode", "storage")
    await s.polls()
    s.store.outbox_add('{"wall": 1, "key": "old", "tier": "info", "kind": "note", "message": ""}')
    with monkeypatch.context() as patch:
        calls = fail(patch, Damaged("row 7 missing"))
        assert sorted(await s.round()) == [FAILED, ("old", "note")]
        assert not s.store.in_memory and kept(s) == [] and s.bat.mode.value == "storage"
        assert "not the second time" in s.svc.alerts.active()[0]["message"]
        assert await s.round() == [] and len(calls) == 1
    error = sqlite3.DatabaseError("malformed")
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    looks, second_look = [], backup.second_look
    monkeypatch.setattr(backup, "second_look",
                        lambda *args: looks.append(args) or second_look(*args))
    s.passes(3600)
    s.store.note_damage(error)
    await s.keeper.round()
    assert not s.store.in_memory and len(looks) == 1 and s.store.latest_battery("battery")
    s.store.note_damage(error)
    s.passes(3599)
    await s.keeper.round()
    assert len(looks) == 1  # not all the time
    s.passes(1)
    await s.keeper.round()
    assert len(looks) == 2 and kept(s) == []


async def test_an_error_in_reading_does_not_replace_the_database(broken, monkeypatch):
    s = await broken()

    def unreadable(*args):
        raise sqlite3.OperationalError("disk I/O error")

    notice(s)
    with monkeypatch.context() as patch:
        patch.setattr(backup, "second_look", unreadable)
        for _ in range(4):
            await s.keeper.round()
    assert s.store.in_memory and kept(s) == []
    assert "disk I/O error" in s.svc.alerts.active()[0]["message"]
    assert await s.round() == [REPAIRED]


async def test_without_space_the_damaged_file_stays(broken, monkeypatch):
    s = await broken()
    notice(s)
    before = sorted(p.name for p in s.folder.iterdir() if "-" not in p.name)
    with monkeypatch.context() as patch:
        patch.setattr(backup.shutil, "disk_usage", lambda p: SimpleNamespace(free=10**6))
        for _ in range(5):  # not counted: nothing was written
            await s.keeper.round()
    assert s.store.in_memory and "1 MB free" in s.svc.alerts.active()[0]["message"]
    assert sorted(p.name for p in s.folder.iterdir() if "-" not in p.name) == [
        *before, "x.db.safety"]
    assert await s.round() == [REPAIRED]


async def test_damage_ends_a_backup_and_is_repaired_in_the_same_round(broken, monkeypatch):
    s = await broken()
    s.passes(7 * DAY_S)

    def make(db_path, folder, now, stop):
        assert not stop()
        s.store.damaged = sqlite3.DatabaseError("malformed")
        assert stop()
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(backup, "make", make)
    assert await s.round() == [REPAIRED]
    assert s.svc.alerts.active() == []


async def test_damage_found_by_the_backup_is_repaired_at_once(broken):
    s = await broken()
    s.passes(7 * DAY_S)
    assert await s.round() == [REPAIRED]
    assert s.svc.alerts.active() == [] and s.svc.backup["error"] is None
    assert await s.round() == [MADE]


async def test_a_file_that_proves_damaged_while_it_is_taken_back_is_replaced(system, monkeypatch):
    s = system(FakeBattery([bat(55)]))
    await s.polls()
    real, looks = Store.add_rows_of, []

    def fails(self, other, **kwargs):
        if not looks:
            looks.append(1)
            error = sqlite3.DatabaseError("malformed")
            self.note_damage(error)
            raise error
        real(self, other, **kwargs)

    monkeypatch.setattr(Store, "add_rows_of", fails)
    monkeypatch.setattr(backup, "second_look", lambda *args: "malformed")
    s.card()
    await s.keeper.round()
    assert s.store.in_memory
    await s.keeper.round()
    assert not s.store.in_memory and len(kept(s)) == 1


async def test_damage_met_before_the_keeper_began_wakes_it(broken):
    s = await broken()
    notice(s)
    s.restart()
    assert s.keeper._wake.is_set()


async def test_damage_wakes_the_keeper(broken):
    s = await broken()
    stop, never = asyncio.Event(), asyncio.Event()
    s.keeper._sleep = lambda seconds: never.wait()
    running = asyncio.create_task(s.keeper.run(stop))
    try:
        await asyncio.sleep(0)
        notice(s)
        async with asyncio.timeout(20):
            while not kept(s) or s.store.in_memory:
                await asyncio.sleep(0.001)
    finally:
        stop.set()
        await running


async def test_a_replacement_that_does_not_open_is_opened_later(broken, monkeypatch):
    s = await broken()
    notice(s)
    real = keeper_module.open_store

    def away(*args, **kwargs):
        raise OSError("card gone")

    with monkeypatch.context() as patch:
        patch.setattr(keeper_module, "open_store", away)
        await s.keeper.round()
        await s.keeper.round()
    assert s.store.in_memory and keeper_module.open_store is real
    told = await s.round()
    assert told == [REPAIRED] and len(kept(s)) == 1


@pytest.mark.parametrize("ended", [True, False])
async def test_the_end_of_the_service_during_a_repair(broken, monkeypatch, ended):
    """Either the repair was over in time, and gets what is in memory, or it changes nothing."""
    s = await broken()
    notice(s)
    begun, go, real = threading.Event(), threading.Event(), backup.restore

    def slow(path, source, stop, **kwargs):
        begun.set()
        assert go.wait(20)
        return real(path, source, (lambda: False) if ended else stop, **kwargs)

    monkeypatch.setattr(backup, "restore", slow)
    repair = asyncio.create_task(s.keeper.round())
    try:
        async with asyncio.timeout(20):
            while not begun.is_set():
                await asyncio.sleep(0.001)
        s.svc.set_option("battery", "mode", "storage")
        s.svc._rt.stop.set()
        repair.cancel()
        await asyncio.gather(repair, return_exceptions=True)
    finally:
        go.set()
    await s.keeper.last_try()
    assert s.store.in_memory != ended and len(kept(s)) == ended
    assert not (s.folder / "x.db.partial").exists()
    if ended:
        assert json.loads(s.saved("options")) == {"battery": {"mode": "storage"}}


# the cold side of it

async def test_a_latch_of_this_run_goes_into_the_restored_file(broken):
    s = await broken(damaged=False)
    s.battery._script._items = [bat(45, on=False, temp=-1.0), bat(45, on=False, temp=1.0)]
    await s.polls()
    assert await s.round() == []
    damage_live(s)
    notice(s)
    assert await s.round() == [REPAIRED]
    assert json.loads(s.saved("controller"))["cold_latched"] == "1"
    await s.polls(2)
    assert s.battery.writes == [] and await next_start(s) == []


async def test_what_this_run_knows_wins_over_the_backup(broken):
    """The backup has a latch, a refusal and other limits; since then it got warm."""
    def cold(s):
        s.store.put({"controller": json.dumps({**CONTROLLER, "cold_latched": "1"}),
                     "limits_refused": json.dumps(REFUSED), "cold_seen": "-7",
                     "limits": json.dumps({"trip_c": 5.0, "recover_c": 9.0})})

    s = await broken(before=cold)
    notice(s)
    assert await s.round() == [REPAIRED]
    assert json.loads(s.saved("controller"))["cold_latched"] == "0"
    assert s.saved("limits_refused") == s.saved("cold_seen") == ENDED
    assert json.loads(s.saved("limits")) == {"trip_c": 0.0, "recover_c": 2.0}
    s.battery._script._items = [bat(45, on=False, temp=1.0)]
    await s.polls()
    assert s.battery.writes == [True]


async def test_without_a_controller_the_damage_may_hide_a_latch(broken):
    s = await broken()
    s.battery._limit_failures = NEVER
    s.store.put({"limits": None})
    s.restart()
    await s.polls()
    assert s.bat.controller is None
    notice(s)
    assert await s.round() == [REPAIRED]
    assert s.saved("cold_seen") == "unknown"
    s.battery._limit_failures = 0
    s.battery._script._items = [bat(45, on=False, temp=1.0)]
    await s.polls(2)
    assert s.battery.writes == [] and await next_start(s) == []


async def test_a_refusal_of_this_run_goes_into_the_restored_file(broken):
    s = await broken(damaged=False)
    s.battery._limits = ColdLimits(40.0, 45.0)
    s.bat.forget_cold_limits()
    await s.polls()
    assert s.bat.limits_refused is not None
    damage_live(s)
    notice(s)
    assert sorted(await s.round()) == [REPAIRED, ("limits_refused", "raised")]
    assert json.loads(s.saved("limits_refused")) == REFUSED
    assert s.bat.limits_refused is not None and s.bat.controller._refused


async def test_a_file_found_damaged_when_the_card_is_back(system):
    """The service started without it, so only the file has the mode and a latch."""
    b = FakeBattery([bat(61, on=True, temp=5.0), bat(45, on=False, temp=1.0)])
    s = system(b, cfg=config(mode="travel"), state={
        "options": {"battery": {"mode": "storage", "low_soc": 47}}, "controller": CONTROLLER})
    old = Store(s.prepared)
    old.add_change(5.0, "battery", "k", "1", "2", "applied", "")
    old.add_battery("battery", replace(bat(), ts=5.0, details={"x": MARK * 100}))
    old.close()
    lose_page(s.prepared, MARK)
    await s.polls()
    s.svc.set_option("battery", "low_soc", 48)
    await s.back()
    assert s.bat.mode.value == "storage" and s.bat.control.low_soc == 48
    assert [c["key"] for c in s.store.changes()] == ["k"]
    await s.polls(2)
    assert b.writes == [] and await next_start(s) == []  # the latch is set after a restore


# --- hourly summaries --------------------------------------------------------------------------

HOUR = 3600
FIRST = int(WALL0) // DAY_S * DAY_S + 2 * DAY_S  # of the readings below


class Summaries(Backups):
    """Waits are only noted, and the clocks go on by them."""

    async def start(self):
        await super().start()
        self.waits, self.slices, self.on_wait = [], [], lambda: None
        self.restart()
        self.passes(3600)
        return self

    def restart(self):
        super().restart()
        self.keeper._sleep = self.wait

    async def wait(self, seconds):
        self.waits.append(seconds)
        self.clock.advance(seconds)
        self.on_wait()

    def watch(self, monkeypatch, seconds=0.0):
        """Note each slice as (start hour, hours) after FIRST; each takes so long."""
        real = rollup.summarise

        def summarise(path, kind, device, fields, start, end, stop):
            self.slices.append(((start - FIRST) // HOUR, (end - start) // HOUR))
            self.clock.advance(seconds)
            return real(path, kind, device, fields, start, end, stop)

        monkeypatch.setattr(rollup, "summarise", summarise)

    def at(self, hour, **values):
        """A reading so many hours after FIRST."""
        self.store.add_battery("battery", replace(bat(), ts=FIRST + hour * HOUR + 7.0, **values))

    def goto(self, hour, minutes=5):
        self.passes(FIRST + hour * HOUR + minutes * 60 - self.clock.wall())

    async def summarise(self):
        return await self.keeper.summarise(asyncio.Event())

    def hours(self, field="soc", device="battery"):
        """hour -> avg of the summaries as another process sees them."""
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            return {(hour - FIRST) // HOUR: avg for hour, avg in db.execute(
                "SELECT hour, avg FROM hourly WHERE device = ? AND field = ? ORDER BY hour",
                (device, field))}

    def done(self):
        return (self.store.hourly_done("battery")[0] - FIRST) // HOUR


@pytest.fixture
async def hourly(tmp_path):
    s = await Summaries(tmp_path).start()
    s.store._db.execute("DELETE FROM battery")
    s.store._db.commit()
    yield s
    s.store.close()


async def test_only_complete_hours_are_summarised(hourly):
    s = hourly
    for hour in (0, 1, 1.5, 2):
        s.at(hour, soc=int(hour * 10))
    s.goto(2, minutes=4.9)
    assert await s.summarise() is False
    assert s.hours() == {0: 0} and s.done() == 1
    s.goto(2, minutes=5)
    await s.summarise()
    assert s.hours() == {0: 0, 1: 12.5} and s.done() == 2
    assert s.hours("power").keys() == {0, 1} and s.waits == []
    changes = s.store._db.total_changes
    await s.summarise()  # nothing to do, and nothing written
    assert s.store._db.total_changes == changes


async def test_ten_days_are_caught_up_in_ten_slices(hourly, monkeypatch):
    s = hourly
    s.watch(monkeypatch, seconds=3.0)
    for hour in range(240):
        s.at(hour)
    s.goto(240, minutes=5)
    assert await s.summarise() is False
    assert s.slices == [(24 * day, 24) for day in range(10)]
    assert s.waits == [12.0] * 9  # four times as long
    assert len(s.hours()) == 240 and s.done() == 240


async def test_a_short_slice_is_followed_by_a_wait_too(hourly):
    s = hourly
    s.at(0)
    s.at(24)
    s.goto(100)
    await s.summarise()
    assert s.waits == [keeper_module.SUMMARY_WAIT_S]


async def test_stretches_without_readings_are_skipped(hourly, monkeypatch):
    s = hourly
    s.watch(monkeypatch)
    for hour in (0, 30, 400):
        s.at(hour)
    s.goto(500)
    await s.summarise()
    assert s.slices == [(0, 24), (30, 24), (400, 24)] and s.done() == 424


async def test_a_round_is_not_held_up_and_a_restart_goes_on(hourly, monkeypatch):
    s = hourly
    s.watch(monkeypatch, seconds=100.0)  # and 400 of wait
    for hour in range(120):
        s.at(hour)
    s.goto(120, minutes=5)
    assert await s.summarise() is True  # there is more
    assert s.slices == [(0, 24), (24, 24)]
    s.restart()
    assert await s.summarise() is False and len(s.slices) == 2  # the clock is not trusted yet
    s.passes(300)
    while await s.summarise():
        pass
    assert s.slices == [(24 * day, 24) for day in range(5)] and len(s.hours()) == 120


async def test_the_loop_goes_on_with_the_summaries_after_a_round(hourly):
    s, stop, did = hourly, asyncio.Event(), []

    async def a_round():
        did.append("round")

    async def summarise(_stop):
        did.append("summaries")
        return len(did) == 2

    async def prune():
        did.append("prune")
        if len(did) == 12:
            stop.set()
        return len(did) == 9

    s.keeper.round, s.keeper.summarise, s.keeper.prune = a_round, summarise, prune
    await s.keeper.run(stop)
    assert did == ["round", "summaries", "prune"] * 4
    assert s.waits == [ROUND_S, ROUND_S, keeper_module.PRUNE_WAIT_S]


async def test_damage_or_the_end_breaks_the_catching_up_off(hourly, monkeypatch):
    s = hourly
    s.watch(monkeypatch)
    for hour in range(100):
        s.at(hour)
    s.goto(200)
    s.on_wait = s.keeper._wake.set
    assert await s.summarise() is False and len(s.slices) == 1
    s.keeper._wake.clear()
    s.on_wait = s.svc._rt.stop.set
    assert await s.summarise() is False and len(s.slices) == 2


async def test_no_summaries_with_a_clock_that_jumps(hourly):
    s = hourly
    s.at(0)
    s.goto(5)
    s.clock.wall_t += 40  # nobody has looked at the clock since
    assert await s.summarise() is False and s.hours() == {}
    s.passes(300)
    await s.summarise()
    assert s.hours().keys() == {0}


async def test_readings_from_the_future_wait_for_their_time(hourly):
    s = hourly
    for hour in (0, 50):
        s.at(hour)
    s.goto(10)
    await s.summarise()
    assert s.hours().keys() == {0} and s.done() == 10
    s.at(10)
    s.goto(12)
    await s.summarise()
    assert s.hours().keys() == {0, 10} and s.done() == 12
    s.goto(52)
    await s.summarise()
    assert s.hours().keys() == {0, 10, 50}


async def test_hours_done_with_a_clock_that_was_ahead_are_done_again(hourly):
    s = hourly
    s.at(0)
    s.at(48, soc=1)
    s.goto(60)
    await s.summarise()
    s.clock.wall_t -= 55 * HOUR
    s.passes(300)
    s.at(5)
    s.goto(7)
    await s.summarise()
    assert s.hours() == {0: 55, 5: 55, 48: 1} and s.done() == 60
    s.at(48.5, soc=3)
    s.goto(60)
    await s.summarise()
    assert s.hours()[48] == 2  # nothing twice


async def test_a_late_reading_is_included(hourly, monkeypatch):
    s = hourly
    for hour in range(30):
        s.at(hour)
    s.goto(30, minutes=5)
    await s.summarise()
    s.at(20.5, soc=65)
    s.watch(monkeypatch)
    await s.summarise()
    assert s.slices == [(20, 1)] and s.hours()[20] == 60 and s.done() == 30


async def test_a_late_reading_during_a_slice_is_included(hourly, monkeypatch):
    s = hourly
    for hour in range(3):
        s.at(hour)
    s.goto(4)
    real = asyncio.to_thread

    async def to_thread(*args):
        result = await real(*args)
        monkeypatch.undo()
        s.at(1.5, soc=65)
        return result

    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    await s.summarise()
    assert s.hours() == {0: 55, 1: 60, 2: 55} and s.done() == 4


async def test_changed_fields_start_again(hourly, monkeypatch):
    s = hourly
    for hour in range(30):
        s.at(hour)
    s.goto(30, minutes=5)
    await s.summarise()
    [monitor] = s.svc.devices.values()
    fields = (Field("soc", "S", "", "G", ("column", "soc"), scale=2.0),
              Field("power", "P", "", "G", ("json", "details", "$.p")))  # without a value now
    monkeypatch.setattr(type(monitor.driver), "fields", fields)
    s.restart()
    s.passes(300)
    s.watch(monkeypatch)
    await s.summarise()
    assert s.slices == [(0, 24), (24, 6)]
    assert set(s.hours().values()) == {110} and s.hours("power") == {}
    with contextlib.closing(sqlite3.connect(s.path)) as db:  # the others are gone
        assert db.execute("SELECT DISTINCT field FROM hourly").fetchall() == [("soc",)]


def half_pruned(s, hour):
    """Pruned up to a time within an hour, as earlier versions did."""
    with s.store._db:
        s.store._prune_battery("battery", FIRST + hour * HOUR)


async def test_old_summaries_are_taken_over(hourly, monkeypatch):
    s = hourly
    monkeypatch.setattr(rollup, "OLD_HOURS", 4)
    for hour in range(10):
        s.at(hour, soc=20)
        s.at(hour + 0.75, soc=40)
    half_pruned(s, 9.5)  # in the middle of the last hour
    s.goto(12)
    await s.summarise()
    assert s.hours() == {**dict.fromkeys(range(9), 30.0), 9: 40}  # its readings win
    assert s.hours("power").keys() == {9} and s.done() == 12
    assert len(s.waits) == 3


async def test_nothing_is_pruned_before_it_is_summarised(hourly):
    s = hourly
    for hour in (0, 1):
        s.at(hour)
    now = FIRST + 30 * DAY_S
    s.store.prune(now, keep_days=7)
    assert s.store.next_reading("battery", "battery", 0) is not None
    s.goto(3)
    await s.summarise()
    s.store.prune(now, keep_days=7)
    assert s.store.next_reading("battery", "battery", 0) is None
    await s.summarise()
    assert s.hours("power").keys() == {0, 1}


async def test_summaries_for_batteries_and_chargers_alike(tmp_path):
    clock, path = Clock(), str(tmp_path / "x.db")
    store = Store(path)
    try:
        for n in range(3):
            store.add_battery("battery", replace(bat(), ts=WALL0 + n * HOUR))
            store.add_charger("charger", replace(chg(), ts=WALL0 + n * HOUR))
        cfg = replace(config(charger=True), db_path=path, keep_days=0)
        rig = Rig(clock, store, cfg, FakeBattery([bat()]), charger=FakeCharger([chg()]))
        waits = []

        async def sleep(seconds):
            waits.append(seconds)

        keeper = Keeper(rig.svc, store, cfg, mono=clock.mono, sleep=sleep)
        clock.advance(4 * HOUR)
        await keeper.summarise(asyncio.Event())
        assert store._db.execute("SELECT device, COUNT(*) FROM hourly WHERE field IN "
                                 "('soc', 'battery_voltage') GROUP BY device").fetchall() == [
            ("battery", 3), ("charger", 3)]
        assert len(waits) == 1  # also between two devices
    finally:
        store.close()


async def test_an_hour_that_cannot_be_read_is_left_out(hourly, caplog):
    s = hourly
    for hour in range(6):
        s.at(hour)
    s.store._db.execute("UPDATE battery SET cell_voltages = '[' WHERE ts = ?",
                        (FIRST + 2 * HOUR + 7.0,))
    s.store._db.commit()
    s.goto(7)
    await s.summarise()
    assert s.hours().keys() == {0, 1, 3, 4, 5} and s.done() == 7
    assert "malformed JSON" in caplog.text


async def test_a_database_that_is_busy_or_full_is_tried_again(hourly, monkeypatch, caplog):
    s = hourly
    s.at(0)
    s.goto(3)

    def fails(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "add_hourly", fails)
        since = s.clock.wall()
        for _ in range(3):
            assert await s.summarise() is False
            s.passes(ROUND_S)
        api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)
        failing = api.status()["devices"]["battery"]["summaries_failing"]
        assert failing == {"since": control_api._iso(since), "error": "database is locked"}
    assert caplog.text.count("database is locked") == 1  # not in every round
    assert s.store.hourly_done("battery") is None
    await s.summarise()
    assert s.hours().keys() == {0}
    assert api.status()["devices"]["battery"]["summaries_failing"] is None


async def test_a_failure_is_shown_until_a_whole_round_works(hourly, monkeypatch, caplog):
    s, shown = hourly, []
    for hour in range(72):
        s.at(hour)
    s.goto(73)
    real, failing = rollup.summarise, s.svc.summaries_failing

    def summarise(path, kind, device, fields, start, *args):
        shown.append("battery" in failing)
        if start >= FIRST + DAY_S:  # the first day works each time
            raise sqlite3.OperationalError("disk I/O error")
        return real(path, kind, device, fields, start, *args)

    since = None
    with monkeypatch.context() as patch:
        patch.setattr(rollup, "summarise", summarise)
        for _ in range(3):
            await s.summarise()
            since = since or failing["battery"]["since"]
            assert failing["battery"]["since"] == since
            s.at(0.25)  # so that there is a piece that works before the one that fails
            s.passes(ROUND_S)
    assert shown == [False, False, True, True, True, True]
    assert caplog.text.count("could not be made") == 1
    s.watch(monkeypatch, seconds=200.0)  # the time is up before all is done
    assert await s.summarise() is True and not failing


async def test_damage_met_by_the_summaries_is_noticed(hourly):
    s = hourly
    s.at(0, details={"x": MARK * 100})
    s.goto(3)
    s.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    lose_page(s.path, MARK)
    await s.summarise()
    assert s.store.damaged is not None and s.keeper._wake.is_set()
    assert await s.summarise() is False  # nothing before the round


async def test_no_summaries_in_memory(system):
    s = system(FakeBattery([bat(55)]))
    await s.polls()
    s.clock.advance(DAY_S)
    s.svc._rt.clock.observe()
    assert await s.keeper.summarise(asyncio.Event()) is False
    assert s.store.hourly_done("battery") is None


async def test_summaries_after_the_file_was_away(tmp_path):
    s = Summaries(tmp_path)
    try:
        old = Store(s.prepared)
        for hour in range(5):
            old.add_battery("battery", replace(bat(), ts=FIRST + hour * HOUR + 7.0))
        old.add_hourly("battery", [("soc", FIRST + hour * HOUR, 1, 55, 55, 55)
                                   for hour in range(5)], FIRST + 5 * HOUR,
                       rollup.signature(s.bat.driver.fields))
        old.close()
        s.at(3.5, soc=65)  # in memory; the clock was behind
        s.at(20)
        await s.start()
        s.goto(30)
        await s.summarise()
        assert {h: v for h, v in s.hours().items() if h < 30} == {
            0: 55, 1: 55, 2: 55, 3: 60, 4: 55, 20: 55}
    finally:
        s.store.close()


async def test_summaries_after_a_repair(hourly, monkeypatch):
    s = hourly
    for hour in range(5):
        s.at(hour)
    s.goto(6)
    await s.summarise()
    s.at(6)  # in the backup, but not summarised
    s.passes(HOUR)
    assert MADE in await s.round()
    for hour in range(7, 150):
        s.at(hour)
    s.goto(150, minutes=5)
    while await s.summarise():
        pass
    assert s.done() == 150
    damage_live(s)
    notice(s)
    await s.keeper.round()
    assert not s.store.in_memory and s.done() == 6
    s.at(151)
    s.goto(153)
    s.watch(monkeypatch)
    s.keeper._wake.clear()  # as run() does
    await s.summarise()
    assert s.slices == [(6, 24), (151, 2)]  # the week that is missing costs nothing
    assert s.hours().keys() == {0, 1, 2, 3, 4, 6, 151}


async def test_the_wal_is_emptied_in_the_thread_while_catching_up(hourly, monkeypatch):
    s = hourly
    monkeypatch.setattr(keeper_module, "CHECKPOINT_PIECES", 3)
    real, threads = keeper_module.checkpoint, []

    def checkpoint(path):
        real(path)
        with open(path, "rb") as f:  # what was summarised is in the file itself now
            threads.append((threading.current_thread() is threading.main_thread(),
                            b"warning_battery_mode" in f.read()))

    monkeypatch.setattr(keeper_module, "checkpoint", checkpoint)
    for hour in range(24 * 7):
        s.at(hour, details={"warning": {"battery_mode": 1}})
    s.goto(24 * 7)
    await s.summarise()
    assert threads == [(False, True)] * 2 and len(s.hours()) == 24 * 7


# --- hourly summaries: what must never be lost ---

def rows(s):
    with contextlib.closing(sqlite3.connect(s.path)) as db:
        return {(field, (hour - FIRST) // HOUR): values for field, hour, *values in db.execute(
            "SELECT field, hour, n, avg, min, max FROM hourly WHERE device = 'battery'")}


async def all_done(s):
    while await s.summarise():
        pass


async def pruned(s, days=20, keep_days=5):
    """Days of readings, summarised, and only the last few of them still there."""
    for hour in range(days * 24):
        for half in (0, 0.5):
            s.at(hour + half, soc=hour % 90, cell_temp_c=10.0 + hour % 7)
    s.goto(days * 24)
    await all_done(s)
    s.store.prune(s.clock.wall(), keep_days=keep_days)
    return rows(s)


async def with_old_clock(s, starts, minutes, every=60, prune_every=60):
    """Starts of the program with a clock from before all that is kept. The readings count
    as if that clock were trusted: after 5 minutes it is."""
    real = s.clock.wall_t
    for start in range(starts):
        s.clock.wall_t = FIRST + 3 * DAY_S + start * 600
        s.restart()
        s.store._forget_hourly()  # as another process
        s.store.prune(s.clock.wall(), keep_days=5)  # as at each start
        for minute in range(0, minutes, every):
            s.passes(every * 60)
            s.store.add_battery("battery", replace(bat(), ts=s.clock.wall(), soc=1))
            if minute % prune_every == 0:
                s.store.prune(s.clock.wall(), keep_days=5)
                await s.summarise()
        s.clock.wall_t = real + 1000 * (start + 1)
        s.passes(1)
        s.passes(900)
        s.store.prune(s.clock.wall(), keep_days=5)
        await all_done(s)


@pytest.mark.parametrize(("starts", "minutes", "every"), [(2, 6, 1), (1, 26 * 60, 10)])
async def test_readings_from_an_old_clock_destroy_no_summary(hourly, starts, minutes, every):
    s = hourly
    before = await pruned(s)
    await with_old_clock(s, starts, minutes, every)
    after = rows(s)
    assert len(before) > 5000 and {k: after.get(k) for k in before} == before


async def test_the_hour_where_pruning_stopped_keeps_its_summary(hourly):
    s = hourly
    for hour in range(48):
        for quarter in range(4):
            s.at(hour + quarter / 4, soc=quarter * 10)
    s.goto(48)
    await s.summarise()
    half_pruned(s, 10.6)
    before = rows(s)
    s.at(10.9, soc=30)
    s.at(11.9, soc=65)
    await s.summarise()
    after = rows(s)
    assert {k for k in before if before[k] != after[k]} >= {("soc", 11)}
    assert {hour for (_, hour) in before if before[_, hour] != after[_, hour]} == {11}
    assert after["soc", 10][1] == 15 and after["soc", 11][1] == 25


async def test_a_reading_with_a_clock_not_trusted_yet_opens_nothing(hourly, monkeypatch):
    s = hourly
    for hour in range(72):
        s.at(hour)
    s.goto(72)
    await s.summarise()
    before = rows(s)
    s.restart()
    for script, hour in ((s.battery._script, 10.25), (s.battery._script, 11.25)):
        script._items = [replace(bat(5), ts=FIRST + hour * HOUR)]
        await s.svc.poll_once()
        assert not s.svc.clock_trusted
    s.passes(300)
    s.watch(monkeypatch)
    await s.summarise()
    assert s.slices == [] and rows(s) == before
    assert s.store.soc_at_or_before("battery", FIRST + 10.25 * HOUR) == 5  # but it is stored
    s.battery._script._items = [replace(bat(65), ts=FIRST + 12.25 * HOUR)]
    await s.svc.poll_once()
    await s.summarise()
    assert s.slices == [(12, 1)]  # not all that came after it
    assert s.hours()[12] == 60 and s.done() == 72


async def test_nothing_is_pruned_before_changed_fields_are_summarised(hourly, monkeypatch):
    s = hourly
    for hour in range(48):
        s.at(hour)
    s.goto(48)
    await s.summarise()
    [monitor] = s.svc.devices.values()
    monkeypatch.setattr(type(monitor.driver), "fields",
                        (*monitor.driver.fields, Field("new", "N", "", "G", ("column", "cycles"))))
    s.restart()
    s.store.prune(FIRST + 30 * DAY_S, keep_days=7)
    assert s.store.next_reading("battery", "battery", 0) == FIRST + 7
    s.passes(300)
    await s.summarise()
    s.store.prune(FIRST + 30 * DAY_S, keep_days=7)
    assert s.store.next_reading("battery", "battery", 0) is None
    assert s.hours("new").keys() == set(range(48))


async def test_summaries_go_on_after_a_clock_that_was_far_ahead(hourly):
    s = hourly
    for hour in range(48):
        s.at(hour)
    s.goto(48)
    await all_done(s)
    for hour in range(100 * 24, 110 * 24, 6):  # the clock is ahead, for long
        s.at(hour, soc=1)
    s.goto(110 * 24)
    await all_done(s)
    s.store.prune(s.clock.wall(), keep_days=5)
    assert s.store.intact_from("battery") > FIRST + 104 * DAY_S
    before = rows(s)
    s.clock.wall_t = FIRST + 50 * HOUR
    s.restart()
    s.passes(300)
    for hour in (50, 51, 52, 53):
        s.at(hour, soc=65)
    s.at(47.5, soc=1)  # its readings are gone: that summary stays
    s.goto(54)
    await all_done(s)
    s.at(51.5, soc=75)  # late
    await all_done(s)
    after = rows(s)
    assert {h: v for h, v in s.hours().items() if 47 <= h < 100} == {
        47: 55, 50: 65, 51: 70, 52: 65, 53: 65}
    assert {key: after[key] for key in before} == before


async def test_a_takeover_that_was_broken_off_goes_on_past_a_stray_reading(hourly, monkeypatch):
    s = hourly
    monkeypatch.setattr(rollup, "OLD_HOURS", 4)
    for hour in range(12):
        s.at(hour, soc=20)
    half_pruned(s, 10.5)
    s.at(6.5, soc=90)
    s.goto(12)
    s.on_wait = s.keeper._wake.set
    await s.summarise()
    s.keeper._wake.clear()
    s.on_wait = lambda: None
    await s.summarise()
    assert s.hours() == dict.fromkeys(range(12), 20)


# --- old readings are removed ------------------------------------------------------------------

def days_left(s):
    """Days after FIRST with readings, as another process sees them."""
    with contextlib.closing(sqlite3.connect(s.path)) as db:
        return sorted({int(ts - FIRST) // DAY_S for ts, in db.execute("SELECT ts FROM battery")})


async def old_readings(s, days=10, keep_days=3):
    """All summarised, and the clock is at the end of them."""
    s.svc.config = replace(s.svc.config, keep_days=keep_days)
    for hour in range(0, days * 24, 6):
        s.at(hour)
    s.goto(days * 24)
    await all_done(s)
    s.waits.clear()


async def test_pruning_goes_on_until_done(hourly):
    s = hourly
    await old_readings(s)
    before, stop, left = rows(s), asyncio.Event(), []

    def on_wait():
        left.append(days_left(s))
        if len(left) == 8:
            stop.set()

    s.on_wait = on_wait
    await s.keeper.run(stop)
    assert left == [list(range(n, 10)) for n in range(8)]
    # that all is done is known after the seventh day
    assert s.waits == [ROUND_S, *[keeper_module.PRUNE_WAIT_S] * 6, ROUND_S]
    assert rows(s) == before  # the summaries stay


async def test_pruning_goes_on_after_a_restart(hourly):
    s = hourly
    await old_readings(s)
    assert [await s.keeper.prune() for _ in range(3)] == [True] * 3
    s.restart()
    assert await s.keeper.prune() is False and days_left(s) == list(range(3, 10))
    s.passes(300)
    assert [await s.keeper.prune() for _ in range(4)] == [True] * 3 + [False]
    assert days_left(s) == [7, 8, 9]


async def test_nothing_is_pruned_before_the_clock_is_trusted(hourly):
    s = hourly
    await old_readings(s, keep_days=30)
    s.clock.wall_t += 400 * DAY_S
    s.restart()
    for minute in range(10):
        if minute == 2:
            s.clock.wall_t -= 400 * DAY_S  # network time
        assert await s.keeper.prune() is False
        s.clock.advance(60)
    assert days_left(s) == list(range(10))


async def test_a_jump_of_the_clock_stops_pruning_at_once(hourly):
    s = hourly
    await old_readings(s)
    assert await s.keeper.prune() is True
    s.clock.wall_t += 400 * DAY_S  # nobody has looked at the clock since
    assert await s.keeper.prune() is False and days_left(s) == list(range(1, 10))


@pytest.mark.parametrize(("keep_days", "first"), [(0, 0), (30, 0), (8, 2)])
async def test_keep_days_sets_what_is_pruned(hourly, keep_days, first):
    s = hourly
    await old_readings(s, keep_days=keep_days)
    while await s.keeper.prune():
        pass
    assert days_left(s) == list(range(first, 10))


async def test_nothing_is_pruned_while_the_database_is_exchanged_or_at_the_end(hourly):
    s = hourly
    await old_readings(s)
    s.keeper._wake.set()  # damage was noticed: the round comes first
    assert await s.keeper.prune() is False
    s.keeper._wake.clear()
    s.svc._rt.stop.set()
    assert await s.keeper.prune() is False
    s.svc._rt.stop.clear()
    assert days_left(s) == list(range(10))
    file, memory = s.store._db, Store(":memory:")
    memory.add_battery("battery", replace(bat(), ts=float(FIRST)))
    s.store._db, s.store.in_memory = memory._db, True
    assert await s.keeper.prune() is False
    assert s.store.next_reading("battery", "battery", 0) == FIRST
    s.store._db, s.store.in_memory = file, False
    memory.close()


async def test_pruning_that_keeps_failing_is_told(hourly, monkeypatch):
    s = hourly
    await old_readings(s)

    def fails(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "prune_one", fails)
        for _ in range(3):
            assert await s.keeper.prune() is False
            s.svc._rt.stop.set()
            assert await s.keeper.prune() is False  # one that is left out is no success
            s.svc._rt.stop.clear()
        await s.svc.deliver()
        [event] = s.rig.raised("internal_error")
        assert event.message == "Internal error in prune: OperationalError; see the service log"
    assert await s.keeper.prune() is True
    await s.svc.deliver()
    assert s.events("internal_error") == ["raised", "cleared"]


async def test_the_wal_is_emptied_in_the_thread_while_pruning(hourly, monkeypatch):
    s = hourly
    await old_readings(s)
    s.store._db.execute("DELETE FROM events")
    s.store._db.commit()
    real, threads = keeper_module.checkpoint, []

    def checkpoint(path):
        real(path)
        threads.append(threading.current_thread() is threading.main_thread())
        with contextlib.closing(sqlite3.connect(f"file:{path}?immutable=1", uri=True)) as db:
            threads.append(db.execute("SELECT MIN(ts) FROM battery").fetchone()[0])

    monkeypatch.setattr(keeper_module, "checkpoint", checkpoint)
    while await s.keeper.prune():
        pass
    # what is left is in the file itself each time, and the WAL is emptied before it grows by
    # the next day; a small rest is left to SQLite
    assert threads == [False, FIRST + 7.0, *(
        x for day in range(1, 7) for x in (False, FIRST + day * DAY_S + 7.0) * 2)]


async def test_the_wal_is_emptied_before_each_device_is_pruned(hourly, monkeypatch):
    s, did = hourly, []
    s.svc.config = replace(s.svc.config, keep_days=2)
    for day in range(5):
        for device in ("a", "b", "c"):
            s.store.add_battery(device, replace(bat(), ts=float(FIRST + day * DAY_S)))
    s.goto(6 * 24)
    s.store._db.execute("DELETE FROM events")
    s.store._db.commit()
    real = Store.prune_one
    monkeypatch.setattr(keeper_module, "checkpoint", lambda path: did.append("checkpoint"))

    def prune_one(store, table, device, *args, **kwargs):
        did.append(device)
        return real(store, table, device, *args, **kwargs)

    monkeypatch.setattr(Store, "prune_one", prune_one)
    assert await s.keeper.prune() is True
    assert did == ["checkpoint", "a", "checkpoint", "b", "checkpoint", "c", "checkpoint"]
    while await s.keeper.prune():
        pass
    did.clear()
    assert await s.keeper.prune() is False and did == []  # no needless writes


async def test_a_day_of_pruning_ends_where_the_last_days_begin(hourly):
    """The oldest reading is not from midnight, so a day from there on reaches into them."""
    s = hourly
    s.svc.config = replace(s.svc.config, keep_days=3)
    for hour in range(6, 4 * 24, 6):
        s.at(hour)
    s.goto(4 * 24)
    await all_done(s)
    s.passes(400 * DAY_S)
    while await s.keeper.prune():
        pass
    with contextlib.closing(sqlite3.connect(s.path)) as db:
        first, count = db.execute("SELECT MIN(ts), COUNT(*) FROM battery").fetchone()
    assert (first - 7 - FIRST) / HOUR == 24 and count == 3 * 4


async def test_a_clock_far_ahead_does_not_cost_all_readings(hourly):
    s = hourly
    await old_readings(s)
    s.clock.wall_t += 400 * DAY_S
    assert await s.keeper.prune() is False
    s.passes(1)
    s.passes(300)
    while await s.keeper.prune():
        pass
    assert days_left(s) == [7, 8, 9]  # as many as keep_days
    [alert] = s.svc.alerts.active()
    assert alert["key"] == "clock_jumped" and alert["tier"] == "warning"
    assert "jumped ahead by 400.0 days" in alert["message"]
    [event] = [e for e in s.store.events(0) if e["key"] == "clock_jumped"]
    assert event["kind"] == "raised"
    s.passes(DAY_S)
    await s.round()
    assert s.svc.alerts.active() == []