"""Copies of the database, and the check that makes them trustworthy."""
import os
import sqlite3
from collections import namedtuple
from contextlib import closing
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
    thin(folder, 2, NOW)
    assert names(folder) == sorted([made[0].name, made[1].name, "notes.txt"])


def test_thin_never_removes_the_last_one(tmp_path):
    [only] = touch(tmp_path / "backups", 30)
    thin(tmp_path / "backups", 0, NOW)
    assert names(only.parent) == [only.name]
