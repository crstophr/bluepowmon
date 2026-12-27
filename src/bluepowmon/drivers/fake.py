"""Scripted drivers for tests: no Bluetooth.

They stand in for the WattCycle battery and the Renogy charger, and share those
drivers' knowledge of settings and alerts. The bytes read_settings returns are in
``raw_settings``: ``settings`` is the driver contract's list of writable ones.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Self

from bluepowmon.drivers import BatteryDriver, ChargerDriver, DeviceConfig, DriverError, Find
from bluepowmon.drivers.renogy import CHARGER_SETTINGS_BLOCKS, RenogyCharger
from bluepowmon.drivers.wattcycle import BATTERY_SETTINGS_DPS, WattcycleBattery
from bluepowmon.readings import BatteryReading, ChargerReading, ColdLimits
from bluepowmon.settings import Value


class _Script:
    """Pops the next scripted item per read; repeats the last when exhausted.
    A DriverError item is raised instead of returned."""

    def __init__(self, items: Sequence[object]) -> None:
        if not items:
            raise ValueError("script needs at least one item")
        self._items = list(items)
        self.reads = 0

    def next(self) -> object:
        self.reads += 1
        item = self._items.pop(0) if len(self._items) > 1 else self._items[0]
        if isinstance(item, DriverError):
            raise item
        return item


def _default_battery_settings() -> dict[int, bytes]:
    return {dp: bytes([dp, 0x00, 0x01]) for dp in BATTERY_SETTINGS_DPS}


def _default_charger_settings() -> dict[int, bytes]:
    return {start: bytes(range(2 * count)) for start, count in CHARGER_SETTINGS_BLOCKS}


class _SettingWrites:
    """write_setting for both fakes: records every attempt."""

    def _script_setting_writes(
        self,
        error: DriverError | None,
        on_write: Callable[[Self, str, Value], None] | None,
    ) -> None:
        self.setting_writes: list[tuple[str, Value]] = []
        self._setting_write_error = error  # every setting write raises this
        self._on_setting_write = on_write  # called after one that succeeds

    async def write_setting(self, key: str, value: Value) -> None:
        self.setting_writes.append((key, value))
        if self._setting_write_error is not None:
            raise self._setting_write_error
        if self._on_setting_write is not None:
            self._on_setting_write(self, key, value)


# the mixin comes first so that its write_setting overrides the driver base's
class FakeBattery(_SettingWrites, BatteryDriver):
    controls_charge = True
    watched_settings = WattcycleBattery.watched_settings
    alert_rules = WattcycleBattery.alert_rules
    describe_settings = WattcycleBattery.describe_settings
    settings = WattcycleBattery.settings
    fields = WattcycleBattery.fields
    private_settings = WattcycleBattery.private_settings
    setting_values = WattcycleBattery.setting_values
    check_setting = WattcycleBattery.check_setting

    @classmethod
    def from_config(cls, cfg: DeviceConfig, find: Find) -> FakeBattery:
        raise NotImplementedError("the fakes are built by the tests")

    def __init__(
        self,
        script: Sequence[BatteryReading | DriverError],
        limits: ColdLimits | None = None,
        limit_failures: int = 0,
        write_error: DriverError | None = None,
        write_failures: int = 0,
        ignore_writes: bool = False,
        clock: Callable[[], float] | None = None,
        settings: dict[int, bytes] | None = None,
        settings_failures: int = 0,
        setting_write_error: DriverError | None = None,
        on_setting_write: Callable[[FakeBattery, str, Value], None] | None = None,
    ) -> None:
        self._script = _Script(script)
        self._script_setting_writes(setting_write_error, on_setting_write)
        # public so tests can change what the next read_settings returns
        self.raw_settings = settings if settings is not None else _default_battery_settings()
        self._settings_failures = settings_failures  # the first N settings reads raise
        self.settings_reads = 0
        self.closes = 0
        self._limits = limits if limits is not None else ColdLimits(trip_c=0.0, recover_c=2.0)
        self._limit_failures = limit_failures
        self._write_error = write_error  # every write raises this
        self._write_failures = write_failures  # the first N writes raise
        self._ignore_writes = ignore_writes  # writes are acked but change nothing
        self._clock = clock  # if given, restamps each reading's ts
        self._charge_on: bool | None = None  # set by set_charge_mos
        self.writes: list[bool] = []
        self.limit_reads = 0

    @property
    def reads(self) -> int:
        return self._script.reads

    async def read(self) -> BatteryReading:
        r = self._script.next()
        if not isinstance(r, BatteryReading):
            raise TypeError(f"FakeBattery script item is not a BatteryReading: {r!r}")
        if self._charge_on is not None:
            r = replace(r, charge_mos_on=self._charge_on)
        if self._clock is not None:
            r = replace(r, ts=self._clock())
        return r

    async def close(self) -> None:
        self.closes += 1

    async def read_cold_limits(self) -> ColdLimits:
        self.limit_reads += 1
        if self.limit_reads <= self._limit_failures:
            raise DriverError("cold limits not available")
        return self._limits

    async def read_settings(self) -> dict[int, bytes]:
        self.settings_reads += 1
        if self.settings_reads <= self._settings_failures:
            raise DriverError("settings not available")
        return dict(self.raw_settings)

    async def set_charge_mos(self, on: bool) -> None:
        self.writes.append(on)
        if self._write_error is not None:
            raise self._write_error
        if len(self.writes) <= self._write_failures:
            raise DriverError("write failed")
        if not self._ignore_writes:
            self._charge_on = on


class FakeCharger(_SettingWrites, ChargerDriver):
    watched_settings = RenogyCharger.watched_settings
    comparable_setting = RenogyCharger.comparable_setting
    describe_settings = RenogyCharger.describe_settings
    describe_live = RenogyCharger.describe_live
    settings = RenogyCharger.settings
    fields = RenogyCharger.fields
    private_settings = RenogyCharger.private_settings
    setting_values = RenogyCharger.setting_values
    check_setting = RenogyCharger.check_setting

    @classmethod
    def from_config(cls, cfg: DeviceConfig, find: Find) -> FakeCharger:
        raise NotImplementedError("the fakes are built by the tests")

    def __init__(
        self,
        script: Sequence[ChargerReading | DriverError],
        clock: Callable[[], float] | None = None,
        settings: dict[int, bytes] | None = None,
        settings_failures: int = 0,
        setting_write_error: DriverError | None = None,
        on_setting_write: Callable[[FakeCharger, str, Value], None] | None = None,
    ) -> None:
        self._script = _Script(script)
        self._script_setting_writes(setting_write_error, on_setting_write)
        self._clock = clock
        self.raw_settings = settings if settings is not None else _default_charger_settings()
        self._settings_failures = settings_failures
        self.settings_reads = 0
        self.closes = 0

    async def close(self) -> None:
        self.closes += 1

    @property
    def reads(self) -> int:
        return self._script.reads

    async def read(self) -> ChargerReading:
        r = self._script.next()
        if not isinstance(r, ChargerReading):
            raise TypeError(f"FakeCharger script item is not a ChargerReading: {r!r}")
        if self._clock is not None:
            r = replace(r, ts=self._clock())
        return r

    async def read_settings(self) -> dict[int, bytes]:
        self.settings_reads += 1
        if self.settings_reads <= self._settings_failures:
            raise DriverError("settings not available")
        return dict(self.raw_settings)
