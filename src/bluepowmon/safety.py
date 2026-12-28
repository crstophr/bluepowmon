"""A small file beside the database for the time in which that cannot be written.

It holds the mode and the other options, which are newer than those in the database. And that it
is there tells the next start that a cell may have been cold since the database was last written.
So such a start takes the cold state of every battery for unknown, whatever is in the file and
in the database, and also if the file cannot be read: the file can only make it more careful.

The service writes it when it goes on without the database, and again when an option changes
(Service.keep_safe). It is removed only when the database in use has the facts. The id of the
file is saved with them, so the options of one that could not be removed are not used again.
It is also emptied then, for a start that cannot ask the database.
"""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bluepowmon.store import Store

log = logging.getLogger(__name__)

FOLDER_SYNC = os.name != "nt"  # Windows cannot sync a folder

OPTIONS_KEY = "options"  # state key: {target: {option: value}}
DONE_KEY = "safety_done"  # state key: the id of the last file whose options were taken over


@dataclass(frozen=True)
class Kept:
    """options: all saved options, None if the run did not know them; then ``changes`` are
    those it changed, with None for one that was removed. id: that of the file; None if it
    could not be read, and then there are no options. batteries: the keys of the cold state
    of those that the run looked after. The next start may not have them in its config, and
    the database may not know them. base: the id of the file that was there when the run began
    without its database; that knows if it had taken over its options. Then only those in
    ``since`` are new: the changes made after it, as in ``changes``."""

    options: Mapping[str, Any] | None = None
    changes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    batteries: tuple[str, ...] = ()
    id: str | None = field(default=None, compare=False)
    base: str | None = None
    since: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def rows(self, saved: Mapping[str, str]) -> dict[str, str]:
        """What to write into a database that has the states ``saved``. Nothing about the cold
        state, see above."""
        if self.id is None:
            return {}
        rows = {DONE_KEY: self.id}
        done = saved.get(DONE_KEY)
        if done == self.id:
            return rows
        outdated = self.base is not None and done == self.base
        changes = self.since if outdated else self.changes
        if self.options is not None and not outdated:
            rows[OPTIONS_KEY] = json.dumps(self.options)
        elif changes:
            options = _table(saved.get(OPTIONS_KEY))
            for target, changed in changes.items():
                own = options.get(target)
                own = {**(own if isinstance(own, dict) else {}), **changed}
                options[target] = {k: v for k, v in own.items() if v is not None}
            rows[OPTIONS_KEY] = json.dumps({t: o for t, o in options.items() if o})
        return rows

    @property
    def changed(self) -> set[tuple[str, str]]:
        return _keys(self.changes)

    @property
    def changed_since(self) -> set[tuple[str, str]]:
        return _keys(self.since)


def _keys(changes: Mapping[str, Mapping[str, Any]]) -> set[tuple[str, str]]:
    return {(target, key) for target, own in changes.items() for key in own}


def _is_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]+", value) is not None


def _is_changes(value: object) -> bool:
    return isinstance(value, dict) and all(isinstance(own, dict) for own in value.values())


def _table(text: str | None) -> dict[str, Any]:
    try:
        found = json.loads(text or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _parse(data: bytes) -> Kept:
    """ValueError if it makes no sense."""
    found = json.loads(data)
    if not isinstance(found, dict):
        raise ValueError("not a table")
    id_, options, changes = (found.get(k) for k in ("id", "options", "changes"))
    if not _is_id(id_):
        raise ValueError("no valid id")
    batteries = found.get("batteries", [])
    if not isinstance(batteries, list) or not all(
            isinstance(key, str) and key.isprintable() for key in batteries):
        raise ValueError("no valid batteries")
    base, since = found.get("base"), found.get("since", {})
    if not (options is None or isinstance(options, dict)) or not _is_changes(changes) or (
            not _is_changes(since)) or not (base is None or _is_id(base)):
        raise ValueError("no valid options")
    return Kept(options, changes, tuple(batteries), id_, base, since)


class Sidecar:
    def __init__(self, db_path: str) -> None:
        self.path = Path(db_path + ".safety")

    def read(self) -> Kept | None:
        """None only if there is none."""
        try:
            return _parse(self.path.read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as exc:
            log.warning("%s cannot be read, so the options are those in the database, without "
                        "the latest changes: %r", self.path, exc)
            return Kept()

    @property
    def exists(self) -> bool:
        return os.path.exists(self.path)

    def write(self, facts: Kept) -> str:
        """All of it, and on the disk. Returns its id. On a failure the old one is still
        there, or the new one is but may be gone after a power cut."""
        id_ = uuid.uuid4().hex
        data = json.dumps({
            "id": id_, "options": facts.options, "changes": facts.changes,
            "batteries": facts.batteries,
            **({} if facts.base is None else {"base": facts.base, "since": facts.since}),
        }).encode()
        partial = Path(f"{self.path}.partial")
        try:
            with open(partial, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(partial, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                partial.unlink(missing_ok=True)
            raise
        self._sync_folder()
        return id_

    def remove(self) -> bool:
        """Only when a database has the facts and the id. Never raises. False if it is still
        there; then without its options, if that much can be done."""
        try:
            self._unlink()
        except OSError as exc:
            log.warning("%s could not be removed: %s", self.path, exc)
            self._empty()
            return False
        with contextlib.suppress(OSError):  # if it comes back, the database knows its id
            self._sync_folder()
        return True

    def _empty(self) -> None:
        """In place: whoever may not remove a file may often write it. Cut off half-way it
        cannot be read, which is safe too."""
        with contextlib.suppress(OSError, ValueError):
            kept = _parse(self.path.read_bytes())
            if kept.options is None and not kept.changes:
                return
            with open(self.path, "r+b") as f:
                f.truncate(0)
                f.write(json.dumps({"id": kept.id, "options": None, "changes": {},
                                    "batteries": kept.batteries}).encode())
                f.flush()
                os.fsync(f.fileno())

    def _unlink(self) -> None:
        self.path.unlink(missing_ok=True)

    def _sync_folder(self) -> None:
        if not FOLDER_SYNC:
            return
        fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):  # this file system cannot
                raise
        finally:
            os.close(fd)


def take_over(store: Store, sidecar: Sidecar, kept: Kept,
              unknown: Callable[[Iterable[str]], Mapping[str, str | None]]) -> None:
    """At a start, before anything reads the database: put into it that the cold state is not
    known, and the options that an earlier run kept. unknown: gives the states for the first,
    also for the batteries to which the states with these keys belong. Raises only if the
    database does; then the file stays."""
    log.warning("the last run ended without its database (there is %s): charging is held until "
                "the batteries are seen warm", sidecar.path)
    saved = store.states()
    store.put({**unknown([*saved, *kept.batteries]), **kept.rows(saved)})
    sidecar.remove()
