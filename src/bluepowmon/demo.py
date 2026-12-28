"""The devices of `bluepowmon demo`: made up, so that the page can be seen and tried
without any hardware. Nothing here can reach Bluetooth.
"""
from __future__ import annotations

import contextlib
import re
import stat
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from bluepowmon import demo_data
from bluepowmon.alerts import Tier
from bluepowmon.config import (
    BackupConfig,
    Config,
    ControlConfig,
    Device,
    PollConfig,
    ServerConfig,
)
from bluepowmon.drivers import DeviceConfig, Driver, DriverError
from bluepowmon.drivers.fake import FakeBattery, FakeCharger, battery_takes, charger_takes
from bluepowmon.readings import BatteryReading, ChargerReading, ColdLimits
from bluepowmon.service_alerts import ServiceAlerts
from bluepowmon.settings import Value

HOST = "127.0.0.1"
HISTORY_DAYS = 7
DB_NAME = "demo.db"
FOLDER_PREFIX = "bluepowmon-demo-"  # of the temporary folder that it is in
_FOLDER = re.compile(re.escape(FOLDER_PREFIX) + "[a-z0-9_]{8}")  # as tempfile completes it
LEFTOVER_S = 86400
OFFLINE_AFTER_S = 30  # when the device named with --offline stops answering
POLL_S = 5
# Hour of the day each device is in when the demonstration starts: late morning, so
# charging, and evening, so discharging
_START_HOUR = {"house": 10.8, "trailer": 20.4, "dc-dc": 10.8, "roof": 12.0}
BATTERIES, _CHARGERS = ("house", "trailer"), ("dc-dc", "roof")
DEVICES = (*BATTERIES, *_CHARGERS)

Clock = Callable[[], float]


def config(db_path: str, port: int, read_only: str | None = None) -> Config:
    """``read_only`` is the battery that is not to be written to."""
    # the addresses are never used, as no driver is made from them
    return Config(
        devices=(
            Device("house", "battery", DeviceConfig("made up 1", driver="fake"),
                   ControlConfig(mode="travel", allow_writes=read_only != "house")),
            # its state of charge starts below this, so there is an alert to see
            Device("trailer", "battery", DeviceConfig("made up 2", driver="fake"),
                   ControlConfig(mode="storage", allow_writes=read_only != "trailer",
                                 discharge_guard_a=20.0),
                   alerts={"soc_low": 75, "soc_low_clear": 78, "soc_low_hold_s": 0}),
            Device("dc-dc", "charger", DeviceConfig("made up 3", driver="fake"), battery="house"),
            Device("roof", "charger", DeviceConfig("made up 4", driver="fake")),
        ),
        control=ControlConfig(allow_writes=True), poll=PollConfig(interval_s=POLL_S,
                                                                  verify_interval_s=POLL_S),
        db_path=db_path, server=ServerConfig(host=HOST, port=port),
        backup=BackupConfig(every_days=0))


def remove_leftovers(temp: Path, now: float) -> None:
    """The folders of demonstrations that were killed: with the name that they get, nothing in
    them but the files of the database, and no change for LEFTOVER_S, as another demonstration
    can be running. Never raises; what cannot be removed stays."""
    with contextlib.suppress(OSError):
        for folder in list(temp.iterdir()):
            if _FOLDER.fullmatch(folder.name):
                with contextlib.suppress(OSError):
                    _remove_leftover(folder, now)


def _remove_leftover(folder: Path, now: float) -> None:
    about = folder.lstat()
    if not stat.S_ISDIR(about.st_mode):  # also not a link
        return
    files = list(folder.iterdir())
    found = [f.lstat() for f in files]
    if not all(f.name.startswith(DB_NAME) and stat.S_ISREG(s.st_mode)
               for f, s in zip(files, found, strict=True)):
        return
    if now - max(s.st_mtime for s in [about, *found]) < LEFTOVER_S:
        return
    for f in files:
        f.unlink()
    folder.rmdir()


def show_faults(alerts: ServiceAlerts) -> None:
    """Two faults of the service itself, which nothing clears."""
    alerts.set("demo_urgent", Tier.URGENT, "made-up urgent fault",
               "Made up: history is not being saved, because the card cannot be written")
    alerts.set("demo_warning", Tier.WARNING, "made-up warning",
               "Made up: the last backup of the database failed. It is tried again in a day")


class _Battery(FakeBattery):
    def __init__(self, index: int, shift_s: float, answers: Callable[[], None],
                 wall: Clock) -> None:
        super().__init__([demo_data.battery(wall(), index, shift_s)],
                         on_setting_write=battery_takes)
        self._index, self._shift_s, self._answers, self._wall = index, shift_s, answers, wall

    async def read(self) -> BatteryReading:
        self._answers()
        r = demo_data.battery(self._wall(), self._index, self._shift_s)
        charge, discharge = self._charge_on is not False, self.discharge_on is not False
        blocked = not (charge if r.current > 0 else discharge)
        return replace(r, charge_mos_on=charge, discharge_mos_on=discharge,
                       current=0.0 if blocked else r.current)

    async def read_settings(self) -> dict[int, bytes]:
        self._answers()
        return await super().read_settings()

    async def read_cold_limits(self) -> ColdLimits:
        self._answers()
        values = self.setting_values(self.raw_settings)
        return ColdLimits(trip_c=float(values["charge_low_temp"]),
                          recover_c=float(values["charge_low_temp_recover"]))

    async def write_setting(self, key: str, value: Value) -> None:
        self._answers()
        await super().write_setting(key, value)


class _Charger(FakeCharger):
    def __init__(self, shift_s: float, answers: Callable[[], None], wall: Clock) -> None:
        super().__init__([demo_data.charger(wall(), shift_s)], on_setting_write=charger_takes)
        self._shift_s, self._answers, self._wall = shift_s, answers, wall

    async def read(self) -> ChargerReading:
        self._answers()
        return demo_data.charger(self._wall(), self._shift_s)

    async def read_settings(self) -> dict[int, bytes]:
        self._answers()
        return await super().read_settings()

    async def write_setting(self, key: str, value: Value) -> None:
        self._answers()
        await super().write_setting(key, value)


def prepare(db_path: str, offline: str | None = None, wall: Clock = time.time,
            mono: Clock = time.monotonic) -> dict[str, Driver]:
    """Write the past readings to a new database; the drivers that carry on from there,
    by device name. ``offline`` stops answering after OFFLINE_AFTER_S."""
    now = wall()
    shifts = {name: hour * 3600 - now % 86400 for name, hour in _START_HOUR.items()}
    demo_data.make(db_path, HISTORY_DAYS, batteries=BATTERIES, chargers=_CHARGERS, end=now,
                   shifts=shifts)
    ends = mono() + OFFLINE_AFTER_S

    def gone() -> None:
        if mono() >= ends:
            raise DriverError("does not answer (--offline)")

    def answers(name: str) -> Callable[[], None]:
        return gone if name == offline else lambda: None

    return {
        **{name: _Battery(index, shifts[name], answers(name), wall)
           for index, name in enumerate(BATTERIES)},
        **{name: _Charger(shifts[name], answers(name), wall) for name in _CHARGERS}}
