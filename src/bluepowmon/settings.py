"""A writable device setting: what values it takes and how they are shown.

Drivers declare theirs (Driver.settings). Values arrive from outside, often as
text, so ``parse`` accepts what is unambiguous and explains what is not.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

Value = bool | int | float | str

_TOLERANCE = 1e-6  # float error, as in 13.8 + 3 * 0.1
_SWITCH_WORDS = {"on": True, "true": True, "off": False, "false": False}


@dataclass(frozen=True, kw_only=True)
class Setting:
    key: str
    title: str
    kind: str  # "number" | "choice" | "switch"
    unit: str = ""
    lo: float | None = None  # number only, inclusive
    hi: float | None = None
    step: float | None = None  # None = any value in the range
    choices: tuple[str, ...] = ()
    warning: str = ""  # shown with every proposal
    live: bool = False  # present value is in the reading, not in read_settings

    def parse(self, value: object) -> Value:
        """The value in its proper type; ValueError with a readable reason."""
        if self.kind == "switch":
            return self._parse_switch(value)
        if self.kind == "choice":
            return self._parse_choice(value)
        return self._parse_number(value)

    def _parse_switch(self, value: object) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in _SWITCH_WORDS:
            return _SWITCH_WORDS[value.lower()]
        raise ValueError(f"{self.key}: must be on or off, got {value!r}")

    def _parse_choice(self, value: object) -> str:
        if isinstance(value, str):
            for choice in self.choices:
                if choice.lower() == value.lower():
                    return choice
        raise ValueError(f"{self.key}: must be one of {', '.join(self.choices)}, got {value!r}")

    def _parse_number(self, value: object) -> int | float:
        number = math.nan
        # bool is an int to Python, but "true volts" is a mistake
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            try:
                number = float(value)
            except (ValueError, OverflowError):
                pass
        if not math.isfinite(number):
            raise ValueError(f"{self.key}: must be a number, got {value!r}")
        if (self.lo is not None and number < self.lo) or (
                self.hi is not None and number > self.hi):
            raise ValueError(f"{self.key}: must be {self._range()}, got {value!r}")
        if self.step is not None:
            base = 0.0 if self.lo is None else self.lo
            nearest = base + round((number - base) / self.step) * self.step
            if abs(number - nearest) > _TOLERANCE:
                raise ValueError(
                    f"{self.key}: must be in steps of {self.show(self.step)} "
                    f"from {self.show(base)}, got {value!r}")
            if self.lo is not None and self.step % 1 == 0 and self.lo % 1 == 0:
                return round(number)
        return round(number, 3)

    def _range(self) -> str:
        if self.hi is None:
            return f"at least {self.show(self.lo)}"
        if self.lo is None:
            return f"at most {self.show(self.hi)}"
        return f"{self.show(self.lo)} to {self.show(self.hi)}"

    def show(self, value: Value | None) -> str:
        """The value in words: "14.0 V", "on", "lithium", "unknown"."""
        if value is None:
            return "unknown"
        if isinstance(value, bool):
            return "on" if value else "off"
        if isinstance(value, str):
            return value
        # as many decimals as the step has, more if the value needs them, so that
        # an off-step value read from a device is not hidden by rounding
        whole, _, decimals = f"{value:.3f}".partition(".")
        decimals = decimals.rstrip("0")
        if self.step is not None:
            decimals = decimals.ljust(len(f"{self.step:.3f}".partition(".")[2].rstrip("0")), "0")
        text = f"{whole}.{decimals}" if decimals else whole
        return f"{text} {self.unit}" if self.unit else text

    def describe(self) -> dict[str, object]:
        """For a client that has to choose a value; empty fields are left out."""
        fields = {
            "key": self.key, "title": self.title, "kind": self.kind, "unit": self.unit,
            "min": self.lo, "max": self.hi, "step": self.step,
            "choices": list(self.choices), "warning": self.warning,
        }
        return {name: value for name, value in fields.items() if value not in (None, "", [])}


def same(a: Value | None, b: Value | None) -> bool:
    """Whether two values are the same setting. None (unknown) never is."""
    if a is None or b is None:
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= _TOLERANCE
    return a == b
