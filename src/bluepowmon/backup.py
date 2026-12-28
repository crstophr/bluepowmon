"""Copies of the database that are known to be good, and putting one in its place.

Everything here can take minutes with a database of a year, so it belongs in a thread.
Each step opens a connection of its own, never the one of :class:`bluepowmon.store.Store`.
``stop`` is asked all the time; when it says True, the step ends at once with
sqlite3.OperationalError.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import sqlite3
from collections.abc import Callable, Collection
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from bluepowmon.store import (
    DatabaseDamaged,
    NeedsConversion,
    Store,
    complete,
    files_put_aside,
    is_corrupt,
    is_corrupt_code,
    is_missing,
    open_store,
    remove_partial,
)

log = logging.getLogger(__name__)

DAY_S = 86400
FAR_FEWER = 10  # times fewer readings than another backup: as good as empty
SPARE_BYTES = 200_000_000  # to leave free beside the copy
LOW_SPACE_BYTES = 500_000_000  # damaged files are deleted below this, or what a copy needs
STOP_CHECK_STEPS = 10_000  # SQLite instructions between two looks at ``stop``
_NAME = re.compile(r"bluepowmon-(\d{8}-\d{6})\.db")
_TIME = "%Y%m%d-%H%M%S"


class Damaged(Exception):
    """The database itself failed the check; the text says what is wrong."""


def _open(path: str | Path, stop: Callable[[], bool]) -> sqlite3.Connection:
    """For reading only. Never creates the file."""
    # as_uri() escapes characters such as # and ? that would end the path
    db = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True)
    db.set_progress_handler(stop, STOP_CHECK_STEPS)
    return db


def quick_check(path: str | Path, stop: Callable[[], bool], full: bool = False) -> str | None:
    """What is wrong with the database, None if it is good. Raises if that cannot be
    told, for example because the file cannot be read. It is about the structure of the
    file, not about the values in it. full: also whether the indexes match, which takes
    much longer."""
    check = "integrity_check" if full else "quick_check"
    try:
        with closing(_open(path, stop)) as db:
            text = db.execute(f"PRAGMA {check}(1)").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        if is_corrupt(exc):
            return str(exc)
        raise
    if text == "ok":
        return None
    # a page that could not be read is a line of the result too, not an exception
    code = re.search(r"error code=(\d+)", text)
    if code and not is_corrupt_code(int(code[1])):
        raise sqlite3.OperationalError(text)
    return text


def second_look(path: str, stop: Callable[[], bool]) -> str | None:
    """Judge a database again that seemed to be damaged, before it is given up: from the
    disk, not from memory, and more thoroughly. It must not be open anywhere else here.
    Answers and raises as quick_check does."""
    for suffix in ("", "-wal"):
        with contextlib.suppress(OSError):
            _sync(Path(path + suffix), os.O_RDWR, forget=True)
    try:
        open_store(path, convert=False).close()
    except DatabaseDamaged as exc:
        return str(exc)
    except NeedsConversion:
        pass
    return quick_check(path, stop) or quick_check(path, stop, full=True)


def file_name(now: float) -> str:
    return f"bluepowmon-{datetime.fromtimestamp(now, UTC).strftime(_TIME)}.db"


def taken_at(path: Path) -> float | None:
    """When the backup was made, by its name; None if it is not one."""
    match = _NAME.fullmatch(path.name)
    try:
        return datetime.strptime(match[1], _TIME).replace(tzinfo=UTC).timestamp() if match else None
    except ValueError:  # digits that are no date
        return None


def from_future(path: Path, now: float) -> bool:
    """Whether its name comes from a clock that was wrong."""
    taken = taken_at(path)
    return taken is not None and taken > now + DAY_S


def by_name(folder: Path) -> list[Path]:
    """The backups, the newest first, whatever the clock says now."""
    if not folder.is_dir():
        return []
    found = [p for p in folder.iterdir() if taken_at(p) is not None and p.is_file()]
    return sorted(found, key=lambda p: p.name, reverse=True)


def any_in(folder: Path) -> bool:
    """OSError if the folder is there but cannot be read."""
    return bool(by_name(folder))


def existing(folder: Path, now: float) -> list[Path]:
    """The backups, the newest first, by name. Those from the future come last."""
    return sorted(by_name(folder), key=lambda p: from_future(p, now))


def thin(folder: Path, keep: int, now: float, own: Collection[str]) -> None:
    """Remove all but the first ``keep`` of existing(), at least one. For after a good backup.
    own: the names that count and may be removed. The others are of another database, and
    can hold readings that this one does not have."""
    found = [p for p in existing(folder, now) if p.name in own]
    for path in found[max(keep, 1):]:
        path.unlink()
        log.info("old backup removed: %s", path)


def _sync(path: Path, flags: int, forget: bool = False) -> None:
    """forget: also drop what memory holds of it, so that the next read is from the disk."""
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
        if forget and hasattr(os, "posix_fadvise"):  # not on Windows
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)


def _space_needed(db_path: str | Path) -> int:
    """For a copy of the database."""
    size = os.path.getsize(db_path)
    with contextlib.suppress(FileNotFoundError):
        size += os.path.getsize(f"{db_path}-wal")
    return int(size * 1.2) + SPARE_BYTES


def check_space(db_path: str | Path, folder: Path) -> None:
    """OSError if there is not enough for a copy of the database in the folder."""
    needed, free = _space_needed(db_path), shutil.disk_usage(folder).free
    if free < needed:
        raise OSError(f"{folder} has {free / 1e6:.0f} MB free, a copy needs {needed / 1e6:.0f}")


def _copy(source: str | Path, partial: Path, stop: Callable[[], bool]) -> None:
    """A copy of the database, also of what is still in its WAL, that has passed its check."""
    with closing(_open(source, stop)) as db:
        db.execute("VACUUM INTO ?", (str(partial),))
    _sync(partial, os.O_RDWR, forget=True)  # Windows syncs only what is open for writing
    if (wrong := quick_check(partial, stop)) is not None:
        raise OSError(f"the copy failed its check: {wrong}")


def make(db_path: str, folder: Path, now: float, stop: Callable[[], bool]) -> Path:
    """Check the database, copy it into ``folder`` and check the copy, which gets its name
    only then. On any failure no new file is left and the old ones are untouched. ``Damaged``
    is only about the database, not about the copy, and is found also without space for one."""
    if (wrong := quick_check(db_path, stop)) is not None:
        raise Damaged(wrong)
    folder.mkdir(parents=True, exist_ok=True)
    # only our own (with SQLite's journal of it): the folder can be one that others use
    for left in folder.glob("bluepowmon-*.db.partial*"):
        left.unlink()
    check_space(db_path, folder)
    path = folder / file_name(now)
    partial = folder / f"{path.name}.partial"
    try:
        _copy(db_path, partial, stop)
        os.replace(partial, path)
    except BaseException:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise
    with contextlib.suppress(OSError):  # not every system can sync a folder
        _sync(folder, os.O_RDONLY)
    return path


# --- a damaged database -------------------------------------------------------------

@dataclass
class Salvaged:
    """What could be read of a damaged database, besides its readings."""

    state: dict[str, str] = field(default_factory=dict)
    state_complete: bool = False  # as far as can be told
    changes: list[tuple] = field(default_factory=list)  # ts, target, key, old, new, result, detail
    outbox: list[str] = field(default_factory=list)
    newest: float | None = None  # time of the newest reading


def _rows(db: sqlite3.Connection, table: str, columns: str) -> tuple[list[tuple], bool]:
    """What can be read of a table, and whether that is all: from both ends up to the
    damage."""
    found: dict[int, tuple] = {}
    for order in ("", " DESC"):
        try:
            for row in db.execute(f"SELECT rowid, {columns} FROM {table} ORDER BY rowid{order}"):
                found[row[0]] = row[1:]
        except sqlite3.Error as exc:
            log.warning("%s cannot be read completely: %s", table, exc)
        else:
            return [found[key] for key in sorted(found)], True
    return [found[key] for key in sorted(found)], False


def salvage(path: str | Path) -> Salvaged:
    """Never raises an error of the database or the disk."""
    found, db_path = Salvaged(), str(path)
    try:
        if is_missing(db_path):
            # only if restore() was cut off after putting it aside: an older one is out of date
            if is_missing(db_path + ".partial") or not (aside := files_put_aside(db_path)):
                return found
            path = aside[0]
        with closing(_open(path, lambda: False)) as db:
            db.text_factory = lambda raw: raw.decode(errors="replace")
            state, found.state_complete = _rows(db, "state", "key, value")
            found.state = {k: v for k, v in state if isinstance(k, str) and isinstance(v, str)}
            found.changes = [
                row for row in _rows(db, "changes", "ts, target, key, old, new, result, detail")[0]
                if isinstance(row[0], int | float) and all(isinstance(v, str) for v in row[1:])]
            found.outbox = [e for e, in _rows(db, "outbox", "event")[0] if isinstance(e, str)]
            for table in ("battery", "charger"):
                with contextlib.suppress(sqlite3.Error):
                    newest = db.execute(f"SELECT MAX(ts) FROM {table}").fetchone()[0]
                    if isinstance(newest, int | float):
                        found.newest = max(newest, found.newest or newest)
    except (sqlite3.Error, OSError) as exc:
        log.warning("nothing more can be saved of %s: %s", path, exc)
    return found


def _free_name(db_path: str, now: float, label: str) -> Path:
    # later than the others, whatever the clock says: by this the newest is known
    stamp = max([int(now), *(put_aside_at(p) + 1 for p in files_put_aside(db_path)[:1])])
    while any(os.path.exists(f"{db_path}.{label}-{stamp}{end}") for end in ("", "-wal", "-shm")):
        stamp += 1
    return Path(f"{db_path}.{label}-{stamp}")


def put_aside_at(path: Path) -> int:
    """The time in the name of one of files_put_aside()."""
    return int(path.name.rpartition("-")[2])


def _next_aside(db_path: str, now: float, label: str) -> Path:
    """Where put_aside will put the database, or has put it before it was cut off."""
    free = _free_name(db_path, now, label)
    return next(iter(files_put_aside(db_path)), free) if is_missing(db_path) else free


def kept_as(db_path: str, aside: Path) -> Path | None:
    """For ``fill`` of restore(): where the old database will be; None if it is missing."""
    return None if is_missing(db_path) and is_missing(str(aside)) else aside


def put_aside(db_path: str, now: float, label: str = "corrupt") -> Path:
    """Rename the database with its WAL. If it has gone already, because this was cut off,
    only what is left of it."""
    free, aside = _free_name(db_path, now, label), _next_aside(db_path, now, label)
    if aside == free and not is_missing(db_path):
        os.replace(db_path, aside)
    # after it, so that a file without its WAL is never taken for the whole
    for suffix in ("-wal", "-shm"):  # never let a stale WAL meet the new file
        if os.path.exists(db_path + suffix):
            taken = os.path.exists(f"{aside}{suffix}")
            os.replace(db_path + suffix, f"{free if taken else aside}{suffix}")
    return aside


def candidates(folder: Path) -> list[Path]:
    """by_name(), and none if the folder cannot be read."""
    try:
        return by_name(folder)
    except OSError as exc:
        log.warning("cannot look for backups in %s: %s", folder, exc)
        return []


def check_backup(path: Path, stop: Callable[[], bool]) -> str | None:
    """As quick_check, for a file that is to take the place of the database: an empty file
    is a sound database to SQLite."""
    if (wrong := quick_check(path, stop)) is not None:
        return wrong
    with closing(_open(path, stop)) as db:
        found = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'state'").fetchone()
    return None if found else "it is not a database of this program"


@dataclass(frozen=True)
class Found:
    """A backup, not checked yet."""

    path: Path
    readings: int | None  # that its database has ever had; None = cannot be told

    def as_good_as_empty(self, others: Collection[Found]) -> bool:
        """Beside one of ``others``: probably of a new database, made after that one was
        lost."""
        return self.readings is not None and any(
            self.readings * FAR_FEWER < (o.readings or 0) for o in others)


@dataclass(frozen=True)
class Choice:
    """Which backup is to take the place of the database."""

    source: Path
    newer: list[Found]  # than that one, and not used, though nothing is known against them
    ours: bool  # the source is of the same database
    damaged: set[Path]  # of those that were looked at


def _readings(path: Path, stop: Callable[[], bool]) -> int | None:
    """Also those that were removed later, of which the summaries tell. The counts are made
    in the indexes, so this is quick beside the check, which reads the whole file."""
    for _ in range(2):  # an error in reading can pass
        counts = []
        try:
            with closing(_open(path, stop)) as db:
                for table in ("battery", "charger"):
                    counts.append(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                    counts.append(
                        db.execute(f"SELECT TOTAL(n) FROM {table}_hourly").fetchone()[0])
        except (sqlite3.Error, OSError) as exc:
            if stop():
                raise
            error = exc
        else:
            return int(sum(counts))
    log.warning("the readings in the backup %s cannot be counted: %s", path, error)
    return None


def listed(folder: Path, stop: Callable[[], bool]) -> list[Found]:
    """All backups, the newest first by their names. The clock is not asked: it may be old at
    the start."""
    return [Found(path, _readings(path, stop)) for path in candidates(folder)]


def _in_turn(found: list[Found], own: Collection[str]) -> list[Found]:
    """The order in which to try them: the newest first, but before all others those of the
    same database, and last those that are as good as empty beside another."""
    ours = [f for f in found if f.path.name in own]
    return [*ours, *sorted((f for f in found if f not in ours),
                           key=lambda f: f.as_good_as_empty(found))]


def likely(found: list[Found], own: Collection[str] = ()) -> Path | None:
    """What choose() takes if that is good."""
    return next((f.path for f in _in_turn(found, own)), None)


def choose(found: list[Found], stop: Callable[[], bool],
           own: Collection[str] = ()) -> Choice | None:
    """The newest good one of the same database, if any is known to be: ``own`` has their
    names. What is in older ones of another was not in use before either. Otherwise the
    newest good one that is not as good as empty beside another good one. found: listed()."""
    good: dict[Path, bool] = {}

    def passes(f: Found) -> bool:
        if f.path not in good:
            good[f.path] = is_good(f.path, stop)
        return good[f.path]

    while left := [f for f in found if good.get(f.path, True)]:
        first = _in_turn(left, own)[0]
        if not passes(first):
            continue
        ours = first.path.name in own
        newer = [f for f in left if f.path.name > first.path.name]
        # one that is damaged itself is no reason to pass over others
        if newer and not ours and not passes(max(left, key=lambda f: f.readings or 0)):
            continue
        return Choice(first.path, newer, ours, {path for path, ok in good.items() if not ok})
    return None


def is_good(path: Path, stop: Callable[[], bool]) -> bool:
    """Whether it passes the check. If not, the log says why."""
    for _ in range(2):  # an error in reading can pass
        try:
            wrong = check_backup(path, stop)
        except (sqlite3.Error, OSError) as exc:
            if stop():
                raise
            wrong = f"it cannot be read: {exc}"
        else:
            break
    if wrong is not None:
        log.warning("the backup %s cannot be used: %s", path, wrong)
    return wrong is None


def saved_state(path: Path, key: str, stop: Callable[[], bool]) -> str | None:
    """What a backup has under this key; None if it has nothing there."""
    with closing(_open(path, stop)) as db:
        row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def restore(db_path: str, source: Path | None, stop: Callable[[], bool], *, now: float,
            label: str = "corrupt",
            fill: Callable[[Store, Path], None] | None = None) -> Path:
    """Put a copy of ``source``, or without one an empty database, in place of the database.
    Returns where that was put. Nobody else may have it open.

    The new one is complete, checked and on the disk before the old one is touched; until
    then a failure changes nothing. ``fill`` gets it before that, and the path where the old
    one will be."""
    partial = Path(db_path + ".partial")
    try:
        remove_partial(str(partial))
        if source is not None:
            check_space(source, partial.parent)
            _copy(source, partial, stop)
        complete(str(partial), lambda store: fill and fill(store, _next_aside(db_path, now, label)))
        _give_to_owner(partial)
        if stop():
            raise sqlite3.OperationalError("interrupted")
        aside = put_aside(db_path, now, label)
        os.replace(partial, db_path)
    except BaseException:
        with contextlib.suppress(OSError):
            remove_partial(str(partial))
        raise
    with contextlib.suppress(OSError):  # not every system can sync a folder
        _sync(partial.parent, os.O_RDONLY)
    return aside


def _give_to_owner(path: Path) -> None:
    """As root: to the owner of its directory, or the service could not write it."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        owner = path.parent.stat()
        os.chown(path, owner.st_uid, owner.st_gid)


def tidy(db_path: str, source: Path | None = None, folder: Path | None = None) -> None:
    """Remove what a restore that was cut off left. And, if the disk has less than
    LOW_SPACE_BYTES, or less than a copy of ``source`` in ``folder`` needs, the oldest of the
    damaged files until it has that. None if all of them would not be enough: they can hold
    readings that nothing else has. Never the newest, for the same reason."""
    remove_partial(db_path + ".partial")
    parent, copy = Path(db_path).parent, 0
    if source is not None:
        folder = parent if folder is None or not folder.is_dir() else folder
        with contextlib.suppress(FileNotFoundError):
            if folder.stat().st_dev == parent.stat().st_dev:  # or it would not help
                copy = _space_needed(source)
    old = [[p for end in ("", "-wal", "-shm") if (p := Path(f"{path}{end}")).exists()]
           for path in reversed(files_put_aside(db_path, "corrupt")[1:])]
    possible = shutil.disk_usage(parent).free + sum(
        p.stat().st_size for files in old for p in files)
    # if it cannot be as much as we want, then at least the copy
    needed = next((n for n in (max(LOW_SPACE_BYTES, copy), copy) if n <= possible), 0)
    for files in old:
        if shutil.disk_usage(parent).free >= needed:
            return
        for path in files:
            path.unlink(missing_ok=True)
        log.warning("little space is left; old damaged database removed: %s", files[0])
