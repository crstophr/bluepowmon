"""Two small made-up drivers, as another package might provide them.

They are the worked example of docs/adding-a-device.md, and test_drivers.py runs
the service with them. ``_exchange`` stands in for the real Bluetooth traffic.
"""
from __future__ import annotations

import struct
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from bluepowmon.drivers import BatteryDriver, ChargerDriver, DeviceConfig, DriverError, Find, Rows
from bluepowmon.readings import BatteryReading, ChargerReading


async def _exchange(device: Any, request: bytes) -> bytes:
    """A real driver connects to ``device`` here, sends the request and checks the
    reply (length, checksum) before trusting any of it."""
    return device.replies[request]


@dataclass(frozen=True, kw_only=True)
class ExampleBatteryConfig(DeviceConfig):
    capacity_ah: float  # no default: the user must set it
    pin: str = ""

    def validate(self) -> None:
        if not self.capacity_ah > 0:
            raise ValueError(f"capacity_ah: must be above 0, got {self.capacity_ah}")


class ExampleBattery(BatteryDriver):
    """A battery that can be read but not switched: controls_charge stays False."""

    config_type = ExampleBatteryConfig
    alert_defaults = {"cell_spread": 0.080, "cell_spread_clear": 0.060}

    def __init__(self, cfg: ExampleBatteryConfig, find: Find) -> None:
        self._cfg, self._find = cfg, find

    @classmethod
    def from_config(cls, cfg: ExampleBatteryConfig, find: Find) -> ExampleBattery:
        return cls(cfg, find)

    async def read(self) -> BatteryReading:
        try:
            raw = await _exchange(await self._find(self._cfg.address), b"status")
            soc, millivolts, centiamps, cold = struct.unpack(">BHh?", raw)
        except DriverError:
            raise
        except Exception as exc:  # only DriverError may leave a driver
            raise DriverError(f"battery I/O failed: {exc!r}") from exc
        full = self._cfg.capacity_ah
        return BatteryReading(
            ts=time.time(), soc=soc, voltage=millivolts / 1000,
            current=centiamps / 100,  # positive = into the battery
            cell_voltages=(), cell_temp_c=None, mos_temp_c=None, pcb_temp_c=None,
            remaining_ah=full * soc / 100, full_ah=full, design_ah=full, cycles=0,
            charge_mos_on=True, discharge_mos_on=True,
            # this battery's own name for the flag, translated
            protections=("charge_low_temp",) if cold else (), faults=(), warnings=(),
        )


class ExampleCharger(ChargerDriver):
    """A solar controller with one setting worth watching."""

    watched_settings = frozenset({1})

    def __init__(self, cfg: DeviceConfig, find: Find) -> None:
        self._cfg, self._find = cfg, find

    @classmethod
    def from_config(cls, cfg: DeviceConfig, find: Find) -> ExampleCharger:
        return cls(cfg, find)

    async def _ask(self, request: bytes) -> bytes:
        try:
            return await _exchange(await self._find(self._cfg.address), request)
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"charger I/O failed: {exc!r}") from exc

    async def read(self) -> ChargerReading:
        raw = await self._ask(b"live")
        if len(raw) != 4:
            raise DriverError(f"live reply has {len(raw)} bytes, expected 4")
        millivolts, yield_wh = struct.unpack(">HH", raw)
        return ChargerReading(
            ts=time.time(), battery_voltage=millivolts / 1000, charge_current=0.0,
            controller_temp_c=None, battery_temp_c=None,
            alternator_voltage=0.0, alternator_current=0.0, pv_voltage=0.0, pv_current=0.0,
            charging_state=0, fault_bits=0, model="Example",
            details={"yield_today_wh": yield_wh},
        )

    async def read_settings(self) -> dict[int, bytes]:
        return {1: await self._ask(b"float voltage")}

    def describe_settings(self, settings: Mapping[int, bytes]) -> Rows:
        return [("float voltage", f"{int.from_bytes(raw, 'big') / 1000:.2f} V")
                for raw in settings.values()]
