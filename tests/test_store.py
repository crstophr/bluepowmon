import dataclasses
import json
import sqlite3

import pytest

from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.store import Store, open_store

DAY = 86400
HOUR = 3600


def bat(ts, soc=50, temp=20.0, full_ah=100.0):
    return BatteryReading(
        ts=ts, soc=soc, voltage=13.2, current=-1.5,
        cell_voltages=(3.3, 3.31, 3.29, 3.3), cell_temp_c=temp,
        mos_temp_c=25.0, pcb_temp_c=None, remaining_ah=50.0, full_ah=full_ah,
        design_ah=100.0, cycles=7, charge_mos_on=True, discharge_mos_on=False,
        protections=("a", "b"), faults=(), warnings=("w",),
    )


def chg(ts, v=13.5, a=10.0):
    return ChargerReading(
        ts=ts, battery_voltage=v, charge_current=a, controller_temp_c=30,
        battery_temp_c=20, alternator_voltage=14.0, alternator_current=5.0,
        pv_voltage=0.0, pv_current=0.0, charging_state=3, fault_bits=0,
        model="X",
    )


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def test_battery_round_trip(store):
    r = bat(1000.0)
    store.add_battery(r)
    assert store.latest_battery() == r


def test_charger_round_trip(store):
    r = chg(1000.0)
    store.add_charger(r)
    assert store.latest_charger() == r


def test_latest_empty(store):
    assert store.latest_battery() is None
    assert store.latest_charger() is None


def test_state_get_set_overwrite(store):
    assert store.get_state("k") is None
    store.set_state("k", json.dumps({"a": 1}))
    assert store.get_state("k") == '{"a": 1}'
    store.set_state("k", "two")
    assert store.get_state("k") == "two"


def test_soc_at_or_before(store):
    assert store.soc_at_or_before(1000.0) is None
    store.add_battery(bat(100.0, soc=80))
    store.add_battery(bat(200.0, soc=70))
    store.add_battery(bat(300.0, soc=60))
    assert store.soc_at_or_before(50.0) is None
    assert store.soc_at_or_before(200.0) == 70
    assert store.soc_at_or_before(250.0) == 70
    assert store.soc_at_or_before(999.0) == 60


def test_soc_at_or_before_respects_max_gap(store):
    ts = 10 * DAY
    store.add_battery(bat(ts - 30 * HOUR, soc=61))
    assert store.soc_at_or_before(ts - DAY, max_gap_s=7200) is None
    assert store.soc_at_or_before(ts - DAY, max_gap_s=None) == 61
    assert store.soc_at_or_before(ts - DAY) == 61
    # a row exactly max_gap_s older than ts is still returned
    store.add_battery(bat(ts - DAY - 7200, soc=62))
    assert store.soc_at_or_before(ts - DAY, max_gap_s=7200) == 62


def test_cell_temp_at_or_before(store):
    assert store.cell_temp_at_or_before(1000.0) is None
    store.add_battery(bat(100.0, temp=5.5))
    store.add_battery(bat(200.0, temp=None))
    assert store.cell_temp_at_or_before(150.0) == 5.5
    assert store.cell_temp_at_or_before(250.0) is None


def test_max_full_ah(store):
    assert store.max_full_ah() is None
    store.add_battery(bat(100.0, full_ah=95.0))
    store.add_battery(bat(200.0, full_ah=101.5))
    store.add_battery(bat(300.0, full_ah=99.0))
    assert store.max_full_ah() == 101.5


def test_outbox(store):
    assert store.outbox_pending() == []
    a = store.outbox_add("one")
    b = store.outbox_add("two")
    c = store.outbox_add("three")
    assert store.outbox_pending() == [(a, "one"), (b, "two"), (c, "three")]
    assert store.outbox_pending(limit=2) == [(a, "one"), (b, "two")]
    store.outbox_done(a)
    assert store.outbox_pending() == [(b, "two"), (c, "three")]


def test_prune_rolls_up_and_keeps_recent(store):
    now = 200 * DAY
    old_hour = 10 * DAY  # aligned to an hour boundary
    for i in range(4):
        store.add_battery(bat(old_hour + i * 600, soc=50 + i, full_ah=110.0 if i == 0 else 100.0))
        store.add_charger(chg(old_hour + i * 600, v=13.0 + i))
    store.add_battery(bat(old_hour + HOUR + 5, soc=10))  # second hour bucket
    recent = bat(now - DAY, soc=77)
    store.add_battery(recent)
    store.add_charger(chg(now - DAY))

    store.prune(now)

    assert store.latest_battery() == recent
    assert store.soc_at_or_before(now - 10 * DAY) is None
    assert store.max_full_ah() == 110.0  # survives pruning
    rows = store._db.execute(
        "SELECT hour, soc_avg, soc_min, soc_max FROM battery_hourly ORDER BY hour"
    ).fetchall()
    assert rows == [(old_hour, 51.5, 50, 53), (old_hour + HOUR, 10.0, 10, 10)]
    crows = store._db.execute("SELECT hour, voltage_avg FROM charger_hourly").fetchall()
    assert crows == [(old_hour, 14.5)]
    assert store._db.execute("SELECT COUNT(*) FROM battery").fetchone()[0] == 1
    assert store._db.execute("SELECT COUNT(*) FROM charger").fetchone()[0] == 1


def test_prune_twice_no_duplicates_and_merges(store):
    now = 200 * DAY
    h = 10 * DAY
    store.add_battery(bat(h + 10, soc=40))
    store.prune(now)
    store.prune(now)
    assert store._db.execute("SELECT COUNT(*) FROM battery_hourly").fetchone()[0] == 1
    # late straggler in the same hour merges into the existing summary
    store.add_battery(bat(h + 20, soc=60))
    store.prune(now)
    row = store._db.execute(
        "SELECT soc_avg, soc_min, soc_max, n FROM battery_hourly"
    ).fetchall()
    assert row == [(50.0, 40, 60, 2)]


def test_reopen_file_db_keeps_state(tmp_path):
    p = str(tmp_path / "t.db")
    s = Store(p)
    s.set_state("k", "v")
    s.add_battery(bat(1.0, soc=42))
    oid = s.outbox_add("e")
    s.close()
    s = Store(p)
    try:
        assert s.get_state("k") == "v"
        assert s.soc_at_or_before(5.0) == 42
        assert s.outbox_pending() == [(oid, "e")]
        assert s._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        s.close()


# --- I4: corrupt database ------------------------------------------------------

GARBAGE = b"this is not an sqlite database\n" * 200


def test_open_store_resets_garbage_file(tmp_path):
    db = tmp_path / "bluepowmon.db"
    db.write_bytes(GARBAGE)
    s, moved = open_store(str(db), now=1_800_000_123.9)
    try:
        assert moved == str(db) + ".corrupt-1800000123"
        assert (tmp_path / "bluepowmon.db.corrupt-1800000123").read_bytes() == GARBAGE
        assert s.get_state("alerts") is None
        s.set_state("k", "v")
        assert s.get_state("k") == "v"
    finally:
        s.close()


def test_open_store_resets_wrong_schema(tmp_path):
    import sqlite3

    db = tmp_path / "bluepowmon.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE state (k TEXT)")  # no value column
    con.commit()
    con.close()
    s, moved = open_store(str(db), now=1_800_000_000.0)
    try:
        assert moved is not None
        s.set_state("k", "v")
        assert s.get_state("k") == "v"
    finally:
        s.close()


def test_open_store_keeps_good_database(tmp_path):
    db = str(tmp_path / "bluepowmon.db")
    s = Store(db)
    s.set_state("controller", "{}")
    s.close()
    s, moved = open_store(db, now=1_800_000_000.0)
    try:
        assert moved is None
        assert s.get_state("controller") == "{}"
    finally:
        s.close()
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_outbox_count():
    s = Store(":memory:")
    assert s.outbox_count() == 0
    a = s.outbox_add("{}")
    s.outbox_add("{}")
    assert s.outbox_count() == 2
    s.outbox_done(a)
    assert s.outbox_count() == 1
    s.close()


def test_open_store_locked_database_is_not_moved(tmp_path):
    import sqlite3

    db = tmp_path / "bluepowmon.db"
    sqlite3.connect(db).close()  # not yet WAL: opening it as a Store needs a lock
    holder = sqlite3.connect(db, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError):
            open_store(str(db), now=1_800_000_000.0)
    finally:
        holder.close()
    assert db.exists()
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_open_store_garbage_file_is_moved(tmp_path):
    db = tmp_path / "bluepowmon.db"
    db.write_bytes(GARBAGE)
    s, moved = open_store(str(db), now=1_800_000_000.0)
    s.close()
    assert moved is not None and (tmp_path / "bluepowmon.db.corrupt-1800000000").exists()


def test_synchronous_is_normal_for_file_database(tmp_path):
    s = Store(str(tmp_path / "bluepowmon.db"))
    try:
        assert s._db.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert s._db.execute("PRAGMA busy_timeout").fetchone()[0] == 2000
    finally:
        s.close()


def test_charger_round_trip_with_unknown_temperatures():
    from dataclasses import replace
    s = Store(":memory:")
    r = replace(chg(1.0), controller_temp_c=None, battery_temp_c=None)
    s.add_charger(r)
    assert s.latest_charger() == r
    s.close()


def test_old_database_with_not_null_charger_temps_is_migrated(tmp_path):
    import sqlite3
    from dataclasses import replace
    db = str(tmp_path / "bluepowmon.db")
    con = sqlite3.connect(db)
    con.executescript("""
    CREATE TABLE charger (
        ts REAL PRIMARY KEY, battery_voltage REAL NOT NULL,
        charge_current REAL NOT NULL, controller_temp_c INTEGER NOT NULL,
        battery_temp_c INTEGER NOT NULL, alternator_voltage REAL NOT NULL,
        alternator_current REAL NOT NULL, pv_voltage REAL NOT NULL,
        pv_current REAL NOT NULL, charging_state INTEGER NOT NULL,
        fault_bits INTEGER NOT NULL, model TEXT NOT NULL
    );
    INSERT INTO charger VALUES (5.0, 13.5, 10.0, 30, 20, 14.0, 5.0, 0.0, 0.0, 1, 0, 'M');
    """)
    con.commit()
    con.close()
    s, moved = open_store(db, now=1_800_000_000.0)
    try:
        assert moved is None
        old = s.latest_charger()
        assert old is not None and old.ts == 5.0 and old.controller_temp_c == 30
        info = {c[1]: c[3] for c in s._db.execute("PRAGMA table_info(charger)")}
        assert info["controller_temp_c"] == 0 and info["battery_temp_c"] == 0
        assert s._db.execute(
            "SELECT name FROM sqlite_master WHERE name = 'charger_old'").fetchone() is None
        new = replace(chg(6.0), controller_temp_c=None, battery_temp_c=None)
        s.add_charger(new)
        assert s.latest_charger() == new
    finally:
        s.close()
    s, _ = open_store(db, now=1_800_000_000.0)  # migrating twice is harmless
    try:
        assert s.latest_charger() == new
    finally:
        s.close()


def test_outbox_add_returns_the_row_id():
    s = Store(":memory:")
    assert s.outbox_add("{}") == 1
    s.close()


def test_failed_charger_migration_changes_nothing(tmp_path, monkeypatch):
    import sqlite3

    import bluepowmon.store as store_mod
    db = tmp_path / "bluepowmon.db"
    con = sqlite3.connect(db)
    con.executescript("""
    CREATE TABLE charger (
        ts REAL PRIMARY KEY, battery_voltage REAL NOT NULL,
        charge_current REAL NOT NULL, controller_temp_c INTEGER NOT NULL,
        battery_temp_c INTEGER NOT NULL, alternator_voltage REAL NOT NULL,
        alternator_current REAL NOT NULL, pv_voltage REAL NOT NULL,
        pv_current REAL NOT NULL, charging_state INTEGER NOT NULL,
        fault_bits INTEGER NOT NULL, model TEXT NOT NULL
    );
    INSERT INTO charger VALUES (5.0, 13.5, 10.0, 30, 20, 14.0, 5.0, 0.0, 0.0, 1, 0, 'M');
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(store_mod, "_CHARGER_TABLE", "CREATE TABLE charger (this is not sql);")
    with pytest.raises(sqlite3.Error):
        open_store(str(db), now=1_800_000_000.0)
    assert db.exists() and not list(tmp_path.glob("*.corrupt-*"))
    con = sqlite3.connect(db)
    try:
        assert con.execute("SELECT ts, controller_temp_c FROM charger").fetchall() == [(5.0, 30)]
        assert con.execute(
            "SELECT name FROM sqlite_master WHERE name = 'charger_old'").fetchone() is None
    finally:
        con.close()


def test_prune_cutoff_boundary_row_at_cutoff_is_kept(store):
    now = 200 * DAY
    cutoff = now - 90 * DAY
    store.add_battery(bat(cutoff - 1, soc=10))
    store.add_battery(bat(cutoff, soc=20))
    store.prune(now)
    # strictly older rows are rolled up; a row exactly at the cutoff stays
    assert store.soc_at_or_before(cutoff - 1) is None
    assert store.soc_at_or_before(cutoff) == 20
    n = store._db.execute("SELECT SUM(n) FROM battery_hourly").fetchone()[0]
    assert n == 1


def test_prune_keep_days_sets_the_cutoff(store):
    now = 200 * DAY
    store.add_battery(bat(now - 8 * DAY, soc=30))
    store.add_battery(bat(now - 2 * DAY, soc=40))
    store.prune(now, keep_days=7)
    assert store.soc_at_or_before(now - 5 * DAY) is None
    assert store.latest_battery().soc == 40
    store.prune(now, keep_days=1)
    assert store.latest_battery() is None


def test_prune_keep_days_zero_keeps_every_reading(store):
    now = 5000 * DAY
    store.add_battery(bat(10 * DAY, soc=30))
    store.add_charger(chg(10 * DAY))
    store.prune(now, keep_days=0)
    assert store.latest_battery().soc == 30
    assert store._db.execute("SELECT COUNT(*) FROM charger").fetchone()[0] == 1
    assert store._db.execute("SELECT COUNT(*) FROM battery_hourly").fetchone()[0] == 0


def test_max_full_ah_does_not_scan_the_readings(store):
    # read at every start: with years of readings a full scan could outlast
    # TimeoutStartSec in deploy/bluepowmon.service
    seen = []
    store._db.set_trace_callback(seen.append)
    store.max_full_ah()
    store._db.set_trace_callback(None)
    [sql] = seen
    plan = [row[3] for row in store._db.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any("battery_full_ah" in p for p in plan)


def test_duplicate_timestamp_replaces_earlier_reading(store):
    store.add_battery(bat(1000.0, soc=10))
    store.add_battery(bat(1000.0, soc=90))
    store.add_charger(chg(1000.0, v=12.0))
    store.add_charger(chg(1000.0, v=14.0))
    assert store.latest_battery().soc == 90
    assert store.soc_at_or_before(1000.0) == 90
    assert store.latest_charger().battery_voltage == 14.0
    assert store._db.execute("SELECT COUNT(*) FROM battery").fetchone()[0] == 1
    assert store._db.execute("SELECT COUNT(*) FROM charger").fetchone()[0] == 1


def test_battery_details_round_trip():
    s = Store(":memory:")
    r = bat(1000.0)
    s.add_battery(dataclasses.replace(r, details={"warning": {"battery_mode": 2}}))
    assert s.latest_battery().details == {"warning": {"battery_mode": 2}}


_OLD_BATTERY_DDL = """
CREATE TABLE battery (
    ts REAL PRIMARY KEY, soc INTEGER NOT NULL, voltage REAL NOT NULL,
    current REAL NOT NULL, cell_voltages TEXT NOT NULL, cell_temp_c REAL,
    mos_temp_c REAL, pcb_temp_c REAL, remaining_ah REAL NOT NULL,
    full_ah REAL NOT NULL, design_ah REAL NOT NULL, cycles INTEGER NOT NULL,
    charge_mos_on INTEGER NOT NULL, discharge_mos_on INTEGER NOT NULL,
    protections TEXT NOT NULL, faults TEXT NOT NULL, warnings TEXT NOT NULL
);
"""


def test_old_battery_table_gains_details_column(tmp_path):
    p = str(tmp_path / "old.db")
    db = sqlite3.connect(p)
    db.executescript(_OLD_BATTERY_DDL)
    db.execute(
        "INSERT INTO battery VALUES (500.0,50,13.2,-1.5,'[3.3]',20.0,25.0,NULL,"
        "50.0,100.0,100.0,7,1,0,'[]','[]','[]')"
    )
    db.commit()
    db.close()
    s = Store(p)
    got = s.latest_battery()
    assert got is not None and got.ts == 500.0 and got.details == {}
    new = dataclasses.replace(bat(501.0), details={"warning": {"battery_mode": 2}})
    s.add_battery(new)
    assert s.latest_battery() == new
    s.close()
    s = Store(p)  # migrating twice is harmless
    try:
        assert s.latest_battery() == new
    finally:
        s.close()


def test_charger_registers_round_trip(store):
    r = dataclasses.replace(chg(1.0), registers=tuple(range(37)))
    store.add_charger(r)
    assert store.latest_charger() == r


def test_temps_rebuild_on_a_table_without_registers(tmp_path):
    p = str(tmp_path / "old.db")
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE charger (
        ts REAL PRIMARY KEY, battery_voltage REAL NOT NULL,
        charge_current REAL NOT NULL, controller_temp_c INTEGER NOT NULL,
        battery_temp_c INTEGER NOT NULL, alternator_voltage REAL NOT NULL,
        alternator_current REAL NOT NULL, pv_voltage REAL NOT NULL,
        pv_current REAL NOT NULL, charging_state INTEGER NOT NULL,
        fault_bits INTEGER NOT NULL, model TEXT NOT NULL
    );
    INSERT INTO charger VALUES (5.0, 13.5, 10.0, 30, 20, 14.0, 5.0, 0.0, 0.0, 1, 0, 'M');
    """)
    con.commit()
    con.close()
    s = Store(p)
    try:
        got = s.latest_charger()
        assert got is not None and got.ts == 5.0 and got.registers == ()
        info = {c[1]: c[3] for c in s._db.execute("PRAGMA table_info(charger)")}
        assert info["controller_temp_c"] == 0 and info["battery_temp_c"] == 0
        assert "registers" in info
        new = dataclasses.replace(
            chg(6.0), controller_temp_c=None, battery_temp_c=None, registers=(1, 2, 3)
        )
        s.add_charger(new)
        assert s.latest_charger() == new
    finally:
        s.close()
    s = Store(p)  # migrating twice is harmless
    try:
        assert s.latest_charger() == new
    finally:
        s.close()


# --- settings snapshots ----------------------------------------------------------

def test_settings_round_trip(store):
    assert store.latest_settings("battery") == {}
    store.add_settings(10.0, "battery", {1: "0a0b", 70: "ff"})
    store.add_settings(10.0, "charger", {0x000C: "0001"})
    assert store.latest_settings("battery") == {1: "0a0b", 70: "ff"}
    assert store.latest_settings("charger") == {0x000C: "0001"}


def test_latest_settings_is_newest_per_address(store):
    store.add_settings(10.0, "battery", {1: "01", 30: "1e"})
    store.add_settings(20.0, "battery", {1: "02"})  # DP 30 silent this time
    store.add_settings(15.0, "battery", {70: "46"})
    assert store.latest_settings("battery") == {1: "02", 30: "1e", 70: "46"}
    rows = store._db.execute("SELECT COUNT(*) FROM device_settings").fetchone()[0]
    assert rows == 4  # history is kept


def test_settings_are_not_pruned(store):
    store.add_settings(10.0, "battery", {1: "01"})
    store.prune(now=10.0 + 400 * DAY)
    assert store.latest_settings("battery") == {1: "01"}


def test_old_database_gets_settings_table(tmp_path):
    p = str(tmp_path / "old.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.commit()
    con.close()
    s = Store(p)
    try:
        cols = [c[1] for c in s._db.execute("PRAGMA table_info(device_settings)")]
        assert cols == ["ts", "device", "address", "raw"]
        s.add_settings(1.0, "charger", {0xE001: "00"})
        assert s.latest_settings("charger") == {0xE001: "00"}
    finally:
        s.close()


def test_charger_details_round_trip_and_added_to_an_old_table(tmp_path):
    path = str(tmp_path / "x.db")
    s = Store(path)
    s.add_charger(chg(1.0))
    s._db.execute("ALTER TABLE charger DROP COLUMN details")
    s._db.commit()
    s.close()
    s = Store(path)
    assert s.latest_charger() == chg(1.0)  # the old row reads back as before
    new = dataclasses.replace(chg(2.0), details={"yield_today_wh": 480})
    s.add_charger(new)
    assert s.latest_charger() == new
    s.close()


# --- events and changes ------------------------------------------------------------

def test_events_round_trip_newest_first_since_and_limit(store):
    assert store.events(0.0) == []
    store.add_event(10.0, "soc_low", "warning", "raise", "low")
    store.add_event(30.0, "note", "info", "note", "hello")
    store.add_event(20.0, "soc_low", "warning", "clear", "ok again")
    assert store.events(20.0) == [
        {"ts": 30.0, "key": "note", "tier": "info", "kind": "note", "message": "hello"},
        {"ts": 20.0, "key": "soc_low", "tier": "warning", "kind": "clear", "message": "ok again"},
    ]
    assert [e["ts"] for e in store.events(0.0, limit=1)] == [30.0]


def test_changes_round_trip_newest_first_and_limit(store):
    assert store.changes() == []
    store.add_change(10.0, "service", "keep_days", "90", "30", "confirmed", "")
    store.add_change(20.0, "charger", "boost_v", "14.0", "14.2", "not_changed", "read back 14.0")
    assert store.changes(limit=1) == [{
        "ts": 20.0, "target": "charger", "key": "boost_v", "old": "14.0", "new": "14.2",
        "result": "not_changed", "detail": "read back 14.0",
    }]
    assert [c["ts"] for c in store.changes()] == [20.0, 10.0]


def test_prune_drops_old_events_and_keeps_changes(store):
    now = 200 * DAY
    cutoff = now - 90 * DAY
    store.add_event(cutoff - 1, "a", "info", "note", "old")
    store.add_event(cutoff, "b", "info", "note", "kept")
    store.add_change(1.0, "service", "k", "1", "2", "confirmed", "")
    store.prune(now)
    assert [e["message"] for e in store.events(0.0)] == ["kept"]
    assert len(store.changes()) == 1


def test_prune_keep_days_zero_keeps_events(store):
    store.add_event(1.0, "a", "info", "note", "old")
    store.prune(5000 * DAY, keep_days=0)
    assert len(store.events(0.0)) == 1


def test_settings_time_is_the_newest_snapshot(store):
    assert store.settings_time("battery") is None
    store.add_settings(20.0, "battery", {1: "01"})
    store.add_settings(10.0, "battery", {2: "02"})
    store.add_settings(30.0, "charger", {1: "01"})
    assert store.settings_time("battery") == 20.0


def test_old_database_gains_events_and_changes(tmp_path):
    p = str(tmp_path / "old.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.commit()
    con.close()
    s, moved = open_store(p, now=1.0)
    try:
        assert moved is None
        s.add_event(1.0, "k", "info", "note", "m")
        s.add_change(1.0, "t", "k", "a", "b", "confirmed", "")
        assert len(s.events(0.0)) == 1 and len(s.changes()) == 1
    finally:
        s.close()
    s = Store(p)  # opening again keeps them
    try:
        assert len(s.events(0.0)) == 1 and len(s.changes()) == 1
    finally:
        s.close()


def test_a_change_is_started_then_finished(tmp_path):
    s = Store(str(tmp_path / "c.db"))
    try:
        first = s.add_change(10.0, "charger", "boost_v", "", "14.2", "started", "")
        second = s.add_change(20.0, "service", "keep_days", "90", "30", "started", "")
        assert isinstance(first, int) and first != second
        s.finish_change(first, "14.0", "confirmed", "read back 14.2")
        assert s.changes() == [
            {"ts": 20.0, "target": "service", "key": "keep_days", "old": "90", "new": "30",
             "result": "started", "detail": ""},
            {"ts": 10.0, "target": "charger", "key": "boost_v", "old": "14.0", "new": "14.2",
             "result": "confirmed", "detail": "read back 14.2"},
        ]
    finally:
        s.close()


def test_finish_change_of_an_unknown_id_raises(store):
    with pytest.raises(ValueError):
        store.finish_change(99, "a", "confirmed", "")


def test_add_change_works_in_memory(store):
    change_id = store.add_change(1.0, "service", "k", "1", "2", "started", "")
    store.finish_change(change_id, "1", "confirmed", "")
    assert store.changes()[0]["result"] == "confirmed"


def test_add_change_alone_is_committed_with_full_sync(tmp_path):
    s = Store(str(tmp_path / "c.db"))
    seen = []
    try:
        s._db.set_trace_callback(seen.append)
        change_id = s.add_change(1.0, "charger", "k", "1", "2", "started", "")
        s._db.set_trace_callback(None)
        words = [q.split()[0] if "synchronous" not in q else q for q in seen]
        assert words == [
            "PRAGMA synchronous=FULL", "BEGIN", "INSERT", "COMMIT", "PRAGMA synchronous=NORMAL",
        ]
        assert s._db.execute("PRAGMA synchronous").fetchone()[0] == 1
        s.finish_change(change_id, "1", "confirmed", "")
        assert s._db.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        s.close()


def test_add_change_restores_normal_sync_when_the_insert_fails(tmp_path):
    s = Store(str(tmp_path / "c.db"))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            s.add_change(1.0, None, "k", "1", "2", "started", "")
        assert s._db.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert not s._db.in_transaction
        assert s.changes() == []
    finally:
        s.close()
