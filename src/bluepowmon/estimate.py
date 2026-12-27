"""Roughly how long until a battery is full, or empty, at its present current."""
from __future__ import annotations

from collections.abc import Sequence

WINDOW_S = 600  # the current is averaged over this long
FRESH_S = 180  # the newest reading may be at most this old
MIN_READINGS = 3
MIN_CURRENT_A = 0.5  # less than this is neither charging nor discharging
MAX_HOURS = 720


def estimate(readings: Sequence[tuple[float, float]], remaining_ah: float | None,
             full_ah: float | None, now: float) -> dict | None:
    """``readings`` are (time, current in A, positive = charging), newest last.

    {"kind": "to_full" | "to_empty", "hours": float}, or None if it cannot be said.
    """
    recent = [(ts, amps) for ts, amps in readings if 0 <= now - ts <= WINDOW_S]
    if (len(recent) < MIN_READINGS or now - recent[-1][0] > FRESH_S
            or remaining_ah is None or full_ah is None):
        return None
    current = sum(amps for _, amps in recent) / len(recent)
    if not abs(current) >= MIN_CURRENT_A:  # also NaN
        return None
    kind, left = (("to_full", full_ah - remaining_ah) if current > 0
                  else ("to_empty", remaining_ah))
    hours = left / abs(current)
    if not 0 <= hours <= MAX_HOURS:
        return None
    return {"kind": kind, "hours": round(hours, 1)}
