"""Copies of the database that are known to be good.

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
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from bluepowmon.store import is_corrupt, is_corrupt_code

log = logging.getLogger(__name__)

DAY_S = 86400
SPARE_BYTES = 200_000_000  # to leave free beside the copy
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


def quick_check(path: str | Path, stop: Callable[[], bool]) -> str | None:
    """What is wrong with the database, None if it is good. Raises if that cannot be
    told, for example because the file cannot be read."""
    try:
        with closing(_open(path, stop)) as db:
            text = db.execute("PRAGMA quick_check(1)").fetchone()[0]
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


def existing(folder: Path, now: float) -> list[Path]:
    """The backups, the newest first, by name. Those from the future come last."""
    if not folder.is_dir():
        return []
    found = [p for p in folder.iterdir() if taken_at(p) is not None and p.is_file()]
    found.sort(key=lambda p: p.name, reverse=True)
    return sorted(found, key=lambda p: from_future(p, now))


def thin(folder: Path, keep: int, now: float) -> None:
    """Remove all but the first ``keep`` of existing(), at least one. For after a good backup."""
    for path in existing(folder, now)[max(keep, 1):]:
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


def _check_space(db_path: str, folder: Path) -> None:
    size = os.path.getsize(db_path)
    with contextlib.suppress(FileNotFoundError):
        size += os.path.getsize(db_path + "-wal")
    needed, free = int(size * 1.2) + SPARE_BYTES, shutil.disk_usage(folder).free
    if free < needed:
        raise OSError(f"{folder} has {free / 1e6:.0f} MB free, a backup needs {needed / 1e6:.0f}")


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
    _check_space(db_path, folder)
    path = folder / file_name(now)
    partial = folder / f"{path.name}.partial"
    try:
        with closing(_open(db_path, stop)) as db:
            db.execute("VACUUM INTO ?", (str(partial),))
        _sync(partial, os.O_RDWR, forget=True)  # Windows syncs only what is open for writing
        if (wrong := quick_check(partial, stop)) is not None:
            raise OSError(f"the copy failed its check: {wrong}")
        os.replace(partial, path)
    except BaseException:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise
    with contextlib.suppress(OSError):  # not every system can sync a folder
        _sync(folder, os.O_RDONLY)
    return path
