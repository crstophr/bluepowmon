"""Made-up readings, written through Store: for timing history queries, the
tests and a demonstration without hardware.

The values follow a daily cycle (solar charging by day, loads at night), with small
swings of a few minutes, and are the same on every run.
"""
from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.store import Store

_DAY_S = 86400
_CAPACITY_AH = 300.0
_LIVE_REGISTERS = 37
_TOTAL_WH = 84_200  # what a charger has delivered so far; needs both of its registers
# A real battery row also holds the replies as received and more numbers that
# only repeat its columns. This brings the details to the size of a real row
# (about 1100 bytes), which is what a query for a value in them has to parse.
_PADDING = {"replies": "0" * 530}


def _sun(ts: float) -> float:
    """0 at night, 1 at noon (UTC)."""
    return max(0.0, -math.cos(2 * math.pi * (ts % _DAY_S) / _DAY_S))


def _swing(ts: float) -> float:
    """Between -1 and 1, over about two minutes: clouds, and loads that come and go."""
    return 0.7 * math.sin(ts / 19) + 0.3 * math.sin(ts / 7)


def switches(charge: bool, discharge: bool) -> int:
    """Status register 3, which says which switches are on."""
    return 2 * charge + 4 * discharge


def battery(ts: float, index: int = 0, shift_s: float = 0.0) -> BatteryReading:
    """The reading at ``ts`` of a battery whose day is ``shift_s`` ahead of UTC."""
    day_s = ts + shift_s
    sun = _sun(day_s)
    soc = round(65 + 25 * math.sin(2 * math.pi * ((day_s % _DAY_S) / _DAY_S - 0.4)) - 3 * index)
    current = round(20 * sun - 6 - index + 0.8 * _swing(ts), 2)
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
            "cell_temperature_states": [0, 0], "battery_mode": int(current > 0),
            **{f"status_register_{n}": 0 for n in (1, 2, 5)},
            "status_register_3": switches(soc < 90, True),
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


def charger(ts: float, shift_s: float = 0.0) -> ChargerReading:
    """Likewise for a charger. Its voltage is near that of a battery with the same day."""
    sun = _sun(ts + shift_s)
    pv_voltage = round(12 + 8 * sun, 1) if sun else 0.0
    pv_current = round(12 * sun * (1 + 0.05 * _swing(ts)), 2)
    voltage = round(13.2 + 0.3 * sun, 1)
    current = round(pv_voltage * pv_current * 0.95 / voltage, 2)
    state = 2 if sun else 0
    temp = round(15 + 15 * sun)
    registers = [0] * _LIVE_REGISTERS
    registers[10], registers[11], registers[12] = 128, round(voltage * 10), round(current * 100)
    registers[8], registers[35] = round(pv_voltage * pv_current), round(voltage * current)
    registers[27], registers[28] = divmod(_TOTAL_WH, 65536)
    registers[36] = 3 if sun else 0
    registers[31] = state
    return ChargerReading(
        ts=ts, battery_voltage=voltage, charge_current=current, controller_temp_c=temp,
        battery_temp_c=temp - 4, alternator_voltage=0.0, alternator_current=0.0,
        pv_voltage=pv_voltage, pv_current=pv_current, charging_state=state, fault_bits=0,
        model="DEMO", registers=tuple(registers),
    )


def make(
    path: str, days: int = 365, interval_s: int = 60,
    batteries: Sequence[str] = ("battery", "battery-2"), chargers: Sequence[str] = ("charger",),
    end: float | None = None, shifts: Mapping[str, float] | None = None,
) -> None:
    """Write a new database with ``days`` of readings up to ``end`` (now), one every
    ``interval_s``, of devices with these names. ``shifts`` has the shift_s of a device.

    FileExistsError if there is a file already: it could hold real readings.
    """
    if Path(path).exists():
        raise FileExistsError(f"{path} exists; made-up readings go into a new database only")
    end = time.time() if end is None else end
    shifts = shifts or {}
    count = days * _DAY_S // interval_s
    store = Store(path)
    try:
        for step in range(count - 1, -1, -1):
            ts = end - step * interval_s
            for index, name in enumerate(batteries):
                store.add_battery(name, battery(ts, index, shifts.get(name, 0.0)))
            for name in chargers:
                store.add_charger(name, charger(ts, shifts.get(name, 0.0)))
    finally:
        store.close()
