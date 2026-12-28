"""A small file beside the database for what must not be forgotten while the database cannot
be written: the cold state of the batteries, and the mode and the other options.

The service writes it when it goes on without the database, and again when one of these facts
changes (Service.keep_safe). The next start takes them over before anything else, and they win
over what the database says: that can be older, although it looks good. The file is removed only
when the database in use has the facts. The mark of the file is saved with them, so one that
could not be removed is not used a second time.
"""
from __future__ import annotations

import contextlib
import hashlib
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
DONE_KEY = "safety_done"  # state key: the mark of the last file that was taken over


@dataclass(frozen=True)
class Kept:
    """state: rows for the table of that name, about the cold side. options: all saved
    options, None if the run did not know them; then ``changes`` are those it changed,
    with None for one that was removed."""

    state: Mapping[str, str] = field(default_factory=dict)
    options: Mapping[str, Any] | None = None
    changes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    mark: str = field(default="", compare=False)

    def over(self, saved: Mapping[str, str]) -> dict[str, str]:
        """The rows to write into a database that has the states ``saved``."""
        rows = dict(self.state)
        for key in rows:
            if key.partition(":")[0] == "controller":
                rows[key] = _controller_over(rows[key], saved.get(key))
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


def _controller_over(new: str, old: str | None) -> str:
    """A run that could not read the old state leaves out what it does not know, such as the
    time of the last calibration."""
    mine, before = _table(new), _table(old)
    if mine.get("mode") != before.get("mode"):
        before.pop("storage_on", None)  # belongs to its mode
    return json.dumps({**before, **mine})


def _parse(data: bytes) -> Kept:
    """ValueError if it makes no sense."""
    found = json.loads(data)
    if not isinstance(found, dict):
        raise ValueError("not a table")
    state, options, changes = (found.get(k) for k in ("state", "options", "changes"))
    if not isinstance(state, dict) or not all(isinstance(v, str) for v in state.values()):
        raise ValueError("no valid cold state")
    if not (options is None or isinstance(options, dict)) or not isinstance(changes, dict) or (
            not all(isinstance(own, dict) for own in changes.values())):
        raise ValueError("no valid options")
    return Kept(state, options, changes)


class Sidecar:
    def __init__(self, db_path: str) -> None:
        self.path = Path(db_path + ".safety")

    def read(self, unknown: Mapping[str, str | None]) -> Kept | None:
        """None if there is none. ``unknown``: the state to take if there is one that cannot
        be read; the options are then those of the database."""
        data = b""
        try:
            data = self.path.read_bytes()
            kept = _parse(data)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("%s cannot be read, so charging is held until the batteries are seen "
                        "warm, and the options are those in the database: %r", self.path, exc)
            kept = Kept({k: v for k, v in unknown.items() if v is not None})
        return Kept(kept.state, kept.options, kept.changes, hashlib.sha256(data).hexdigest())

    def write(self, facts: Kept) -> str:
        """All of it or, on a failure, nothing, and on the disk. Returns its mark."""
        data = json.dumps({
            "id": uuid.uuid4().hex,  # no two files have the same mark
            "state": dict(facts.state), "options": facts.options,
            "changes": facts.changes}).encode()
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
        return hashlib.sha256(data).hexdigest()

    def remove(self) -> None:
        """Only when a database has the facts and the mark. Never raises."""
        try:
            self._unlink()
        except OSError as exc:
            log.warning("%s could not be removed; it is not used any more: %s", self.path, exc)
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


def take_over(store: Store, sidecar: Sidecar, kept: Kept) -> None:
    """At a start, before anything reads the database: put what an earlier run kept into it.
    Raises only if the database does; then the file stays."""
    if store.get_state(DONE_KEY) != kept.mark:
        log.warning("the last run ended without its database: the cold state and the options "
                    "that it kept in %s are taken over", sidecar.path)
        store.put({**kept.over(store.states()), DONE_KEY: kept.mark})
    sidecar.remove()
