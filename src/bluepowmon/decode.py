"""Turn raw settings blocks into (label, value) rows for `snapshot --full`.

Known items get a name and a unit; everything else is shown as raw hex.
Nothing here raises on odd input: unknown or short data falls back to raw rows.
"""

from __future__ import annotations

import re

Rows = list[tuple[str, str]]

_BATTERY_TYPES = {4: "lithium"}

# register offset from 0xE001 -> (label, kind); kinds: a = x0.01 A, v = x0.1 V,
# ah, s, min, days
_E001 = {
    0xE001: ("max charging current", "a"),
    0xE002: ("battery capacity", "ah"),
    0xE005: ("over voltage protection", "v"),
    0xE006: ("charge limit voltage", "v"),
    0xE007: ("equalization voltage", "v"),
    0xE008: ("boost voltage", "v"),
    0xE009: ("float voltage", "v"),
    0xE00A: ("boost return voltage", "v"),
    0xE00B: ("low voltage recover", "v"),
    0xE00C: ("low voltage warning", "v"),
    0xE00D: ("low voltage disconnect", "v"),
    0xE00E: ("discharge limit voltage", "v"),
    0xE010: ("over-discharge delay", "s"),
    0xE011: ("equalization duration", "min"),
    0xE012: ("boost duration", "min"),
    0xE013: ("equalization interval", "days"),
    0xE038: ("low solar current shutdown", "a"),
}
_CLOCK = 0xE022


def _fmt(value: int, kind: str) -> str:
    if kind == "a":
        return f"{value / 100:.2f} A"
    if kind == "v":
        return f"{value / 10:.1f} V"
    if kind == "ah":
        return f"{value} Ah"
    return f"{value} {kind}"


def _ascii(regs: list[int]) -> str:
    out = bytearray()
    for r in regs:
        out += bytes([(r >> 8) & 0xFF, r & 0xFF])
    return out.replace(b"\x00", b" ").decode("ascii", "replace").strip()


def _reg_row(reg: int, value: int) -> tuple[str, str]:
    return (f"register 0x{reg:04X}", f"0x{value & 0xFFFF:04X}")


def _decode_e001(start: int, regs: list[int]) -> Rows:
    rows: Rows = []
    skip: set[int] = set()
    clock = regs[_CLOCK - start:_CLOCK - start + 6] if start <= _CLOCK else []
    if len(clock) == 6 and clock[0] and all(isinstance(x, int) for x in clock):
        y, mo, d, h, mi, s = clock
        rows.append(("clock", f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"))
        skip = set(range(_CLOCK, _CLOCK + 6))
    for i, v in enumerate(regs):
        reg = start + i
        if reg in skip:
            continue
        if reg in _E001:
            label, kind = _E001[reg]
            rows.append((label, _fmt(v, kind)))
        elif reg == 0xE003:
            rows.append(("system voltage (assumed)", f"{v >> 8} V / {v & 0xFF} V"))
        elif reg == 0xE004:
            rows.append(("battery type", _BATTERY_TYPES.get(v, str(v))))
        else:
            rows.append(_reg_row(reg, v))
    return rows


def decode_charger_settings(settings: dict[int, list[int]]) -> Rows:
    rows: Rows = []
    for start, regs in settings.items():
        try:
            if start == 0x000C:
                rows.append(("model", _ascii(regs)))
            elif start == 0x0014 and len(regs) >= 2:
                v = regs[1]
                rows.append(("software version", f"{regs[0]}.{v >> 8}.{v & 0xFF}"))
                rows.extend(_reg_row(start + i, r) for i, r in enumerate(regs[2:], 2))
            elif start == 0x001F:
                rows.append(("serial number", _ascii(regs)))
            elif start == 0xE001 or start == 0xE034:
                rows.extend(_decode_e001(start, regs))
            else:
                rows.extend(_reg_row(start + i, r) for i, r in enumerate(regs))
        except Exception:  # unknown never raises
            rows.extend(_reg_row(start + i, r) for i, r in enumerate(regs))
    return rows


def decode_charger_live(registers: tuple[int, ...]) -> Rows:
    named = {
        10: ("min battery voltage today", "v"),
        11: ("max battery voltage today", "v"),
    }
    rows: Rows = []
    for i, v in enumerate(registers):
        if i in named:
            rows.append((named[i][0], _fmt(v, "v")))
        elif i == 20:
            rows.append(("working days", str(v)))
        else:
            rows.append((f"live register {i}", f"0x{v & 0xFFFF:04X}"))
    return rows


def _word(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 2], "big")


def _temp(raw: int) -> str:
    return f"{(raw - 2730) / 10:.1f} C"


def _dp1(b: bytes) -> Rows:
    names = ["charge high temperature", "charge low temperature",
             "discharge high temperature", "discharge low temperature",
             "MOS high temperature"]
    rows: Rows = []
    for n, name in enumerate(names):
        off = n * 12
        if off + 12 > len(b):
            break
        rows.append((name, f"trip {_temp(_word(b, off))}, recover {_temp(_word(b, off + 6))}"))
    used = len(rows) * 12
    if used < len(b):
        rows.append((f"DP 1 from byte {used}", b[used:].hex()))
    return rows


def _dp70(b: bytes) -> Rows:
    items = [("cell over-voltage", 1000, 3), ("cell under-voltage", 1000, 3),
             ("pack over-voltage", 100, 2), ("pack under-voltage", 100, 2)]
    rows: Rows = []
    for n, (name, div, dec) in enumerate(items):
        off = n * 15
        if off + 15 > len(b):
            break
        v, r = _word(b, off), _word(b, off + 6)
        rows.append((name, f"trip {v / div:.{dec}f} V, recover {r / div:.{dec}f} V"))
    used = len(rows) * 15
    if used < len(b):
        rows.append((f"DP 70 from byte {used}", b[used:].hex()))
    return rows


def _dp146(b: bytes) -> Rows:
    parts = [p.strip() for p in re.split(rb"\x00+", b) if p.strip()]
    labels = ["firmware", "identity"]
    return [
        (labels[i] if i < len(labels) else f"product info {i + 1}",
         p.decode("ascii", "replace"))
        for i, p in enumerate(parts)
    ]


def decode_battery_settings(settings: dict[int, bytes]) -> Rows:
    rows: Rows = []
    for dp, data in settings.items():
        decoded: Rows = []
        try:
            if dp == 1:
                decoded = _dp1(data)
            elif dp == 70:
                decoded = _dp70(data)
            elif dp == 146:
                decoded = _dp146(data)
        except Exception:  # unknown never raises
            decoded = []
        rows.extend(decoded if decoded else [(f"DP {dp}", data.hex())])
    return rows
