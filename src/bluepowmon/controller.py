"""Charge controller: decides when to switch the battery's Charge MOS.

Pure logic: no I/O, no clock calls. The caller passes a monotonic time (all
timers) and a wall-clock time (calibration schedule only), and reports back
whether each command it sent was acknowledged.

Rules, in priority order (spec section 6):
1. No reading, or one older than temp_max_age_s: do nothing, no opinion.
2. Work out the wanted state (mode, storage band, discharge guard, calibration;
   the charging option "on" or "off" replaces all of these but the guard).
   If all that says off while a cell is low (below low_cell_v in LOW_CELL_READINGS
   readings in a row, or a low-voltage protection flag), the state of charge is not
   to be believed: on is wanted until the battery is full or the mode changes.
   That has no time limit. See _update_low_cell for when it may start again.
3. Cold rule: never send "on" while the cell is cold, recovering, or unknown. While
   changed limits have not been read back (doubt_limits), the highest trip a battery
   can have counts as well.
4. Battery reports charge off with a charge-blocking protection flag: it is
   protecting itself.
5. Reported state already matches: nothing to send.
6. Otherwise send, at most write_attempts times, write_retry_s apart. A send
   that never reached the battery (confirm_sent delivered=False) is retried
   without consuming an attempt, but once that has gone on for
   write_undelivered_s the decision reports write_undelivered (an alert) and the
   retries slow to write_failed_retry_s. After write_failed latches, "on" is still
   re-sent, backing off: write_failed_retry_s, then double each time up to
   write_failed_retry_max_s; "off" stays latched.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from enum import Enum

from bluepowmon.config import ControlConfig
from bluepowmon.drivers import COLD_TRIP_RANGE_C
from bluepowmon.readings import (
    BatteryReading,
    ColdLimits,
    blocks_charge,
    classify_flag,
    is_low_voltage,
)

MIN_PLAUSIBLE_WALL = 1_700_000_000.0  # earlier than this, the clock is not set
TEMP_RANGE_C = (-40.0, 100.0)  # outside this a cell temperature is nonsense
LOW_CELL_READINGS = 3  # in a row, to ride out a short load
FULL_CELL_V = 3.50  # a LiFePO4 cell at this voltage is full
LOW_CELL_WAIT_S = 86400  # a full charge this recent does not have to be repeated
GUARD_DOUBLINGS = 3  # of the guard's release time: at most 8 times
GUARD_OVERSHOOT_SOC = 3  # points the guard may add above the band before it ends sooner
GUARD_EARLY_ENDS = 2  # of that kind in a chain of guards


class Mode(Enum):
    STORAGE = "storage"
    TRAVEL = "travel"


class Command(Enum):
    NONE = 0
    CHARGE_ON = 1
    CHARGE_OFF = 2


@dataclass(frozen=True)
class Decision:
    command: Command
    wanted_on: bool | None  # None = no opinion (no usable data)
    cold_blocked: bool  # wanted on, but the cold rule forbids sending it
    self_protecting: bool  # charge off with a charge-blocking protection flag while on is wanted
    guard_active: bool
    calibrating: bool
    write_failed: bool  # attempts exhausted with no protection active
    write_undelivered: bool  # sends have not reached the battery for write_undelivered_s
    events: tuple[str, ...]
    # high_soc, while loads have kept charging on well above it; else None
    guard_above_soc: int | None = None
    guard_chain: bool = False  # the guard is on, or was in the last discharge_guard_linger_s


def _cell_temp(reading: BatteryReading) -> float | None:
    t = reading.cell_temp_c
    if t is None or not TEMP_RANGE_C[0] <= t <= TEMP_RANGE_C[1]:
        return None
    return t


_CHARGING = ("auto", "on", "off")
_UNSET = object()  # "no mode seen yet", distinct from mode None


class ChargeController:
    def set_limits(self, limits: ColdLimits) -> None:
        """Use new cold limits from the next step. The cold latch is left as it is:
        it clears only by the normal rule (temperature reaching the recover value).
        Ends doubt_limits: the send attempts start afresh, and a cell that was below
        the new trip in the meantime counts as cold."""
        self._limits = limits
        if self._doubted:
            self._doubted = False
            if self._coldest_in_doubt < limits.trip_c:
                self._cold_latched = True
            self._reset_attempts()

    def doubt_limits(self) -> None:
        """The battery's limits were changed and the new ones are not known. Until
        set_limits, "on" also needs a cell at or above the highest trip there can be."""
        self._doubted = True
        self._doubt_reported = False
        self._coldest_in_doubt = math.inf

    def reconfigure(self, cfg: ControlConfig) -> None:
        """Use a new config from the next step. Attempts, latches and the band
        memory are left as they are; the next step judges them by the new values."""
        self._cfg = cfg

    def set_charging(self, value: str) -> None:
        """The charging option, "auto" | "on" | "off", from the next step. It only
        changes the wanted state: every rule on sending still applies. A change
        starts the send attempts afresh, so it is tried even after write_failed.
        Not part of the snapshot, so the caller sets it again after a restart."""
        if value not in _CHARGING:
            raise ValueError(f"charging: must be one of {', '.join(_CHARGING)}, got {value!r}")
        if value != self._charging:
            self._charging = value
            self._reset_attempts()

    def __init__(
        self, cfg: ControlConfig, limits: ColdLimits, saved: dict[str, str] | None = None
    ) -> None:
        self._cfg = cfg
        self._limits = limits
        self._charging = "auto"
        self._doubted = False  # see doubt_limits
        self._doubt_reported = False
        self._coldest_in_doubt = math.inf
        # persisted across restarts (see snapshot)
        self._storage_on: bool | None = None  # band memory: last wanted state in storage
        self._cold_latched = False
        self._last_calibration: float | None = None  # wall clock
        self._calibrating = False
        self._calibration_started: float | None = None  # wall clock
        self._low_cell = False
        self._low_cell_held = False  # full, but a cell stays low: do not start again
        self._low_cell_fulls = 0  # low-cell charges that ended at full, at most 2 count
        self._low_cell_full_at: float | None = None  # wall clock, the last of them
        self._mode: object = _UNSET
        # never persisted
        self._low_readings = 0  # in a row with a cell below low_cell_v
        self._low_counted_ts: float | None = None  # ts of the last reading counted
        # monotonic, never persisted
        self._guard_active = False
        self._guard_since: float | None = None
        self._last_load = -math.inf  # last reading at or beyond discharge_guard_a
        self._calm_since: float | None = None  # discharge below discharge_release_a
        self._positive_since: float | None = None  # current above 0
        self._charger_releases: deque[float] = deque(
            maxlen=GUARD_DOUBLINGS)  # when a charger ended the guard
        # A chain of guards goes on until the guard has been off for
        # discharge_guard_linger_s, or the mode changes. None = no chain.
        self._chain_soc: int | None = None  # state of charge at its start
        self._guard_off_at = -math.inf
        self._early_ends = 0  # in this chain: ends by a charger on an overshoot
        self._above_reported = False  # in this chain
        self._above = False  # see _update_guard_above
        self._attempts = 0
        self._last_send: float | None = None
        self._write_failed = False
        self._failed_resends = 0  # "on" re-sends since write_failed (back-off exponent)
        self._undelivered_since: float | None = None  # first undelivered send of this run
        self._write_undelivered = False
        self._attempt_key: tuple[object, bool] | None = None
        if saved:
            self._restore(saved)

    @property
    def low_cell(self) -> bool:
        """Charging is wanted because a cell was low, until the battery is full."""
        return self._low_cell

    # --- persistence ---------------------------------------------------------

    def snapshot(self) -> dict[str, str]:
        snap = {
            "cold_latched": "1" if self._cold_latched else "0",
            "calibrating": "1" if self._calibrating else "0",
            "low_cell": "1" if self._low_cell else "0",
            "low_cell_held": "1" if self._low_cell_held else "0",
            "low_cell_fulls": str(self._low_cell_fulls),
        }
        if self._low_cell_full_at is not None:
            snap["low_cell_full_at"] = repr(self._low_cell_full_at)
        if self._calibration_started is not None:
            snap["calibration_started"] = repr(self._calibration_started)
        if self._storage_on is not None:
            snap["storage_on"] = "1" if self._storage_on else "0"
        if self._last_calibration is not None:
            snap["last_calibration"] = repr(self._last_calibration)
        if self._mode is not _UNSET:
            snap["mode"] = self._mode.value if isinstance(self._mode, Mode) else ""
        return snap

    @staticmethod
    def _finite(saved: dict[str, str], key: str) -> float | None:
        """A saved float, or None if missing, garbage, nan or inf."""
        try:
            value = float(saved[key])
        except (KeyError, TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    def _restore(self, saved: dict[str, str]) -> None:
        flags = {"0": False, "1": True}
        if saved.get("storage_on") in flags:
            self._storage_on = flags[saved["storage_on"]]
        if saved.get("cold_latched") in flags:
            self._cold_latched = flags[saved["cold_latched"]]
        if saved.get("calibrating") in flags:
            self._calibrating = flags[saved["calibrating"]]
        if saved.get("low_cell") in flags:
            self._low_cell = flags[saved["low_cell"]]
        if saved.get("low_cell_held") in flags:
            self._low_cell_held = flags[saved["low_cell_held"]]
        if saved.get("low_cell_fulls") in ("1", "2"):
            self._low_cell_fulls = int(saved["low_cell_fulls"])
        self._low_cell_full_at = self._finite(saved, "low_cell_full_at")
        self._last_calibration = self._finite(saved, "last_calibration")
        self._calibration_started = self._finite(saved, "calibration_started")
        mode = saved.get("mode")
        if mode == "":
            self._mode = None
        elif mode in {m.value for m in Mode}:
            self._mode = Mode(mode)

    # --- helpers -------------------------------------------------------------

    def _fresh(self, reading: BatteryReading | None, age: float | None) -> bool:
        return reading is not None and age is not None and age <= self._cfg.temp_max_age_s

    def _known_cold(self, reading: BatteryReading) -> bool:
        t = _cell_temp(reading)
        return t is None or t < self._limits.trip_c or self._cold_latched

    def _cold_blocks(self, reading: BatteryReading) -> bool:
        if self._known_cold(reading):
            return True
        return self._doubted and _cell_temp(reading) < COLD_TRIP_RANGE_C[1]

    def _update_cold_latch(self, reading: BatteryReading) -> None:
        t = _cell_temp(reading)
        if t is None:
            return
        self._coldest_in_doubt = min(self._coldest_in_doubt, t)
        if t < self._limits.trip_c:
            self._cold_latched = True
        elif t >= self._limits.recover_c:
            self._cold_latched = False

    def _update_guard(self, mono: float, r: BatteryReading, events: list[str]) -> None:
        """The discharge guard: with Charge MOS off, a load's current runs through the
        body diode of that MOSFET and heats it, so a load switches charging on.

        It starts after discharge_guard_hold_s at discharge_guard_a or more with Charge
        MOS off. It must not end in each pause of a load that comes and goes, or Charge
        MOS switches all day. So it ends only when

        - a charger is there: the current was above 0, and no reading since has shown a
          discharge, for the release time (see _charger_release_s). After
          GUARD_EARLY_ENDS of these on an overshoot, loads plainly keep coming with a
          strong charger there, and this no longer ends the guard in this chain: the
          battery charges until the loads stop; or
        - the loads have gone: the last reading at discharge_guard_a or more is
          discharge_guard_linger_s old, and the discharge has been below
          discharge_release_a for discharge_release_s.

        Until then charging stays allowed. Without a charger that changes nothing."""
        cfg = self._cfg
        load = r.current <= -cfg.discharge_guard_a
        if not self._guard_active:
            if mono - self._guard_off_at >= cfg.discharge_guard_linger_s:
                self._end_guard_chain()
            if r.charge_mos_on or not load:
                self._guard_since = None
                return
            if self._guard_since is None:
                self._guard_since = mono
            if mono - self._guard_since >= cfg.discharge_guard_hold_s:
                self._guard_active = True
                self._guard_since = None
                self._last_load = mono
                self._calm_since = self._positive_since = None
                if self._chain_soc is None:
                    self._chain_soc = r.soc
                events.append("guard_on")
            return
        if load:
            self._last_load = mono
        if r.current <= -cfg.discharge_release_a:
            self._calm_since = None
        elif self._calm_since is None:
            self._calm_since = mono
        if r.current < 0:
            self._positive_since = None
        elif r.current > 0 and self._positive_since is None:
            self._positive_since = mono
        charger = (
            self._positive_since is not None
            and self._early_ends < GUARD_EARLY_ENDS
            and mono - self._positive_since >= self._charger_release_s(mono, r)
        )
        loads_gone = (
            self._calm_since is not None
            and mono - self._calm_since >= cfg.discharge_release_s
            and mono - self._last_load >= cfg.discharge_guard_linger_s
        )
        if charger:
            self._charger_releases.append(mono)
            self._early_ends += self._overshoot(r)
        if charger or loads_gone:
            self._guard_active = False
            self._guard_off_at = mono
            events.append("guard_off")

    def _end_guard_chain(self) -> None:
        self._chain_soc = None
        self._early_ends = 0
        self._above_reported = self._above = False

    def _overshoot(self, r: BatteryReading) -> bool:
        """The state of charge is above the band, and well above the one this chain of
        guards began with. (A guard that starts again does not move that one up.)"""
        return (
            self._chain_soc is not None
            and r.soc >= self._cfg.high_soc
            and r.soc >= self._chain_soc + GUARD_OVERSHOOT_SOC
        )

    def _charger_release_s(self, mono: float, r: BatteryReading) -> float:
        """How long a charger must have been there to end the guard.

        discharge_release_s, doubled for each such end in the last
        discharge_guard_linger_s (up to 8 times), so that weak solar between the loads
        does not end the guard again and again. Not doubled on an overshoot: then the
        charger is strong, and must not charge for long above the band."""
        if self._overshoot(r):
            return self._cfg.discharge_release_s
        linger = self._cfg.discharge_guard_linger_s
        recent = sum(mono - t < linger for t in self._charger_releases)
        return self._cfg.discharge_release_s * 2**recent

    def _update_calibration(
        self, wall: float, mode: Mode | None, r: BatteryReading, events: list[str]
    ) -> None:
        cfg = self._cfg
        # otherwise none starts, and a running one is cancelled
        possible = (
            mode is Mode.STORAGE
            and self._charging != "off"
            and cfg.calibration_days > 0
            and cfg.shore_power_in_storage
        )
        if self._calibrating:
            if r.soc >= 100 or any(classify_flag(p) == "over_voltage" for p in r.protections):
                self._calibrating = False
                self._calibration_started = None
                self._last_calibration = wall if wall >= MIN_PLAUSIBLE_WALL else None
                events.append("calibration_done")
                return
            if not possible:
                self._calibrating = False  # cancelled: not a completed calibration
                self._calibration_started = None
                return
            if wall < MIN_PLAUSIBLE_WALL:
                return  # clock not set: neither reset the start nor judge the limit
            # The wall clock may jump either way: an unknown start, or a start in
            # the future, is replaced by now so the limit counts from here.
            if self._calibration_started is None or wall < self._calibration_started:
                self._calibration_started = wall
            if (
                cfg.calibration_max_hours > 0
                and wall - self._calibration_started >= cfg.calibration_max_hours * 3600
            ):
                self._calibrating = False
                self._calibration_started = None
                self._last_calibration = wall
                events.append("calibration_timeout")
            return
        if wall < MIN_PLAUSIBLE_WALL:
            return
        if self._last_calibration is None or self._last_calibration > wall:
            self._last_calibration = wall  # unset, or the clock went back
        if possible and wall - self._last_calibration >= cfg.calibration_days * 86400:
            self._calibrating = True
            self._calibration_started = wall
            events.append("calibration_start")

    def _update_low_cell(
        self, wall: float, wanted: bool, r: BatteryReading, events: list[str]
    ) -> None:
        """Start or end the charge for a low cell. wanted: what the other rules want.

        A bad cell is low again soon after every full charge, and must not switch
        charging on and off all day. So the charge does not start again

        - if a cell was still low when the battery was full: until no cell is low, or
          LOW_CELL_WAIT_S has passed;
        - after a second full charge within LOW_CELL_WAIT_S of the one before: until that
          time has passed. (Charging lifts the voltage of a bad cell, so it need not be
          low in the reading that says full.)

        A change of mode ends the wait as well."""
        flagged = any(is_low_voltage(p) for p in r.protections)
        below = bool(r.cell_voltages) and min(r.cell_voltages) < self._cfg.low_cell_v
        low = flagged or below
        # step() may get a reading again when a poll has failed: count it once
        if r.cell_voltages and r.ts != self._low_counted_ts:
            self._low_counted_ts = r.ts
            self._low_readings = self._low_readings + 1 if below else 0
        full = any(classify_flag(p) == "over_voltage" for p in r.protections) or (
            bool(r.cell_voltages) and max(r.cell_voltages) >= FULL_CELL_V
        )
        self._update_low_cell_wait(wall)
        if self._low_cell_held and self._low_cell_fulls < 2 and r.cell_voltages and not low:
            self._low_cell_held = False
        if self._low_cell:
            # a count of 100 % proves nothing while a cell is still low
            if full or (r.soc >= 100 and not low):
                self._low_cell = False
                self._low_cell_fulls = min(self._low_cell_fulls + 1, 2)
                self._low_cell_full_at = wall if wall >= MIN_PLAUSIBLE_WALL else None
                self._low_cell_held = low or self._low_cell_fulls == 2
                events.append("low_cell_stays" if self._low_cell_held else "low_cell_off")
        elif (
            not wanted
            and not full
            and not self._low_cell_held
            and (flagged or self._low_readings >= LOW_CELL_READINGS)
        ):
            self._low_cell = True
            events.append("low_cell_on")

    def _update_low_cell_wait(self, wall: float) -> None:
        """Forget the full charges LOW_CELL_WAIT_S after the last one. The wall clock is
        treated as for the calibration limit."""
        if not (self._low_cell_held or self._low_cell_fulls) or wall < MIN_PLAUSIBLE_WALL:
            return
        if self._low_cell_full_at is None or wall < self._low_cell_full_at:
            self._low_cell_full_at = wall
        if wall - self._low_cell_full_at >= LOW_CELL_WAIT_S:
            self._end_low_cell_wait()

    def _end_low_cell_wait(self) -> None:
        self._low_cell_held = False
        self._low_cell_fulls = 0
        self._low_cell_full_at = None

    def _update_guard_above(self, mode: Mode | None, r: BatteryReading) -> None:
        """Whether to report that loads have kept charging on well above the band: from
        the first overshoot of a chain, until the chain ends or the state of charge is
        back in the band."""
        if mode is not Mode.STORAGE or r.soc < self._cfg.high_soc:
            self._above = False
        elif (
            self._guard_active
            and r.charge_mos_on
            and self._overshoot(r)
            and not self._above_reported
            # nothing else wants charging
            and not (self._charging == "on" or self._calibrating or self._low_cell)
        ):
            self._above = self._above_reported = True

    def _wanted(
        self, wall: float, mode: Mode | None, r: BatteryReading, events: list[str]
    ) -> bool:
        wanted = self._wanted_auto(mode, r)  # always run: it keeps the band memory going
        if self._charging == "off":
            wanted = self._guard_active
        elif self._charging == "on":
            wanted = True
        self._update_low_cell(wall, wanted, r, events)
        return wanted or self._low_cell

    def _wanted_auto(self, mode: Mode | None, r: BatteryReading) -> bool:
        if mode is not Mode.STORAGE:
            return True  # travel, or unknown mode: fail toward charging
        if self._storage_on is None:
            self._storage_on = r.charge_mos_on
        if r.soc <= self._cfg.low_soc:
            self._storage_on = True
        elif r.soc >= self._cfg.high_soc:
            self._storage_on = False
        return self._guard_active or self._calibrating or self._storage_on

    def _reset_attempts(self) -> None:
        self._attempts = 0
        self._last_send = None
        self._write_failed = False
        self._failed_resends = 0
        self._undelivered_since = None
        self._write_undelivered = False

    # --- public API ----------------------------------------------------------

    def step(
        self,
        mono: float,
        wall: float,
        mode: Mode | None,
        reading: BatteryReading | None,
        reading_age_s: float | None,
    ) -> Decision:
        # Rule 1: no usable data -> no opinion, nothing advances.
        if not self._fresh(reading, reading_age_s):
            return self._decision(Command.NONE, None, events=[])
        r = reading
        events: list[str] = []

        if self._mode is _UNSET:
            self._mode = mode
        elif mode != self._mode:
            self._mode = mode
            self._storage_on = None  # new mode: band starts from what the battery reports
            events.append("mode_changed")
            self._end_guard_chain()
            if self._guard_active:
                self._chain_soc = r.soc  # the guard goes on, in a new chain
            self._end_low_cell_wait()
            if self._low_cell:
                self._low_cell = False
                events.append("low_cell_off")

        self._update_cold_latch(r)
        self._update_guard(mono, r, events)
        self._update_calibration(wall, mode, r, events)

        # Rule 2: wanted state.
        wanted = self._wanted(wall, mode, r, events)
        self._update_guard_above(mode, r)
        if (mode, wanted) != self._attempt_key:
            self._attempt_key = (mode, wanted)
            self._reset_attempts()
        # Sends that never reach the battery for write_undelivered_s: reported
        # to the alerts, and the retry rate drops to write_failed_retry_s.
        self._write_undelivered = (
            self._undelivered_since is not None
            and mono - self._undelivered_since >= self._cfg.write_undelivered_s
        )

        # Rule 3: cold rule.
        if wanted and not r.charge_mos_on and self._cold_blocks(r):
            # Nothing is being sent: an old undelivered streak says nothing now.
            self._undelivered_since = None
            self._write_undelivered = False
            if not self._known_cold(r) and not self._doubt_reported:
                self._doubt_reported = True
                events.append("cold_limit_unread")
            return self._decision(Command.NONE, wanted, events, cold_blocked=True)
        # Rule 4: battery protecting itself (only flags that block charging count).
        if wanted and not r.charge_mos_on and any(blocks_charge(p) for p in r.protections):
            self._reset_attempts()
            return self._decision(Command.NONE, wanted, events, self_protecting=True)
        # Rule 5: already confirmed.
        if r.charge_mos_on == wanted:
            self._reset_attempts()
            return self._decision(Command.NONE, wanted, events)
        # Rule 6: send, with bounded retries.
        if self._write_failed:
            # Fail toward charging: keep offering "on" now and then (the
            # write_failed alert stays raised); "off" stays latched.
            gap = min(
                self._cfg.write_failed_retry_s * 2**self._failed_resends,
                self._cfg.write_failed_retry_max_s,
            )
            if not wanted or (self._last_send is not None and mono - self._last_send < gap):
                return self._decision(Command.NONE, wanted, events)
            self._last_send = mono  # the exponent advances in confirm_sent, if delivered
            events.append("charge_on_sent")
            return self._decision(Command.CHARGE_ON, wanted, events)
        interval = (
            self._cfg.write_failed_retry_s if self._write_undelivered else self._cfg.write_retry_s
        )
        due = self._last_send is None or mono - self._last_send >= interval
        if not due:
            return self._decision(Command.NONE, wanted, events)
        if self._attempts >= self._cfg.write_attempts:
            self._write_failed = True
            events.append("write_failed")
            return self._decision(Command.NONE, wanted, events)
        self._attempts += 1
        self._last_send = mono
        command = Command.CHARGE_ON if wanted else Command.CHARGE_OFF
        events.append("charge_on_sent" if wanted else "charge_off_sent")
        return self._decision(command, wanted, events)

    def confirm_sent(
        self, mono: float, command: Command, ok: bool, delivered: bool = True
    ) -> None:
        """Record when a command actually went out.

        ok=False with delivered=True (e.g. a dry run) is an unconfirmed attempt:
        the retry path in step() handles it. delivered=False means the command
        never reached the battery (link busy, timeout, no or bad ack): it does
        not consume an attempt and is retried every write_retry_s while the
        reading stays fresh, until write_undelivered_s has passed since the
        first one: then write_undelivered is reported and retries slow to
        write_failed_retry_s. Only a delivered send that a later fresh reading
        still contradicts uses up an attempt.

        Callers must call this after every command step() returns (the
        write_failed back-off advances here)."""
        if command is Command.NONE:
            return
        if self._last_send is not None:
            self._last_send = max(self._last_send, mono)
        if delivered:
            self._undelivered_since = None
            if self._write_failed and command is Command.CHARGE_ON:
                self._failed_resends += 1  # back off only on re-sends that went out
        else:
            if self._undelivered_since is None:
                self._undelivered_since = mono  # keep the earliest
            if not self._write_failed and self._attempts > 0:
                self._attempts -= 1

    def shutdown_command(
        self, reading: BatteryReading | None, reading_age_s: float | None
    ) -> Command:
        if not self._fresh(reading, reading_age_s):
            return Command.NONE
        self._update_cold_latch(reading)  # it may be newer than the last step
        if reading.charge_mos_on or self._cold_blocks(reading):
            return Command.NONE
        return Command.CHARGE_ON

    def _decision(
        self,
        command: Command,
        wanted: bool | None,
        events: list[str],
        cold_blocked: bool = False,
        self_protecting: bool = False,
    ) -> Decision:
        return Decision(
            command=command,
            wanted_on=wanted,
            cold_blocked=cold_blocked,
            self_protecting=self_protecting,
            guard_active=self._guard_active,
            calibrating=self._calibrating,
            write_failed=self._write_failed,
            write_undelivered=self._write_undelivered,
            events=tuple(events),
            guard_above_soc=self._cfg.high_soc if self._above else None,
            guard_chain=self._chain_soc is not None,
        )
