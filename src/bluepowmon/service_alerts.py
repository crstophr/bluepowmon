"""Alerts about the service itself, such as a database that cannot be opened.

Those about a device come from the rules in alerts.py. Here the caller says when one
begins and ends; this only avoids saying the same thing twice.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from bluepowmon.alerts import AlertEvent, Tier


@dataclass
class _Active:
    tier: Tier
    title: str
    message: str
    since: float  # wall clock
    urgent_at: float | None = None  # monotonic; when it was last sent as urgent


class ServiceAlerts:
    def __init__(
        self, post: Callable[[AlertEvent], None], mono: Callable[[], float],
        wall: Callable[[], float], repeat_s: Callable[[], float],
    ) -> None:
        """repeat_s: how long after the last event an urgent alert is sent again."""
        self._post = post
        self._mono = mono
        self._wall = wall
        self._repeat_s = repeat_s
        self._active: dict[str, _Active] = {}

    def set(self, key: str, tier: Tier, title: str, message: str | None,
            repeat_s: float | None = None, told: bool = False,
            urgent_at: float | None = None) -> None:
        """A message raises the alert, also again if it becomes urgent, or repeats an urgent
        one once repeat_s has passed; None clears it. One that is urgent on and off is sent
        as such only once in that time. Without an event, the message still replaces the last
        one. repeat_s: instead of the common one; such a repeat is sent also when it comes
        late, as the next one may be a day away. told: it was sent lately, before a restart, so
        raising it now makes no event. urgent_at: monotonic; when an earlier run last sent it
        as urgent. That counts as if this one had."""
        mono, wall = self._mono(), self._wall()
        alert = self._active.get(key)
        if message is None:
            if alert is not None:
                del self._active[key]
                self._post(AlertEvent(wall, key, alert.tier, "cleared", f"Cleared: {alert.title}"))
            return
        if alert is None:
            if tier is Tier.URGENT and not told and urgent_at is not None:
                told = mono - urgent_at < (self._repeat_s() if repeat_s is None else repeat_s)
            if tier is Tier.URGENT and (not told or urgent_at is None):
                urgent_at = mono
            self._active[key] = _Active(tier, title, message, wall, urgent_at)
            if not told:
                self._post(AlertEvent(wall, key, tier, "raised", message))
            return
        rises = alert.tier is not tier
        alert.tier, alert.title, alert.message = tier, title, message
        if tier is not Tier.URGENT:
            return
        own_repeat_s = repeat_s
        repeat_s = self._repeat_s() if repeat_s is None else repeat_s
        if alert.urgent_at is None or mono - alert.urgent_at >= repeat_s:
            alert.urgent_at = mono
            again = "repeat" if own_repeat_s is None else "returned"  # see Dispatcher._is_stale
            self._post(AlertEvent(wall, key, tier, "raised" if rises else again, message))

    def urgent_at(self, key: str) -> float | None:
        """Monotonic; when it was last sent as urgent. None if it was not or is not active."""
        alert = self._active.get(key)
        return None if alert is None else alert.urgent_at

    def is_active(self, key: str) -> bool:
        return key in self._active

    def active(self) -> list[dict[str, str]]:
        """Those active now, the oldest first."""
        return [
            {"key": key, "tier": a.tier.value, "title": a.title, "message": a.message,
             "since": datetime.fromtimestamp(a.since, UTC).isoformat(
                 timespec="seconds").replace("+00:00", "Z")}
            for key, a in self._active.items()]
