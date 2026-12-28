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
    sent_at: float  # monotonic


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

    def set(self, key: str, tier: Tier, title: str, message: str | None) -> None:
        """A message raises the alert, also again if the tier is worse now, or repeats an
        urgent one once repeat_s has passed; None clears it. Without an event, the message
        still replaces the last one."""
        mono, wall = self._mono(), self._wall()
        alert = self._active.get(key)
        if message is None:
            if alert is not None:
                del self._active[key]
                self._post(AlertEvent(wall, key, alert.tier, "cleared", f"Cleared: {alert.title}"))
            return
        if alert is None:
            self._active[key] = _Active(tier, title, message, wall, mono)
            self._post(AlertEvent(wall, key, tier, "raised", message))
            return
        worse = list(Tier).index(tier) < list(Tier).index(alert.tier)
        alert.tier, alert.title, alert.message = tier, title, message
        if worse:
            alert.sent_at = mono
            self._post(AlertEvent(wall, key, tier, "raised", message))
            return
        if tier is Tier.URGENT and mono - alert.sent_at >= self._repeat_s():
            alert.sent_at = mono
            self._post(AlertEvent(wall, key, tier, "repeat", message))

    def active(self) -> list[dict[str, str]]:
        """Those active now, the oldest first."""
        return [
            {"key": key, "tier": a.tier.value, "title": a.title, "message": a.message,
             "since": datetime.fromtimestamp(a.since, UTC).isoformat(
                 timespec="seconds").replace("+00:00", "Z")}
            for key, a in self._active.items()]
