"""Made-up readings, written through Store: for timing history queries, the
tests and a demonstration without hardware.

The values follow a daily cycle (solar charging by day, loads at night) and are
the same on every run.
"""
from __future__ import annotations

import math
import time

from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.store import Store

_DAY_S = 86400
_CAPACITY_AH = 300.0
_LIVE_REGISTERS = 37
# A real battery row also holds the replies as received and more numbers that
# only repeat its columns. This brings the details to the size of a real row
# (about 1100 bytes), which is what a query for a value in them has to parse.
_PADDING = {"replies": "0" * 530}


def _sun(ts: float) -> float:
    """0 at night, 1 at noon (UTC)."""
    return max(0.0, -math.cos(2 * math.pi * (ts % _DAY_S) / _DAY_S))


def _names(kind: str, count: int) -> list[str]:
    return [kind if n == 0 else f"{kind}-{n + 1}" for n in range(count)]


def _battery(ts: float, index: int) -> BatteryReading:
    sun = _sun(ts + 1800 * index)
    soc = round(65 + 25 * math.sin(2 * math.pi * ((ts % _DAY_S) / _DAY_S - 0.4)) - 3 * index)
    current = round(30 * sun - 6 - index, 2)
    voltage = round(13.0 + soc / 200 + current / 200, 2)
    cells = tuple(round(voltage / 4 + offset, 3) for offset in (0.0, 0.004, -0.003, 0.001))
    temp = round(12 + 10 * sun - index, 1)
    details = {
        "raw": _PADDING,
        "analog": {
            "cell_temperatures": [temp, temp + 0.5], "design_capacity": _CAPACITY_AH,
            "cycle_number": 40 + index, "cell_count": 4, "temperature_count": 2,
        },
        "warning": {
            "balance_states": [0, int(soc > 85), 0, 0], "cell_states": [0, 0, 0, 0],
            "cell_temperature_states": [0, 0], "battery_mode": 1 if current >= 0 else 2,
            **{f"status_register_{n}": 0 for n in (1, 2, 3, 5)},
            **{f"warning_register_{n}": 0 for n in (1, 2)},
            "voltage_state": 0, "charge_current_state": 0, "discharge_current_state": 0,
            "mos_temperature_state": 0, "pcb_temperature_state": 0,
            "cell_count": 4, "temperature_count": 2,
        },
    }
    return BatteryReading(
        ts=ts, soc=soc, voltage=voltage, current=current, cell_voltages=cells,
        cell_temp_c=temp, mos_temp_c=temp + 3, pcb_temp_c=temp + 2,
        remaining_ah=round(_CAPACITY_AH * soc / 100, 2), full_ah=_CAPACITY_AH,
        design_ah=_CAPACITY_AH, cycles=40 + index, charge_mos_on=soc < 90,
        discharge_mos_on=True, protections=(), faults=(), warnings=(), details=details,
    )


def _charger(ts: float) -> ChargerReading:
    sun = _sun(ts)
    pv_voltage = round(12 + 8 * sun, 1) if sun else 0.0
    pv_current = round(12 * sun, 2)
    voltage = round(13.2 + 1.0 * sun, 1)
    current = round(pv_voltage * pv_current * 0.95 / voltage, 2)
    state = 2 if sun else 0
    temp = round(15 + 15 * sun)
    registers = [0] * _LIVE_REGISTERS
    registers[10], registers[11], registers[12] = 128, round(voltage * 10), round(current * 100)
    registers[31] = state
    return ChargerReading(
        ts=ts, battery_voltage=voltage, charge_current=current, controller_temp_c=temp,
        battery_temp_c=temp - 4, alternator_voltage=0.0, alternator_current=0.0,
        pv_voltage=pv_voltage, pv_current=pv_current, charging_state=state, fault_bits=0,
        model="DEMO", registers=tuple(registers),
    )


def make(
    path: str, days: int = 365, interval_s: int = 60, batteries: int = 2,
    chargers: int = 1, end: float | None = None,
) -> None:
    """Add ``days`` of readings up to ``end`` (now), one every ``interval_s``.

    The devices are "battery", "battery-2", ... and "charger", "charger-2", ...
    """
    end = time.time() if end is None else end
    count = days * _DAY_S // interval_s
    store = Store(path)
    try:
        for step in range(count - 1, -1, -1):
            ts = end - step * interval_s
            for index, name in enumerate(_names("battery", batteries)):
                store.add_battery(name, _battery(ts, index))
            for name in _names("charger", chargers):
                store.add_charger(name, _charger(ts))
    finally:
        store.close()
