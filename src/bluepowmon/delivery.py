"""Gets alert events out: into the outbox, then to the notifiers.

Device monitors only ``post`` events, which touches the database but never the
network. The service's delivery loop does the sending, so a slow or dead network
holds up no device. Posting also adds each event to the history of past events.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.notify import Dispatcher
from bluepowmon.store import Store

log = logging.getLogger(__name__)

UNQUEUED_MAX = 200  # events kept in memory while the outbox cannot be written
# direct sends per delivery round while the outbox cannot be written
DIRECT_SENDS_PER_ROUND = 1


class Delivery:
    def __init__(
        self, dispatcher: Dispatcher, store: Store,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dispatcher = dispatcher
        self._store = store
        self._mono = mono
        self.wake = asyncio.Event()  # set when there is something to deliver
        self._unqueued: list[AlertEvent] = []  # events whose enqueue failed, oldest first
        self._posted: dict[int, float] = {}  # monotonic, by id() of those events
        self._unqueued_since: float | None = None  # monotonic; first held a non-INFO event
        self._backlog_since: float | None = None  # monotonic; outbox first left non-empty
        self._direct_sends_left = DIRECT_SENDS_PER_ROUND

    def post(self, events: list[AlertEvent], label: str = "") -> None:
        """Queue events for delivery. Never raises: what the outbox does not take
        is kept in memory, and the next round tries again and reports it. ``label``
        goes in front of the messages that are sent; the history has the device."""
        if not events:
            return
        held = [replace(e, message=label + e.message) for e in events]
        self._unqueued += held
        self._posted.update((id(e), self._mono()) for e in held)
        try:
            self._queue_held()
        except Exception:
            log.warning("outbox not writable; alerts are held in memory", exc_info=True)
        self.wake.set()
        for e in events:  # after queueing: the history matters less than the alert
            try:
                self._store.add_event(e.wall, e.device, e.key, e.tier.value, e.kind, e.message)
            except Exception:
                log.warning("event %s not added to the history", e.key, exc_info=True)

    def _queue_held(self) -> None:
        """Move the held events to the outbox, oldest first, one at a time."""
        try:
            while self._unqueued:
                event = self._unqueued[0]
                self._dispatcher.enqueue([event], self._held_s(event))
                del self._unqueued[0]
        except Exception:
            del self._unqueued[:-UNQUEUED_MAX]
            raise
        finally:
            self._note_held()

    def _held_s(self, event: AlertEvent) -> float:
        now = self._mono()
        return now - self._posted.get(id(event), now)

    def waiting(self, clock_trusted: bool) -> list[float]:
        """For how long each alert has waited to be sent, in the outbox or in memory; INFO
        events do not count. clock_trusted: see Dispatcher.waiting."""
        return [*self._dispatcher.waiting(clock_trusted),
                *(self._held_s(e) for e in self._unqueued if e.tier is not Tier.INFO)]

    def _note_held(self) -> None:
        """How long an alert has been held in memory, for the dead-man check."""
        now = self._mono()
        self._posted = {id(e): self._posted.get(id(e), now) for e in self._unqueued}
        if not any(e.tier is not Tier.INFO for e in self._unqueued):
            self._unqueued_since = None
        elif self._unqueued_since is None:
            self._unqueued_since = self._mono()

    def start_round(self) -> None:
        self._direct_sends_left = DIRECT_SENDS_PER_ROUND

    async def push(self) -> None:
        """Queue the held events. If the outbox still cannot be written, send up
        to the round's remaining DIRECT_SENDS_PER_ROUND of the non-INFO ones
        directly (urgent before warning, then oldest first), and re-raise. An
        event every notifier accepted directly is not kept (it would be delivered
        twice); INFO events, refused ones and ones over the budget are (a
        duplicate beats a lost alert)."""
        try:
            self._queue_held()
        except Exception:
            # stable sort: urgent first, list order (oldest first) within a tier
            eligible = sorted((e for e in self._unqueued if e.tier is not Tier.INFO),
                              key=lambda e: e.tier is not Tier.URGENT)
            for event in eligible[:max(0, self._direct_sends_left)]:
                self._direct_sends_left -= 1
                if await self._dispatcher.send_now(event):
                    # by identity, on the present list: more may have been posted
                    self._unqueued = [e for e in self._unqueued if e is not event]
            self._note_held()
            raise

    async def flush(self, mono: float) -> None:
        """Flush the outbox and track how long it has been non-empty."""
        try:
            await self._dispatcher.flush()
        finally:
            try:
                backlog = self._dispatcher.backlog()
            except Exception:
                log.exception("outbox count failed")
                backlog = 1 if self._backlog_since is not None else 0
            if backlog == 0:
                self._backlog_since = None
            elif self._backlog_since is None:
                self._backlog_since = mono

    def lost(self, mono: float, limit: float) -> bool:
        """Alerts are not getting through: the outbox has been stuck, an alert
        was dropped for good recently, or one has been held in memory, for
        longer than ``limit`` seconds."""
        if self._backlog_since is not None and mono - self._backlog_since > limit:
            return True
        dropped = self._dispatcher.last_drop_at
        if dropped is not None and mono - dropped < limit:
            return True
        return self._unqueued_since is not None and mono - self._unqueued_since > limit
