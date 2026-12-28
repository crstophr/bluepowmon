"""Notifiers, the persistent outbox dispatcher and the dead-man ping."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

import httpx

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.clock import MIN_PLAUSIBLE_WALL
from bluepowmon.store import Store

log = logging.getLogger(__name__)

LATE_AFTER_S = 300
HTTP_TIMEOUT_S = 10
# On a whole send. httpx's limit is per read or write, so a server that answers in
# drips could otherwise hold it up for ever.
SEND_LIMIT_S = 30
# Of these only the newest is kept in the queue, per alert and kind.
REPLACED_KINDS = frozenset({"repeat", "returned"})
ROUND_MAX = 50  # events per flush, so that a long queue does not hold up the rest of a round
# ntfy answers these when the request itself is wrong; retrying cannot help.
PERMANENT_STATUS = frozenset({400, 401, 403, 404, 413})

_PRIORITY = {Tier.URGENT: "5", Tier.WARNING: "3"}
_ORDER = {Tier.URGENT: 0, Tier.WARNING: 1, Tier.INFO: 2}
_TAGS = {Tier.URGENT: "rotating_light", Tier.WARNING: "warning"}


class PermanentRejection(Exception):
    """The notifier refused the event for good (retrying cannot help): the
    event is dropped, and the drop is recorded for the dead-man check."""


def _reason(exc: Exception) -> str:
    """Why a send failed, for the status. Never the text of an exception, because that can
    hold the URL, except for the HTTP status that is given here."""
    if isinstance(exc, PermanentRejection) and re.fullmatch(r"HTTP \d{3}", str(exc)):
        return str(exc)
    return type(exc).__name__


class Notifier(Protocol):
    name: str

    async def send(self, event: AlertEvent) -> bool:
        """Deliver the event. False means try again later; PermanentRejection
        means it can never be delivered and is dropped. After a False, an attribute
        ``failure`` can say why, without anything private."""
        ...


class LogNotifier:
    name = "log"

    async def send(self, event: AlertEvent) -> bool:
        log.info("alert [%s] %s %s: %s", event.tier.value, event.key, event.kind, event.message)
        return True


class NtfyNotifier:
    name = "ntfy"

    def __init__(
        self, url: str, token: str = "", client: httpx.AsyncClient | None = None
    ) -> None:
        self._url = url
        self._token = token
        self._client = client or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        self.failure: str | None = None  # why the last send gave False

    async def send(self, event: AlertEvent) -> bool:
        if event.tier is Tier.INFO:
            return True
        headers = {
            "Title": "bluepowmon: " + event.key.encode("ascii", "replace").decode(),
            "Priority": _PRIORITY[event.tier],
            "Tags": _TAGS[event.tier],
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            resp = await self._client.post(
                self._url, content=event.message.encode("utf-8"), headers=headers
            )
        except Exception as exc:
            self.failure = _reason(exc)
            log.warning("ntfy send failed: %s", self.failure)
            return False
        if resp.status_code in PERMANENT_STATUS:
            log.error(
                "ntfy rejected the alert permanently (HTTP %d); dropping %s %s",
                resp.status_code, event.key, event.kind,
            )
            raise PermanentRejection(f"HTTP {resp.status_code}")
        if not resp.is_success:  # a redirect too: following it would take the token along
            self.failure = f"HTTP {resp.status_code}"
            log.warning("ntfy send failed: %s", self.failure)
            return False
        return True


def _to_json(event: AlertEvent) -> str:
    d = asdict(event)
    d["tier"] = event.tier.value
    return json.dumps(d)


def _from_json(text: str) -> AlertEvent:
    d = json.loads(text)
    return AlertEvent(
        wall=float(d["wall"]),
        key=d["key"],
        tier=Tier(d["tier"]),
        kind=d["kind"],
        message=d["message"],
        device=d.get("device", ""),  # absent in rows from before 2026-12-26
    )


@dataclass
class _Waiting:
    """An alert in the outbox."""

    since: float  # monotonic; when it was posted, or found there if an earlier run did
    wall: float | None = None  # then, when that posted it


class Dispatcher:
    def __init__(
        self,
        store: Store,
        notifiers: list[Notifier],
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._notifiers = notifiers
        self._wall = wall
        self._mono = mono
        self.active_at = mono()  # when the last send ended
        # monotonic time a notifier last dropped an event for good
        self.last_drop_at: float | None = None
        self.last_drop_reason = ""
        # why a send last failed (see _reason), with its wall and its monotonic time
        self.last_failure: tuple[float, str] | None = None
        self._failed_at = 0.0
        self._waiting: dict[int, _Waiting] = {}  # by row id; not the INFO ones
        # row id -> names of notifiers that already accepted it (memory only)
        self._sent: dict[int, set[str]] = {}
        self._added = False  # rows were added since _pending() last looked
        self._flushing = asyncio.Lock()
        self._sending: int | None = None  # row id that flush() is sending at the moment
        # (device, key, kind) -> row id of the newest queued event of REPLACED_KINDS;
        # None: queue not read yet
        self._repeats: dict[tuple[str, str, str], int] | None = None

    async def _send_one(self, n: Notifier, event: AlertEvent) -> bool:
        """One notifier's attempt. A permanent rejection counts as accepted
        (the event is dropped) and its time is recorded."""
        try:
            async with asyncio.timeout(SEND_LIMIT_S):
                accepted = await n.send(event)
            if not accepted:
                self._note_failure(getattr(n, "failure", None) or "not accepted")
            return accepted
        except PermanentRejection as exc:
            self.last_drop_at, self.last_drop_reason = self._mono(), _reason(exc)
            self._note_failure(self.last_drop_reason)
            return True
        except Exception as exc:
            self._note_failure(_reason(exc))
            log.warning("%s send failed: %r", n.name, exc)
            return False
        finally:
            self.active_at = self._mono()

    def _note_failure(self, reason: str) -> None:
        self.last_failure, self._failed_at = (self._wall(), reason), self._mono()

    def failure_within(self, seconds: float) -> str | None:
        """Why a send last failed, if that was not longer ago."""
        if self.last_failure is None or self._mono() - self._failed_at > seconds:
            return None
        return self.last_failure[1]

    def last_drop(self) -> tuple[float, str] | None:
        """How long ago a notifier last dropped an event for good, and why."""
        if self.last_drop_at is None:
            return None
        return self._mono() - self.last_drop_at, self.last_drop_reason

    def waiting(self, clock_trusted: bool) -> list[float]:
        """For how long each alert in the outbox has waited, INFO events left out. Does not
        read the database. How long those of an earlier run waited before this one only the
        wall clock can tell."""
        mono, wall = self._mono(), self._wall()
        return [max(mono - w.since, wall - w.wall if clock_trusted and w.wall is not None
                    and w.wall >= MIN_PLAUSIBLE_WALL else 0.0)
                for w in self._waiting.values()]

    def _done(self, row_id: int) -> None:
        self._store.outbox_done(row_id)
        self._forget([row_id])

    def _forget(self, row_ids: list[int]) -> None:
        """These rows are no longer in the outbox."""
        gone = set(row_ids)
        for row_id in gone:
            self._sent.pop(row_id, None)
            self._waiting.pop(row_id, None)
        if self._repeats:
            self._repeats = {a: i for a, i in self._repeats.items() if i not in gone}

    def forget_queue(self) -> None:
        """Forget what is known about the rows: the store has another database now. Only
        while no flush runs, so exchange the database and call this within paused():
        flush() would remove the row it was sending from the new database, by an id that
        means another alert there."""
        self._repeats = None
        self._sent.clear()
        self._waiting.clear()
        self._added = False

    def paused(self) -> asyncio.Lock:
        """``async with`` this no flush runs: one in progress ends first."""
        return self._flushing

    def backlog(self) -> int:
        return self._store.outbox_count()

    def enqueue(self, events: list[AlertEvent], waited_s: float = 0.0) -> None:
        """Add the events to the outbox. A repeat takes the place of the one still
        queued for the same alert, so that an outage does not pile them up, and so does
        a return. waited_s: how long ago they were posted."""
        if self._repeats is None:
            self._repeats = self._queued_repeats()
        for e in events:
            if e.kind in REPLACED_KINDS:
                row_id, waiting = self._enqueue_repeat(e, self._repeats)
            else:
                row_id, waiting = self._store.outbox_add(_to_json(e)), None
            if e.tier is not Tier.INFO:
                self._waiting[row_id] = waiting or _Waiting(self._mono() - waited_s)
            self._added = True

    def _enqueue_repeat(self, event: AlertEvent,
                        repeats: dict[tuple[str, str, str], int],
                        ) -> tuple[int, _Waiting | None]:
        """Its row, and since when the one has waited whose place it took."""
        alert = event.device, event.key, event.kind
        before = repeats.get(alert)
        # one being sent stays: flush() has yet to note whether it was delivered
        drop = [] if before is None or before == self._sending else [before]
        repeats[alert] = self._store.outbox_replace(_to_json(event), drop)
        waiting = None
        for row_id in drop:
            self._sent.pop(row_id, None)
            waiting = self._waiting.pop(row_id, None)
        return repeats[alert], waiting

    def _queued_repeats(self) -> dict[tuple[str, str, str], int]:
        repeats = {}
        for row_id, text in self._store.outbox_pending():
            try:
                event = _from_json(text)
            except (ValueError, KeyError, TypeError):
                continue  # _pending() reports and drops it
            if event.kind in REPLACED_KINDS:
                repeats[event.device, event.key, event.kind] = row_id
        return repeats

    async def send_now(self, event: AlertEvent) -> bool:
        """Send to every notifier without touching the store (for when the
        outbox cannot be written). True if every notifier accepted it."""
        ok = True
        for n in self._notifiers:
            accepted = await self._send_one(n, event)
            ok = ok and accepted
        return ok

    def _pending(self) -> list[tuple[int, AlertEvent]]:
        """The queue in reverse: the last one is to be sent next. Urgent goes before
        warning before info, and oldest first within a tier. The events of one alert keep
        their order: if its tier rose, the older ones go along with the urgent one."""
        self._added = False
        events = []
        for row_id, text in self._store.outbox_pending():
            try:
                events.append((row_id, _from_json(text)))
            except (ValueError, KeyError, TypeError) as exc:
                log.error("dropping malformed outbox row %d: %r", row_id, exc)
                self._done(row_id)
        now = self._mono()
        self._waiting = {row_id: self._waiting.get(row_id) or _Waiting(now, event.wall)
                         for row_id, event in events if event.tier is not Tier.INFO}
        first: dict[tuple[str, str], int] = {}  # by alert: the best place of this or a later row
        ranked = []
        for row_id, event in reversed(events):
            alert = event.device, event.key
            first[alert] = min(_ORDER[event.tier], first.get(alert, _ORDER[event.tier]))
            ranked.append((first[alert], row_id, event))
        ranked.sort(key=lambda r: r[:2], reverse=True)
        return [(row_id, event) for _, row_id, event in ranked]

    def _is_stale(self, event: AlertEvent) -> bool:
        return event.kind == "repeat" and self._wall() - event.wall > LATE_AFTER_S

    def _drop_stale(
        self, queue: list[tuple[int, AlertEvent]]
    ) -> list[tuple[int, AlertEvent]]:
        """The queue without the repeats that are too old to send, which are removed
        from the outbox in one go."""
        stale = [row_id for row_id, event in queue if self._is_stale(event)]
        if not stale:
            return queue
        try:
            self._store.outbox_done_many(stale)
        except Exception as exc:
            # flush() meets them again, after the alerts that go before them
            log.warning("old repeats not removed from the outbox: %r", exc)
            return queue
        self._forget(stale)
        gone = set(stale)
        return [(row_id, event) for row_id, event in queue if row_id not in gone]

    async def flush(self) -> int:
        """Deliver up to ROUND_MAX pending events, most urgent first; stop at the first
        failure. The next flush starts again with the most urgent, so a refused lower one
        does not hold it up."""
        async with self._flushing:
            return await self._flush()

    async def _flush(self) -> int:
        delivered = 0
        queue = self._drop_stale(self._pending())
        while delivered < ROUND_MAX:
            if self._added:  # during the last send: it may be more urgent than the rest
                queue = self._pending()
            if not queue:
                break
            row_id, event = queue.pop()
            if self._is_stale(event):  # since the start of this flush
                self._done(row_id)
                continue
            if self._wall() - event.wall > LATE_AFTER_S:
                stamp = datetime.fromtimestamp(event.wall, UTC).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
                event = replace(event, message=f"[{stamp}] {event.message}")
            done = self._sent.setdefault(row_id, set())
            ok = True
            self._sending = row_id
            try:
                for n in self._notifiers:
                    if n.name in done:
                        continue
                    accepted = await self._send_one(n, event)
                    if accepted:
                        done.add(n.name)
                    else:
                        ok = False
            finally:
                self._sending = None
            if not ok:
                break
            self._done(row_id)
            delivered += 1
        return delivered


async def deadman_ping(url: str, client: httpx.AsyncClient) -> str | None:
    """None if it got through, else why not, without anything private."""
    try:
        async with asyncio.timeout(SEND_LIMIT_S):
            resp = await client.get(url, timeout=HTTP_TIMEOUT_S)
    except Exception as exc:
        failure = _reason(exc)
    else:
        if resp.is_success:
            return None
        failure = f"HTTP {resp.status_code}"
    log.warning("dead-man ping failed: %s", failure)
    return failure
