"""Plain data types shared by the drivers and the controller.

Protection flags. The controller and the alerts recognise a flag in
``BatteryReading.protections`` by its name, so a driver must translate its
battery's own names to these (the ones wattcycle_ble uses):

    refuses to charge   cell_overcharge, total_overcharge, charge_voltage_high,
                        charge_overcurrent, charge_high_temp, charge_low_temp,
                        mos_high_temp, env_high_temp, hardware
    other               cell_overdischarge, total_overdischarge,
                        discharge_overcurrent, discharge_high_temp,
                        discharge_low_temp, env_low_temp

Any other name still raises the protection alert. One that starts with
``charge_`` or contains ``overcharge`` counts as refusing to charge, which keeps
the service from switching charging on; the rest do not.
``cell_overdischarge`` and ``total_overdischarge`` (any name that contains
``overdischarge``) allow charging in storage mode whatever the state of charge says.
``charge_low_temp`` and the over-voltage flags are treated as normal when the
battery is cold or full.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BatteryReading:
    ts: float
    soc: int
    voltage: float
    current: float  # amps, positive = into the battery
    cell_voltages: tuple[float, ...]
    cell_temp_c: float | None  # lowest plausible cell sensor; None if none plausible
    mos_temp_c: float | None
    pcb_temp_c: float | None
    remaining_ah: float
    full_ah: float
    design_ah: float
    cycles: int
    charge_mos_on: bool  # charging path closed; True if the battery cannot tell
    discharge_mos_on: bool  # likewise for discharging
    protections: tuple[str, ...]  # names as in the module docstring
    faults: tuple[str, ...]
    warnings: tuple[str, ...]
    # anything else the driver knows (decoded values, raw replies), for the
    # record; must be JSON-serialisable
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ColdLimits:
    trip_c: float
    recover_c: float


@dataclass(frozen=True)
class ChargerReading:
    ts: float
    battery_voltage: float
    charge_current: float
    controller_temp_c: int | None  # None if outside the plausible range
    battery_temp_c: int | None
    alternator_voltage: float  # 0.0 for an input the charger does not have
    alternator_current: float
    pv_voltage: float
    pv_current: float
    charging_state: int  # the charger's own code, recorded only
    fault_bits: int  # 0 = no fault; anything else raises the charger fault alert
    model: str
    registers: tuple[int, ...] = ()  # every register of the live block
    # anything else the driver knows, for the record; must be JSON-serialisable
    details: dict[str, Any] = field(default_factory=dict)


def classify_flag(flag: str) -> str:
    """Classify a protection flag: "cold_charge", "over_voltage" or "other"."""
    f = flag.lower()
    if f == "charge_low_temp":
        return "cold_charge"
    if "overcharge" in f or "voltage_high" in f:
        return "over_voltage"
    return "other"


_BLOCKS_CHARGE = {"mos_high_temp", "hardware", "env_high_temp"}


def blocks_charge(flag: str) -> bool:
    """True if this protection flag means the battery itself refuses to charge.

    Discharge-side and low-voltage flags (cell_overdischarge, discharge_*,
    env_low_temp, ...) do not: an over-discharged battery must be allowed to charge.
    """
    f = flag.lower()
    return f.startswith("charge_") or "overcharge" in f or f in _BLOCKS_CHARGE


def is_low_voltage(flag: str) -> bool:
    """True if this protection flag means that the battery is empty."""
    return "overdischarge" in flag.lower()
