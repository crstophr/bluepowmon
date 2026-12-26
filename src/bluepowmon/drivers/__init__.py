"""Device drivers."""
from __future__ import annotations

from typing import Protocol

from bluepowmon.readings import BatteryReading, ColdLimits

# Data points read for the daily settings snapshot (function 0x03 reads only,
# all seen read by the phone app). DP 1 is also the cold-limits read, which
# stays its own call.
BATTERY_SETTINGS_DPS = (1, 30, 50, 70, 146)


class DriverError(Exception):
    """A device read or write failed; no usable data was produced."""


class BatteryDriver(Protocol):
    async def read(self) -> BatteryReading:
        """Raises DriverError."""
        ...

    async def read_cold_limits(self) -> ColdLimits:
        """Raises DriverError."""
        ...

    async def set_charge_mos(self, on: bool) -> None:
        """Raises DriverError if the battery does not acknowledge."""
        ...

    async def read_settings(self) -> dict[int, bytes]:
        """Payload per data point in BATTERY_SETTINGS_DPS, over one connection.
        A data point with no valid reply is left out; raises DriverError only
        if none answers."""
        ...
