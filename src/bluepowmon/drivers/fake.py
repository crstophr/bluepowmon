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
from bluepowmon.drivers.renogy import _WRITABLE, CHARGER_SETTINGS_BLOCKS, RenogyCharger
from bluepowmon.drivers.wattcycle import WattcycleBattery, _writes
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


def _put(raw: dict[int, bytes], block: int, offset: int, word: int) -> None:
    raw[block] = raw[block][:offset] + word.to_bytes(2, "big") + raw[block][offset + 2:]


# data point written -> where a settings read has it: (data point, offset)
_READ_AT = {
    2: (1, 0), 4: (1, 12), 6: (1, 24), 8: (1, 36), 56: (50, 31), 71: (70, 0), 72: (70, 6),
    77: (70, 30), 78: (70, 36), 80: (70, 45), 84: (70, 66), 86: (70, 75)}


def _put_battery(raw: dict[int, bytes], key: str, value: Value) -> None:
    for dp, payload in _writes(key, value):
        word = int.from_bytes(payload, "big")
        if dp in (84, 86):  # written in A, read back in 0.1 A, under the same flags
            word = (word & 0xC000) | 10 * (word & 0x3FFF)
        _put(raw, *_READ_AT[dp], word)


def _default_battery_settings() -> dict[int, bytes]:
    raw = {1: bytes(60), 30: b"\x00\x01", 50: bytes(43), 70: bytes(90),
           146: b"FAKE-1\x00\x00MADE-UP-00001\x00"}
    for key, value in (
            ("parallel_mode", False), ("charge_voltage_limit", 14.6),
            ("charge_current_limit", 210), ("discharge_current_limit", 210),
            ("discharge_cutoff_voltage", 10.0), ("charge_high_temp", 55),
            ("charge_low_temp", 0), ("discharge_high_temp", 60), ("discharge_low_temp", -20),
            ("sleep_timeout", 30)):
        _put_battery(raw, key, value)
    for offset, recover in ((6, 50), (18, 2), (30, 55), (42, -15)):
        _put(raw, 1, offset, recover * 10 + 2730)
    _put(raw, 70, 51, 1200)  # of the cut-off voltage
    return raw


def battery_takes(driver: FakeBattery, key: str, value: Value) -> None:
    """For ``on_setting_write``: the write takes effect, as with a real battery."""
    if key == "discharge":
        driver.discharge_on = bool(value)
    else:
        _put_battery(driver.raw_settings, key, value)


# What choosing a battery type loads, from register 0xE005 on and at 0xE011 and 0xE01B
_PRESETS = {
    "lithium": ((158, 155, 142, 142, 142, 133, 126, 120, 111), (120, 120, 30), 1),
    "user": ((160, 155, 148, 146, 138, 132, 126, 120, 111), (120, 120, 30), 0)}


def _put_register(raw: dict[int, bytes], register: int, word: int) -> None:
    start = max(s for s, _ in CHARGER_SETTINGS_BLOCKS if s <= register)
    _put(raw, start, 2 * (register - start), word)


def _put_charger(raw: dict[int, bytes], key: str, value: Value) -> None:
    if key == "battery_type":
        voltages, durations, activation = _PRESETS[str(value)]
        for start, words in ((0xE005, voltages), (0xE011, durations), (0xE01B, (activation,))):
            for i, word in enumerate(words):
                _put_register(raw, start + i, word)
        _put_register(raw, _WRITABLE[key].register, 0 if value == "user" else 4)
        return
    _put_register(raw, _WRITABLE[key].register, round(float(value) * _WRITABLE[key].scale))


def _default_charger_settings() -> dict[int, bytes]:
    raw = {start: bytes(2 * count) for start, count in CHARGER_SETTINGS_BLOCKS}
    raw[0x000C] = b"FAKE-CHARGER".ljust(16)
    raw[0x001F] = b"MADE-UP-00002".ljust(18, b"\x00")
    for key, value in (("battery_type", "lithium"), ("max_charging_current", 30),
                       ("low_solar_cutoff", 0)):
        _put_charger(raw, key, value)
    return raw


def charger_takes(driver: FakeCharger, key: str, value: Value) -> None:
    """For ``on_setting_write``: the write takes effect, and in lithium type the boost
    voltage moves others with it, as with the real charger."""
    raw = driver.raw_settings
    if key == "boost_voltage" and driver.setting_values(raw)["battery_type"] == "lithium":
        word = round(float(value) * 10)
        for register, offset in ((0xE005, 16), (0xE007, 0), (0xE009, 0), (0xE00A, -9)):
            _put_register(raw, register, word + offset)
    _put_charger(raw, key, value)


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
        self.discharge_on: bool | None = None  # if set, every reading says so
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
        if self.discharge_on is not None:
            r = replace(r, discharge_mos_on=self.discharge_on)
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
    not_applicable = RenogyCharger.not_applicable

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
