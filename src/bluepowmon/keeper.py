"""Looks after the database while the service runs: takes it back once it can be opened,
and makes the regular backups.

A database that cannot be opened (card read-only or full, permissions) must not end the
service. It then goes on with one in memory, and the Keeper tries the file again.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from bluepowmon import backup
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config
from bluepowmon.monitor import mark_cold_unknown, wait_first
from bluepowmon.service import Service
from bluepowmon.store import ConversionFailed, NeedsConversion, Store, open_store

log = logging.getLogger(__name__)

ROUND_S = 600
LAST_TRY_S = 10  # to wait at the end for what still uses the database
MEMORY_KEEP_S = 86400  # of the readings and events, while they are only in memory
FIRST_BACKUP_S = 3600  # after the start, if there is no backup yet
BACKUP_RETRY_S = 86400  # after a failure
# state key: {"last": last_backup, "last_good": time, "started": time while one is being made,
# "alerts": the texts of those active, by key}
BACKUP_KEY = "backup"
FAILED_KEY, DAMAGED_KEY = "backup_failed", "database_damaged"
_ALERTS = {DAMAGED_KEY: (Tier.URGENT, "database damaged"),
           FAILED_KEY: (Tier.WARNING, "backup failed")}
_ERROR_MAX = 300  # characters of an error in an alert


def reset_event(wall: float, moved: str) -> AlertEvent:
    """For a damaged database that open_store has moved aside."""
    return AlertEvent(
        wall=wall, key="database_reset", tier=Tier.URGENT, kind="note",
        message=f"Database was unreadable; moved to {moved}, started a fresh one "
                "(saved state and history lost)")


def _failed_text(error: str) -> str:
    return f"The database could not be backed up: {error}. It is tried again after a day"


class Keeper:
    def __init__(self, service: Service, store: Store, cfg: Config, *,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 mono: Callable[[], float] = time.monotonic,
                 unconverted: str | None = None) -> None:
        """store: the one that the service and everything else uses. unconverted: the
        database has the old format, and this is how converting it failed."""
        self._service = service
        self._store = store
        self._path = cfg.db_path
        self._devices = cfg.devices
        self._unconverted = unconverted
        self._sleep = sleep
        self._mono = mono
        self._backups = cfg.backup
        self._folder = Path(cfg.backup.dir or Path(cfg.db_path).parent / "backups")
        self._started = mono()
        self._retry_at: float | None = None  # monotonic; after a failure
        self._failed_at: float | None = None  # wall clock; if that was in an earlier run
        self._alerts: dict[str, str] = {}  # texts of the active ones, by key
        self.last_backup: tuple[float, bool, str] | None = None  # time, good, text
        self._last_good: float | None = None
        self._load_backup_state()

    async def run(self, stop: asyncio.Event) -> None:
        """A round every ROUND_S until ``stop`` is set. Never raises."""
        while not stop.is_set():
            await wait_first(self._sleep(ROUND_S), stop)
            if stop.is_set():
                return
            try:
                await self.round()
            except Exception:
                log.exception("the look after the database failed")

    async def round(self) -> None:
        """One look at the database."""
        if self._service.database_error is None:
            self._service.retry_saved_options()
            await self._back_up()
            self._show_alerts()  # each round: an urgent one is repeated
            return
        error = await self._take_back()
        if error is not None:
            self._service.database_unavailable(error)
            self._store.trim(self._service.now() - MEMORY_KEEP_S)
        elif not self._store.in_memory:
            self._load_backup_state()

    async def last_try(self) -> None:
        """After the service has shut down: save what is only in memory, such as a cold
        latch or a changed mode, if the file can be opened now. Never raises. Takes little
        longer than LAST_TRY_S: a database in the old format is not converted here."""
        if self._service.database_error is None:
            return
        try:
            async with asyncio.timeout(LAST_TRY_S):
                error = await self._take_back(ending=True)
        except Exception as exc:
            error = repr(exc)
        if error is not None:
            log.error("the database could not be used until the end; what was only in memory "
                      "is lost: %s", error)

    async def _take_back(self, ending: bool = False) -> str | None:
        """Go on with the file, with what is in memory added to it. If that does not
        work, why not; then nothing has changed. ending: this is last_try."""
        now = self._service.now()
        try:
            file, moved = open_store(
                self._path, now, convert=self._unconverted is None and not ending)
        except NeedsConversion as exc:
            return self._unconverted or str(exc)
        except ConversionFailed as exc:
            log.error("the database cannot be used: %s", exc)
            self._unconverted = str(exc)
            return self._unconverted
        except (sqlite3.Error, OSError) as exc:
            return str(exc)
        try:
            if moved is not None:
                mark_cold_unknown(file, self._devices)
                self._service.post(reset_event(now, moved))
            async with self._service.quiet():
                if self._service.stopping and not ending:
                    return None
                # no await from here on, so nobody uses the store in between
                try:
                    file.add_rows_of(self._store)
                except sqlite3.Error as exc:
                    return str(exc)
                self._store.attach(file)
                self._service.database_returned()
        finally:
            file.close()  # after attach() this is no longer the file
        log.info("the database can be used again; what was kept in memory is in it")
        return None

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
            self._broken_off()
            raise
        except Exception as exc:
            if self._service.stopping:
                self._broken_off()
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
        return self._failed_at is None or now - self._failed_at < BACKUP_RETRY_S

    def _broken_off(self) -> None:
        log.info("the backup was broken off: the service is stopping")
        self._try_save_backup_state()  # an orderly end is no failure

    def _newest(self, now: float) -> float | None:
        """When the newest good backup in the folder was made."""
        return next((backup.taken_at(p) for p in backup.existing(self._folder, now)
                     if not backup.from_future(p, now)), None)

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
        path = backup.make(self._path, self._folder, now, lambda: self._service.stopping)
        size = path.stat().st_size
        try:
            backup.thin(self._folder, self._backups.keep, now)
        except OSError as exc:
            log.warning("old backups could not be removed: %s", exc)
        return path, size

    def _backup_made(self, now: float, path: Path, size: int, seconds: float) -> None:
        self._retry_at = self._failed_at = None
        self.last_backup, self._last_good = (now, True, str(path)), now
        self._alerts.clear()
        self._show_alerts()
        self._service.post(AlertEvent(
            wall=self._service.now(), key="backup_made", tier=Tier.INFO, kind="note",
            message=f"Database checked and backed up to {path}: {size / 1e6:.1f} MB "
                    f"in {seconds:.0f} s"))

    def _backup_failed(self, now: float, exc: Exception) -> None:
        self._retry_at, self._failed_at = self._mono() + BACKUP_RETRY_S, None
        text = " ".join(str(exc).split())[:_ERROR_MAX] or repr(exc)
        self.last_backup = (now, False, text)
        if isinstance(exc, backup.Damaged):
            log.error("the database %s failed its check: %s", self._path, text)
            self._alerts[DAMAGED_KEY] = (
                f"The database failed its check; {text}. No backup is made of it. Earlier "
                f"backups, if there are any, are kept in {self._folder}")
            return
        if not isinstance(exc, (sqlite3.Error, OSError)):
            log.error("the backup failed unexpectedly", exc_info=exc)
        self._alerts[FAILED_KEY] = _failed_text(text)

    def _show_alerts(self) -> None:
        for key, (tier, title) in _ALERTS.items():
            self._service.alerts.set(key, tier, title, self._alerts.get(key))

    def _load_backup_state(self) -> None:
        """Take over from earlier runs, also a failure and the wait after it."""
        if not self._backups.every_days:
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
        except Exception as exc:
            log.warning("what is saved about the last backup cannot be read: %r", exc)
        else:
            self.last_backup, self._last_good, self._alerts = last, last_good, alerts
            if started is not None:
                self._ended_during_backup(started)
            elif last is not None and not last[1]:
                self._retry_at, self._failed_at = self._mono() + BACKUP_RETRY_S, last[0]
        self._show_alerts()
        self._show()

    def _ended_during_backup(self, started: float) -> None:
        """Perhaps because of it: out of memory, or the power gave way under the load. So
        not again soon after every start."""
        text = "the service or the Pi ended during the backup"
        log.warning("the last backup failed: %s", text)
        self.last_backup = (started, False, text)
        self._alerts[FAILED_KEY] = _failed_text(text)
        self._retry_at = self._mono() + BACKUP_RETRY_S
        self._try_save_backup_state()

    def _save_backup_state(self, started: float | None = None) -> None:
        self._store.set_state(BACKUP_KEY, json.dumps(
            {"last": self.last_backup, "last_good": self._last_good, "started": started,
             "alerts": self._alerts}), durable=True)

    def _try_save_backup_state(self) -> None:
        self._show()
        try:
            self._save_backup_state()
        except sqlite3.Error as exc:
            log.warning("the result of the backup could not be saved: %s", exc)

    def _show(self) -> None:
        """For the status."""
        if not self._backups.every_days:
            return
        failed = self.last_backup if self.last_backup and not self.last_backup[1] else None
        self._service.backup = {
            "last_good": self._last_good, "last_failed": failed and failed[0],
            "error": failed and failed[2]}
