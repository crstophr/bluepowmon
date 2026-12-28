"""Alert engine: turns readings and controller decisions into alert events.

Pure logic: no I/O, no clock calls. Hold times and repeats use ctx.mono only;
ctx.wall is used only to stamp events.

Each rule is data: a key, a tier, one or more raise triggers (a condition plus
the name of its hold time), and a clear condition. A condition returns True,
False, or None when its input data is missing; None holds the rule's state and
pauses its pending hold timer (the time without data does not count towards the
hold; False resets it). One loop in AlertEngine.evaluate runs them all.

An alert that keeps coming back is reported once. Its FLAP_COUNT-th raise within
FLAP_WINDOW_S makes it recurring: from then on it stays active, and its returns and
clears are not sent, until it has stayed away for FLAP_WINDOW_S. Only an urgent one
is sent when it returns, at most once per repeat time, and when it is there at the first
reading after a restart, unless it was sent within RESTART_QUIET_S.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from operator import ge, gt, le, lt

from bluepowmon.clock import duration
from bluepowmon.controller import TEMP_RANGE_C, Decision, Mode
from bluepowmon.drivers import COLD_TRIP_RANGE_C
from bluepowmon.readings import (
    BatteryReading,
    ChargerReading,
    ColdLimits,
    classify_flag,
)

FLAP_COUNT = 3  # raises...
FLAP_WINDOW_S = 6 * 3600  # ...within this time make an alert recurring
FLAP_NO_DATA_S = 24 * 3600  # a recurring alert that is away ends after so long without data
_RECURRING_TEXT = ("This keeps coming back, so it is reported as one alert until it has stayed "
                   f"away for {FLAP_WINDOW_S // 3600} hours")


class Tier(Enum):  # the most severe first
    URGENT = "urgent"
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True)
class AlertEvent:
    wall: float
    key: str
    tier: Tier
    # "raised" | "cleared" | "repeat" | "note" | "returned" (an urgent alert that keeps
    # coming back is there again, or one that is repeated only once in a long time)
    kind: str
    message: str
    device: str = ""  # name of the device it is about; "" = the service itself


@dataclass(frozen=True)
class Context:
    mono: float
    wall: float
    mode: Mode | None
    battery: BatteryReading | None
    battery_age_s: float | None
    charger: ChargerReading | None
    charger_age_s: float | None
    decision: Decision
    limits: ColdLimits
    soc_24h_ago: int | None
    cell_temp_rise_per_min: float | None  # degrees C per minute; None = not known
    max_full_ah: float | None
    charger_enabled: bool
    shore_power_in_storage: bool
    discharge_off_requested: bool = False  # discharge was switched off on purpose
    # False: the device gave no reading since the service started, and its age counts
    # from that start, so the silence may be longer
    age_known: bool = True
    # how long the battery's cold limits have not been readable, counted only while it gave
    # readings. None: they have been read, or are not needed
    limits_unread_s: float | None = None
    # the cold limits that the battery reports, if they are not accepted
    limits_refused: ColdLimits | None = None  # NaN: not known which
    # that was before the service restarted, and they have not been read since
    limits_refused_before: bool = False


# Names are the [alerts] config keys: <key> raise value, <key>_clear clear value,
# <key>_hold_s hold time, plus extra names where a rule has a second number.
# A driver can adjust them for its device (alert_defaults). The cell voltages suit
# LiFePO4.
DEFAULT_THRESHOLDS: dict[str, float] = {
    # urgent
    "protection_hold_s": 0,
    "protection_full_soc": 99,  # over-voltage flag at or above this is expected
    "protection_cold_warm_c": 5.0,  # cold-charge flag above this counts as protection...
    "protection_cold_warm_hold_s": 600,  # ...once it has lasted this long
    "soc_urgent": 15, "soc_urgent_clear": 18, "soc_urgent_hold_s": 60,
    "cell_low": 3.00, "cell_low_clear": 3.05, "cell_low_hold_s": 60,
    "cell_high": 3.70, "cell_high_clear": 3.60, "cell_high_hold_s": 0,
    "cell_high_sustained": 3.65, "cell_high_sustained_hold_s": 600,
    "cell_temp_high": 50.0, "cell_temp_high_clear": 47.0, "cell_temp_high_hold_s": 60,
    "mos_temp_high": 80.0, "mos_temp_high_clear": 75.0, "mos_temp_high_hold_s": 60,
    "cell_temp_low": -15.0, "cell_temp_low_clear": -13.0, "cell_temp_low_hold_s": 60,
    "battery_silent_urgent": 7200, "battery_silent_urgent_hold_s": 0,
    "write_failed_hold_s": 0,
    "write_undelivered_hold_s": 0,
    "limits_unread_urgent": 21600, "limits_unread_urgent_hold_s": 0,
    "limits_refused_urgent_hold_s": 21600,
    # warning
    "battery_warning_flag_hold_s": 60,
    "battery_silent": 1800, "battery_silent_hold_s": 0,
    "limits_unread": 1800, "limits_unread_hold_s": 0,
    "limits_refused_hold_s": 0,
    "charge_off_reversed_hold_s": 0,
    "soc_low": 25, "soc_low_clear": 28, "soc_low_hold_s": 60,
    "cell_spread": 0.050, "cell_spread_clear": 0.040, "cell_spread_hold_s": 600,
    "cell_spread_rest_a": 1.0,
    "temp_high": 45.0, "temp_high_clear": 43.0, "temp_high_hold_s": 60,
    "temp_rising": 1.0, "temp_rising_clear": 0.0, "temp_rising_hold_s": 120,
    "no_charge_current": 0.5, "no_charge_current_clear": 0.5, "no_charge_current_hold_s": 600,
    "soc_falling": 2, "soc_falling_clear": 1, "soc_falling_hold_s": 0,
    "unrequested_mos_off_hold_s": 120,
    "discharge_guard_hold_s": 0,
    "guard_above_band_hold_s": 0,
    "mos_warm_charge_off": 60.0, "mos_warm_charge_off_clear": 55.0,
    "mos_warm_charge_off_hold_s": 60,
    "capacity_drop": 0.95, "capacity_drop_clear": 0.96, "capacity_drop_hold_s": 0,
    "cold_blocked_long_s": 86400,
    "cold_blocked_long_soc": 40,  # the limit of cold_blocked_low; config files have this name
    "cold_blocked_long_hold_s": 0,  # no longer read, but config files may have it
    "cold_blocked_low_hold_s": 0,
    "above_band": 65, "above_band_clear": 65, "above_band_hold_s": 604800,
    "charger_fault_hold_s": 60,
    "charger_hot": 60, "charger_hot_clear": 55, "charger_hot_hold_s": 60,
    "charger_silent": 1800, "charger_silent_hold_s": 0,
    "voltage_mismatch": 0.3, "voltage_mismatch_clear": 0.2, "voltage_mismatch_hold_s": 600,
    # info
    # The battery never reports balancing. Its circuit board warms against the MOS
    # sensor while it bleeds the high cells: 0.5 C above at rest, 2.6-3.0 C above
    # charging at 9.5 A, 6.6 C above balancing (bench, 2026-12-21).
    "balancing_temp_gap": 4.0, "balancing_temp_gap_clear": 3.0, "balancing_hold_s": 120,
    "balancing_cell": 3.40,  # WattCycle: balances above 3.4 V...
    "balancing_spread": 0.030,  # ...with 30 mV or more between cells
}


def is_charger_threshold(name: str) -> bool:
    """Whether a charger's rules use the threshold; all others are a battery's."""
    return name.startswith(("charger_", "voltage_mismatch"))


@dataclass(frozen=True)
class _View:
    """What a condition sees: the context, thresholds, and the unexpected
    protection/fault flags worked out before the rules run (None = no battery)."""

    ctx: Context
    th: dict[str, float]
    unexpected: tuple[str, ...] | None


Cond = Callable[[_View], "bool | None"]


@dataclass(frozen=True)
class Trigger:
    cond: Cond
    hold: str  # threshold name of the hold time


@dataclass(frozen=True)
class Rule:
    key: str
    title: str  # used for cleared messages, and while no message is known
    tier: Tier | Callable[[Context], Tier]
    triggers: tuple[Trigger, ...]
    clear: Cond
    # called when the rule raises, and while it is active: then a value may be missing
    message: Callable[[_View], str]
    # the flags behind the alert, None when the data is missing: one that joins an
    # active alert raises it again
    members: Callable[[_View], frozenset[str] | None] | None = None
    of_silence: bool = False  # the message needs no reading: it is about something missing


# --- getters: return None when their input data is missing ------------------

Get = Callable[[_View], "float | None"]


def _temp(t: float | None) -> float | None:
    if t is None or not TEMP_RANGE_C[0] <= t <= TEMP_RANGE_C[1]:
        return None
    return t


def _battery(fn: Callable[[BatteryReading], float | None]) -> Get:
    return lambda v: None if v.ctx.battery is None else fn(v.ctx.battery)


def _charger(fn: Callable[[ChargerReading], float | None]) -> Get:
    return lambda v: None if v.ctx.charger is None else fn(v.ctx.charger)


SOC = _battery(lambda r: r.soc)
MIN_CELL = _battery(lambda r: min(r.cell_voltages) if r.cell_voltages else None)
MAX_CELL = _battery(lambda r: max(r.cell_voltages) if r.cell_voltages else None)
SPREAD = _battery(
    lambda r: max(r.cell_voltages) - min(r.cell_voltages) if r.cell_voltages else None)
CELL_T = _battery(lambda r: _temp(r.cell_temp_c))
MOS_T = _battery(lambda r: _temp(r.mos_temp_c))
PCB_T = _battery(lambda r: _temp(r.pcb_temp_c))
CHG_T = _charger(lambda c: _temp(c.controller_temp_c))
CHG_FAULT = _charger(lambda c: c.fault_bits)


def RISE(v: _View) -> float | None:
    return v.ctx.cell_temp_rise_per_min


def SOC_DROP(v: _View) -> float | None:
    soc, ago = SOC(v), v.ctx.soc_24h_ago
    return None if soc is None or ago is None else ago - soc


def FULL_RATIO(v: _View) -> float | None:
    if v.ctx.battery is None or not v.ctx.max_full_ah:
        return None
    return v.ctx.battery.full_ah / v.ctx.max_full_ah


def BOARD_GAP(v: _View) -> float | None:
    """Circuit board temperature above the MOS temperature."""
    pcb, mos = PCB_T(v), MOS_T(v)
    return None if pcb is None or mos is None else pcb - mos


def MISMATCH(v: _View) -> float | None:
    """Battery voltage against the charger's. Not comparable while Charge MOS is
    off: the battery measures its cells, but its terminals then sit a diode drop
    (about 0.5 V) lower, or as high as a charger drives them (bench, 2026-12-23)."""
    if v.ctx.battery is None or v.ctx.charger is None or not v.ctx.battery.charge_mos_on:
        return None
    return abs(v.ctx.battery.voltage - v.ctx.charger.battery_voltage)


# --- conditions --------------------------------------------------------------

def _cmp(get: Get, op: Callable[[float, float], bool], name: str) -> Cond:
    def cond(v: _View) -> bool | None:
        x = get(v)
        return None if x is None else op(x, v.th[name])
    return cond


def _not(cond: Cond) -> Cond:
    def neg(v: _View) -> bool | None:
        r = cond(v)
        return None if r is None else not r
    return neg


def _when_battery(fn: Callable[[BatteryReading, _View], bool | None]) -> Cond:
    return lambda v: None if v.ctx.battery is None else fn(v.ctx.battery, v)


def _silent(age: Callable[[Context], float | None], name: str) -> Cond:
    # None age = no reading expected yet (the service supplies time since start)
    return lambda v: (age(v.ctx) or 0.0) >= v.th[name]


def _silence_text(kind: str, age_s: float | None, v: _View) -> str:
    silent = duration(age_s or 0)
    if v.ctx.age_known:
        return f"No {kind} data for {silent}"
    return f"No {kind} data since the service started {silent} ago, possibly longer"


def _charger_silent(v: _View) -> bool:
    return v.ctx.charger_enabled and (v.ctx.charger_age_s or 0.0) >= v.th["charger_silent"]


# Silence ends only with a reading. A low age is not enough: it counts from the
# service start until the first reading, so a restart would clear the alert.
def _battery_back(v: _View) -> bool:
    return v.ctx.battery is not None


def _charger_back(v: _View) -> bool:
    return not v.ctx.charger_enabled or v.ctx.charger is not None


def _limits_unread(name: str) -> Cond:
    return lambda v: (v.ctx.limits_unread_s or 0.0) >= v.th[name]


# Not by a low time: it begins at 0 again after a restart.
def _limits_read(v: _View) -> bool:
    return v.ctx.limits_unread_s is None


def _limits_unread_text(v: _View) -> str:
    # without any limits there is no charge control
    return "The battery's charge low-temperature limit cannot be read, so " + (
        "charging is not controlled" if math.isnan(v.ctx.limits.trip_c)
        else f"charging is switched on only at {COLD_TRIP_RANGE_C[1]:g} C or warmer")


def _limits_refused(v: _View) -> bool:
    return v.ctx.limits_refused is not None


def _limits_refused_text(v: _View) -> str:
    limits, before = v.ctx.limits_refused, v.ctx.limits_refused_before
    values = "" if math.isnan(limits.trip_c) else (
        f" of {limits.trip_c:.1f} C with recovery at {limits.recover_c:.1f} C")
    return ("Charging cannot be switched on, and is not switched off either: "
            + ("before the service restarted, the battery reported" if before
               else "the battery reports")
            + f" a charge low-temperature limit{values}, which the service does not accept"
            + (", and it has not been read since" if before else "")
            + ". This lasts until the battery reports plausible values")


def _charger_fault(v: _View) -> bool | None:
    bits = CHG_FAULT(v)
    return None if bits is None else bits != 0


def _protection(v: _View) -> bool | None:
    return None if v.unexpected is None else bool(v.unexpected)


def _cold_blocked(v: _View) -> bool | None:
    if _limits_refused(v):
        return False  # not blocked by cold; it has an alert of its own
    return None if v.ctx.decision.wanted_on is None else v.ctx.decision.cold_blocked


def _cold_blocked_low_soc(v: _View) -> bool | None:
    blocked, soc = _cold_blocked(v), SOC(v)
    if blocked is None or soc is None:
        return None
    return blocked and soc < v.th["cold_blocked_long_soc"]


def _unrequested_off(r: BatteryReading, v: _View) -> bool | None:
    if not r.discharge_mos_on and not v.ctx.discharge_off_requested:
        return True  # never asked for, so no decision is needed to judge it
    if r.charge_mos_on:
        return False
    d = v.ctx.decision
    if d.wanted_on is None:
        return None
    return d.wanted_on and not (d.cold_blocked or d.self_protecting)


# Both have no opinion while the discharge guard is on: charging is wanted because of a
# load then, and discharge_guard already reports it. A load that comes and goes would
# raise and clear the alert each time.
def _no_current(r: BatteryReading, v: _View) -> bool | None:
    d = v.ctx.decision
    if d.wanted_on is None or d.guard_active:
        return None
    return (v.ctx.mode is Mode.STORAGE and d.wanted_on and r.charge_mos_on
            and not (d.cold_blocked or d.self_protecting)
            and r.current < v.th["no_charge_current"])


def _current_back(r: BatteryReading, v: _View) -> bool | None:
    d = v.ctx.decision
    if d.wanted_on is None or d.guard_active:
        return None
    return (v.ctx.mode is not Mode.STORAGE or not d.wanted_on
            or r.current >= v.th["no_charge_current_clear"])


def _unexpected_warnings(r: BatteryReading, v: _View) -> tuple[str, ...]:
    """Battery warning flags, less the over-voltage ones at full charge: the
    highest cell passes the warning level for a few minutes before the battery
    cuts charging at full (bench, 2026-12-21)."""
    at_full = r.soc >= v.th["protection_full_soc"]
    return tuple(f for f in r.warnings
                 if not (at_full and classify_flag(f) == "over_voltage"))


def _protection_flags(v: _View) -> frozenset[str] | None:
    return None if v.unexpected is None else frozenset(v.unexpected)


def _warning_flags(v: _View) -> frozenset[str] | None:
    r = v.ctx.battery
    return None if r is None else frozenset(_unexpected_warnings(r, v))


def _cell_spread(r: BatteryReading, v: _View) -> bool | None:
    spread = SPREAD(v)
    if spread is None:
        return None
    return spread > v.th["cell_spread"] and abs(r.current) < v.th["cell_spread_rest_a"]


def _soc_falling(r: BatteryReading, v: _View) -> bool | None:
    drop = SOC_DROP(v)
    if drop is None:
        return None
    return v.ctx.mode is Mode.STORAGE and not r.charge_mos_on and drop > v.th["soc_falling"]


def _balancing(v: _View) -> bool | None:
    gap, top, spread = BOARD_GAP(v), MAX_CELL(v), SPREAD(v)
    if gap is None or top is None or spread is None:
        return None
    return (gap >= v.th["balancing_temp_gap"] and top >= v.th["balancing_cell"]
            and spread >= v.th["balancing_spread"])


def _balancing_stopped(v: _View) -> bool | None:
    gap, top, spread = BOARD_GAP(v), MAX_CELL(v), SPREAD(v)
    if gap is None or top is None or spread is None:
        return None
    return (gap < v.th["balancing_temp_gap_clear"] or top < v.th["balancing_cell"]
            or spread < v.th["balancing_spread"])


def _above_band(r: BatteryReading, v: _View) -> bool:
    return v.ctx.mode is Mode.STORAGE and r.soc > v.th["above_band"]


def _guard_above(v: _View) -> bool:
    return v.ctx.decision.guard_above_soc is not None


def _mos_warm_charge_off(r: BatteryReading, v: _View) -> bool | None:
    t = MOS_T(v)
    return None if t is None else not r.charge_mos_on and t > v.th["mos_warm_charge_off"]


def _or_not_storage(cond: Cond) -> Cond:
    """A clear condition that also holds once the mode is no longer storage."""
    def clear(v: _View) -> bool | None:
        return True if v.ctx.mode is not Mode.STORAGE else cond(v)
    return clear


def _flag(attr: str) -> Cond:
    return lambda v: getattr(v.ctx.decision, attr)


def _no_charge_tier(ctx: Context) -> Tier:
    return Tier.WARNING if ctx.shore_power_in_storage else Tier.INFO


# --- the rules ---------------------------------------------------------------

def _rule(key: str, title: str, tier, raise_: Cond, clear: Cond, message,
          members=None, of_silence: bool = False) -> Rule:
    """A rule with one trigger whose hold time is <key>_hold_s."""
    return Rule(key, title, tier, (Trigger(raise_, f"{key}_hold_s"),), clear, message,
                members, of_silence)


def _band(key: str, title: str, tier: Tier, get: Get, low: bool, message) -> Rule:
    """Raise when get() crosses <key> (below if low, else above); clear at <key>_clear."""
    raise_op, clear_op = (lt, ge) if low else (gt, le)
    return _rule(key, title, tier, _cmp(get, raise_op, key), _cmp(get, clear_op, f"{key}_clear"),
                 message)


U, W = Tier.URGENT, Tier.WARNING

RULES: list[Rule] = [
    # urgent
    _rule("protection", "Battery protection", U, _protection, _not(_protection),
          lambda v: f"Battery protection or fault: {', '.join(v.unexpected or ())}",
          _protection_flags),
    _band("soc_urgent", "Very low state of charge", U, SOC, True,
          lambda v: f"State of charge {SOC(v)}% (limit {v.th['soc_urgent']:g}%)"),
    _band("cell_low", "Low cell voltage", U, MIN_CELL, True,
          lambda v: f"Lowest cell {MIN_CELL(v):.3f} V (limit {v.th['cell_low']:g} V)"),
    Rule("cell_high", "High cell voltage", U,
         (Trigger(_cmp(MAX_CELL, gt, "cell_high"), "cell_high_hold_s"),
          Trigger(_cmp(MAX_CELL, gt, "cell_high_sustained"), "cell_high_sustained_hold_s")),
         _cmp(MAX_CELL, le, "cell_high_clear"),
         lambda v: f"Highest cell {MAX_CELL(v):.3f} V (limit {v.th['cell_high']:g} V, "
                   f"or {v.th['cell_high_sustained']:g} V sustained)"),
    _band("cell_temp_high", "High cell temperature", U, CELL_T, False,
          lambda v: f"Cell temperature {CELL_T(v):.1f} C (limit {v.th['cell_temp_high']:g} C)"),
    _band("mos_temp_high", "High MOS temperature", U, MOS_T, False,
          lambda v: f"MOS temperature {MOS_T(v):.1f} C (limit {v.th['mos_temp_high']:g} C)"),
    _band("cell_temp_low", "Low cell temperature", U, CELL_T, True,
          lambda v: f"Cell temperature {CELL_T(v):.1f} C (limit {v.th['cell_temp_low']:g} C)"),
    _rule("battery_silent_urgent", "Battery silent", U,
          _silent(lambda c: c.battery_age_s, "battery_silent_urgent"),
          _battery_back,
          lambda v: _silence_text("battery", v.ctx.battery_age_s, v), of_silence=True),
    _rule("write_failed", "Charge MOS write failed", U, _flag("write_failed"),
          _not(_flag("write_failed")),
          lambda v: "Charge MOS command not confirmed after all attempts"),
    _rule("write_undelivered", "Charge MOS command not getting through", U,
          _flag("write_undelivered"), _not(_flag("write_undelivered")),
          lambda v: "Charge MOS command is not reaching the battery"),
    _rule("limits_unread_urgent", "Charge low-temperature limit not readable", U,
          _limits_unread("limits_unread_urgent"), _limits_read, _limits_unread_text,
          of_silence=True),
    # time without a reading does not count: a silent battery has its own alert
    _rule("limits_refused_urgent", "Charge low-temperature limit not accepted", U,
          _when_battery(lambda r, v: _limits_refused(v)), _not(_limits_refused),
          _limits_refused_text, of_silence=True),
    # warning
    _rule("battery_warning_flag", "Battery warning", W,
          _when_battery(lambda r, v: bool(_unexpected_warnings(r, v))),
          _when_battery(lambda r, v: not _unexpected_warnings(r, v)),
          lambda v: "Battery warning: "
                    + ", ".join(_unexpected_warnings(v.ctx.battery, v)),
          _warning_flags),
    _rule("battery_silent", "Battery silent", W,
          _silent(lambda c: c.battery_age_s, "battery_silent"),
          _battery_back,
          lambda v: _silence_text("battery", v.ctx.battery_age_s, v), of_silence=True),
    _rule("limits_unread", "Charge low-temperature limit not readable", W,
          _limits_unread("limits_unread"), _limits_read, _limits_unread_text,
          of_silence=True),
    _rule("limits_refused", "Charge low-temperature limit not accepted", W,
          _limits_refused, _not(_limits_refused), _limits_refused_text, of_silence=True),
    _rule("charge_off_reversed", "Battery switches charging back on", W,
          _flag("off_reversed"), _not(_flag("off_reversed")),
          lambda v: "The battery has switched charging back on each time after it was "
                    "switched off, so it is switched off less and less often now. The charge "
                    "can go above the limit that is set"),
    _band("soc_low", "Low state of charge", W, SOC, True,
          lambda v: f"State of charge {SOC(v)}% (limit {v.th['soc_low']:g}%)"),
    _rule("cell_spread", "Cell imbalance", W, _when_battery(_cell_spread),
          _cmp(SPREAD, lt, "cell_spread_clear"),
          lambda v: f"Cells {SPREAD(v) * 1000:.0f} mV apart "
                    f"(limit {v.th['cell_spread'] * 1000:g} mV at rest)"),
    _band("temp_high", "High temperature", W, CELL_T, False,
          lambda v: f"Cell temperature {CELL_T(v):.1f} C (limit {v.th['temp_high']:g} C)"),
    _rule("temp_rising", "Temperature rising", W, _cmp(RISE, gt, "temp_rising"),
          _cmp(RISE, le, "temp_rising_clear"),
          lambda v: f"Cell temperature rising {RISE(v):.1f} C per minute"),
    _rule("no_charge_current", "No charge current", _no_charge_tier,
          _when_battery(_no_current), _when_battery(_current_back),
          lambda v: f"Charging wanted but current is {v.ctx.battery.current:.1f} A"),
    _rule("soc_falling", "State of charge falling", W, _when_battery(_soc_falling),
          _or_not_storage(_cmp(SOC_DROP, le, "soc_falling_clear")),
          lambda v: f"State of charge fell {SOC_DROP(v):g}% in 24 h in storage"),
    _rule("unrequested_mos_off", "Battery switched a MOS off", W,
          _when_battery(_unrequested_off), _not(_when_battery(_unrequested_off)),
          lambda v: "Battery switched off its "
                    + ("discharge" if not v.ctx.battery.discharge_mos_on
                       and not v.ctx.discharge_off_requested else "charge")
                    + " path without being asked"),
    # one alert for a chain of guards: the text must be true while the guard is off, too
    _rule("discharge_guard", "Discharge guard", W, _flag("guard_chain"),
          _not(_flag("guard_chain")),
          lambda v: "Discharge guard: a load drew a large current while charging was off. To "
                    "protect the battery's charge switch, charging is allowed when such a "
                    "load comes and for some time after it"),
    # active until that chain ends, so the text must be true below the band, too
    _rule("guard_above_band", "Loads override the storage band", W,
          _when_battery(lambda r, v: _guard_above(v)), _not(_guard_above),
          lambda v: "Loads have been overriding the storage band. If they go on, a charger "
                    "can charge the battery up to full, until some hours after they stop. "
                    f"State of charge now {SOC(v)}% "
                    f"(the band ends at {v.ctx.decision.guard_above_soc}%)"),
    _rule("mos_warm_charge_off", "MOS warm with charge off", W,
          _when_battery(_mos_warm_charge_off), _cmp(MOS_T, le, "mos_warm_charge_off_clear"),
          lambda v: f"MOS temperature {MOS_T(v):.1f} C "
                    f"(limit {v.th['mos_warm_charge_off']:g} C with Charge MOS off)"),
    _band("capacity_drop", "Capacity dropping", W, FULL_RATIO, True,
          lambda v: f"Full capacity {v.ctx.battery.full_ah:.1f} Ah, "
                    f"{FULL_RATIO(v) * 100:.0f}% of the best seen ({v.ctx.max_full_ah:.1f} Ah)"),
    Rule("cold_blocked_long", "Charging blocked by cold", W,
         (Trigger(_cold_blocked, "cold_blocked_long_s"),),
         _not(_cold_blocked),
         lambda v: "Charging blocked by cold" + (
             "" if SOC(v) is None else f", state of charge {SOC(v)}%")),
    _rule("cold_blocked_low", "Charging blocked by cold and the charge is low", W,
          _cold_blocked_low_soc, _not(_cold_blocked),
          lambda v: f"Charging blocked by cold, state of charge {SOC(v)}% "
                    f"(limit {v.th['cold_blocked_long_soc']:g}%)"),
    _rule("above_band", "Above storage band", W, _when_battery(_above_band),
          _or_not_storage(_cmp(SOC, le, "above_band_clear")),
          lambda v: f"State of charge {SOC(v)}% in storage for a week; consider a discharge"),
    _rule("charger_fault", "Charger fault", W, _charger_fault, _not(_charger_fault),
          lambda v: f"Charger fault code 0x{int(CHG_FAULT(v)):x}"),
    _band("charger_hot", "Charger hot", W, CHG_T, False,
          lambda v: f"Charger temperature {CHG_T(v):g} C (limit {v.th['charger_hot']:g} C)"),
    _rule("charger_silent", "Charger silent", W, _charger_silent, _charger_back,
          lambda v: _silence_text("charger", v.ctx.charger_age_s, v), of_silence=True),
    _band("voltage_mismatch", "Voltage mismatch", W, MISMATCH, False,
          lambda v: f"Battery and charger disagree by {MISMATCH(v):.2f} V "
                    f"(limit {v.th['voltage_mismatch']:g} V)"),
    # info
    _rule("balancing", "Cell balancing (likely)", Tier.INFO, _balancing, _balancing_stopped,
          lambda v: f"Cell balancing likely: board {BOARD_GAP(v):.1f} C above MOS, "
                    f"cells {SPREAD(v) * 1000:.0f} mV apart, highest {MAX_CELL(v):.3f} V"),
]

# The rules about a charger. Every device has an engine of its own, so no device's
# alerts wait for another. voltage_mismatch needs a reading of the battery too.
_CHARGER_KEYS = frozenset({"charger_fault", "charger_hot", "charger_silent",
                           "voltage_mismatch"})
# Rules that rest on how one make of battery behaves: they run only for a driver
# that names them in ``alert_rules``.
OPTIONAL_RULES = frozenset({"balancing"})
CHARGER_RULES = [r for r in RULES if r.key in _CHARGER_KEYS]
BATTERY_RULES = [r for r in RULES if r.key not in _CHARGER_KEYS]


def rules_for(rules: Sequence[Rule], opted_in: Collection[str]) -> list[Rule]:
    """The rules without the optional ones the drivers did not ask for."""
    unknown = sorted(set(opted_in) - OPTIONAL_RULES)
    if unknown:
        raise ValueError(f"driver names unknown optional alert rule: {', '.join(unknown)}")
    return [r for r in rules if r.key not in OPTIONAL_RULES or r.key in opted_in]


_EVENT_TIERS: dict[str, Tier] = {
    "calibration_timeout": Tier.WARNING,
    "cold_limit_unread": Tier.WARNING,
    "low_cell_on": Tier.WARNING,
    "low_cell_stays": Tier.WARNING,
}
# Every event of the controller; would_charge_* are what the monitor makes of the sent
# ones in a dry run.
_EVENT_MESSAGES: dict[str, str] = {
    "charge_on_sent": "Switching charging on: command sent to the battery",
    "charge_off_sent": "Switching charging off: command sent to the battery",
    "would_charge_on": "Would switch charging on; nothing was sent because allow_writes is false",
    "would_charge_off":
        "Would switch charging off; nothing was sent because allow_writes is false",
    "write_failed": "The battery did not confirm the charging command after all attempts",
    "mode_changed": "Mode changed between storage and travel",
    "guard_on": "Discharge guard on: a load draws from the battery, so charging is wanted",
    "guard_off": "Discharge guard off: a charger is there, or the loads have stopped",
    "calibration_start": "Calibration charge due: the battery is to be charged to 100%",
    "calibration_done": "Calibration charge finished: the battery is full",
    "calibration_timeout": (
        "Calibration charge stopped: battery did not reach full in the time allowed. It is "
        "tried again in 3 days, or in calibration_days if that is less"
    ),
    "cold_limit_unread": (
        "Charging waits: the battery's charge low-temperature limit could not be read, and "
        "the last known one may be out of date. Charging is switched on once it can be read, "
        f"or once the cells are at {COLD_TRIP_RANGE_C[1]:g} C"
    ),
    "low_cell_on": (
        "A cell is low, so the battery is to be charged until it is full, whatever the "
        "state of charge or the option charging says. If the state of charge shown is not "
        "low, it is probably wrong; a full charge corrects it. Nothing is sent while the "
        "cells are too cold or allow_writes is false"
    ),
    "low_cell_stays": (
        "Charging for a low cell ended because the battery is full, but the cell is still "
        "low or was low again soon after the last full charge. The battery probably has a "
        "bad or badly unbalanced cell. If it stays low, the next such charge is in a day"
    ),
    "low_cell_off": (
        "Charging for a low cell ended: the battery is full or the mode was changed"
    ),
}
_NOTE_KEYS = ("expected_cold_charge", "expected_over_voltage")
_MAX_WALL = 1e11  # a saved time beyond this (the year 5138) is not one
RESTART_QUIET_S = 3600  # see _sent_lately
_AWAY = -1  # in place of a trigger's number: the timer of a recurring alert that is away


def _is_time(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < _MAX_WALL


class AlertEngine:
    def __init__(
        self, thresholds: dict[str, float], urgent_repeat_s: int, saved: dict | None = None,
        rules: Sequence[Rule] = RULES, boot_id: str | None = None,
    ) -> None:
        """boot_id: that of the system, see read_boot_id."""
        self._rules = rules
        self._boot_id = boot_id
        self.reconfigure(thresholds, urgent_repeat_s)
        # persisted (see snapshot)
        self._active: dict[str, Tier] = {}
        self._noted: set[str] = set()
        # flags reported since the alert was raised; no entry = not known
        self._members: dict[str, set[str]] = {}
        self._recurring: set[str] = set()  # these are in _active too
        # (monotonic, wall) times of the raises that may count towards recurring. The
        # wall time is what is persisted; the monotonic one is None after a restart
        self._raises: dict[str, list[tuple[float | None, float]]] = {}
        # recurring alerts whose condition has cleared. Not persisted: it is seen again
        self._away: set[str] = set()
        # monotonic, never persisted
        self._pending: dict[tuple[str, int], float] = {}
        self._paused: dict[tuple[str, int], float] = {}  # when each hold timer was paused
        self._last_repeat: dict[str, float | None] = {}
        self._told: set[str] = set()  # active alerts with a message since the start
        self._untold: set[str] = set()  # recurring ones that returned without a message
        # recurring since before a restart, and no data yet that says if they are away
        self._unseen: set[str] = set()
        # likewise, and there has been no reading yet
        self._unread: set[str] = set()
        # the monotonic time of the last message about each urgent alert, and the boot that it
        # belongs to. Persisted for the recurring ones, so it changes the saved state only
        # when one is sent
        self._sent: dict[str, tuple[float, str | None]] = {}
        self._sent_before: dict[str, tuple[float, str | None]] = {}  # by an earlier run
        self._cold_warm_since: float | None = None
        self._messages: dict[str, str] = {}
        if saved:
            self._restore(saved)

    def reconfigure(self, thresholds: dict[str, float], urgent_repeat_s: int) -> None:
        """Use new thresholds from the next evaluate; a name left out gets its
        default. Active alerts and running timers are kept: an active alert ends
        by its (new) clear value."""
        unknown = sorted(set(thresholds) - set(DEFAULT_THRESHOLDS))
        if unknown:
            raise ValueError(f"unknown alert threshold: {', '.join(unknown)}")
        self._th = {**DEFAULT_THRESHOLDS, **thresholds}
        self._repeat_s = urgent_repeat_s

    def active(self) -> list[dict[str, str]]:
        """The active alerts, with the recurring ones that are away at the moment. The
        message has the values of the last reading, or the present length of a silence.
        After a restart the title stands in until there is a reading."""
        return [
            {"key": r.key, "tier": self._active[r.key].value, "title": r.title,
             "message": self._text(r)}
            for r in self._rules if r.key in self._active
        ]

    def _text(self, rule: Rule) -> str:
        """The message of an active alert, as it is shown and sent."""
        key = rule.key
        if key not in self._away:
            text = self._messages.get(key, rule.title)
        elif any((key, i) in self._pending for i in range(len(rule.triggers))):
            text = f"{rule.title}: present again, but not yet long enough to count"
        else:
            text = f"{rule.title}: cleared for now"
        return f"{text}. {_RECURRING_TEXT}" if key in self._recurring else text

    # --- persistence ---------------------------------------------------------

    def snapshot(self) -> dict:
        return {
            "active": {key: tier.value for key, tier in self._active.items()},
            "notes": sorted(self._noted),
            "members": {key: sorted(flags) for key, flags in self._members.items()},
            "recurring": sorted(self._recurring),
            "raises": {key: [wall for _, wall in times] for key, times in self._raises.items()},
            "sent": {key: list(at) for key, at in self._sent.items() if key in self._recurring},
        }

    def _restore(self, saved: dict) -> None:
        keys = {r.key for r in self._rules}
        tiers = {t.value: t for t in Tier}
        active = saved.get("active")
        if isinstance(active, dict):
            for key, tier in active.items():
                if key in keys and tier in tiers:
                    self._active[key] = tiers[tier]
                    self._last_repeat[key] = None  # restarts at the first evaluate
        notes = saved.get("notes")
        if isinstance(notes, list):
            self._noted = {n for n in notes if n in _NOTE_KEYS}
        members = saved.get("members")
        if isinstance(members, dict):
            for key, flags in members.items():
                if key in self._active and isinstance(flags, list):
                    known = {f for f in flags if isinstance(f, str)}
                    if known:
                        self._members[key] = known
        recurring = saved.get("recurring")
        if isinstance(recurring, list):
            self._recurring = {k for k in recurring if isinstance(k, str) and k in self._active}
            self._unseen, self._unread = set(self._recurring), set(self._recurring)
        sent = saved.get("sent")
        if isinstance(sent, dict):
            for key, at in sent.items():
                # an earlier version also saved the wall time: such an entry does not count
                if (key in self._recurring and isinstance(at, list) and len(at) == 2
                        and _is_time(at[0]) and isinstance(at[1], str)):
                    self._sent[key] = (at[0], at[1])
            self._sent_before = dict(self._sent)
        raises = saved.get("raises")
        if isinstance(raises, dict):
            for key, walls in raises.items():
                if key in keys and isinstance(walls, list):
                    times = [(None, w) for w in walls
                             if type(w) in (int, float) and 0 <= w < _MAX_WALL]
                    if times:
                        self._raises[key] = times

    # --- evaluation ----------------------------------------------------------

    def evaluate(self, ctx: Context) -> list[AlertEvent]:
        events: list[AlertEvent] = []
        unexpected = self._expected_states(ctx, events)
        for name in ctx.decision.events:
            events.append(AlertEvent(
                ctx.wall, name, _EVENT_TIERS.get(name, Tier.INFO), "note",
                _EVENT_MESSAGES.get(name, name.replace("_", " "))))
        view = _View(ctx, self._th, unexpected)
        for rule in self._rules:
            event = self._step(rule, view)
            if event is not None:
                events.append(event)
        return events

    def _step(self, rule: Rule, v: _View) -> AlertEvent | None:
        key, mono = rule.key, v.ctx.mono
        if key in self._active and key not in self._away:
            if not rule.clear(v):
                if key in self._unseen:
                    if all(t.cond(v) is None for t in rule.triggers):
                        if self._no_data_long(key, mono):
                            return self._end_without_data(rule, v)
                    else:
                        self._unseen.discard(key)
                return self._still_active(rule, v)
            if key not in self._recurring:
                return self._clear(rule, v)
            self._away.add(key)
            self._unseen.discard(key)
            self._unread.discard(key)
            self._untold.discard(key)
            if key not in self._told:  # its repeat time ran from the restart, not a message
                self._last_repeat.pop(key, None)
            self._held_s((key, _AWAY), True, mono)
            return None
        opinion = None
        for i, trigger in enumerate(rule.triggers):
            result = trigger.cond(v)
            held = self._held_s((key, i), result, mono)
            if held is not None and held >= v.th[trigger.hold]:
                return self._raise(rule, v)
            if result is not None:
                opinion = True
        if key in self._away:
            away = self._held_s((key, _AWAY), opinion, mono)
            if away is None:
                if self._no_data_long(key, mono):
                    return self._end_without_data(rule, v)
            elif away >= FLAP_WINDOW_S:
                return self._clear(rule, v)
        return None

    def _no_data_long(self, key: str, mono: float) -> bool:
        """Whether there was nothing to judge the alert by for FLAP_NO_DATA_S. Call it on
        each evaluate without data."""
        return mono - self._paused.setdefault((key, _AWAY), mono) >= FLAP_NO_DATA_S

    def _held_s(self, k: tuple[str, int], result: bool | None, mono: float) -> float | None:
        """How long the condition with this timer has been true, None if it is not now."""
        if result is None:  # missing data: pause the hold timer
            self._paused.setdefault(k, mono)
            return None
        if not result:  # false: reset the hold
            self._pending.pop(k, None)
            self._paused.pop(k, None)
            return None
        paused_at = self._paused.pop(k, None)
        if paused_at is not None and k in self._pending:
            self._pending[k] += mono - paused_at  # the gap is not evidence
        return mono - self._pending.setdefault(k, mono)

    def _clear(self, rule: Rule, v: _View) -> AlertEvent:
        key = rule.key
        tier = self._active.pop(key)
        self._last_repeat.pop(key, None)
        self._messages.pop(key, None)
        self._members.pop(key, None)
        self._recurring.discard(key)
        self._sent.pop(key, None)
        for keys in (self._away, self._told, self._untold, self._unseen, self._unread):
            keys.discard(key)
        self._stop_timers(rule)
        return AlertEvent(v.ctx.wall, key, tier, "cleared", f"Cleared: {rule.title}")

    def _end_without_data(self, rule: Rule, v: _View) -> AlertEvent:
        """The cause may be present: after a restart it is not known if it had cleared."""
        return replace(self._clear(rule, v), message=(
            f"Ended: {rule.title}. There has been no data about it for a day"))

    def _stop_timers(self, rule: Rule) -> None:
        for i in (_AWAY, *range(len(rule.triggers))):
            self._pending.pop((rule.key, i), None)
            self._paused.pop((rule.key, i), None)

    def _still_active(self, rule: Rule, v: _View, worse: bool = False) -> AlertEvent | None:
        """Follow an alert whose condition is present. It is sent again if its tier is
        worse now or a new flag joined it, and repeated if it is urgent."""
        key, mono = rule.key, v.ctx.mono
        joined, first = self._update(rule, v), self._first_reading(rule, v)
        if joined or worse:
            return self._tell(rule, v, "raised")
        if self._active[key] is Tier.URGENT:
            if first and not self._sent_lately(key, v.ctx):
                # The cause of the alert may be that of the restart, so do not wait. It may
                # have been away meanwhile. Not a repeat, see below
                return self._tell(rule, v, "returned", "Still active: ")
            last = self._last_repeat.get(key)
            due = last is not None and mono - last >= self._repeat_s
            if key in self._untold and (due or last is None):
                # not a repeat: the dispatcher drops one that it cannot deliver at once
                return self._tell(rule, v, "returned", "Back again: ")
            if due:
                return self._tell(rule, v, "repeat", "Still active: ")
            if last is None:
                self._last_repeat[key] = mono
        return None

    def _first_reading(self, rule: Rule, v: _View) -> bool:
        """Whether this is the first look at a recurring alert with a reading since a restart,
        and that says something about it."""
        reading = v.ctx.charger if rule.key in _CHARGER_KEYS else v.ctx.battery
        if (rule.key not in self._unread or reading is None
                or all(t.cond(v) is None for t in rule.triggers)):
            return False
        self._unread.discard(rule.key)
        return True

    def _sent_lately(self, key: str, ctx: Context) -> bool:
        """Whether an earlier run is known to have sent it within RESTART_QUIET_S: a service
        that restarts over and over would send it each time. Never after a reboot, or if that
        is not known: no clock then tells for certain how long ago it was."""
        mono, boot_id = self._sent_before.get(key, (0.0, None))
        return (boot_id is not None and boot_id == self._boot_id
                and 0 <= ctx.mono - mono < RESTART_QUIET_S)

    def _tell(self, rule: Rule, v: _View, kind: str, prefix: str = "") -> AlertEvent:
        """A message about an active alert. The time to its next repeat starts."""
        key = rule.key
        if self._active[key] is Tier.URGENT:
            self._sent[key] = (v.ctx.mono, self._boot_id)
        self._last_repeat[key] = v.ctx.mono
        self._told.add(key)
        self._untold.discard(key)
        return AlertEvent(v.ctx.wall, key, self._active[key], kind, prefix + self._text(rule))

    def _update(self, rule: Rule, v: _View) -> bool:
        """Bring the message of an active alert up to date, if there is data for it.
        True if a flag that was not reported yet has joined it."""
        key = rule.key
        reading = v.ctx.charger if key in _CHARGER_KEYS else v.ctx.battery
        if reading is None and not rule.of_silence:
            return False
        if all(t.cond(v) is None for t in rule.triggers):
            return False  # nothing says what is the case now: the last message stays
        flags = None if rule.members is None else rule.members(v)
        if rule.members is not None and not flags:
            return False
        try:
            self._messages[key] = rule.message(v)
        except (TypeError, ValueError, AttributeError):
            pass  # a value is missing: the last message stays
        if not flags:
            return False
        known = self._members.setdefault(key, set(flags))
        joined = not flags <= known
        known |= flags
        return joined

    def _raise(self, rule: Rule, v: _View) -> AlertEvent | None:
        key = rule.key
        tier = rule.tier(v.ctx) if callable(rule.tier) else rule.tier
        self._stop_timers(rule)
        if key in self._recurring:  # it was away and is back
            self._away.discard(key)
            self._untold.add(key)
            tiers = list(Tier)
            worse = tiers.index(tier) < tiers.index(self._active[key])
            if worse:
                self._active[key] = tier
            return self._still_active(rule, v, worse)
        self._active[key] = tier
        if rule.members is not None:
            self._members[key] = set(rule.members(v) or ())
        self._messages[key] = rule.message(v)
        self._count_raise(key, v.ctx)
        return self._tell(rule, v, "raised")

    def _count_raise(self, key: str, ctx: Context) -> None:
        """Note the raise. The alert is recurring if there were enough of them lately."""
        recent = [
            (mono, wall) for mono, wall in self._raises.pop(key, ())
            # abs: after a restart the clock may be a little behind
            if (abs(ctx.wall - wall) if mono is None else ctx.mono - mono) <= FLAP_WINDOW_S]
        recent.append((ctx.mono, ctx.wall))
        if len(recent) >= FLAP_COUNT:
            self._recurring.add(key)
        else:
            self._raises[key] = recent

    def _expected_states(self, ctx: Context, events: list[AlertEvent]) -> tuple[str, ...] | None:
        """Split the battery's protection flags into expected states (INFO notes,
        once per episode) and unexpected ones, returned for the protection rule."""
        r, th = ctx.battery, self._th
        if r is None:
            return None  # missing data: protection holds, escalation timer untouched
        t = _temp(r.cell_temp_c)
        unexpected = list(r.faults)
        cold: list[str] = []
        over_seen = over_expected = False
        for flag in r.protections:
            kind = classify_flag(flag)
            if kind == "cold_charge":
                cold.append(flag)
            elif kind == "over_voltage":
                over_seen = True
                if r.soc >= th["protection_full_soc"]:
                    over_expected = True
                else:
                    unexpected.append(flag)
            else:
                unexpected.append(flag)

        warm = cold and t is not None and t > th["protection_cold_warm_c"]
        if warm and self._cold_warm_since is None:
            self._cold_warm_since = ctx.mono
        elif not warm and not (cold and t is None):
            self._cold_warm_since = None  # cooled or flag gone; unknown temp holds the timer
        if (cold and self._cold_warm_since is not None
                and ctx.mono - self._cold_warm_since >= th["protection_cold_warm_hold_s"]):
            unexpected += cold

        self._note(ctx, events, "expected_cold_charge", bool(cold),
                   bool(cold) and t is not None and t < ctx.limits.recover_c,
                   lambda: f"Charge low-temperature protection at cell {t:.1f} C "
                           f"(expected below {ctx.limits.recover_c:g} C)")
        self._note(ctx, events, "expected_over_voltage", over_seen, over_expected,
                   lambda: f"Over-voltage protection at {r.soc}% (expected at full charge)")
        return tuple(unexpected)

    def _note(self, ctx: Context, events: list[AlertEvent], key: str, present: bool,
              expected: bool, message: Callable[[], str]) -> None:
        if not present:
            self._noted.discard(key)  # episode over
        elif expected and key not in self._noted:
            self._noted.add(key)
            events.append(AlertEvent(ctx.wall, key, Tier.INFO, "note", message()))
