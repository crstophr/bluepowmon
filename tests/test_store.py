import dataclasses
import json
import os
import sqlite3

import pytest

from bluepowmon import store as store_module
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.store import DatabaseDamaged, Store, open_store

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
    store.add_battery("battery", r)
    assert store.latest_battery("battery") == r


def test_charger_round_trip(store):
    r = chg(1000.0)
    store.add_charger("charger", r)
    assert store.latest_charger("charger") == r


def test_latest_empty(store):
    assert store.latest_battery("battery") is None
    assert store.latest_charger("charger") is None


def test_state_get_set_overwrite(store):
    assert store.get_state("k") is None
    store.set_state("k", json.dumps({"a": 1}))
    assert store.get_state("k") == '{"a": 1}'
    store.set_state("k", "two")
    assert store.get_state("k") == "two"


def test_soc_at_or_before(store):
    assert store.soc_at_or_before("battery", 1000.0) is None
    store.add_battery("battery", bat(100.0, soc=80))
    store.add_battery("battery", bat(200.0, soc=70))
    store.add_battery("battery", bat(300.0, soc=60))
    assert store.soc_at_or_before("battery", 50.0) is None
    assert store.soc_at_or_before("battery", 200.0) == 70
    assert store.soc_at_or_before("battery", 250.0) == 70
    assert store.soc_at_or_before("battery", 999.0) == 60


def test_soc_at_or_before_respects_max_gap(store):
    ts = 10 * DAY
    store.add_battery("battery", bat(ts - 30 * HOUR, soc=61))
    assert store.soc_at_or_before("battery", ts - DAY, max_gap_s=7200) is None
    assert store.soc_at_or_before("battery", ts - DAY, max_gap_s=None) == 61
    assert store.soc_at_or_before("battery", ts - DAY) == 61
    # a row exactly max_gap_s older than ts is still returned
    store.add_battery("battery", bat(ts - DAY - 7200, soc=62))
    assert store.soc_at_or_before("battery", ts - DAY, max_gap_s=7200) == 62


def test_cell_temp_at_or_before(store):
    assert store.cell_temp_at_or_before("battery", 1000.0) is None
    store.add_battery("battery", bat(100.0, temp=5.5))
    store.add_battery("battery", bat(200.0, temp=None))
    assert store.cell_temp_at_or_before("battery", 150.0) == 5.5
    assert store.cell_temp_at_or_before("battery", 250.0) is None


def test_max_full_ah(store):
    assert store.max_full_ah("battery") is None
    store.add_battery("battery", bat(100.0, full_ah=95.0))
    store.add_battery("battery", bat(200.0, full_ah=101.5))
    store.add_battery("battery", bat(300.0, full_ah=99.0))
    assert store.max_full_ah("battery") == 101.5


def test_outbox(store):
    assert store.outbox_pending() == []
    a = store.outbox_add("one")
    b = store.outbox_add("two")
    c = store.outbox_add("three")
    assert store.outbox_pending() == [(a, "one"), (b, "two"), (c, "three")]
    assert store.outbox_pending()[:2] == [(a, "one"), (b, "two")]
    store.outbox_done(a)
    assert store.outbox_pending() == [(b, "two"), (c, "three")]


def test_outbox_replace_and_done_many(store):
    a, b, c = (store.outbox_add(t) for t in ("one", "two", "three"))
    d = store.outbox_replace("four", [a, c])
    assert store.outbox_pending() == [(b, "two"), (d, "four")]
    e = store.outbox_replace("five", [])
    store.outbox_done_many([b, e])
    assert store.outbox_pending() == [(d, "four")]
    assert not store._db.in_transaction


def test_a_failed_outbox_replace_keeps_the_old_rows(store):
    a = store.outbox_add("one")
    with pytest.raises(sqlite3.IntegrityError):
        store.outbox_replace(None, [a])  # the column is NOT NULL
    store.outbox_add("two")  # its commit must not bring the deletion along
    assert [text for _, text in store.outbox_pending()] == ["one", "two"]


def test_prune_rolls_up_and_keeps_recent(store):
    now = 200 * DAY
    old_hour = 10 * DAY  # aligned to an hour boundary
    for i in range(4):
        store.add_battery("battery", bat(old_hour + i * 600, soc=50 + i,
                                         full_ah=110.0 if i == 0 else 100.0))
        store.add_charger("charger", chg(old_hour + i * 600, v=13.0 + i))
    store.add_battery("battery", bat(old_hour + HOUR + 5, soc=10))  # second hour bucket
    recent = bat(now - DAY, soc=77)
    store.add_battery("battery", recent)
    store.add_charger("charger", chg(now - DAY))

    store.prune(now)

    assert store.latest_battery("battery") == recent
    assert store.soc_at_or_before("battery", now - 10 * DAY) is None
    assert store.max_full_ah("battery") == 110.0  # survives pruning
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
    store.add_battery("battery", bat(h + 10, soc=40))
    store.prune(now)
    store.prune(now)
    assert store._db.execute("SELECT COUNT(*) FROM battery_hourly").fetchone()[0] == 1
    # late straggler in the same hour merges into the existing summary
    store.add_battery("battery", bat(h + 20, soc=60))
    store.prune(now)
    row = store._db.execute(
        "SELECT soc_avg, soc_min, soc_max, n FROM battery_hourly"
    ).fetchall()
    assert row == [(50.0, 40, 60, 2)]


def test_reopen_file_db_keeps_state(tmp_path):
    p = str(tmp_path / "t.db")
    s = Store(p)
    s.set_state("k", "v")
    s.add_battery("battery", bat(1.0, soc=42))
    oid = s.outbox_add("e")
    s.close()
    s = Store(p)
    try:
        assert s.get_state("k") == "v"
        assert s.soc_at_or_before("battery", 5.0) == 42
        assert s.outbox_pending() == [(oid, "e")]
        assert s._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        s.close()


# --- I4: corrupt database ------------------------------------------------------

GARBAGE = b"this is not an sqlite database\n" * 200


def test_open_store_leaves_a_garbage_file_where_it_is(tmp_path):
    db = tmp_path / "bluepowmon.db"
    db.write_bytes(GARBAGE)
    for _ in range(2):  # also the second time
        with pytest.raises(DatabaseDamaged, match="not a database"):
            open_store(str(db))
    assert [p.name for p in tmp_path.iterdir()] == [db.name] and db.read_bytes() == GARBAGE


def test_open_store_refuses_a_wrong_schema(tmp_path):
    db = tmp_path / "bluepowmon.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE state (k TEXT)")  # no value column
    con.commit()
    con.close()
    with pytest.raises(DatabaseDamaged, match="value"):
        open_store(str(db))
    db.rename(tmp_path / "it was closed")


def overwrite(path, text):
    """The page that holds this text, as a worn card does."""
    data = path.read_bytes()
    at = data.index(text) // 4096 * 4096
    with open(path, "r+b") as f:
        f.seek(at)
        f.write(b"\xa5" * 4096)


@pytest.mark.parametrize("kind", ["battery", "charger"])
def test_damage_in_the_page_of_the_newest_reading_is_found(tmp_path, kind):
    db = tmp_path / "bluepowmon.db"
    s = Store(str(db))
    for n in range(100):
        mark = {"mark": "NEWEST" if n == 99 else "x" * 200}
        if kind == "battery":
            s.add_battery("house", dataclasses.replace(bat(n + 1.0), details=mark))
        else:
            s.add_charger("roof", dataclasses.replace(chg(n + 1.0), details=mark))
    s.close()
    open_store(str(db)).close()
    overwrite(db, b"NEWEST")
    with pytest.raises(DatabaseDamaged):
        open_store(str(db))


def test_a_reading_that_makes_no_sense_is_no_damage(tmp_path):
    db = str(tmp_path / "bluepowmon.db")
    s = Store(db)
    s.add_battery("house", bat(1.0))
    s._db.execute("UPDATE battery SET details = '{'")
    s._db.commit()
    s.close()
    open_store(db).close()


def test_a_new_database_has_its_state_from_the_first_moment(tmp_path, monkeypatch):
    db, seen, replace = str(tmp_path / "bluepowmon.db"), [], os.replace

    def looked(source, target):
        con = sqlite3.connect(source)
        seen.append(con.execute("SELECT * FROM state").fetchall())
        con.close()
        replace(source, target)

    monkeypatch.setattr(os, "replace", looked)
    s = open_store(db, new={"cold_seen": "unknown"})
    assert s.get_state("cold_seen") == "unknown" and seen == [[
        ("backup", '{"own": []}'), ("cold_seen", "unknown")]]
    s.set_state("cold_seen", "none")
    s.close()
    s = open_store(db, new={"cold_seen": "unknown"})
    assert s.get_state("cold_seen") == "none"  # only a new one gets it
    s.close()


def test_a_new_database_that_cannot_be_filled_does_not_appear(tmp_path, monkeypatch):
    def full(self, *args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Store, "put", full)
    with pytest.raises(sqlite3.OperationalError):
        open_store(str(tmp_path / "bluepowmon.db"), new={"cold_seen": "unknown"})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", ["corrupt", "before-restore"])
def test_a_database_put_aside_without_another_in_its_place_is_no_new_start(tmp_path, name):
    aside = tmp_path / f"bluepowmon.db.{name}-1800000000"
    aside.write_bytes(GARBAGE)
    with pytest.raises(DatabaseDamaged, match="nothing has taken its place"):
        open_store(str(tmp_path / "bluepowmon.db"))
    assert list(tmp_path.iterdir()) == [aside]


def test_a_missing_file_beside_backups_is_no_new_start(tmp_path):
    db = str(tmp_path / "bluepowmon.db")
    with pytest.raises(DatabaseDamaged, match="it is missing"):
        open_store(db, backups=lambda: True)
    assert list(tmp_path.iterdir()) == []

    def unreadable():
        raise OSError(5, "Input/output error")

    with pytest.raises(OSError):  # whether there are any is not known
        open_store(db, backups=unreadable)
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(sqlite3.OperationalError):  # the card is away: nothing to replace yet
        open_store(str(tmp_path / "card" / "bluepowmon.db"), backups=lambda: True)
    open_store(db, backups=lambda: False).close()
    open_store(db, backups=unreadable).close()  # not asked when the file is there


def test_a_file_that_cannot_be_looked_at_is_not_taken_for_missing(tmp_path, monkeypatch):
    db = str(tmp_path / "bluepowmon.db")
    open_store(db).close()

    def stat(path, *args, **kwargs):
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", stat)
        with pytest.raises(OSError, match="Input/output"):
            open_store(db)
    assert [p.name for p in tmp_path.iterdir()] == ["bluepowmon.db"]


# --- noticing damage ------------------------------------------------------------

def test_an_error_of_a_damaged_file_is_noted_and_passed_on(tmp_path):
    db, told = tmp_path / "bluepowmon.db", []
    s = Store(str(db))
    for n in range(300):
        s.add_event(n, "", "k", "info", "note", ("MIDDLE" if n == 150 else "") + "x" * 200)
    s.set_state("mark", "STATE" * 300)
    s.close()
    overwrite(db, b"MIDDLE")
    s = Store(str(db))
    s.on_damage = lambda: told.append(s.damaged)
    try:
        s.get_state("other")
        assert s.damaged is None
        with pytest.raises(sqlite3.DatabaseError) as caught:  # the first rows can be read
            s._db.execute("SELECT message FROM events ORDER BY rowid").fetchall()
        assert s.damaged is caught.value and told == [caught.value]
    finally:
        s.close()
    overwrite(db, b"STATESTATE")
    s = Store(str(db))
    s.on_damage = lambda: told.append(s.damaged)
    try:
        with pytest.raises(sqlite3.DatabaseError) as caught:
            s._db.execute("SELECT COUNT(value), SUM(length(value)) FROM state")
        assert s.damaged is caught.value and told[1:] == [caught.value]
    finally:
        s.close()


def test_a_locked_database_is_not_damaged(tmp_path):
    db = str(tmp_path / "bluepowmon.db")
    s, holder = Store(db), sqlite3.connect(db, isolation_level=None)
    try:
        s._db.execute("PRAGMA busy_timeout=0")
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            s.set_state("k", "v")
        assert s.damaged is None
    finally:
        holder.close()
        s.close()


def test_open_store_keeps_good_database(tmp_path):
    db = str(tmp_path / "bluepowmon.db")
    s = Store(db)
    s.set_state("controller", "{}")
    s.close()
    s = open_store(db)
    try:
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
            open_store(str(db))
    finally:
        holder.close()
    assert db.exists()
    assert not list(tmp_path.glob("*.corrupt-*"))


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
    s.add_charger("charger", r)
    assert s.latest_charger("charger") == r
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
    s = open_store(db)
    try:
        old = s.latest_charger("charger")
        assert old is not None and old.ts == 5.0 and old.controller_temp_c == 30
        info = {c[1]: c[3] for c in s._db.execute("PRAGMA table_info(charger)")}
        assert info["controller_temp_c"] == 0 and info["battery_temp_c"] == 0
        assert s._db.execute(
            "SELECT name FROM sqlite_master WHERE name = 'charger_old'").fetchone() is None
        new = replace(chg(6.0), controller_temp_c=None, battery_temp_c=None)
        s.add_charger("charger", new)
        assert s.latest_charger("charger") == new
    finally:
        s.close()
    s = open_store(db)  # migrating twice is harmless
    try:
        assert s.latest_charger("charger") == new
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
    # the rows cannot be copied into this table: the rebuild fails half way
    monkeypatch.setitem(store_mod._TABLES, "charger",
                        store_mod._TABLES["charger"] + " CHECK (ts < 0)")
    with pytest.raises(sqlite3.Error):
        open_store(str(db))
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
    store.add_battery("battery", bat(cutoff - 1, soc=10))
    store.add_battery("battery", bat(cutoff, soc=20))
    store.prune(now)
    # strictly older rows are rolled up; a row exactly at the cutoff stays
    assert store.soc_at_or_before("battery", cutoff - 1) is None
    assert store.soc_at_or_before("battery", cutoff) == 20
    n = store._db.execute("SELECT SUM(n) FROM battery_hourly").fetchone()[0]
    assert n == 1


def test_prune_keep_days_sets_the_cutoff(store):
    now = 200 * DAY
    store.add_battery("battery", bat(now - 8 * DAY, soc=30))
    store.add_battery("battery", bat(now - 2 * DAY, soc=40))
    store.prune(now, keep_days=7)
    assert store.soc_at_or_before("battery", now - 5 * DAY) is None
    assert store.latest_battery("battery").soc == 40
    store.prune(now, keep_days=1)
    assert store.latest_battery("battery") is None


def test_the_cutoff_is_a_whole_hour(store):
    hour = 100 * DAY + 7 * HOUR
    for ts in (hour - 1, hour, hour + 1700):
        store.add_battery("battery", bat(float(ts)))
        store.add_charger("charger", chg(float(ts)))
        store.add_event(float(ts), "", "a", "info", "note", "x")
    assert store.prune(hour + 1800 + 90 * DAY) is False
    assert store.next_reading("battery", "battery", 0) == hour
    assert store.next_reading("charger", "charger", 0) == hour
    assert len(store.events(0)) == 2
    assert store.intact_from("battery") == hour


def kept(store):
    """Days with readings of the battery and of the charger, and with events."""
    return [sorted({int(ts // DAY) for ts, in store._db.execute(f"SELECT ts FROM {table}")})
            for table in ("battery", "charger", "events")]


def in_all(store, table):
    """Readings that are there or in a summary of pruning."""
    return store._db.execute(f"SELECT (SELECT COUNT(*) FROM {table}) + "
                             f"(SELECT COALESCE(SUM(n), 0) FROM {table}_hourly)").fetchone()[0]


def test_prune_takes_one_day_at_a_time(store):
    for day in range(12):
        for hour in range(0, 24, 5):
            store.add_battery("battery", bat(float(day * DAY + hour * HOUR)))
            store.add_charger("charger", chg(float(day * DAY + hour * HOUR)))
            store.add_event(float(day * DAY + hour * HOUR), "", "a", "info", "note", "x")
    now = 15 * DAY  # ten of the days are old
    for call in range(1, 11):
        assert store.prune(now, keep_days=5, max_days=1) is (call < 10)
        assert kept(store) == [list(range(call, 12))] * 3
        assert store.intact_from("battery") == (call - 1) * DAY + 21 * HOUR
        assert in_all(store, "battery") == in_all(store, "charger") == 60
    changes = store._db.total_changes
    assert store.prune(now, keep_days=5, max_days=1) is False
    assert kept(store) == [[10, 11]] * 3 and store._db.total_changes == changes


def test_each_device_loses_its_own_oldest_day(store):
    for ts in (3 * HOUR + 60, DAY + 3 * HOUR - 1, DAY + 3 * HOUR):  # a day from the first hour on
        store.add_battery("a", bat(float(ts)))
    for day in (50, 90):  # and nothing between them
        store.add_battery("b", bat(float(day * DAY)))
    store.add_event(70.0 * DAY, "", "a", "info", "note", "x")
    assert store.prune(200 * DAY, max_days=1) is True
    assert store.next_reading("battery", "a", 0) == DAY + 3 * HOUR
    assert store.next_reading("battery", "b", 0) == 90 * DAY
    assert store.events(0) == []
    assert store.prune(200 * DAY, max_days=1) is False
    assert store.devices_in("battery") == []


def test_prune_waits_for_the_summaries(store):
    for hour in range(72):
        store.add_battery("battery", bat(float(hour * HOUR)))
    store.keep_until_summarised = {"battery": "sig"}
    assert store.prune(100 * DAY, max_days=1) is False  # nothing that could go now
    assert store.next_reading("battery", "battery", 0) == 0
    store.add_hourly("battery", [], 30 * HOUR, "sig", replaces=(0, 72 * HOUR))
    assert store.prune(100 * DAY, max_days=1) is True
    assert store.next_reading("battery", "battery", 0) == 24 * HOUR
    store.add_battery("battery", bat(26 * HOUR + 60.0))  # that hour is to be done again
    assert store.prune(100 * DAY, max_days=1) is False
    assert store.next_reading("battery", "battery", 0) == 26 * HOUR
    store.add_hourly("battery", [], 30 * HOUR, "sig", replaces=(26 * HOUR, 27 * HOUR))
    assert store.prune(100 * DAY, max_days=1) is False
    assert store.next_reading("battery", "battery", 0) == 30 * HOUR


def test_a_day_of_a_device_goes_as_a_whole_or_not_at_all(tmp_path):
    s = Store(str(tmp_path / "x.db"))
    try:
        for day in range(3):
            s.add_battery("battery", bat(float(day * DAY)))
            s.add_charger("charger", chg(float(day * DAY)))
        assert s.prune(100 * DAY, max_days=1) is True
        s._db.execute("CREATE TRIGGER fails BEFORE DELETE ON charger "
                      "BEGIN SELECT RAISE(ABORT, 'no'); END")
        with pytest.raises(sqlite3.DatabaseError, match="no"):
            s.prune(100 * DAY, max_days=1)
        s.close()
        s = Store(str(tmp_path / "x.db"))
        assert kept(s)[:2] == [[2], [1, 2]]  # the battery had its own transaction
        assert s.intact_from("battery") == DAY + HOUR and s.intact_from("charger") == HOUR
        s._db.execute("DROP TRIGGER fails")
        assert s.prune(100 * DAY, max_days=1) is True  # goes on where it was
        assert kept(s)[:2] == [[], [2]]
        assert s.prune(100 * DAY, max_days=1) is False
        assert kept(s)[:2] == [[], []] and in_all(s, "battery") == in_all(s, "charger") == 3
    finally:
        s.close()


def test_the_last_days_with_readings_stay_whatever_the_clock_says(store):
    for day in (1, 2, 5, 6, 9):
        for hour in (0, 23):
            store.add_battery("a", bat(float(day * DAY + hour * HOUR)))
    for day in (0, 1, 2, 3):
        store.add_battery("b", bat(float(day * DAY)))
    store.add_charger("few", chg(5.0))
    for day in range(10):
        store.add_event(float(day * DAY), "", "a", "info", "note", "x")
    while store.prune(1000 * DAY, keep_days=3, max_days=1, least_days=3):
        pass
    assert [int(ts // DAY) for ts, in store._db.execute(
        "SELECT ts FROM battery ORDER BY device, ts")] == [5, 5, 6, 6, 9, 9, 1, 2, 3]
    assert kept(store)[1:] == [[0], [5, 6, 7, 8, 9]]  # events as long as those of "a"
    store.prune(8 * DAY, keep_days=2, least_days=2)  # with a clock that is right: no change
    assert store.next_reading("battery", "a", 0) == 6 * DAY


def test_a_floor_later_than_the_cutoff_protects_what_came_after_it(store):
    """The clock was ahead, so more was pruned than there should be; it is right again."""
    store.keep_until_summarised = {"battery": "sig"}
    for day in range(10):
        store.add_battery("battery", bat(float(day * DAY)))
    store.add_hourly("battery", [], 10 * DAY, "sig", replaces=(0, 10 * DAY))
    store.prune(20 * DAY, keep_days=12)
    assert store.next_reading("battery", "battery", 0) == 8 * DAY
    store.add_battery("battery", bat(2.5 * DAY), clock_ok=False)  # in no summary
    assert store.prune_due(10 * DAY, 5) == []
    store.prune(10 * DAY, keep_days=5)
    assert store.next_reading("battery", "battery", 0) == 2.5 * DAY
    store.prune(14 * DAY, keep_days=5)  # the cutoff has reached the floor
    assert store.next_reading("battery", "battery", 0) == 9 * DAY


def test_prune_keep_days_zero_keeps_every_reading(store):
    now = 5000 * DAY
    store.add_battery("battery", bat(10 * DAY, soc=30))
    store.add_charger("charger", chg(10 * DAY))
    store.prune(now, keep_days=0)
    assert store.latest_battery("battery").soc == 30
    assert store._db.execute("SELECT COUNT(*) FROM charger").fetchone()[0] == 1
    assert store._db.execute("SELECT COUNT(*) FROM battery_hourly").fetchone()[0] == 0


def test_max_full_ah_does_not_scan_the_readings(store):
    # read at every start: with years of readings a full scan could outlast
    # TimeoutStartSec in deploy/bluepowmon.service
    seen = []
    store._db.set_trace_callback(seen.append)
    store.max_full_ah("battery")
    store._db.set_trace_callback(None)
    [sql] = seen
    plan = [row[3] for row in store._db.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any("battery_device_full_ah" in p for p in plan)


def test_duplicate_timestamp_replaces_earlier_reading(store):
    store.add_battery("battery", bat(1000.0, soc=10))
    store.add_battery("battery", bat(1000.0, soc=90))
    store.add_charger("charger", chg(1000.0, v=12.0))
    store.add_charger("charger", chg(1000.0, v=14.0))
    assert store.latest_battery("battery").soc == 90
    assert store.soc_at_or_before("battery", 1000.0) == 90
    assert store.latest_charger("charger").battery_voltage == 14.0
    assert store._db.execute("SELECT COUNT(*) FROM battery").fetchone()[0] == 1
    assert store._db.execute("SELECT COUNT(*) FROM charger").fetchone()[0] == 1


def test_battery_details_round_trip():
    s = Store(":memory:")
    r = bat(1000.0)
    s.add_battery("battery", dataclasses.replace(r, details={"warning": {"battery_mode": 2}}))
    assert s.latest_battery("battery").details == {"warning": {"battery_mode": 2}}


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
    got = s.latest_battery("battery")
    assert got is not None and got.ts == 500.0 and got.details == {}
    new = dataclasses.replace(bat(501.0), details={"warning": {"battery_mode": 2}})
    s.add_battery("battery", new)
    assert s.latest_battery("battery") == new
    s.close()
    s = Store(p)  # migrating twice is harmless
    try:
        assert s.latest_battery("battery") == new
    finally:
        s.close()


def test_charger_registers_round_trip(store):
    r = dataclasses.replace(chg(1.0), registers=tuple(range(37)))
    store.add_charger("charger", r)
    assert store.latest_charger("charger") == r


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
        got = s.latest_charger("charger")
        assert got is not None and got.ts == 5.0 and got.registers == ()
        info = {c[1]: c[3] for c in s._db.execute("PRAGMA table_info(charger)")}
        assert info["controller_temp_c"] == 0 and info["battery_temp_c"] == 0
        assert "registers" in info
        new = dataclasses.replace(
            chg(6.0), controller_temp_c=None, battery_temp_c=None, registers=(1, 2, 3)
        )
        s.add_charger("charger", new)
        assert s.latest_charger("charger") == new
    finally:
        s.close()
    s = Store(p)  # migrating twice is harmless
    try:
        assert s.latest_charger("charger") == new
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


# the reading tables as they were before readings carried a device name
_UNNAMED_DDL = """
CREATE TABLE battery (
    ts REAL PRIMARY KEY, soc INTEGER NOT NULL, voltage REAL NOT NULL,
    current REAL NOT NULL, cell_voltages TEXT NOT NULL, cell_temp_c REAL,
    mos_temp_c REAL, pcb_temp_c REAL, remaining_ah REAL NOT NULL,
    full_ah REAL NOT NULL, design_ah REAL NOT NULL, cycles INTEGER NOT NULL,
    charge_mos_on INTEGER NOT NULL, discharge_mos_on INTEGER NOT NULL,
    protections TEXT NOT NULL, faults TEXT NOT NULL, warnings TEXT NOT NULL,
    details TEXT
);
CREATE INDEX battery_full_ah ON battery (full_ah);
CREATE TABLE charger (
    ts REAL PRIMARY KEY, battery_voltage REAL NOT NULL, charge_current REAL NOT NULL,
    controller_temp_c INTEGER, battery_temp_c INTEGER, alternator_voltage REAL NOT NULL,
    alternator_current REAL NOT NULL, pv_voltage REAL NOT NULL, pv_current REAL NOT NULL,
    charging_state INTEGER NOT NULL, fault_bits INTEGER NOT NULL, model TEXT NOT NULL,
    registers TEXT
);
CREATE TABLE battery_hourly (
    hour INTEGER PRIMARY KEY, n INTEGER NOT NULL,
    soc_avg REAL, soc_min INTEGER, soc_max INTEGER,
    voltage_avg REAL, voltage_min REAL, voltage_max REAL,
    current_avg REAL, current_min REAL, current_max REAL,
    cell_temp_min REAL, cell_temp_max REAL, full_ah_max REAL
);
CREATE TABLE charger_hourly (
    hour INTEGER PRIMARY KEY, n INTEGER NOT NULL,
    voltage_avg REAL, voltage_min REAL, voltage_max REAL,
    current_avg REAL, current_max REAL
);
INSERT INTO battery VALUES (500.0,50,13.2,-1.5,'[3.3]',20.0,25.0,NULL,
    50.0,100.0,100.0,7,1,0,'[]','[]','[]','{"a": 1}');
INSERT INTO battery VALUES (560.0,51,13.2,-1.5,'[3.3]',20.0,25.0,NULL,
    50.0,100.0,100.0,7,1,0,'[]','[]','[]',NULL);
INSERT INTO charger VALUES (5.0, 13.5, 10.0, 30, 20, 14.0, 5.0, 0.0, 0.0, 1, 0, 'M', '[1, 2]');
INSERT INTO battery_hourly VALUES (0,60,50,49,51,13.2,13.1,13.3,0,0,0,20,21,103.0);
INSERT INTO charger_hourly VALUES (0,60,13.2,13.1,13.3,0,1);
"""


def test_database_without_device_names_is_converted(tmp_path):
    p = str(tmp_path / "old.db")
    db = sqlite3.connect(p)
    db.executescript(_UNNAMED_DDL)
    db.close()
    for _ in range(2):  # opening it again changes nothing more
        s = Store(p)
        assert s.events(0.0) == [] and s.changes() == []  # tables it did not have
        assert s.latest_battery("battery").ts == 560.0
        assert s.soc_at_or_before("battery", 500.0) == 50
        assert s.latest_charger("charger").registers == (1, 2)
        assert s.latest_charger("charger").details == {}
        assert s.max_full_ah("battery") == 103.0  # from the hourly table
        counts = [s._db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("battery", "charger", "battery_hourly", "charger_hourly")]
        assert counts == [2, 1, 1, 1]
        s.close()
    s = Store(p)
    s._db.execute(  # as the version before does it, should it have to go back in
        "INSERT OR REPLACE INTO charger (ts, battery_voltage, charge_current, alternator_voltage, "
        "alternator_current, pv_voltage, pv_current, charging_state, fault_bits, model) "
        "VALUES (9.0, 13, 0, 0, 0, 0, 0, 0, 0, 'M')")
    assert s.latest_charger("charger").ts == 9.0
    s.close()


def test_devices_do_not_mix(store):
    for name, soc, full in (("a", 10, 100.0), ("b", 90, 200.0)):
        store.add_battery(name, bat(1000.0, soc=soc, full_ah=full))  # same moment
    store.add_charger("c", chg(1000.0, v=12.0))
    store.add_charger("d", chg(1000.0, v=14.0))
    assert (store.latest_battery("a").soc, store.latest_battery("b").soc) == (10, 90)
    assert store.soc_at_or_before("a", 2000.0) == 10
    assert store.cell_temp_at_or_before("nobody", 2000.0) is None
    assert (store.max_full_ah("a"), store.max_full_ah("b")) == (100.0, 200.0)
    assert store.latest_charger("c").battery_voltage == 12.0
    assert store.latest_battery("nobody") is None and store.max_full_ah("nobody") is None
    store.prune(1000 * DAY)
    assert store._db.execute(
        "SELECT device, n, soc_avg, full_ah_max FROM battery_hourly ORDER BY device"
    ).fetchall() == [("a", 1, 10.0, 100.0), ("b", 1, 90.0, 200.0)]
    assert store._db.execute(
        "SELECT device, voltage_avg FROM charger_hourly ORDER BY device"
    ).fetchall() == [("c", 12.0), ("d", 14.0)]
    assert store.max_full_ah("b") == 200.0  # still known from the summary


def test_charger_details_round_trip(store):
    new = dataclasses.replace(chg(2.0), details={"yield_today_wh": 480})
    store.add_charger("charger", new)
    assert store.latest_charger("charger") == new


# --- events and changes ------------------------------------------------------------

def test_events_round_trip_newest_first_since_and_limit(store):
    assert store.events(0.0) == []
    store.add_event(10.0, "house", "soc_low", "warning", "raise", "low")
    store.add_event(30.0, "", "note", "info", "note", "hello")
    store.add_event(20.0, "trailer", "soc_low", "warning", "clear", "ok again")
    assert store.events(20.0) == [
        {"ts": 30.0, "device": "", "key": "note", "tier": "info", "kind": "note",
         "message": "hello"},
        {"ts": 20.0, "device": "trailer", "key": "soc_low", "tier": "warning", "kind": "clear",
         "message": "ok again"},
    ]
    assert [e["device"] for e in store.events(0.0)] == ["", "trailer", "house"]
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
    store.add_event(cutoff - 1, "house", "a", "info", "note", "old")
    store.add_event(cutoff, "trailer", "b", "info", "note", "kept")
    store.add_change(1.0, "service", "k", "1", "2", "confirmed", "")
    store.prune(now)
    assert [e["message"] for e in store.events(0.0)] == ["kept"]
    assert len(store.changes()) == 1


def test_prune_keep_days_zero_keeps_events(store):
    store.add_event(1.0, "", "a", "info", "note", "old")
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
    s = open_store(p)
    try:
        s.add_event(1.0, "house", "k", "info", "note", "m")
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


def test_durable_state_is_committed_with_full_sync(tmp_path):
    s = Store(str(tmp_path / "c.db"))
    seen = []
    try:
        s._db.set_trace_callback(seen.append)
        s.set_state("k", "v", durable=True)
        s.set_state("k", "w")
        s._db.set_trace_callback(None)
        words = [q.split()[0] if "synchronous" not in q else q for q in seen]
        assert words == [
            "PRAGMA synchronous=FULL", "BEGIN", "INSERT", "COMMIT", "PRAGMA synchronous=NORMAL",
            "BEGIN", "INSERT", "COMMIT",
        ]
        assert s._db.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert s.get_state("k") == "w"
    finally:
        s.close()


def test_durable_state_restores_normal_sync_when_the_insert_fails(tmp_path):
    s = Store(str(tmp_path / "c.db"))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            s.set_state("k", None, durable=True)
        assert s._db.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert not s._db.in_transaction
        assert s.get_state("k") is None
    finally:
        s.close()


def test_changes_without_an_outcome(store):
    first = store.add_change(10.0, "house", "k", "1", "2", "started", "")
    store.add_change(20.0, "service", "k", "1", "2", "applied", "")
    second = store.add_change(5.0, "dcdc", "j", "3", "4", "started", "")
    assert store.unfinished_changes() == [
        (first, {"target": "house", "key": "k", "old": "1", "new": "2"}),
        (second, {"target": "dcdc", "key": "j", "old": "3", "new": "4"})]
    store.finish_change(first, "1", "unverified", "")
    assert [row_id for row_id, _ in store.unfinished_changes()] == [second]


# --- exchanging the database ----------------------------------------------------

def test_attach_keeps_the_object_and_closes_the_old_connection(tmp_path):
    memory, file = Store(":memory:"), Store(str(tmp_path / "x.db"))
    assert memory.in_memory and not file.in_memory
    file.set_state("k", "file")
    old = memory._db
    memory.attach(file)
    try:
        assert memory.get_state("k") == "file" and not memory.in_memory
        with pytest.raises(sqlite3.ProgrammingError):
            old.execute("SELECT 1")
        file.close()  # does no harm
        with pytest.raises(sqlite3.ProgrammingError):
            file.get_state("k")
        memory.set_state("k", "still works", durable=True)
        assert memory.get_state("k") == "still works"
    finally:
        memory.close()


def test_the_options_that_were_ever_changed(tmp_path):
    store = Store(str(tmp_path / "x.db"))
    try:
        assert store.applied_changes() == set()
        for n, (key, result) in enumerate(
                (("mode", "applied"), ("mode", "applied"), ("k", "confirmed"))):
            store.add_change(float(n), "house", key, "1", "2", result, "")
        assert store.applied_changes() == {("house", "mode")}
    finally:
        store.close()


def test_a_change_takes_the_place_of_the_same_one(tmp_path):
    memory, file = Store(":memory:"), Store(str(tmp_path / "x.db"))
    try:
        file.add_change(1.0, "house", "k", "1", "2", "started", "")
        file.add_change(2.0, "house", "k", "2", "3", "applied", "")
        memory.add_change(1.0, "house", "k", "1", "2", "confirmed", "")
        memory.add_change(1.0, "house", "j", "1", "2", "confirmed", "")
        file.add_rows_of(memory)
        assert [(c["ts"], c["key"], c["result"]) for c in file.changes()] == [
            (2.0, "k", "applied"), (1.0, "j", "confirmed"), (1.0, "k", "confirmed")]
    finally:
        memory.close()
        file.close()


def test_state_is_taken_over_only_if_asked_for(tmp_path):
    memory, file = Store(":memory:"), Store(str(tmp_path / "x.db"))
    try:
        file.put({"a": "file", "b": "file", "c": "file"}, outbox=["old", "sent"])
        memory.put({"a": "memory", "b": "memory"}, outbox=["new"])
        file.put({"c": None})
        file.add_rows_of(memory, state={"a", "c"}, sent=["sent"])
        assert file.states() == {"a": "memory", "b": "file"}
        assert [t for _, t in file.outbox_pending()] == ["old", "new"]
    finally:
        memory.close()
        file.close()


def test_rows_are_added_all_or_none(tmp_path):
    memory, file = Store(":memory:"), Store(str(tmp_path / "x.db"))
    try:
        for s in (memory, file):
            s.add_event(1.0, "", "k", "info", "note", "m")
            s.outbox_add("{}")
            s.set_state("k", "v")
        memory.set_state("only here", "v")
        file._db.execute("DROP TABLE outbox")
        with pytest.raises(sqlite3.Error):
            file.add_rows_of(memory)
        assert len(file.events(0)) == 1
        file._db.execute("CREATE TABLE outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT)")
        file.add_rows_of(memory)
        assert len(file.events(0)) == 2 and file.outbox_count() == 1
        assert file.get_state("only here") is None
    finally:
        memory.close()
        file.close()


def test_trim():
    s = Store(":memory:")
    try:
        for ts in (10.0, 20.0):
            s.add_event(ts, "", "k", "info", "note", "m")
        s.outbox_add("{}")
        s.trim(20.0)
        assert [e["ts"] for e in s.events(0)] == [20.0]
        assert s.outbox_count() == 1
    finally:
        s.close()


@pytest.mark.parametrize(("code", "failed"), [
    (sqlite3.SQLITE_FULL, True), (sqlite3.SQLITE_BUSY, False), (sqlite3.SQLITE_CORRUPT, False),
    (sqlite3.SQLITE_READONLY, False), (sqlite3.SQLITE_IOERR_READ, False)])
def test_which_failures_are_those_of_the_conversion(tmp_path, monkeypatch, code, failed):
    path = str(tmp_path / "x.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE battery (ts REAL PRIMARY KEY)")
    db.close()
    error = sqlite3.OperationalError("a fault")
    error.sqlite_errorcode = code

    def fails(_table):
        raise error

    monkeypatch.setattr(store_module, "_columns_of", fails)
    with pytest.raises(sqlite3.OperationalError) as caught:
        Store(path)
    assert isinstance(caught.value, store_module.ConversionFailed) == failed
    with pytest.raises(store_module.NeedsConversion):
        Store(path, convert=False)


# --- hourly summaries -----------------------------------------------------------

def hourly(s, device="battery"):
    return s._db.execute("SELECT field, hour, n, avg, min, max FROM hourly WHERE device = ? "
                         "ORDER BY hour, field", (device,)).fetchall()


def summary(hour, value=1.0, key="soc"):
    return key, hour * HOUR, 60, value, value, value


@pytest.fixture
def summarised(tmp_path):
    """Readings of the hours 10 to 14, all summarised."""
    store = Store(str(tmp_path / "summarised.db"))
    for hour in range(10, 15):
        store.add_battery("battery", bat(hour * HOUR + 1))
    store.add_hourly("battery", [summary(h) for h in range(10, 15)], 15 * HOUR, "sig")
    yield store
    store.close()


def test_a_database_of_the_version_before_gets_the_summary_tables(tmp_path):
    p = str(tmp_path / "old.db")
    s = Store(p)
    s.add_battery("battery", bat(1000.0))
    s._db.executescript("DROP TABLE hourly; DROP TABLE hourly_progress")
    columns = {t: store_module._columns(s._db, t) for t in store_module._TABLES}
    s.close()
    s = open_store(p)
    try:
        assert s.hourly_done("battery") is None and hourly(s) == []
        assert store_module._columns(s._db, "hourly") == [
            "device", "field", "hour", "n", "avg", "min", "max"]
        # the version before can still write to it: nothing about its tables has changed
        assert {t: store_module._columns(s._db, t) for t in store_module._TABLES} == columns
        s._db.execute("INSERT INTO charger_hourly (device, hour, n) VALUES ('charger', 0, 1)")
        assert s.latest_battery("battery").ts == 1000.0
    finally:
        s.close()


def test_summaries_and_their_progress_are_one_transaction(store):
    store.add_hourly("battery", [summary(1), summary(2)], 3 * HOUR, "sig")
    assert store.hourly_done("battery") == (3 * HOUR, "sig")
    with pytest.raises(sqlite3.Error):
        store.add_hourly("battery", [summary(3), ("soc", None, 1, 1, 1, 1)], 9 * HOUR, "new")
    assert store.hourly_done("battery") == (3 * HOUR, "sig")
    assert [r[1] for r in hourly(store)] == [HOUR, 2 * HOUR]
    store.add_hourly("battery", [summary(1, 5.0), summary(2, 5.0)], 4 * HOUR, "new",
                     replaces=(2 * HOUR, 3 * HOUR), keys=("soc",))  # the first one stays
    assert hourly(store) == [("soc", HOUR, 60, 1, 1, 1), ("soc", 2 * HOUR, 60, 5, 5, 5)]
    assert store.hourly_done("battery") == (4 * HOUR, "new")
    assert store.hourly_done("other") is None


def test_what_the_same_hours_had_before_is_removed(store):
    store.add_hourly("battery", [summary(h, key=k) for h in (1, 2, 3) for k in ("a", "b")],
                     4 * HOUR, "sig")
    store.add_hourly("battery", [summary(2, 7.0, "a")], 3 * HOUR, "sig",
                     replaces=(2 * HOUR, 3 * HOUR), keys=("a", "b"))
    assert [(r[0], r[1] // HOUR, r[3]) for r in hourly(store)] == [
        ("a", 1, 1), ("b", 1, 1), ("a", 2, 7), ("a", 3, 1), ("b", 3, 1)]


def test_a_late_reading_opens_its_hour_again(summarised):
    s = summarised
    s.add_battery("battery", bat(15 * HOUR))  # not late
    s.add_battery("other", bat(11 * HOUR))
    s.add_battery("battery", bat(13 * HOUR + 5), clock_ok=False)
    assert s.hours_to_redo("battery") == []
    for ts in (14 * HOUR + 9, 12 * HOUR + 99, 12 * HOUR + 100):
        s.add_battery("battery", bat(ts))
    assert s.hours_to_redo("battery") == [12 * HOUR, 14 * HOUR]
    assert s.hours_to_redo("other") == []
    assert s.hourly_done("battery") == (15 * HOUR, "sig")  # nothing else is done again
    s.add_hourly("battery", [], 15 * HOUR, "sig", replaces=(12 * HOUR, 13 * HOUR))
    assert s.hours_to_redo("battery") == [14 * HOUR]


def test_a_late_charger_reading_opens_its_hour_again(store):
    store.add_hourly("charger", [], 9 * HOUR, "sig")
    store.add_charger("charger", chg(4 * HOUR + 1), clock_ok=False)
    store.add_charger("charger", chg(5 * HOUR + 1))
    assert store.hours_to_redo("charger") == [5 * HOUR]


def test_summaries_of_pruned_readings_are_for_good(tmp_path):
    p = str(tmp_path / "x.db")
    s = Store(p)
    try:
        for hour in range(10, 15):
            s.add_battery("battery", bat(hour * HOUR + 1))
        s.add_hourly("battery", [summary(h) for h in range(10, 15)], 15 * HOUR, "sig")
        assert s.intact_from("battery") == 0
        with s._db:
            s._prune_battery("battery", 12 * HOUR + 60)  # in the hour 12, as versions before did
        for _ in range(2):
            for ts in (3 * HOUR, 11 * HOUR, 12 * HOUR + 99):
                s.add_battery("battery", bat(ts))
            assert s.intact_from("battery") == 13 * HOUR
            assert s.hours_to_redo("battery") == [3 * HOUR]  # nothing was removed of that one
            s.prune(13 * HOUR + DAY, keep_days=1)
            s.close()
            s = Store(p)
        s.add_hourly("battery", [summary(h, 9.0) for h in range(10, 15)], 15 * HOUR, "sig",
                     replaces=(10 * HOUR, 15 * HOUR), keys=("soc",))
        assert [(r[1] // HOUR, r[3]) for r in hourly(s)] == [
            (10, 1), (11, 1), (12, 1), (13, 9), (14, 9)]
    finally:
        s.close()


def test_a_reading_that_comes_during_the_work_is_not_lost(summarised):
    s = summarised
    s.watch_hourly("battery")
    s.add_battery("battery", bat(16 * HOUR + 5))
    s.add_battery("battery", bat(30 * HOUR))  # not summarised yet
    s.add_battery("battery", bat(12 * HOUR + 5))
    s.add_hourly("battery", [], 20 * HOUR, "sig", replaces=(12 * HOUR, 20 * HOUR))
    assert s.hourly_done("battery") == (20 * HOUR, "sig")
    assert s.hours_to_redo("battery") == [12 * HOUR, 16 * HOUR]


def test_readings_without_late_ones_cost_no_other_write(tmp_path):
    s = Store(str(tmp_path / "x.db"))
    try:
        s.add_battery("battery", bat(HOUR))
        s.add_hourly("battery", [], 2 * HOUR, "sig")
        s.add_battery("battery", bat(3 * HOUR))
        before, seen = s._db.total_changes, []
        s._db.set_trace_callback(seen.append)
        s.add_battery("battery", bat(3 * HOUR + 60))
        assert s._db.total_changes == before + 1
        assert [q.split()[0] for q in seen] == ["BEGIN", "INSERT", "COMMIT"]
    finally:
        s._db.set_trace_callback(None)
        s.close()


def test_rows_added_from_memory_open_their_hours_again(tmp_path):
    memory, file = Store(":memory:"), Store(str(tmp_path / "x.db"))
    try:
        for hour in range(10, 15):
            file.add_battery("battery", bat(hour * HOUR))
        file.add_charger("charger", chg(10 * HOUR))
        for name in ("battery", "charger"):
            file.add_hourly(name, [], 15 * HOUR, "sig")
        for hour in (2, 12, 14):
            memory.add_battery("battery", bat(hour * HOUR + 9))
        memory.add_charger("charger", chg(20 * HOUR))
        memory.add_battery("new", bat(1.0))
        memory.add_battery("battery", bat(13 * HOUR), clock_ok=False)
        file.add_rows_of(memory)
        assert file.hours_to_redo("battery") == [2 * HOUR, 12 * HOUR, 14 * HOUR]
        assert file.hours_to_redo("charger") == file.hours_to_redo("new") == []
        assert file.hourly_done("new") is None
        memory.attach(file)  # nothing of the other database is remembered
        assert memory.hourly_done("battery") == (15 * HOUR, "sig")
    finally:
        memory.close()
        file.close()


def test_rows_added_from_a_file_open_their_hours_again(tmp_path):
    source, file = Store(str(tmp_path / "y.db")), Store(str(tmp_path / "x.db"))
    try:
        for name in ("battery", "charger"):
            file.add_hourly(name, [], 15 * HOUR, "sig")
        for hour in (2, 12, 14, 16):
            source.add_battery("battery", bat(hour * HOUR + 9))
            source.add_battery("battery", bat(hour * HOUR + 99))
        source.add_charger("charger", chg(3 * HOUR + 0.5))
        source.add_battery("new", bat(1.0))
        file.add_rows_of(source)
        assert file.hours_to_redo("battery") == [2 * HOUR, 12 * HOUR, 14 * HOUR]
        assert file.hours_to_redo("charger") == [3 * HOUR] and file.hours_to_redo("new") == []
    finally:
        source.close()
        file.close()


def test_readings_wait_for_their_summary_before_they_are_pruned(summarised):
    s = summarised
    s.add_battery("gone", bat(10 * HOUR))
    s.add_battery("battery", bat(12 * HOUR + 9))  # that hour is to be done again
    s.add_charger("charger", chg(10 * HOUR))
    s.keep_until_summarised = {"battery": "sig", "charger": "sig"}
    s.prune(100 * DAY, keep_days=1)
    assert s.next_reading("battery", "battery", 0) == 12 * HOUR + 1
    assert s.next_reading("charger", "charger", 0) == 10 * HOUR  # not summarised at all
    assert s.next_reading("battery", "gone", 0) is None
    s.add_hourly("battery", [], 90 * DAY, "sig", replaces=(12 * HOUR, 13 * HOUR))
    s.keep_until_summarised = {"battery": "other fields"}
    s.prune(100 * DAY, keep_days=1)
    assert s.next_reading("battery", "battery", 0) == 12 * HOUR + 1
    s.keep_until_summarised = {"battery": "sig"}
    s.prune(100 * DAY, keep_days=1)
    assert s.next_reading("battery", "battery", 0) is None
    assert s._db.execute("SELECT SUM(n) FROM battery_hourly").fetchone() == (7,)


def test_next_reading(summarised):
    assert summarised.next_reading("battery", "battery", 11 * HOUR + 1) == 11 * HOUR + 1
    assert summarised.next_reading("battery", "battery", 11 * HOUR + 2) == 12 * HOUR + 1
    assert summarised.next_reading("battery", "battery", 15 * HOUR) is None


def test_summaries_of_fields_that_are_gone_are_dropped_in_pieces(store, monkeypatch):
    monkeypatch.setattr(store_module, "DROP_ROWS", 2)
    store.add_hourly("battery", [summary(h, key=k) for h in range(3) for k in "abcd"], HOUR, "s")
    store.add_hourly("other", [summary(1, key="a")], HOUR, "s")
    store.drop_hourly("battery", "a")
    assert [r[1] for r in hourly(store) if r[0] == "a"] == [2 * HOUR]
    assert store.hourly_fields("battery") == ["a", "b", "c", "d"]
    store.drop_hourly("battery", "a")
    assert store.hourly_fields("battery") == ["b", "c", "d"] and len(hourly(store)) == 9
    assert store.hourly_fields("other") == ["a"] and store.hourly_fields("none") == []


# --- a new file is complete and on the disk before it gets its name ----------------------------

def test_a_new_database_is_synced_before_it_gets_its_name(tmp_path, monkeypatch):
    path, done = str(tmp_path / "x.db"), []
    fsync, replace_, opened = os.fsync, os.replace, os.open
    names = {}

    def open_(name, *args, **kwargs):
        fd = opened(name, *args, **kwargs)
        names[fd] = os.path.basename(name)
        return fd

    monkeypatch.setattr(store_module.os, "open", open_)
    monkeypatch.setattr(store_module.os, "fsync", lambda fd: (
        done.append(("sync", names.get(fd))), fsync(fd)))
    monkeypatch.setattr(store_module.os, "replace", lambda a, b: (
        done.append(("name", os.path.basename(b))), replace_(a, b)))
    open_store(path).close()
    assert done == [("sync", "x.db.partial"), ("name", "x.db")]


def test_a_new_database_whose_wal_stays_is_not_used(tmp_path, monkeypatch):
    """Closing takes the WAL into the file, or fails without a word. The file alone would then
    be without its state."""
    path = tmp_path / "x.db"
    close = Store.close

    def left_over(self):
        close(self)
        (tmp_path / "x.db.partial-wal").write_bytes(b"rows")

    monkeypatch.setattr(Store, "close", left_over)
    with pytest.raises(OSError, match="could not be completed"):
        open_store(str(path))
    assert not path.exists() and not list(tmp_path.glob("x.db.partial*"))
