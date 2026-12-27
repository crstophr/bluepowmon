"""Looks after the database while the service runs: takes it back once it can be opened.

A database that cannot be opened (card read-only or full, permissions) must not end the
service. It then goes on with one in memory, and the Keeper tries the file again.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config
from bluepowmon.monitor import wait_first
from bluepowmon.service import Service
from bluepowmon.store import Store, open_store

log = logging.getLogger(__name__)

ROUND_S = 600
MEMORY_KEEP_S = 86400  # of the readings and events, while they are only in memory


def reset_event(wall: float, moved: str) -> AlertEvent:
    """For a damaged database that open_store has moved aside."""
    return AlertEvent(
        wall=wall, key="database_reset", tier=Tier.URGENT, kind="note",
        message=f"Database was unreadable; moved to {moved}, started a fresh one "
                "(saved state and history lost)")


class Keeper:
    def __init__(self, service: Service, store: Store, cfg: Config, *,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        """store: the one that the service and everything else uses."""
        self._service = service
        self._store = store
        self._path = cfg.db_path
        self._sleep = sleep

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
            return
        error = await self._take_back()
        if error is not None:
            self._service.database_unavailable(error)
            self._store.trim(self._service.now() - MEMORY_KEEP_S)

    async def _take_back(self) -> str | None:
        """Go on with the file, with what is in memory added to it. If that does not
        work, why not; then nothing has changed."""
        now = self._service.now()
        try:
            file, moved = open_store(self._path, now)
        except (sqlite3.Error, OSError) as exc:
            return str(exc)
        try:
            if moved is not None:
                self._service.post(reset_event(now, moved))
            async with self._service.quiet():
                if self._service.stopping:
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
