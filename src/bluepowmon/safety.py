"""A small file beside the database for the time in which that cannot be written.

It holds the mode and the other options, which are newer than those in the database. And that it
is there tells the next start that a cell may have been cold since the database was last written.
So such a start takes the cold state of every battery for unknown, whatever is in the file and
in the database, and also if the file cannot be read: the file can only make it more careful.

The service writes it when it goes on without the database, and again when an option changes
(Service.keep_safe). It is removed only when the database in use has the facts. The id of the
file is saved with them, so the options of one that could not be removed are not used again.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bluepowmon.store import Store

log = logging.getLogger(__name__)

OPTIONS_KEY = "options"  # state key: {target: {option: value}}
DONE_KEY = "safety_done"  # state key: the id of the last file whose options were taken over


@dataclass(frozen=True)
class Kept:
    """options: all saved options, None if the run did not know them; then ``changes`` are
    those it changed, with None for one that was removed. id: that of the file; None if it
    could not be read, and then there are no options."""

    options: Mapping[str, Any] | None = None
    changes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    id: str | None = field(default=None, compare=False)

    def rows(self, saved: Mapping[str, str]) -> dict[str, str]:
        """What to write into a database that has the states ``saved``. Nothing about the cold
        state, see above."""
        if self.id is None:
            return {}
        rows = {DONE_KEY: self.id}
        if saved.get(DONE_KEY) == self.id:
            return rows
        if self.options is not None:
            rows[OPTIONS_KEY] = json.dumps(self.options)
        elif self.changes:
            options = _table(saved.get(OPTIONS_KEY))
            for target, changed in self.changes.items():
                own = options.get(target)
                own = {**(own if isinstance(own, dict) else {}), **changed}
                options[target] = {k: v for k, v in own.items() if v is not None}
            rows[OPTIONS_KEY] = json.dumps({t: o for t, o in options.items() if o})
        return rows

    @property
    def changed(self) -> set[tuple[str, str]]:
        return {(target, key) for target, own in self.changes.items() for key in own}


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
    if not isinstance(id_, str) or not id_:
        raise ValueError("no id")
    if not (options is None or isinstance(options, dict)) or not isinstance(changes, dict) or (
            not all(isinstance(own, dict) for own in changes.values())):
        raise ValueError("no valid options")
    return Kept(options, changes, id_)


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

    def write(self, facts: Kept) -> str:
        """All of it or, on a failure, nothing, and on the disk. Returns its id."""
        id_ = uuid.uuid4().hex
        data = json.dumps(
            {"id": id_, "options": facts.options, "changes": facts.changes}).encode()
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

    def remove(self) -> None:
        """Only when a database has the facts and the id. Never raises."""
        try:
            self._unlink()
        except OSError as exc:
            log.warning("%s could not be removed. Its options are not used any more, but each "
                        "start waits until the batteries are seen warm: %s", self.path, exc)
        else:
            self._sync_folder()

    def _unlink(self) -> None:
        self.path.unlink(missing_ok=True)

    def _sync_folder(self) -> None:
        with contextlib.suppress(OSError):  # not every system can sync a folder
            fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def take_over(store: Store, sidecar: Sidecar, kept: Kept,
              unknown: Mapping[str, str | None]) -> None:
    """At a start, before anything reads the database: put into it ``unknown``, by which the
    cold state is not known, and the options that an earlier run kept. Raises only if the
    database does; then the file stays."""
    log.warning("the last run ended without its database (there is %s): charging is held until "
                "the batteries are seen warm", sidecar.path)
    store.put({**unknown, **kept.rows(store.states())})
    sidecar.remove()
