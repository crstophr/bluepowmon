"""The service without its database, and how it takes the file back."""
import asyncio
import json
import os
import shutil
import sqlite3
from dataclasses import replace

import pytest
from test_service import WALL0, Clock, Rig, bat, chg, config

from bluepowmon import keeper as keeper_module
from bluepowmon.alerts import AlertEvent, Tier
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
        self.keeper = Keeper(self.svc, self.store, cfg)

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
    s = system(b, state={"cold_seen": "-2"})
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
