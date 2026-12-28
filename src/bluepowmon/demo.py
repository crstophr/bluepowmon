"""The devices and the Wi-Fi of `bluepowmon demo`: made up, so that the page can be seen
and tried without any hardware. Nothing here can reach Bluetooth or the network.

The service imports this module too, so what is only for the made-up Wi-Fi is
imported where it is used.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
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
MARKER = "made-by-bluepowmon-demo.txt"  # tells that such a folder is ours
MARKER_TEXT = "Made by bluepowmon demo, which removes this folder.\n"
WIFI_OPTIONS, WIFI_STATE = "wifi-options.json", "wifi-state.json"
# all that a demonstration writes there
_FILES = frozenset({DB_NAME, *(DB_NAME + end for end in ("-wal", "-shm", "-journal")), MARKER,
                    WIFI_OPTIONS, WIFI_STATE})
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


@contextlib.contextmanager
def folder() -> Iterator[Path]:
    """A temporary folder for the database."""
    with tempfile.TemporaryDirectory(prefix=FOLDER_PREFIX) as name:
        (Path(name) / MARKER).write_bytes(MARKER_TEXT.encode())
        yield Path(name)


def remove_leftovers(temp: Path, now: float) -> None:
    """The folders of demonstrations that were killed: with the name that they get, the marker
    in them, nothing but the files that belong there, and no change for LEFTOVER_S, as another
    demonstration can be running. Never raises; what cannot be removed stays."""
    with contextlib.suppress(OSError):
        for folder in list(temp.iterdir()):
            if _FOLDER.fullmatch(folder.name):
                with contextlib.suppress(OSError):
                    _remove_leftover(folder, now)


def _is_link(about: os.stat_result) -> bool:
    """Also a junction of Windows, which passes for a folder."""
    return stat.S_ISLNK(about.st_mode) or bool(
        getattr(about, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _remove_leftover(folder: Path, now: float) -> None:
    about = folder.lstat()
    if _is_link(about) or not stat.S_ISDIR(about.st_mode):
        return
    files = {f.name: f.lstat() for f in folder.iterdir()}
    if MARKER not in files or not _FILES.issuperset(files):
        return
    if any(_is_link(s) or not stat.S_ISREG(s.st_mode) for s in files.values()):
        return
    if now - max(s.st_mtime for s in (about, *files.values())) < LEFTOVER_S:
        return
    if (folder / MARKER).read_bytes() != MARKER_TEXT.encode():
        return
    for name in sorted(files, key=lambda name: name == MARKER):  # the marker last, for a retry
        (folder / name).unlink()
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
        details = {**r.details, "warning": {
            **r.details["warning"], "status_register_3": demo_data.switches(charge, discharge)}}
        return replace(r, charge_mos_on=charge, discharge_mos_on=discharge, details=details,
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


class DemoWifi:
    """The Wi-Fi service in this process, over a made-up NetworkManager: what the page
    changes is kept in ``folder``. The Pi is on one saved network, another is out of
    range. The password of the neighbour "Camp Office" is "campfire123"."""

    def __init__(self, folder: Path, clock: Clock = time.monotonic) -> None:
        from bluepowmon.net.config import Overrides, WifiConfig
        from bluepowmon.net.fake import FakeNm
        from bluepowmon.net.fallback import Fallback
        from bluepowmon.net.handler import Handler

        nm = FakeNm()
        nm.passwords = {"Home": "made-up-home", "Camp Office": "campfire123",
                        "Trailhead Cafe": "espresso-42"}
        nm.visible = {"Home": 72, "Camp Office": 55, "RV Park Guest": 41, "Trailhead Cafe": 23}
        nm.active = nm.save("Home", nm.passwords["Home"])
        nm.save("Lakeside Campground", "made-up-lakeside")
        overrides = Overrides(folder / WIFI_OPTIONS)

        def cfg() -> WifiConfig:
            return overrides.apply(WifiConfig())

        fallback = Fallback(nm, cfg, clock, folder / WIFI_STATE)
        self._handler = Handler(nm, fallback, cfg, overrides, "", clock)

    async def request(self, op: str, **fields: object) -> dict:
        if op == "keep":  # there is no Wi-Fi to open the page over
            fields["via_wifi"] = True
        return await self._handler.handle({"op": op, **fields}, local_root=False)

    async def tick(self) -> None:
        await self._handler.tick()

    async def run(self, stop: asyncio.Event) -> None:
        """Tick until ``stop`` is set."""
        from bluepowmon.net.fallback import TICK_S

        await self._handler.start()
        while not stop.is_set():
            await self.tick()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(TICK_S):
                    await stop.wait()
