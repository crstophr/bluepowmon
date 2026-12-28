"""Copies of the database, and the check that makes them trustworthy."""
import os
import shutil
import sqlite3
from collections import namedtuple
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from bluepowmon import backup, demo_data
from bluepowmon.backup import DAY_S, Damaged, existing, make, quick_check, taken_at, thin
from bluepowmon.store import Store

NOW = 1_800_000_000.0  # 2027-01-15 08:00:00 UTC
NAME = "bluepowmon-20270115-080000.db"


def never():
    return False


def database(path, days=1):
    demo_data.make(str(path), days, interval_s=600, end=NOW)
    return str(path)


def damage(path):
    """Overwrite pages in the middle, as a worn card does."""
    size = os.path.getsize(path)
    with open(path, "r+b") as f:
        f.seek(size // 3 // 4096 * 4096)
        f.write(b"\xa5" * 4096 * 20)


def overwrite(path, text):
    """The page that holds this text."""
    at = path.read_bytes().index(text) // 4096 * 4096
    with open(path, "r+b") as f:
        f.seek(at)
        f.write(b"\xa5" * 4096)


def names(folder):
    return sorted(p.name for p in folder.iterdir())


def touch(folder, *days_ago):
    """Files as make() names them, taken so many days before NOW."""
    folder.mkdir(exist_ok=True)
    made = [folder / backup.file_name(NOW - days * DAY_S) for days in days_ago]
    for path in made:
        path.write_bytes(b"")
    return made


# --- the check -----------------------------------------------------------------

def test_a_sound_database_passes(tmp_path):
    assert quick_check(database(tmp_path / "x.db"), never) is None


def test_overwritten_pages_are_found(tmp_path):
    path = database(tmp_path / "x.db", days=20)
    damage(path)
    assert quick_check(path, never)


def test_a_file_that_is_no_database_is_damaged(tmp_path):
    (tmp_path / "x.db").write_bytes(b"no database " * 1000)
    assert "not a database" in quick_check(tmp_path / "x.db", never)


def test_a_missing_file_is_not_called_damaged_and_not_created(tmp_path):
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        quick_check(tmp_path / "x.db", never)
    assert names(tmp_path) == []


@pytest.mark.parametrize("code, damaged", [(266, False), (11, True)])
def test_a_page_the_card_could_not_read_is_not_damage(monkeypatch, code, damaged):
    # SQLite reports both as a line of the result; 266 is SQLITE_IOERR_READ
    text = f"Tree 5 page 9: unable to get the page. error code={code}"
    db = SimpleNamespace(
        set_progress_handler=lambda *a: None, close=lambda: None,
        execute=lambda sql: SimpleNamespace(fetchone=lambda: (text,)))
    monkeypatch.setattr(backup, "_open", lambda path, stop: db)
    if damaged:
        assert quick_check("x.db", never) == text
    else:
        with pytest.raises(sqlite3.OperationalError, match="error code=266"):
            quick_check("x.db", never)


# --- making one ------------------------------------------------------------------

def test_a_copy_has_all_rows_also_those_only_in_the_wal(tmp_path):
    path = database(tmp_path / "x.db")
    store = Store(path)  # stays open, as in the service
    try:
        store.set_state("options", "saved")
        assert os.path.getsize(path + "-wal") > 0
        copy = make(path, tmp_path / "new" / "backups", NOW, never)
    finally:
        store.close()
    assert copy == tmp_path / "new" / "backups" / NAME
    assert names(copy.parent) == [NAME]
    with closing(Store(str(copy))) as opened:
        assert opened.get_state("options") == "saved"
        assert opened.latest_battery("battery") == demo_data.battery(NOW)
        assert opened._db.execute("SELECT COUNT(*) FROM battery").fetchone() == (288,)


def test_a_damaged_database_gives_no_copy(tmp_path):
    path = database(tmp_path / "x.db", days=20)
    damage(path)
    [old] = touch(tmp_path / "backups", 7)
    with pytest.raises(Damaged):
        make(path, tmp_path / "backups", NOW, never)
    assert names(tmp_path / "backups") == [old.name]


def test_a_copy_that_fails_its_check_is_removed(tmp_path, monkeypatch):
    path = database(tmp_path / "x.db")
    [old] = touch(tmp_path / "backups", 7)
    monkeypatch.setattr(backup, "quick_check",
                        lambda p, stop: "row 3 missing" if str(p) != path else None)
    with pytest.raises(OSError, match="row 3 missing"):  # not Damaged: the database is fine
        make(path, tmp_path / "backups", NOW, never)
    assert names(tmp_path / "backups") == [old.name]


def test_too_little_space_leaves_the_old_ones(tmp_path, monkeypatch):
    path = database(tmp_path / "x.db")
    [old] = touch(tmp_path / "backups", 7)
    needed = int(os.path.getsize(path) * 1.2) + backup.SPARE_BYTES
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(0, 0, needed - 1))
    with pytest.raises(OSError, match="free"):
        make(path, tmp_path / "backups", NOW, never)
    assert names(tmp_path / "backups") == [old.name]
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(0, 0, needed + 1))
    make(path, tmp_path / "backups", NOW, never)


@pytest.mark.parametrize("fault", ["no space", "no folder"])
def test_damage_is_found_also_when_no_copy_could_be_made(tmp_path, monkeypatch, fault):
    path = database(tmp_path / "x.db", days=20)
    damage(path)
    if fault == "no space":
        usage = namedtuple("usage", "total used free")
        monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(0, 0, 0))
    else:
        (tmp_path / "backups").write_bytes(b"a file in its place")
    with pytest.raises(Damaged):
        make(path, tmp_path / "backups", NOW, never)


def test_the_copy_is_checked_as_the_disk_has_it(tmp_path, monkeypatch):
    path = database(tmp_path / "x.db")
    steps, check, sync = [], backup.quick_check, os.fsync

    def quick_check(file, stop):
        steps.append(f"check {str(file).rpartition('.')[2]}")
        return check(file, stop)

    def fsync(fd):
        steps.append("sync")
        sync(fd)

    monkeypatch.setattr(backup, "quick_check", quick_check)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)
    monkeypatch.setattr(os, "posix_fadvise",
                        lambda fd, start, length, advice: steps.append(
                            f"drop {start} {length} {advice}"), raising=False)
    make(path, tmp_path / "backups", NOW, never)
    assert steps[:4] == ["check db", "sync", "drop 0 0 4", "check partial"]


def test_leftovers_are_removed_and_other_files_are_not(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    for name in ("bluepowmon-20270101-000000.db.partial",
                 "bluepowmon-20270101-000000.db.partial-journal", "film.partial", "notes.txt"):
        (folder / name).write_bytes(b"x")
    assert existing(folder, NOW) == []
    make(database(tmp_path / "x.db"), folder, NOW, never)
    assert names(folder) == [NAME, "film.partial", "notes.txt"]


@pytest.mark.parametrize("step", ["check", "copy", "check of the copy"])
def test_stop_ends_it_with_no_file_left(tmp_path, monkeypatch, step):
    """The handler is asked by SQLite itself, in each of the three long steps."""
    path = database(tmp_path / "x.db", days=5)
    monkeypatch.setattr(backup, "STOP_CHECK_STEPS", 100)
    folder, opened, asked = tmp_path / "backups", [], []
    real = backup._open

    def count(file, stop):
        opened.append(file)
        return real(file, stop)

    def stop():
        now = len(opened) == ["check", "copy", "check of the copy"].index(step) + 1
        asked.append(now)
        return now

    monkeypatch.setattr(backup, "_open", count)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        make(path, folder, NOW, stop)
    assert asked[-1]
    assert not folder.exists() or names(folder) == []


# --- those there are -------------------------------------------------------------

def test_existing_is_newest_first_and_a_future_name_last(tmp_path):
    folder = tmp_path / "backups"
    assert existing(folder, NOW) == []  # no folder yet
    week, today, future, tomorrow = touch(folder, 7, 0, -400, -0.9)
    (folder / "bluepowmon-20279999-000000.db").write_bytes(b"")  # no date
    (folder / "bluepowmon-20270101-000000.db-wal").write_bytes(b"")
    (folder / "bluepowmon-20270102-000000.db").mkdir()
    assert existing(folder, NOW) == [tomorrow, today, week, future]
    assert taken_at(today) == NOW


def test_thin_keeps_the_newest_two(tmp_path):
    folder = tmp_path / "backups"
    made = touch(folder, 0, 7, 14, 21, -400)
    (folder / "notes.txt").write_bytes(b"")
    thin(folder, 2, NOW, own=[p.name for p in made])
    assert names(folder) == sorted([made[0].name, made[1].name, "notes.txt"])


def test_thin_never_removes_the_last_one(tmp_path):
    [only] = touch(tmp_path / "backups", 30)
    thin(tmp_path / "backups", 0, NOW, own=[only.name])
    assert names(only.parent) == [only.name]


def test_thin_removes_only_its_own(tmp_path):
    made = touch(tmp_path / "backups", 0, 7, 14, 21, 28)
    thin(tmp_path / "backups", 2, NOW, own=[p.name for p in (made[0], made[1], made[2])])
    assert names(tmp_path / "backups") == sorted(p.name for p in made if p != made[2])


# --- what can be saved of a damaged one ----------------------------------------------

def damaged(tmp_path, mark):
    """A database whose page with ``mark`` is lost."""
    path = tmp_path / "x.db"
    store = Store(str(path))
    for n in range(60):
        key = {0: "FIRST", 30: "MIDDLE", 59: "LAST"}.get(n, "k")
        store.set_state(f"{key}{n}", str(n) + key + "s" * 300)
        store.add_change(n, "house", f"c{n}", "1", "2", key, "c" * 300)
        store.outbox_add(f'{{"{key}": "{"o" * 300}"}}')
        store.add_battery("house", replace(demo_data.battery(NOW), ts=float(n)))
    store.close()
    if mark:
        overwrite(path, mark)
    return path


def test_salvage_takes_everything_it_can_read(tmp_path):
    found = backup.salvage(damaged(tmp_path, None))
    assert (len(found.state), len(found.changes), len(found.outbox)) == (60, 60, 60)
    assert found.state_complete and found.newest == 59.0
    assert found.changes[0] == (0.0, "house", "c0", "1", "2", "FIRST", "c" * 300)


def test_salvage_reads_around_a_lost_page(tmp_path):
    found = backup.salvage(damaged(tmp_path, b"30MIDDLE"))
    assert not found.state_complete and 30 < len(found.state) < 60
    assert "FIRST0" in found.state and "LAST59" in found.state
    assert len(found.changes) == len(found.outbox) == 60  # the other tables are whole


def test_salvage_uses_the_file_put_aside_only_if_that_was_cut_off(tmp_path):
    damaged(tmp_path, None).rename(tmp_path / "x.db.corrupt-5")
    assert backup.salvage(tmp_path / "x.db").state == {}  # it may be years old
    (tmp_path / "x.db.partial").write_bytes(b"")
    assert len(backup.salvage(tmp_path / "x.db").state) == 60


@pytest.mark.parametrize("what", ["garbage", "missing", "wrong schema"])
def test_salvage_never_raises(tmp_path, what):
    path = tmp_path / "x.db"
    if what == "garbage":
        path.write_bytes(b"no database " * 1000)
    elif what == "wrong schema":
        with closing(sqlite3.connect(path)) as db:
            db.executescript("CREATE TABLE state (k); CREATE TABLE changes (ts);"
                             "CREATE TABLE outbox (id, event); INSERT INTO outbox VALUES (1, 2)")
    found = backup.salvage(path)
    assert (found.state, found.changes, found.outbox, found.newest) == ({}, [], [], None)
    assert not found.state_complete


# --- putting one in place --------------------------------------------------------------

def test_put_aside_takes_the_wal_along_and_never_overwrites(tmp_path):
    db = tmp_path / "x.db"
    for n in range(2):
        for suffix in ("", "-wal", "-shm"):
            (tmp_path / f"x.db{suffix}").write_text(f"{n}{suffix}")
        assert backup.put_aside(str(db), NOW) == tmp_path / f"x.db.corrupt-{int(NOW) + n}"
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {
        f"x.db.corrupt-{int(NOW) + n}{suffix}": f"{n}{suffix}"
        for n in range(2) for suffix in ("", "-wal", "-shm")}


def test_put_aside_again_after_it_was_cut_off(tmp_path):
    """The file has gone, its WAL is still there: it must not meet the new database."""
    aside = tmp_path / "x.db.corrupt-5"
    aside.write_text("main")
    (tmp_path / "x.db-wal").write_text("wal")
    assert backup.put_aside(str(tmp_path / "x.db"), NOW) == aside
    assert names(tmp_path) == ["x.db.corrupt-5", "x.db.corrupt-5-wal"]


def newest_good(folder, stop):
    choice = backup.choose(backup.listed(folder, stop), stop)
    return choice and choice.source


def test_the_newest_by_name_that_is_good_is_chosen(tmp_path):
    folder = tmp_path / "backups"
    old, newer, newest = touch(folder, 7, 0, -400)
    database(tmp_path / "y.db")
    shutil.copy(tmp_path / "y.db", old)
    shutil.copy(tmp_path / "y.db", newest)  # its name is in the future; the clock may be old
    newer.write_bytes(b"no database " * 1000)
    assert newest_good(folder, never) == newest
    newest.write_bytes(b"")  # SQLite calls that a sound database
    assert newest_good(folder, never) == old
    old.unlink()
    assert newest_good(folder, never) is None
    assert newest_good(tmp_path / "away", never) is None


def test_a_backup_that_cannot_be_read_is_tried_twice_and_skipped(tmp_path, monkeypatch):
    older, newer = touch(tmp_path / "backups", 7, 0)
    asked = []

    def check(path, stop):
        asked.append(path)
        if path == newer:
            raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(backup, "check_backup", check)
    assert newest_good(tmp_path / "backups", never) == older
    assert asked == [newer, newer, older]
    with pytest.raises(sqlite3.OperationalError):  # stopped, not unreadable
        newest_good(tmp_path / "backups", lambda: True)


def holding(path, readings, pruned=0):
    """A database that has had so many readings, ``pruned`` of them removed since."""
    path.unlink(missing_ok=True)
    store = Store(str(path))
    for n in range(readings):
        store.add_battery("house", replace(demo_data.battery(NOW), ts=float(n)))
    if pruned:
        store.prune(40 * DAY_S, keep_days=1)
        left = store._db.execute("SELECT COUNT(*) FROM battery").fetchone()[0]
        assert left == readings - pruned
    store.close()


def choice_of(folder, own=()):
    """Which, how many readings the newer ones have that were passed over, and the damaged."""
    choice = backup.choose(backup.listed(folder, never), never, own)
    return choice.source, [f.readings for f in choice.newer], choice.damaged


def test_one_as_good_as_empty_is_the_last_choice(tmp_path):
    folder = tmp_path / "backups"
    oldest, old, small, empty = made = touch(folder, 21, 14, 7, 0)
    for path, readings in zip(made, (300, 290, 20, 0), strict=True):
        holding(path, readings)
    assert [f.path for f in backup.listed(folder, never)] == [empty, small, old, oldest]
    assert choice_of(folder) == (old, [0, 20], set())
    for path in (old, oldest):  # better than nothing
        path.write_bytes(b"no database " * 1000)
    assert choice_of(folder) == (small, [0], set())


def test_its_own_come_first_whatever_they_have(tmp_path):
    folder = tmp_path / "backups"
    long, own, newer, other = made = touch(folder, 21, 14, 7, 0)
    for path, readings in zip(made, (300, 20, 1, 5), strict=True):
        holding(path, readings)
    names = [own.name, newer.name]
    assert choice_of(folder, names) == (newer, [5], set())
    newer.write_bytes(b"no database " * 1000)
    assert choice_of(folder, names) == (own, [5], {newer})
    own.write_bytes(b"")
    assert choice_of(folder, names) == (long, [5], {newer, own})


def test_readings_that_were_removed_still_count(tmp_path):
    folder = tmp_path / "backups"
    old, new = touch(folder, 7, 0)
    holding(old, 300)
    holding(new, 310, pruned=310)
    assert newest_good(folder, never) == new
    assert backup.listed(folder, never)[0].readings == 310


@pytest.mark.parametrize("failures", [1, 2])
def test_readings_that_cannot_be_counted_at_once_are_counted_again(
        tmp_path, monkeypatch, failures):
    [path] = touch(tmp_path / "backups", 7)
    holding(path, 5)
    left, real = [failures], backup._open

    def _open(path, stop):
        if left[0]:
            left[0] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(path, stop)

    monkeypatch.setattr(backup, "_open", _open)
    [found] = backup.listed(path.parent, never)
    assert found.readings == (5 if failures == 1 else None)


def test_a_shorter_history_that_is_not_far_shorter_is_no_reason(tmp_path):
    folder = tmp_path / "backups"
    old, new = touch(folder, 7, 0)
    holding(old, 300)
    holding(new, 30)
    assert newest_good(folder, never) == new


def restored(tmp_path):
    """A damaged database and a good source."""
    path = database(tmp_path / "x.db", days=20)
    damage(path)
    source = tmp_path / "source.db"
    store = Store(str(source))
    store.set_state("from", "backup")
    store._db.execute("PRAGMA journal_mode=DELETE")  # as make() leaves it
    store.close()
    return path, source, Path(path).read_bytes()


def test_restore_puts_a_copy_in_place(tmp_path):
    path, source, was = restored(tmp_path)
    given = []

    def fill(store, aside):
        given.append((store.get_state("from"), aside, Path(path).read_bytes() == was))
        store.set_state("more", "1")

    aside = backup.restore(path, source, never, now=NOW, fill=fill)
    assert given == [("backup", aside, True)]  # before the old one was touched
    assert aside.read_bytes() == was
    assert names(tmp_path) == ["source.db", "x.db", aside.name]
    with closing(Store(path)) as store:
        assert store.states() == {"from": "backup", "more": "1"}
    with closing(Store(str(source))) as store:
        assert store.states() == {"from": "backup"}


def test_restore_without_a_source_makes_an_empty_one(tmp_path):
    path, _, _ = restored(tmp_path)
    backup.restore(path, None, never, now=NOW, fill=lambda store, aside: store.put({"a": "b"}))
    with closing(Store(path)) as store:
        assert store.states() == {"a": "b"} and store.devices_in("battery") == []


def test_restore_takes_a_source_with_its_wal(tmp_path):
    path, source, _ = restored(tmp_path)
    with closing(Store(str(source))) as writer:
        writer.set_state("from", "wal")
        backup.restore(path, source, never, now=NOW)
    with closing(Store(path)) as store:
        assert store.get_state("from") == "wal"


@pytest.mark.parametrize("fault", ["space", "copy", "check", "fill", "stop", "sync"])
def test_a_restore_that_fails_changes_nothing(tmp_path, monkeypatch, fault):
    path, source, was = restored(tmp_path)
    fill = None

    def fails(*args, **kwargs):
        raise OSError("a fault")

    stop = never
    if fault == "space":
        usage = namedtuple("usage", "total used free")
        monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(0, 0, 1000))
    elif fault == "copy":
        source.write_bytes(b"no database " * 1000)
    elif fault == "check":
        monkeypatch.setattr(backup, "quick_check", lambda path, stop: "row 3 missing")
    elif fault == "fill":
        fill = fails
    elif fault == "sync":
        monkeypatch.setattr(os, "fsync", fails)
    else:
        def stop():
            return True
    with pytest.raises((OSError, sqlite3.Error)):
        backup.restore(path, source, stop, now=NOW, fill=fill)
    assert names(tmp_path) == ["source.db", "x.db"] and Path(path).read_bytes() == was


def test_second_look(tmp_path):
    path = database(tmp_path / "x.db", days=20)
    assert backup.second_look(path, never) is None
    damage(path)
    assert backup.second_look(path, never)
    (tmp_path / "x.db").write_bytes(b"no database " * 1000)
    assert "not a database" in backup.second_look(path, never)


def test_second_look_finds_what_the_quick_check_does_not(tmp_path):
    """An index with a wrong value for a row."""
    path = str(tmp_path / "x.db")
    with closing(Store(path)) as store:
        store.add_event(1.0, "", "k", "info", "note", "")
        store._db.execute("PRAGMA writable_schema=ON")
        store._db.execute("UPDATE sqlite_master SET sql = "
                          "'CREATE INDEX events_ts ON events (ts + 5)' "
                          "WHERE name = 'events_ts'")
        store._db.commit()
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO events VALUES (2, '', '', '', '', '')")
        db.execute("PRAGMA writable_schema=ON")
        db.execute("UPDATE sqlite_master SET sql = 'CREATE INDEX events_ts ON events (ts)' "
                   "WHERE name = 'events_ts'")
        db.commit()
    assert quick_check(path, never) is None
    assert backup.second_look(path, never)


def test_a_second_look_that_cannot_read_is_no_damage(tmp_path, monkeypatch):
    path = database(tmp_path / "x.db")

    def quick_check(path, stop, full=False):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(backup, "quick_check", quick_check)
    with pytest.raises(sqlite3.OperationalError):
        backup.second_look(path, never)


def test_tidy_removes_damaged_files_only_when_space_is_short(tmp_path, monkeypatch):
    db = tmp_path / "x.db"
    for name in ("x.db", "x.db.partial", "x.db.before-restore-1", "x.db.corrupt-notes"):
        (tmp_path / name).write_bytes(b"")
    for n in (9, 10, 11, 12):
        (tmp_path / f"x.db.corrupt-{n}").write_bytes(b"x")
    (tmp_path / "x.db.corrupt-9-wal").write_bytes(b"")
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(0, 0, 500_000_000))
    backup.tidy(str(db))
    assert "x.db.partial" not in names(tmp_path) and "x.db.corrupt-9" in names(tmp_path)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(0, 0, 499_999_999))
    backup.tidy(str(db))
    assert names(tmp_path) == ["x.db", "x.db.before-restore-1", "x.db.corrupt-12",
                               "x.db.corrupt-notes"]


def test_tidy_makes_the_space_that_a_copy_needs(tmp_path, monkeypatch):
    """The oldest first, and only as many as that takes."""
    db = tmp_path / "x.db"
    db.write_bytes(b"")
    for n in (9, 10, 11, 12):
        (tmp_path / f"x.db.corrupt-{n}").write_bytes(b"x" * 800)
    usage = namedtuple("usage", "total used free")
    needs = 2_600_000_000

    def free(_path):
        gone = 4 - len(list(tmp_path.glob("*.corrupt-*")))
        return usage(0, 0, needs - 1000 + 800 * gone)

    monkeypatch.setattr(backup.shutil, "disk_usage", free)
    backup.tidy(str(db))
    assert len(names(tmp_path)) == 5
    monkeypatch.setattr(backup, "_space_needed", lambda path: needs)
    backup.tidy(str(db), db, tmp_path / "backups")
    assert names(tmp_path) == ["x.db", "x.db.corrupt-11", "x.db.corrupt-12"]


def test_tidy_deletes_nothing_if_that_does_not_make_enough_space(tmp_path, monkeypatch):
    """Those files can hold readings that nothing else has."""
    db = tmp_path / "x.db"
    db.write_bytes(b"")
    for n in (9, 10, 11, 12):
        (tmp_path / f"x.db.corrupt-{n}").write_bytes(b"x" * 1000)
    (tmp_path / "x.db.corrupt-10-wal").write_bytes(b"x" * 500)
    usage = namedtuple("usage", "total used free")

    def free(_path):
        left = sum(p.stat().st_size for p in tmp_path.glob("*.corrupt-*"))
        return usage(0, 0, start + 4500 - left)

    monkeypatch.setattr(backup.shutil, "disk_usage", free)
    monkeypatch.setattr(backup, "_space_needed", lambda path: needs)
    low = backup.LOW_SPACE_BYTES
    # all but the newest are 3500 bytes; one too few, for the copy or without one
    start, needs = 10 * low, 10 * low + 3501
    backup.tidy(str(db), db)
    start = low - 3501
    backup.tidy(str(db))
    assert len(names(tmp_path)) == 6
    # too few for LOW_SPACE_BYTES, but the copy fits: only what that takes
    start, needs = low - 4000, low - 3000
    backup.tidy(str(db), db)
    assert names(tmp_path) == ["x.db", "x.db.corrupt-10", "x.db.corrupt-10-wal",
                               "x.db.corrupt-11", "x.db.corrupt-12"]
    # exactly enough
    start, needs = 10 * low, 10 * low + 3500
    backup.tidy(str(db), db)
    assert names(tmp_path) == ["x.db", "x.db.corrupt-12"]


def test_tidy_deletes_nothing_for_a_copy_on_another_disk(tmp_path, monkeypatch):
    db, folder = tmp_path / "x.db", tmp_path / "stick"
    db.write_bytes(b"")
    folder.mkdir()
    for n in (9, 10):
        (tmp_path / f"x.db.corrupt-{n}").write_bytes(b"")
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda p: usage(0, 0, 10**9))
    monkeypatch.setattr(backup, "_space_needed", lambda path: 10**10)
    real = backup.Path.stat
    monkeypatch.setattr(backup.Path, "stat", lambda self, **kw: (
        namedtuple("stat", "st_dev st_mode")(-1, real(self, **kw).st_mode)
        if self == folder else real(self, **kw)))
    backup.tidy(str(db), db, folder)
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 2


def test_a_file_put_aside_with_a_clock_that_went_back_is_the_newest(tmp_path):
    db = tmp_path / "x.db"
    (tmp_path / f"x.db.corrupt-{int(NOW) + 500}").write_bytes(b"old")
    db.write_bytes(b"new")
    aside = backup.put_aside(str(db), NOW)
    assert backup.files_put_aside(str(db))[0] == aside and aside.read_bytes() == b"new"
