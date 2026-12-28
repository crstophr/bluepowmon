"""Whether the wall clock can be trusted.

A Raspberry Pi has no real-time clock. After a boot its wall clock can be unset or
old, and it jumps, perhaps by months, when network time arrives.
"""

from __future__ import annotations

from collections.abc import Callable

MIN_PLAUSIBLE_WALL = 1_700_000_000.0  # earlier than this, the clock is not set
STEADY_S = 300  # without a jump for this long, the clock is trusted
JUMP_S = 30  # a larger change against the monotonic clock between two looks is a jump


class ClockWatch:
    """Compares the wall clock with the monotonic one at each look. A clock that is
    wrong but steady cannot be told."""

    def __init__(self, mono: Callable[[], float], wall: Callable[[], float]) -> None:
        self._mono = mono
        self._wall = wall
        self._offset = wall() - mono()
        self._steady_since = mono()  # starting up counts as a jump
        self._trusted = False
        self._untrusted_since: float | None = mono()

    def observe(self) -> bool:
        """Look at both clocks now; whether the wall clock is trusted."""
        mono, wall = self._mono(), self._wall()
        offset = wall - mono
        if abs(offset - self._offset) > JUMP_S:
            self._steady_since = mono
        self._offset = offset
        self._trusted = wall >= MIN_PLAUSIBLE_WALL and mono - self._steady_since >= STEADY_S
        if self._trusted:
            self._untrusted_since = None
        elif self._untrusted_since is None:
            self._untrusted_since = mono
        return self._trusted

    @property
    def trusted(self) -> bool:
        """The answer of the last look."""
        return self._trusted

    @property
    def untrusted_s(self) -> float | None:
        """For how long it has not been trusted; None if it is."""
        return None if self._untrusted_since is None else self._mono() - self._untrusted_since
