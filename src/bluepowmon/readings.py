"""Plain data types shared by the drivers and the controller."""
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
    charge_mos_on: bool
    discharge_mos_on: bool
    protections: tuple[str, ...]
    faults: tuple[str, ...]
    warnings: tuple[str, ...]
    # every decoded library value plus the raw reply frames, for the record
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
    alternator_voltage: float
    alternator_current: float
    pv_voltage: float
    pv_current: float
    charging_state: int
    fault_bits: int
    model: str
    registers: tuple[int, ...] = ()  # every register of the live block


def classify_flag(flag: str) -> str:
    """Classify a wattcycle_ble protection name: "cold_charge", "over_voltage" or "other"."""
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
