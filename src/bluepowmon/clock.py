"""Whether the wall clock can be trusted.

A Raspberry Pi has no real-time clock. After a boot its wall clock can be unset or
old, and it jumps, perhaps by months, when network time arrives.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

MIN_PLAUSIBLE_WALL = 1_700_000_000.0  # earlier than this, the clock is not set
STEADY_S = 300  # without a jump for this long, the clock is trusted
FAR_S = 86400  # a jump ahead by more than this is told, for as long
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")  # Linux makes a new one at each boot
JUMP_S = 30  # a larger change against the monotonic clock between two looks is a jump


def duration(seconds: float) -> str:
    """For a message. Whole units, rounded down from hours on."""
    if seconds < 2 * 3600:
        return f"{seconds / 60:.0f} min"
    if seconds < 48 * 3600:
        return f"{seconds // 3600:.0f} hours"
    return f"{seconds // 86400:.0f} days"


def read_boot_id(path: Path = BOOT_ID) -> str | None:
    """Two runs with the same one can compare their monotonic clocks. None: not known."""
    try:
        return path.read_text(encoding="ascii").strip() or None
    except (OSError, ValueError):
        return None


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
        self._trusted_offset: float | None = None  # at the last look that trusted it
        self._far_jump: tuple[float, float] | None = None  # seconds ahead, monotonic time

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
            ahead = 0.0 if self._trusted_offset is None else offset - self._trusted_offset
            if abs(ahead) > FAR_S:
                self._far_jump = (ahead, mono) if ahead > 0 else None
            self._trusted_offset = offset
        elif self._untrusted_since is None:
            self._untrusted_since = mono
        return self._trusted

    @property
    def trusted(self) -> bool:
        """The answer of the last look."""
        return self._trusted

    @property
    def jumped_s(self) -> float | None:
        """How far it jumped ahead, if that was more than FAR_S, less than FAR_S ago, and it
        was trusted before and after."""
        if self._far_jump is None or self._mono() - self._far_jump[1] >= FAR_S:
            return None
        return self._far_jump[0]

    @property
    def untrusted_s(self) -> float | None:
        """For how long it has not been trusted; None if it is."""
        return None if self._untrusted_since is None else self._mono() - self._untrusted_since
