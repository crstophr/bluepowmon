"""Looks after the database while the service runs: takes it back once it can be opened,
makes the regular backups, replaces a damaged one by the newest good backup, keeps the
hourly summaries up to date and removes old readings.

A database that cannot be opened (card read-only or full, permissions) must not end the
service. It then goes on with one in memory, and the Keeper tries the file again. So it does
with a damaged one while that is replaced.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from bluepowmon import backup, rollup
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config, Device
from bluepowmon.monitor import DeviceMonitor, cold_unknown, replaced_state, state_key, wait_first
from bluepowmon.notify import Dispatcher
from bluepowmon.safety import DONE_KEY, OPTIONS_KEY, Kept, Sidecar
from bluepowmon.service import Service, still_alive
from bluepowmon.store import (
    BACKUP_KEY,
    HOUR_S,
    ConversionBrokenOff,
    ConversionFailed,
    DatabaseDamaged,
    NeedsConversion,
    Store,
    checkpoint,
    files_put_aside,
    hour_of,
    is_corrupt,
    is_missing,
    open_store,
)

log = logging.getLogger(__name__)

ROUND_S = 600
LAST_TRY_S = 10  # to wait at the end for what still uses the database
MEMORY_KEEP_S = 86400  # of the readings and events, while they are only in memory
FIRST_BACKUP_S = 3600  # after the start, if there is no backup yet
BACKUP_RETRY_S = 86400  # after a failure
TOLD_S = 86400  # an alert that goes on after a restart is not sent again for so long
REPAIRS_MAX = 3  # in REPAIRS_S; more would only wear out a card that is failing
REPAIRS_S = 86400
REPAIR_LONG_S = 3600  # then the owner is told that it is still going on
CONVERSIONS_MAX = 3  # in a run, if the disk fails during each
CUT_OFF_WAIT_S = 3600  # after the start, if a repair did not end in an earlier run
DOUBT_S = 3600  # after damage that a second look did not confirm, before the next one
SUMMARY_WAIT_S = 5  # at least, between two pieces of the hourly summaries...
SUMMARY_WAIT_TIMES = 4  # ...and as many times as long as the last piece took
PRUNE_WAIT_S = 300  # between two days of old readings that are removed
CHECKPOINT_PIECES = 4  # that many add about 750 pages to the WAL; see store.checkpoint
# BACKUP_KEY: {"last": last_backup, "last_good": time, "started": time while one is being made,
# "alerts": the texts of those active, by key, "told": when each was last sent,
# "own": the names of the backups of this database, the only ones that it removes,
# "restored": the last time that a backup took the place of the database, see _restored}
FAILED_KEY = "backup_failed"
CLOCK_KEY = "clock_jumped"
_ALERTS = {FAILED_KEY: (Tier.WARNING, "backup failed")}
_ERROR_MAX = 300  # characters of an error in an alert


def backup_folder(cfg: Config) -> Path:
    return Path(cfg.backup.dir or Path(cfg.db_path).parent / "backups")


def date_of(source: Path) -> str:
    taken = backup.taken_at(source)
    if taken is None:
        return f"unknown date ({source})"
    return datetime.fromtimestamp(taken, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _restored(now: float, source: Path | None, aside: Path | None,
              options: bool) -> dict[str, object]:
    """aside: see backup.kept_as. options: the saved options, such as the mode, are those of a
    backup."""
    return {"at": now, "backup": source and backup.taken_at(source),
            "kept": None if aside is None else str(aside),
            "options": options and source is not None,
            # "backup" is None too if the name of the source does not tell its time
            "from_backup": source is not None}


def _own_of(saved: dict) -> list[str]:
    """With the one that was begun last, if its end was not saved: only a good copy has that
    name. Without one there is no such file."""
    own, last, started = saved.get("own"), saved.get("last"), saved.get("started")
    names = []
    if isinstance(own, list):
        names = [n for n in own if isinstance(n, str)]
    # an older version did not list them: sure is only the one that it says it has made
    elif isinstance(last, list) and len(last) == 3 and last[1] is True and isinstance(
            last[2], str):
        names = [Path(last[2]).name]
    if isinstance(started, int | float) and not isinstance(started, bool):
        with contextlib.suppress(ValueError, OverflowError, OSError):  # no time at all
            names = _in_own(names, Path(backup.file_name(started)))
    return names


def _in_own(own: list[str], source: Path) -> list[str]:
    return [*own, *({source.name} - set(own))]


def _own_after(own: list[str], source: Path) -> list[str]:
    """Those of a database that has been replaced by ``source``. Newer ones can hold readings
    that it does not have."""
    if backup.taken_at(source) is not None:
        own = [n for n in own if n < source.name]
    return _in_own(own, source)


def saved_options(text: str | None) -> dict[str, dict]:
    """Of the state OPTIONS_KEY; what makes no sense is left out."""
    try:
        saved = json.loads(text or "{}")
    except ValueError:
        return {}
    return {t: o for t, o in saved.items() if isinstance(o, dict)} if isinstance(
        saved, dict) else {}


def modes_of(devices: Iterable[Device], options: str | None) -> dict[str, str]:
    """The mode of each battery with these saved options, by its name."""
    saved = saved_options(options)
    found = {d.name: saved.get(d.name, {}).get("mode")
             for d in devices if d.kind == "battery" and d.config.enabled}
    file = {d.name: f"{d.control.mode} (config file)" for d in devices}
    return {name: mode if mode in ("storage", "travel") else file[name]
            for name, mode in found.items()}


def mode_text(devices: Iterable[Device], options: str | None) -> str:
    return ", ".join(f"mode of {name}: {mode}"
                     for name, mode in modes_of(devices, options).items())


def fill_restored(store: Store, source: Path, aside: Path | None, now: float,
                  devices: Iterable[Device], kept: Kept | None = None) -> None:
    """For the command `restore`: what a backup must not bring back, and does not know.
    kept: what a run without the database left beside it, which is not to be used now."""
    store.clear_outbox()  # sent long ago
    own = _own_after(_own_of(_saved_backup_state(store.get_state(BACKUP_KEY))), source)
    saved = [*store.states(), *(() if kept is None else kept.batteries)]
    store.put({**replaced_state(devices, {}, False, saved), BACKUP_KEY: _backup_text(
        source, own, _restored(now, source, aside, options=True)),
        **({} if kept is None or kept.id is None else {DONE_KEY: kept.id})})


def _saved_backup_state(text: str | None) -> dict:
    try:
        saved = json.loads(text or "{}")
    except ValueError:
        return {}
    return saved if isinstance(saved, dict) else {}


def _backup_text(source: Path | None, own: list[str], restored: dict[str, object]) -> str:
    """The state of the backups in a database that has just been put in place. What the
    backup says itself is from before it was made."""
    taken = source and backup.taken_at(source)
    return json.dumps({
        "last": None if taken is None else (taken, True, str(source)), "last_good": taken,
        "started": None, "alerts": {}, "own": own, "restored": restored})


@dataclass(frozen=True)
class _Kept:
    """What goes into the replacement of a damaged database besides the backup."""

    now: float
    state: dict[str, str]
    state_complete: bool
    options_lost: bool
    rescued: backup.Salvaged
    own: list[str]  # none if it is not known


def _failed_text(error: str) -> str:
    return f"The database could not be backed up: {error}. It is tried again after a day"


@dataclass(frozen=True)
class _Piece:
    """Hours of a device to summarise in one go: from ``start`` up to ``end``."""

    start: int
    end: int
    kind: str  # NEW; OLD: from the summaries that pruning made, as the readings are gone;
    # AGAIN: before the progress, which stays, as these hours have got another reading


NEW, OLD, AGAIN = "new", "old", "again"


class Keeper:
    def __init__(self, service: Service, store: Store, cfg: Config, *,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 mono: Callable[[], float] = time.monotonic,
                 unconverted: str | None = None, damage: str | None = None,
                 rescued: backup.Salvaged | None = None, conversions: int = 0,
                 sidecar: Sidecar | None = None, carried: Kept | None = None) -> None:
        """store: the one that the service and everything else uses. unconverted: the
        database has the old format, and this is how converting it failed. damage: what is
        wrong with a damaged one; then ``rescued`` is what could be saved of it, and its
        state was in the store, in memory, when the service was made. conversions: how often
        that was broken off by the disk. sidecar: another place for the file with the
        options than beside the database. carried: see Service.keep_in."""
        self._service = service
        self._store = store
        self._path = cfg.db_path
        self._devices = cfg.devices
        self._unconverted = unconverted
        self._conversions = conversions
        self._sleep = sleep
        self._mono = mono
        self._backups = cfg.backup
        self._folder = backup_folder(cfg)
        self._started = mono()
        self._wake = asyncio.Event()  # a round now
        # --- a damaged database: from when that is known until another has its place
        self._damage: str | None = damage
        self._confirmed = False  # by a second look
        self._rescued = rescued
        # the states in memory that are newer than those in the file, whichever that will
        # be; None = all
        self._newer: frozenset[str] | None = frozenset() if rescued is None else frozenset(
            {*rescued.state, *cold_unknown(cfg.devices)})
        self._working: asyncio.Task[bool] | None = None  # _replace, which nothing cancels
        self._repairs: list[float] = []  # monotonic; when each was begun
        self._last_error = ""  # of a repair
        self._earlier = set(files_put_aside(self._path, "corrupt"))
        self._cut_off = Path(self._path + ".partial").exists()
        self._doubt_until: float | None = None  # monotonic
        self._restored: dict[str, object] | None = None
        self._own: list[str] = []
        store.on_damage = self._wake.set
        # what an earlier run left beside the database, until that has taken it over
        self._carried = carried
        service.keep_in(sidecar or Sidecar(self._path), carried)
        # --- hourly summaries: the signature of the fields of each device that has any
        self._signatures = {m.name: rollup.signature(m.driver.fields)
                            for m in service.devices.values() if m.driver.fields}
        self._tidied: dict[str, int] = {}  # generation in which no summaries were left over
        store.keep_until_summarised = self._signatures
        if damage is not None or store.damaged is not None:
            self._wake.set()
        # --- backups
        self._retry_at: float | None = None  # monotonic; after a failure
        self._failed_at: float | None = None  # wall clock; if that was in an earlier run
        self._alerts: dict[str, str] = {}  # texts of the active ones, by key
        self._told: dict[str, float] = {}  # wall clock; when each of them was sent
        self.last_backup: tuple[float, bool, str] | None = None  # time, good, text
        self._last_good: float | None = None
        self._load_backup_state()

    async def run(self, stop: asyncio.Event) -> None:
        """A round every ROUND_S, and at once when the database is found damaged, until
        ``stop`` is set. The summaries are made between the rounds, and then old readings
        are removed. All one after the other, so none of it meets a backup or an exchange of
        the database half-way. Never raises."""
        more = old_left = False
        while not stop.is_set():
            if not more:
                await wait_first(
                    self._sleep(PRUNE_WAIT_S if old_left else ROUND_S), stop, self._wake)
            if stop.is_set():
                return
            self._wake.clear()
            try:
                await self.round()
            except Exception:
                log.exception("the look after the database failed")
            more = await self.summarise(stop)
            old_left = await self.prune()

    async def round(self) -> None:
        """One look at the database."""
        self._service.keep_safe(again=True)
        self._tell_jump()
        if self._service.database_error is None:
            self._service.retry_saved_options()
            if self._store.damaged is None:
                await self._back_up()
            if self._damage is None and self._store.damaged is not None and (
                    self._doubt_until is None or self._mono() >= self._doubt_until):
                self._damage = str(self._store.damaged)
            if self._damage is None:
                self._show_alerts()  # each round: an urgent one is repeated
                return
            await self._leave(self._damage)
        if self._service.stopping:
            return  # last_try follows
        error = await self._take_back()
        if error is not None and not self._service.stopping:
            self._service.database_unavailable(error)
            self._store.trim(self._service.now() - MEMORY_KEEP_S)

    async def last_try(self) -> None:
        """After the service has shut down: save what is only in memory, such as readings, if
        the file can be opened now. The options and the cold rule do not depend on this, see
        safety.py. Never raises. Takes little longer than LAST_TRY_S: a database in the old
        format is not converted here."""
        if self._service.database_error is None:
            self._service.keep_safe(again=True)
            return
        try:
            async with asyncio.timeout(LAST_TRY_S):
                error = await self._take_back(ending=True)
        except Exception as exc:
            error = repr(exc)
        if error is not None:
            log.error("the database could not be used until the end; the readings that were "
                      "only in memory are lost: %s", error)

    async def _take_back(self, ending: bool = False) -> str | None:
        """Go on with the file, with what is in memory added to it. If that does not
        work, why not; then nothing has changed. ending: this is last_try."""
        file = self._open(ending) if self._damage is None else ""
        if self._damage is not None:
            error = await self._repair(ending)
            if error is not None:
                return error
            file = self._open(ending)
        if isinstance(file, str):
            return file
        try:
            async with self._service.quiet():
                if self._service.stopping and not ending:
                    return None
                # no await from here on, so nobody uses the store in between
                sent = []
                if self._rescued is not None:
                    self._service.save_known()
                    sent = self._rescued.outbox
                try:
                    if self._carried is not None:
                        file.put(self._doubted(file.states()))
                    done = file.get_state(DONE_KEY)
                    file.add_rows_of(self._store, state=self._newer_states(), sent=sent)
                except sqlite3.Error as exc:
                    if file.damaged is not None:
                        self._damage, self._confirmed = str(exc), False
                    return str(exc)
                if self._rescued is None:  # else it has just been told that it is taken over
                    self._service.carried_is_outdated(done)
                options_due = self._service.saved_options_due
                self._store.attach(file)
                self._service.database_returned()
        finally:
            file.close()  # after attach() this is no longer the file
        log.info("the database can be used again; what was kept in memory is in it")
        replaced = self._rescued is not None
        self._rescued, self._newer, self._confirmed = None, frozenset(), False
        self._carried = None
        self._load_backup_state()
        if options_due and replaced and self._restored is not None and self._restored["options"]:
            for b in self._service.batteries:
                log.warning("battery %s: mode %s, as in the backup or changed since",
                            b.name, b.mode.value)
        return None

    def _doubted(self, saved: Iterable[str]) -> dict[str, str | None]:
        """What an earlier run may have learned, and only told by leaving a file: that the
        cold limits in the database do not hold, and that a cell was cold. This run knows the
        latter for the batteries that it looks after; its limits are written after this."""
        assert self._carried is not None
        found = replaced_state(self._devices, {}, False, [*saved, *self._carried.batteries])
        return {k: v for k, v in found.items() if v is None or k not in self._looked_after}

    @property
    def _looked_after(self) -> set[str]:
        """The keys of the cold state of the batteries of this run."""
        return {state_key(b.name, "battery", "cold_seen") for b in self._service.batteries}

    def _open(self, ending: bool) -> Store | str:
        """The file, or why it cannot be used."""
        try:
            with still_alive():
                return open_store(self._path, convert=self._unconverted is None and not ending,
                                  new=cold_unknown(self._devices),
                                  backups=lambda: backup.any_in(self._folder))
        except NeedsConversion as exc:
            return self._unconverted or str(exc)
        except ConversionBrokenOff as exc:
            self._conversions += 1
            if self._conversions >= CONVERSIONS_MAX:
                self._unconverted = (f"{exc}. That was tried {self._conversions} times; the next "
                                     "try is after a restart of the service")
                return self._unconverted
            return str(exc)
        except ConversionFailed as exc:
            log.error("the database cannot be used: %s", exc)
            self._unconverted = str(exc)
            return self._unconverted
        except DatabaseDamaged as exc:
            log.error("the database %s is damaged: %s", self._path, exc)
            self._damage, self._confirmed = str(exc), False
            return f"it is damaged: {exc}"
        except (sqlite3.Error, OSError) as exc:
            return str(exc)

    def _newer_states(self) -> dict[str, str]:
        """The states in memory that are to go into the file. The state of the backups
        belongs to the file. Options that were never read are not all there are."""
        states = self._store.states()
        states.pop(BACKUP_KEY, None)
        if self._service.saved_options_due and (
                self._rescued is None or OPTIONS_KEY not in self._rescued.state):
            states.pop(OPTIONS_KEY, None)
        if self._newer is None:
            return states
        newer = set(self._newer)
        if self._rescued is not None:
            # save_known ends the cold mark if there is a controller, whose latch must
            # then get into the file with it, not only a moment later
            newer.update(state_key(b.name, "battery", what) for b in self._service.batteries
                         if b.controller is not None for what in ("controller", "limits"))
        return {k: v for k, v in states.items() if k in newer}

    # --- a damaged database ------------------------------------------------------------

    @property
    def generation(self) -> int:
        """Raised at each exchange of the database. The result of work in a thread that
        was begun under another number is about another file: drop it."""
        return self._store.generation

    async def _leave(self, damage: str) -> None:
        """Go on in memory, with what can be saved of the damaged file and what the
        service knows. The file is closed then."""
        async with self._service.quiet():
            if self._service.stopping:
                return
            log.error("the database is damaged, going on in memory while it is replaced: %s",
                      damage)
            # no await, so that nothing is written in between
            self._rescued, self._newer = backup.salvage(self._path), None
            memory = Store(":memory:")
            others = {k: v for k, v in cold_unknown(self._devices, self._rescued.state).items()
                      if k not in self._looked_after}  # nobody knows more than the file
            memory.put({**self._rescued.state, **others}, self._rescued.changes,
                       self._rescued.outbox)
            self._store.attach(memory)
            self._service.database_left("it is damaged and is being replaced")

    async def _repair(self, ending: bool) -> str | None:
        """Put the newest good backup, or else an empty database, in place of the damaged
        one. If that does not work, why not. ending: only wait for one that is going on."""
        if self._rescued is None:  # it was away until now
            self._rescued = backup.salvage(self._path)
            self._store.put({}, self._rescued.changes, self._rescued.outbox)
        if self._working is None:
            why_not = "the service is stopping" if ending else self._no_repair()
            if why_not is not None:
                return f"it is damaged: {self._damage}; {why_not}"
            self._working = asyncio.create_task(
                asyncio.to_thread(self._replace, self._to_keep()))
        try:
            # a cancelled keeper leaves it to last_try: nobody may open the file meanwhile
            await self._tell_if_long(self._working)
            replaced = await asyncio.shield(self._working)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._working = None
            if not isinstance(exc, (sqlite3.Error, OSError)):
                log.error("the repair failed unexpectedly", exc_info=exc)
            self._last_error = f". The last error: {exc}"
            return f"it is damaged: {self._damage}; it could not be replaced: {exc}"
        self._working = None
        if not replaced:
            log.warning("the database passed a second look, so it stays in use. The first said: "
                        "%s", self._damage)
            self._doubt_until = self._mono() + DOUBT_S
        self._damage = None
        return None

    async def _tell_if_long(self, working: asyncio.Task[bool]) -> None:
        """Wait for the repair, but not for long without a word. After a try that failed the
        alert is active already, so there only the first one can be without it."""
        if self._service.database_alert:
            return
        timer = asyncio.ensure_future(self._sleep(REPAIR_LONG_S))
        try:
            await asyncio.wait({working, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
        if not working.done():
            self._service.database_unavailable(
                "it is damaged, and replacing it has taken more than an hour until now")

    def _no_repair(self) -> str | None:
        """Why there must be none now."""
        mono, now = self._mono(), self._service.now()
        if self._cut_off and not self._repairs and mono - self._started < CUT_OFF_WAIT_S:
            return ("the service or the Pi ended while it was being replaced, so that is tried "
                    "again an hour after the start")
        earlier = [p for p in self._earlier if abs(now - backup.put_aside_at(p)) < REPAIRS_S]
        if len(earlier) + sum(mono - at < REPAIRS_S for at in self._repairs) >= REPAIRS_MAX:
            return (f"it has been replaced, or that was tried, {REPAIRS_MAX} times within a day. "
                    f"The card is probably failing{self._last_error}")
        return None

    def _to_keep(self) -> _Kept:
        """In the event loop, for the thread that has no access to the store."""
        assert self._rescued is not None
        if self._newer is None:
            self._service.save_known()
        found = self._rescued
        state = {**({} if self._newer is None else found.state), **self._newer_states()}
        state.pop(BACKUP_KEY, None)
        return _Kept(
            now=self._service.now(), state=state, rescued=found,
            state_complete=self._newer is None or found.state_complete,
            options_lost=OPTIONS_KEY not in state and not found.state_complete,
            # the file may have been away until now, and then only it knows
            own=self._own if self._newer is None else _own_of(
                _saved_backup_state(found.state.get(BACKUP_KEY))))

    def _replace(self, keep: _Kept) -> bool:
        """In a thread. False: a second look found no damage, and nothing was changed."""
        def stop() -> bool:
            return self._service.stopping

        partial = Path(self._path + ".partial")
        try:
            found = backup.listed(self._folder, stop)
            likely = backup.likely(found, keep.own)
            backup.tidy(self._path, likely)
            partial.touch()  # the mark that _cut_off looks for; fails if nothing can be written
            if not self._confirmed and not is_missing(self._path):
                if backup.second_look(self._path, stop) is None:
                    return False
                self._confirmed = True
            if likely is not None:  # before the long check
                backup.check_space(likely, partial.parent)
            choice = backup.choose(found, stop, keep.own)
            options = self._options_for(choice, keep, stop)
            self._repairs.append(self._mono())
            backup.restore(self._path, choice and choice.source, stop, now=keep.now,
                           fill=lambda store, aside: self._fill(
                               store, aside, choice, keep, options))
        finally:
            partial.unlink(missing_ok=True)
        return True

    def _options_for(self, choice: backup.Choice | None, keep: _Kept,
                     stop: Callable[[], bool]) -> tuple[Path | None, str | None]:
        """If the saved options, such as the mode, are lost: the backup to take them from, and
        what it has. The newest good one, also if its readings are not used, because the mode
        is to stay as it was. None there means that those of the config file were in force.
        Raises if they cannot be read there: an older one could bring an older mode back, and
        this is tried again."""
        if choice is None or not keep.options_lost:
            return None, None
        source = next((f.path for f in (() if choice.ours else choice.newer)
                       if backup.is_good(f.path, stop)), choice.source)
        try:
            return source, backup.saved_state(source, OPTIONS_KEY, stop)
        except (sqlite3.Error, OSError):  # an error in reading can pass
            if stop():
                raise
            return source, backup.saved_state(source, OPTIONS_KEY, stop)

    def _fill(self, store: Store, aside: Path, choice: backup.Choice | None, keep: _Kept,
              options: tuple[Path | None, str | None]) -> None:
        """All that must be in the new database from its first moment on: whatever happens
        next, the cold rule holds and the owner is told."""
        source = choice and choice.source
        in_backup = _own_of(_saved_backup_state(store.get_state(BACKUP_KEY)))
        own = [] if choice is None else _own_after(
            keep.own if choice.ours else in_backup, choice.source)
        old = backup.kept_as(self._path, aside)
        restored = _restored(keep.now, source, old, options=keep.options_lost)
        store.clear_outbox()  # what was waiting when the backup was made
        saved = [*store.states(), *(() if self._carried is None else self._carried.batteries)]
        # without any in keep.state there were none, or they are lost
        store.put({OPTIONS_KEY: options[1],
                   **replaced_state(self._devices, keep.state, keep.state_complete, saved),
                   BACKUP_KEY: _backup_text(source, own, restored)},
                  keep.rescued.changes, keep.rescued.outbox)
        event = self._repaired_event(keep, choice, old, *options)
        Dispatcher(store, []).enqueue([event])
        store.add_event(event.wall, event.device, event.key, event.tier.value, event.kind,
                        event.message)
        log.warning("%s", event.message)

    def _repaired_event(self, keep: _Kept, choice: backup.Choice | None, aside: Path | None,
                        options_from: Path | None, options: str | None) -> AlertEvent:
        was = "The database file was missing" if aside is None else "The database was damaged"
        if choice is None:
            text = (f"{was}. There was no good backup, so the history starts "
                    f"again. Files in {self._folder} from before are not removed")
        else:
            source, newer = choice.source, choice.newer
            taken, newest = backup.taken_at(source), keep.rescued.newest
            missing = "" if taken is None or newest is None or newest <= taken else (
                f" ({(newest - taken) / backup.DAY_S:.1f} days)")
            text = (f"{was}. It was replaced by the backup of "
                    f"{date_of(source)}; readings since then are missing{missing}")
            if newer:
                why = ("it is not one that the damaged database had made" if choice.ours else
                       f"it has only {newer[0].readings} readings, less than a tenth of those "
                       "of another")
                text += (f". The newer backup of {date_of(newer[0].path)} was not used, because "
                         f"{why}; it is still there")
            if options_from is not None:
                text += (". The mode and the other options are those of the backup of "
                         f"{date_of(options_from)} ({mode_text(self._devices, options)}), except "
                         "what was changed since the start")
        if aside is not None:
            text += f". The damaged file is kept as {aside}"
        return AlertEvent(wall=keep.now, key="database_repaired", tier=Tier.URGENT, kind="note",
                          message=text)

    # --- hourly summaries ----------------------------------------------------------------

    async def summarise(self, stop: asyncio.Event) -> bool:
        """Summarise the hours that are complete, see rollup.py, in pieces with waits between
        them. True if it was broken off because the next round is due. Never raises.

        What is due is told by the progress saved with the summaries, and by the hours that
        the store notes when it gets a reading of one that is done."""
        until, wait, pieces = self._mono() + ROUND_S, 0.0, 0
        for monitor in self._service.devices.values():
            hours, works = rollup.SLICE_HOURS, False
            try:
                while self._can_work():
                    if not self._is_due(monitor):
                        self._summaries_work(monitor.name)
                        break
                    if wait:
                        await wait_first(self._sleep(wait), stop, self._wake)
                        if self._mono() >= until:
                            if works:
                                self._summaries_work(monitor.name)
                            return True
                        if stop.is_set() or not self._can_work():
                            return False
                    begun = self._mono()
                    hours = await self._summarise_piece(monitor, hours)
                    works = True  # but the next piece can be one that fails each time
                    pieces += 1
                    if pieces % CHECKPOINT_PIECES == 0:
                        await asyncio.to_thread(checkpoint, self._path)
                    wait = max(SUMMARY_WAIT_S, SUMMARY_WAIT_TIMES * (self._mono() - begun))
            except Exception as exc:
                if self._service.stopping:
                    return False
                if isinstance(exc, sqlite3.DatabaseError) and is_corrupt(exc):
                    self._store.note_damage(exc)
                    return False
                self._summaries_failed(monitor.name, exc)  # the other devices go on
        return False

    def _summaries_failed(self, name: str, exc: Exception) -> None:
        """Tried again after the next round. Until it works nothing of this device is
        pruned, so the status tells it; the log only when it begins."""
        failing = self._service.summaries_failing
        since = failing[name]["since"] if name in failing else self._service.now()
        if name not in failing:
            log.warning("the hourly summaries of %s could not be made; until that works its "
                        "old readings are kept: %s", name, exc,
                        exc_info=not isinstance(exc, (sqlite3.Error, OSError)))
        failing[name] = {"since": since, "error": str(exc) or repr(exc)}

    def _summaries_work(self, name: str) -> None:
        if self._service.summaries_failing.pop(name, None) is not None:
            log.info("the hourly summaries of %s are made again", name)

    def _can_work(self) -> bool:
        """On the summaries or old readings. The clock says which hours are complete. If it
        proves wrong later, the hours of the readings with the right time are summarised
        again. What it costs then to have removed readings: see prune."""
        return not (self._service.stopping or self._wake.is_set() or self._store.in_memory
                    or self._store.damaged is not None) and self._service.look_at_clock()

    def _is_due(self, monitor: DeviceMonitor) -> bool:
        return (self._next_piece(monitor, rollup.SLICE_HOURS) is not None
                or self._left_over(monitor) is not None)

    def _left_over(self, monitor: DeviceMonitor) -> str | None:
        """A field with summaries that the driver no longer has."""
        name = monitor.name
        if name not in self._signatures or self._tidied.get(name) == self.generation:
            return None
        known = {f.key for f in monitor.driver.fields}
        for field in self._store.hourly_fields(name):
            if field not in known:
                return field
        self._tidied[name] = self.generation
        return None

    def _next_piece(self, monitor: DeviceMonitor, hours: int) -> _Piece | None:
        """A few steps in the indexes, however large the database is."""
        store, name, kind = self._store, monitor.name, monitor.kind
        if name not in self._signatures:
            return None
        limit = rollup.complete_to(self._service.now())
        start, fields = store.hourly_done(name) or (0, None)
        # readings can be left of the hour in which pruning stopped; an older one is there
        # only because of a wrong clock
        intact = store.intact_from(name, limit)
        oldest = max(0, intact - HOUR_S)
        if fields == self._signatures[name]:
            again = [h for h in store.hours_to_redo(name) if h < min(start, limit)]
            if again:
                end = again[0] + HOUR_S
                while end in again and end < again[0] + hours * HOUR_S:
                    end += HOUR_S
                return _Piece(again[0], end, AGAIN)
        elif fields is not None:  # all that can be done again
            reading = store.next_reading(kind, name, oldest)
            if reading is not None:
                start = min(start, hour_of(reading))
        reading = store.next_reading(kind, name, max(start, oldest))
        # in that hour its readings win over the old summary
        old_end = oldest if reading is not None and reading < intact else intact
        if store.has_old_summaries(kind, name, start, old_end):
            return _Piece(start, old_end, OLD)
        if reading is None or hour_of(reading) >= limit:
            return None
        first = hour_of(reading)
        return _Piece(first, min(first + hours * HOUR_S, limit), NEW)

    async def _summarise_piece(self, monitor: DeviceMonitor, hours: int) -> int:
        """At most so many hours. How many to take next."""
        store, name, fields = self._store, monitor.name, monitor.driver.fields
        piece = self._next_piece(monitor, hours)
        if piece is None:
            field = self._left_over(monitor)
            if field is not None:
                store.drop_hourly(name, field)
            return hours
        store.watch_hourly(name)
        source = self._path, monitor.kind, name, fields, piece.start
        keys = [f.key for f in fields]
        if piece.kind == OLD:
            rows, end = await asyncio.to_thread(
                rollup.old_summaries, *source, piece.end, self._stopping)
            store.add_hourly(name, rows, end, self._signatures[name])
            return hours
        try:
            rows = await asyncio.to_thread(rollup.summarise, *source, piece.end, self._stopping)
        except sqlite3.Error as exc:
            # not of the disk or a lock, but for example JSON that makes no sense
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
                raise
            if piece.end - piece.start > HOUR_S:
                return 1  # find the hour
            log.warning("no hourly summary of %s for %s: %s", name,
                        datetime.fromtimestamp(piece.start, UTC).strftime("%Y-%m-%d %H:%M UTC"),
                        exc)
            rows, hours = [], rollup.SLICE_HOURS
            if piece.kind == AGAIN:
                keys = []  # the summary from before that reading is better than none
        done_to = piece.end
        if piece.kind == AGAIN and (done := store.hourly_done(name)) is not None:
            done_to = done[0]
        store.add_hourly(name, rows, done_to, self._signatures[name],
                         replaces=(piece.start, piece.end), keys=keys)
        return hours

    def _stopping(self) -> bool:
        return self._service.stopping

    # --- old readings --------------------------------------------------------------------

    async def prune(self) -> bool:
        """Remove what is older than ``keep_days``, of each device one day at most. True if
        there is more; then the next day follows after PRUNE_WAIT_S. Never raises.

        One long transaction would hold up the event loop, and with it the control of
        charging, and fill the card with its WAL. Nothing is saved about the progress: the
        oldest reading tells it.

        A clock that is wrong but steady cannot be told. While it is ahead this removes a day
        of readings every 5 minutes at most, and never the last ``keep_days`` days that have
        readings; the hourly summaries stay. After a jump nothing is removed until the clock is
        trusted again, and the owner is told of one that is far ahead.

        The pages that become free are used again, so the file does not shrink. No VACUUM: it
        needs the space of the database twice and blocks everything meanwhile."""
        if not self._can_work():
            return False  # outside the stage: this does not show that it works
        self._tell_jump()
        with self._service.stages.stage("prune"):  # so that failing again and again is told
            return await self._prune()
        return False

    async def _prune(self) -> bool:
        """Each device in a transaction of its own, and what is in the WAL is taken into the
        database in a thread before each. Otherwise one of the commits here does that."""
        keep_days, more = self._service.config.keep_days, False
        due = self._store.prune_due(self._service.now(), keep_days, least_days=keep_days)
        for table, device in due:
            await asyncio.to_thread(checkpoint, self._path)
            if not self._can_work():
                return False
            more |= self._store.prune_one(table, device, self._service.now(), keep_days,
                                          max_days=1, least_days=keep_days)
        if more:  # else SQLite does it some time, as with all that is written
            await asyncio.to_thread(checkpoint, self._path)
        return more

    def _tell_jump(self) -> None:
        """Of the clock, far ahead. Before readings are removed by it."""
        ahead, text = self._service.clock_jumped_s, None
        if ahead is not None:
            now = datetime.fromtimestamp(self._service.now(), UTC).strftime("%Y-%m-%d %H:%M UTC")
            text = (f"The clock of the Pi has jumped ahead by {ahead / backup.DAY_S:.1f} days and "
                    f"says {now}. If that is wrong, set it: old readings are removed by it, and "
                    "new ones get a wrong time")
        self._service.alerts.set(CLOCK_KEY, Tier.WARNING, "clock jumped ahead", text)

    # --- backups -----------------------------------------------------------------------

    async def _back_up(self) -> None:
        """Make a backup if one is due. The long work is done in a thread, with
        connections of its own; only this task ever exchanges the database, so that does
        not happen meanwhile."""
        if (not self._backups.every_days or self._store.in_memory
                or not self._service.clock_trusted):
            return
        now, begun = self._service.now(), self._mono()
        if self._last_good is None:  # a new database does not know those in the folder
            await self._look_for_good(now)
        if self._waiting(now, begun):
            return
        try:
            if not await asyncio.to_thread(self._due, now, begun):
                return
            log.info("backing up the database to %s", self._folder)
            # if this takes the whole process down, the next run must know: see
            # _ended_during_backup
            self._save_backup_state(started=now)
            path, size = await asyncio.to_thread(self._make, now)
        except asyncio.CancelledError:  # the end of the service does not wait any longer
            self._broken_off("the service is stopping")
            raise
        except backup.Damaged as exc:
            self._damage = str(exc)  # the repair follows
            # and if there is nothing to repair:
            self._backup_failed(now, OSError(
                f"the check of the database failed once, but not the second time: {exc}"))
        except Exception as exc:
            if self._service.stopping:
                self._broken_off("the service is stopping")
                return
            if self._store.damaged is not None:
                self._broken_off("the database is damaged")
                return
            self._backup_failed(now, exc)
        else:
            self._backup_made(now, path, size, self._mono() - begun)
        self._try_save_backup_state()

    def _waiting(self, now: float, mono: float) -> bool:
        """After a failure, for a day. If it was in an earlier run the wall clock counts too,
        or many short runs would add up to no backup."""
        if self._retry_at is None or mono >= self._retry_at:
            return False
        # one from the future comes from a clock that was wrong
        return self._failed_at is None or (
            -backup.DAY_S < now - self._failed_at < BACKUP_RETRY_S)

    def _broken_off(self, why: str) -> None:
        log.info("the backup was broken off: %s", why)
        self._try_save_backup_state()  # an orderly end is no failure

    def _newest(self, now: float) -> float | None:
        """When the newest good backup of this database in the folder was made."""
        return next((backup.taken_at(p) for p in backup.existing(self._folder, now)
                     if not backup.from_future(p, now)
                     and p.name in self._own), None)

    async def _look_for_good(self, now: float) -> None:
        try:
            self._last_good = await asyncio.to_thread(self._newest, now)
        except OSError as exc:
            log.warning("cannot look for backups in %s: %s", self._folder, exc)
        self._show()

    def _due(self, now: float, mono: float) -> bool:
        taken = self._newest(now)
        if taken is None:
            return mono - self._started >= FIRST_BACKUP_S
        return now - taken >= self._backups.every_days * backup.DAY_S

    def _make(self, now: float) -> tuple[Path, int]:
        backup.tidy(self._path, Path(self._path), self._folder)
        path = backup.make(self._path, self._folder, now, lambda: (
            self._service.stopping or self._store.damaged is not None))
        size = path.stat().st_size
        try:
            self._own = [*(n for n in self._own if (self._folder / n).is_file()), path.name]
            backup.thin(self._folder, self._backups.keep, now, self._own)
        except OSError as exc:
            log.warning("old backups could not be removed: %s", exc)
        return path, size

    def _backup_made(self, now: float, path: Path, size: int, seconds: float) -> None:
        self._retry_at = self._failed_at = None
        self.last_backup, self._last_good = (now, True, str(path)), now
        self._alerts.clear()
        self._told.clear()
        self._show_alerts()
        self._service.post(AlertEvent(
            wall=self._service.now(), key="backup_made", tier=Tier.INFO, kind="note",
            message=f"Database checked and backed up to {path}: {size / 1e6:.1f} MB "
                    f"in {seconds:.0f} s"))

    def _backup_failed(self, now: float, exc: Exception) -> None:
        self._retry_at, self._failed_at = self._mono() + BACKUP_RETRY_S, None
        text = " ".join(str(exc).split())[:_ERROR_MAX] or repr(exc)
        self.last_backup = (now, False, text)
        if not isinstance(exc, (sqlite3.Error, OSError)):
            log.error("the backup failed unexpectedly", exc_info=exc)
        self._alerts[FAILED_KEY] = _failed_text(text)

    def _show_alerts(self) -> None:
        alerts, now, sent = self._service.alerts, self._service.now(), False
        for key, (tier, title) in _ALERTS.items():
            text, told = self._alerts.get(key), False
            if text is not None and not alerts.is_active(key):
                told = key in self._told and abs(now - self._told[key]) < TOLD_S
                if not told:
                    self._told[key], sent = now, True
            alerts.set(key, tier, title, text, told=told)
        if sent:
            self._try_save_backup_state()

    def _load_backup_state(self) -> None:
        """Take over from earlier runs, also a failure and the wait after it."""
        self._retry_at = self._failed_at = None
        self._told = {}
        saved = _saved_backup_state(self._store.get_state(BACKUP_KEY))
        self._own, restored = _own_of(saved), saved.get("restored")
        self._restored = restored if isinstance(restored, dict) and restored.keys() >= {
            "at", "backup", "kept", "options"} else None
        if not self._backups.every_days:
            self._show()
            return
        try:
            saved = json.loads(self._store.get_state(BACKUP_KEY) or "{}")
            last, last_good, started = (saved.get(k) for k in ("last", "last_good", "started"))
            if last is not None:
                time_, good, text = last
                last = float(time_), bool(good), str(text)
            last_good = None if last_good is None else float(last_good)
            started = None if started is None else float(started)
            alerts = {k: str(v) for k, v in saved.get("alerts", {}).items() if k in _ALERTS}
            told = {k: float(v) for k, v in saved.get("told", {}).items() if k in _ALERTS}
        except Exception as exc:
            log.warning("what is saved about the last backup cannot be read: %r", exc)
        else:
            self.last_backup, self._last_good, self._alerts = last, last_good, alerts
            self._told = told
            if started is not None:
                self._ended_during_backup(started)
            elif last is not None and not last[1]:
                self._retry_at, self._failed_at = self._mono() + BACKUP_RETRY_S, last[0]
        self._show_alerts()
        self._show()

    def _ended_during_backup(self, started: float) -> None:
        """Perhaps because of it: out of memory, or the power gave way under the load. So
        not again soon after every start. Unless the copy is there: only a good one gets its
        name, so it was just the result that could not be saved."""
        made = self._folder / backup.file_name(started)
        with contextlib.suppress(OSError):
            if made.is_file():
                self.last_backup, self._last_good = (started, True, str(made)), started
                self._alerts, self._told = {}, {}
                self._own = _in_own(self._own, made)
                self._try_save_backup_state()
                return
        text = "the service or the Pi ended during the backup"
        log.warning("the last backup failed: %s", text)
        self.last_backup = (started, False, text)
        self._alerts[FAILED_KEY] = _failed_text(text)
        self._retry_at = self._mono() + BACKUP_RETRY_S
        self._try_save_backup_state()

    def _save_backup_state(self, started: float | None = None) -> None:
        self._store.set_state(BACKUP_KEY, json.dumps(
            {"last": self.last_backup, "last_good": self._last_good, "started": started,
             "alerts": self._alerts, "told": self._told, "own": self._own,
             "restored": self._restored}), durable=True)

    def _try_save_backup_state(self) -> None:
        self._show()
        try:
            self._save_backup_state()
        except sqlite3.Error as exc:
            log.warning("the result of the backup could not be saved: %s", exc)

    def _show(self) -> None:
        """For the status."""
        if not self._backups.every_days and self._restored is None:
            return
        failed = self.last_backup if self.last_backup and not self.last_backup[1] else None
        self._service.backup = {
            "last_good": self._last_good, "last_failed": failed and failed[0],
            "error": failed and failed[2], "restored": self._restored}
