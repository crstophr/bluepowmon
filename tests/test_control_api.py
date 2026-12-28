"""The control API with fake devices and a real Service: what a client may read, and
that a change is made once, checked, recorded and announced."""
import asyncio
import importlib.metadata
import inspect
import json
import sqlite3
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from test_service import WALL0, Clock, Recorder, bat, chg

from bluepowmon import control_api, monitor
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import (
    Config,
    ControlConfig,
    Device,
    NotifyConfig,
    PollConfig,
    ServerConfig,
)
from bluepowmon.control_api import ApiError, ControlApi
from bluepowmon.controller import ChargeController
from bluepowmon.drivers import DeviceConfig, DriverError, WriteRejected
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.notify import Dispatcher, NtfyNotifier
from bluepowmon.options import CHARGING
from bluepowmon.readings import ColdLimits
from bluepowmon.service import Service
from bluepowmon.store import Store

ADDRESS = "AA:BB:CC:DD:EE:0"  # + one digit per device
OTHER_MAC = "12:34:56:78:9A:BC"
SERIAL = "SERIAL-0000-TEST"
NTFY = "https://ntfy.example/private-topic"
DEADMAN = "https://ping.example/check/0000-1111-2222-3333"
NTFY_TOKEN, SERVER_TOKEN = "ntfy-token-for-tests", "server-token-for-tests"
RAW_FRAME = "1e00010300deadbeef"
SECRETS = (ADDRESS, ADDRESS.replace(":", ""), ADDRESS.replace(":", "_"), OTHER_MAC, SERIAL,
           SERIAL.encode().hex(), "ntfy.example", "private-topic", "ping.example",
           "0000-1111-2222-3333", "elsewhere.example", NTFY_TOKEN, SERVER_TOKEN, RAW_FRAME)
LEAK = " ".join((ADDRESS + "1", "dev_" + (ADDRESS + "2").replace(":", "_"),
                 (ADDRESS + "1").replace(":", "").lower(), OTHER_MAC, SERIAL,
                 SERIAL.encode().hex(), SERIAL.encode().hex(" "), NTFY, DEADMAN + "/fail",
                 "https://elsewhere.example/x", NTFY_TOKEN, SERVER_TOKEN))


def put(raw, block, offset, word):
    data = bytearray(raw[block])
    data[offset:offset + 2] = word.to_bytes(2, "big")
    raw[block] = bytes(data)


def battery_raw(limit=14.6):
    raw = {1: bytes(48), 30: b"\x00\x01", 50: bytes(43), 70: bytes(80),
           146: b"FW-1\x00\x00" + SERIAL.encode() + b"\x00"}
    for n, (trip, recover) in enumerate(((55, 50), (0, 5), (60, 55), (-20, -15))):
        put(raw, 1, 12 * n, trip * 10 + 2730)
        put(raw, 1, 12 * n + 6, recover * 10 + 2730)
    put(raw, 50, 31, 30)
    for offset, word in ((0, 3650), (6, 3350), (30, round(limit * 100)), (36, 1340),
                         (45, 1000), (51, 1200), (66, 0x4000 | 2100), (75, 0xC000 | 2100)):
        put(raw, 70, offset, word)
    return raw


def charger_raw():
    raw = {0x000C: b"TEST-MODEL".ljust(16, b"\x00"), 0x0014: bytes(4),
           0x001F: SERIAL.encode().ljust(18), 0xE001: bytes(94), 0xE034: bytes(10)}
    for register, word in ((0xE001, 3000), (0xE004, 4), (0xE005, 160), (0xE007, 142),
                           (0xE008, 142), (0xE009, 142), (0xE00B, 126), (0xE00C, 120),
                           (0xE00D, 111), (0xE01B, 1)):
        put(raw, 0xE001, 2 * (register - 0xE001), word)
    return raw


def takes_effect(driver, key, value):
    """What the devices do with the writes used here."""
    raw = driver.raw_settings
    if key == "charge_voltage_limit":
        put(raw, 70, 30, round(value * 100))
    elif key == "charge_low_temp":
        put(raw, 1, 12, round(value * 10) + 2730)
    elif key == "boost_voltage":  # the charger moves others with it
        for register in (0xE005, 0xE007, 0xE008, 0xE009):
            put(raw, 0xE001, 2 * (register - 0xE001), round(value * 10))
    elif key == "battery_type":
        put(raw, 0xE001, 6, 0 if value == "user" else 4)
    elif key == "discharge":
        driver.discharge = value


class Battery(FakeBattery):
    discharge = True
    hook = None  # called with the name of each driver call, before it does anything

    async def read(self):
        await self.step("read")
        r = await super().read()
        return replace(r, discharge_mos_on=r.discharge_mos_on and self.discharge,
                       details={"raw": {"140": RAW_FRAME}, "id": SERIAL})

    async def read_settings(self):
        await self.step("read_settings")
        return await super().read_settings()

    async def write_setting(self, key, value):
        await self.step("write")
        await super().write_setting(key, value)

    async def step(self, what):
        self.calls = [*getattr(self, "calls", []), what]
        if self.hook is not None:
            result = self.hook(what)
            if result is not None:
                await result


class Rig:
    def __init__(self, path, allow_writes=True):
        self.clock, self.rec = Clock(), Recorder()
        self.path = str(path / "test.db")
        self.store = Store(self.path)
        self.house = Battery([bat()], clock=self.clock.wall, settings=battery_raw(),
                             on_setting_write=takes_effect)
        self.second = Battery([bat(61)], clock=self.clock.wall, settings=battery_raw(),
                              on_setting_write=takes_effect)
        self.dcdc = FakeCharger([chg()], clock=self.clock.wall, settings=charger_raw(),
                                on_setting_write=takes_effect)
        control = ControlConfig(mode="storage", allow_writes=allow_writes)
        self.cfg = Config(
            devices=(
                Device("house", "battery", DeviceConfig(ADDRESS + "1"), control,
                       alerts={"soc_low": 25.0}),
                Device("second", "battery", DeviceConfig(ADDRESS + "2"), control),
                Device("dcdc", "charger", DeviceConfig(ADDRESS + "3"), battery="house"),
                Device("spare", "charger", DeviceConfig(ADDRESS + "4", enabled=False)),
            ),
            control=control, server=ServerConfig(token=SERVER_TOKEN),
            notify=NotifyConfig(ntfy_url=NTFY, ntfy_token=NTFY_TOKEN, deadman_url=DEADMAN))
        self.settled = []
        self.build()

    def build(self):
        self.svc = Service(
            self.cfg, {"house": self.house, "second": self.second, "dcdc": self.dcdc},
            self.store, Dispatcher(self.store, [self.rec], wall=self.clock.wall,
                                   mono=self.clock.mono),
            mono=self.clock.mono, wall=self.clock.wall, sleep=self.sleep,
            http=object())
        self.api = ControlApi(self.svc, self.store, self.path, wall=self.clock.wall,
                              mono=self.clock.mono, sleep=self.sleep)

    async def sleep(self, seconds):
        self.settled.append(seconds)
        await asyncio.sleep(0)

    async def poll(self):
        for m in self.svc.devices.values():
            await m.poll()
        for d in (self.house, self.second):
            d.calls = []

    async def change(self, target, key, value):
        """Propose and apply."""
        proposal = await self.api.propose(target, key, value)
        self.house.calls = []
        return await self.api.apply(proposal["change_id"])

    def log(self):
        return [(c["target"], c["key"], c["old"], c["new"], c["result"])
                for c in self.store.changes()]

    def announced(self):
        return [e for e in self.store.events(0, 1000) if e["key"] == "setting_changed"]


@pytest.fixture
async def rig(tmp_path):
    r = Rig(tmp_path)
    await r.poll()
    yield r
    r.store.close()


VOLTS = ("house", "charge_voltage_limit", 14.4)
LOGGED = ("house", "charge_voltage_limit", "14.6 V", "14.4 V")


# --- proposing ------------------------------------------------------------------------

async def test_a_proposal_changes_nothing_and_says_what_it_would(rig):
    p = await rig.api.propose("house", "discharge_current_limit", "150")
    assert p.pop("change_id") and p.pop("next_step").startswith("Nothing has been changed yet.")
    assert p.pop("warnings")[0].startswith("With a load above this limit")
    assert p == {"target": "house", "key": "discharge_current_limit",
                 "title": "Discharge current limit", "old": "210 A", "new": "150 A",
                 "dangerous": True,
                 "expires_at": "2027-01-15T08:10:00Z"}
    assert rig.house.calls == ["read_settings"]
    await rig.api.propose("dcdc", "boost_voltage", 14.0)
    await rig.api.propose("house", "low_soc", 40)
    assert not rig.house.setting_writes and not rig.dcdc.setting_writes
    assert rig.svc.option_overrides() == {}
    assert rig.log() == [] and rig.announced() == []


@pytest.mark.parametrize("target,key,value,why", [
    ("house", "charge_voltage_limit", 15, "13.8 V to 14.6 V"),
    ("house", "charge_voltage_limit", float("nan"), "must be a number"),
    ("house", "charge_voltage_limit", True, "must be a number"),
    ("house", "charge_voltage_limit", None, "null"),
    ("house", "charge_voltage_limit", 14.6, "already"),
    ("house", "charge_low_temp", 6, "recover value"),
    ("dcdc", "float_voltage", 13.5, "battery type user"),
    ("house", "nonsense", 1, "nonsense"),
    ("service", "low_soc", 40, "low_soc"),
    ("service", "poll_interval_s", None, "no override"),
    ("service", "poll_interval_s", 60, "already"),
    ("house", "low_soc", 70, "must be below"),
    ("house", CHARGING, "auto", "already"),
])
async def test_what_a_proposal_refuses(rig, target, key, value, why):
    with pytest.raises(ApiError, match=why):
        await rig.api.propose(target, key, value)
    assert rig.api._proposals == {}


async def test_nothing_is_proposed_without_allow_writes(tmp_path):
    rig = Rig(tmp_path, allow_writes=False)
    for target, key, value in (VOLTS, ("dcdc", "boost_voltage", 14.0), ("house", CHARGING, "on")):
        with pytest.raises(ApiError, match="allow_writes.*config file"):
            await rig.api.propose(target, key, value)
    assert not hasattr(rig.house, "calls") and rig.dcdc.settings_reads == 0
    assert (await rig.change("house", "low_soc", 40))["result"] == "applied"  # no device write
    rig.store.close()


async def test_the_present_current_must_be_recent(rig):
    rig.clock.advance(180)
    await rig.api.propose("house", "discharge_current_limit", 100)
    rig.clock.advance(1)
    with pytest.raises(ApiError, match="not known"):
        await rig.api.propose("house", "discharge_current_limit", 100)


async def test_an_unknown_present_value_is_said(rig):
    put(rig.house.raw_settings, 70, 6, 1)  # no longer either set of Parallel Mode
    p = await rig.api.propose("house", "parallel_mode", True)
    assert p["old"] is None and "not known" in " ".join(p["warnings"])
    assert (await rig.api.apply(p["change_id"]))["result"] == "unverified"  # the fake does nothing
    p = await rig.api.propose("house", "parallel_mode", True)
    put(rig.house.raw_settings, 70, 6, 3350)  # off
    r = await rig.api.apply(p["change_id"])
    assert r["result"] == "refused" and len(rig.house.setting_writes) == 1


# --- ids ------------------------------------------------------------------------------

async def test_an_id_works_once_and_for_ten_minutes(rig):
    p = await rig.api.propose(*VOLTS)
    rig.clock.advance(599)
    assert (await rig.api.apply(p["change_id"]))["result"] == "confirmed"
    for change_id in (p["change_id"], "unknown"):
        with pytest.raises(ApiError, match="unknown or already used"):
            await rig.api.apply(change_id)
    p = await rig.api.propose("house", "charge_voltage_limit", 14.2)
    rig.clock.advance(600)
    with pytest.raises(ApiError, match="expired"):
        await rig.api.apply(p["change_id"])
    assert len(rig.house.setting_writes) == 1


async def test_the_time_for_a_proposal_can_be_shorter(rig):
    api = ControlApi(rig.svc, rig.store, rig.path, wall=rig.clock.wall, mono=rig.clock.mono,
                     proposal_s=20)
    p = await api.propose("house", "low_soc", 40)
    assert p["expires_at"] == "2027-01-15T08:00:20Z"
    rig.clock.advance(20)
    with pytest.raises(ApiError, match="expired"):
        await api.apply(p["change_id"])


async def test_two_applies_at_once_write_once(rig):
    p = await rig.api.propose(*VOLTS)
    results = await asyncio.gather(*(rig.api.apply(p["change_id"]) for _ in range(2)),
                                   return_exceptions=True)
    assert results[0]["result"] == "confirmed" and isinstance(results[1], ApiError)
    assert len(rig.house.setting_writes) == 1


async def test_at_most_twenty_proposals_are_kept(rig):
    ids = [(await rig.api.propose(*VOLTS))["change_id"] for _ in range(21)]
    with pytest.raises(ApiError, match="unknown"):
        await rig.api.apply(ids[0])
    assert (await rig.api.apply(ids[1]))["result"] == "confirmed"


# --- applying to a device -------------------------------------------------------------

async def test_the_steps_of_a_change(rig):
    p = await rig.api.propose(*VOLTS)
    rig.clock.advance(5)
    seen = []
    rig.house.calls = []
    rig.house.hook = lambda what: seen.append((what, rig.log()[0][4], list(rig.settled)))
    rig.svc.devices["house"].wake.clear()
    result = await rig.api.apply(p["change_id"])
    assert result == {
        "target": "house", "key": "charge_voltage_limit", "title": "Charge voltage limit",
        "result": "confirmed", "old": "14.6 V", "new": "14.4 V", "actual": "14.4 V",
        # parallel mode is no longer known with this limit, which is not a change of it
        "also_changed": [], "detail": ""}
    # recorded first, and the settling wait between the write and the read-back
    assert seen == [("read_settings", "started", []), ("write", "started", []),
                    ("read_settings", "started", [3.0])]
    assert rig.house.setting_writes == [("charge_voltage_limit", 14.4)]
    assert rig.log() == [(*LOGGED, "confirmed")]
    [event] = rig.announced()
    assert (event["device"], event["tier"], event["kind"]) == ("house", "warning", "note")
    assert "14.6 V" in event["message"] and "14.4 V" in event["message"]
    assert "Parallel" not in event["message"] and "Parallel" not in rig.store.changes()[0]["detail"]
    # the read-back is the new copy, so the daily check has nothing to report
    assert rig.store.settings_time("house") == WALL0 + 5
    assert rig.store.latest_settings("house")[70] == rig.house.raw_settings[70].hex()
    assert rig.svc.devices["house"].wake.is_set()
    # the other battery was left alone
    assert rig.second.calls == [] and rig.second.setting_writes == []
    assert rig.store.settings_time("second") == WALL0


async def test_a_change_of_the_charger_lists_what_moved_with_it(rig):
    rig.house.hook = None
    result = await rig.change("dcdc", "boost_voltage", 14.0)
    assert result["result"] == "confirmed" and result["actual"] == "14.0 V"
    assert {c["key"]: (c["old"], c["new"]) for c in result["also_changed"]} == {
        "over_voltage_protection": ("16.0 V", "14.0 V"),
        "equalization_voltage": ("14.2 V", "14.0 V"), "float_voltage": ("14.2 V", "14.0 V")}
    assert "Float voltage" in rig.announced()[0]["message"]
    detail = rig.api.changes(1)[0]["detail"]
    assert "read back: 14.0 V" in detail and "Float voltage: 14.2 V -> 14.0 V" in detail
    assert rig.dcdc.setting_writes == [("boost_voltage", 14.0)]


async def test_measured_values_are_not_reported_as_settings(rig):
    p = await rig.api.propose("house", "sleep_timeout", 20)

    def load_comes_on(what):
        if what == "write":
            m = rig.svc.devices["house"]
            m.reading = replace(m.reading, current=-40.0, discharge_mos_on=False)
            put(rig.house.raw_settings, 50, 31, 20)

    rig.house.hook = load_comes_on
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "confirmed" and result["also_changed"] == []


async def test_a_block_missing_from_the_read_back_is_not_a_change(rig):
    p = await rig.api.propose("house", "sleep_timeout", 20)

    def loses_a_block(what):
        if what == "write":
            put(rig.house.raw_settings, 50, 31, 20)
            del rig.house.raw_settings[70]

    rig.house.hook = loses_a_block
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "confirmed" and result["also_changed"] == []


async def test_a_value_changed_since_the_proposal_is_refused(rig):
    p = await rig.api.propose(*VOLTS)
    put(rig.house.raw_settings, 70, 30, 1420)
    result = await rig.api.apply(p["change_id"])
    assert (result["result"], result["old"], result["actual"]) == ("refused", "14.2 V", "14.2 V")
    assert "14.6 V" in result["detail"]
    assert rig.house.setting_writes == [] and rig.announced() == []
    assert rig.log() == [("house", "charge_voltage_limit", "14.2 V", "14.4 V", "refused")]


async def test_the_rules_are_checked_again(rig):
    p = await rig.api.propose("house", "charge_low_temp", 4)
    put(rig.house.raw_settings, 1, 18, 2730 + 30)  # recover is now 3 C
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "refused" and "recover value" in result["detail"]
    assert rig.house.setting_writes == []


@pytest.mark.parametrize("what", ["allow_writes", "stopping"])
async def test_permission_is_checked_right_before_the_write(rig, what):
    p = await rig.api.propose(*VOLTS)
    m = rig.svc.devices["house"]

    def withdraw(call):
        if what == "stopping":
            rig.svc._rt.stop.set()
        else:
            m.control = replace(m.control, allow_writes=False)

    rig.house.hook = withdraw
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "refused" and what in result["detail"]
    assert rig.house.setting_writes == [] and rig.log() == [(*LOGGED, "refused")]


async def test_present_values_that_cannot_be_read_stop_the_change(rig):
    p = await rig.api.propose(*VOLTS)
    rig.house._settings_failures = 99
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "refused" and result["actual"] is None
    assert rig.house.setting_writes == [] and rig.log() == [(*LOGGED, "refused")]


async def test_acknowledged_but_without_effect(rig):
    rig.house._on_setting_write = None
    result = await rig.change(*VOLTS)
    assert (result["result"], result["actual"]) == ("not_changed", "14.6 V")
    assert len(rig.house.setting_writes) == 1 and rig.log() == [(*LOGGED, "not_changed")]
    assert "did not take effect" in rig.announced()[0]["message"]
    assert "read back: 14.6 V" in rig.api.changes(1)[0]["detail"]


async def test_a_third_value_is_not_confirmed(rig):
    rig.house._on_setting_write = lambda d, k, v: put(d.raw_settings, 70, 30, 1450)
    result = await rig.change(*VOLTS)
    assert (result["result"], result["actual"]) == ("not_changed", "14.5 V")
    message = rig.announced()[0]["message"]
    assert "changed to 14.5 V instead" in message and "did not take effect" not in message
    assert "read back: 14.5 V" in rig.api.changes(1)[0]["detail"]


async def test_a_rejected_write(rig):
    rig.house._setting_write_error = WriteRejected("code 7")
    result = await rig.change(*VOLTS)
    assert result["result"] == "not_changed" and "code 7" in result["detail"]
    assert rig.house.calls == ["read_settings", "write", "read_settings"]
    assert len(rig.announced()) == 1


@pytest.mark.parametrize("error", [DriverError("no ack"), RuntimeError("bug")])
async def test_the_read_back_decides_not_the_acknowledgement(rig, error):
    def lost(what):
        if what == "write":
            takes_effect(rig.house, "charge_voltage_limit", 14.4)
            raise error

    p = await rig.api.propose(*VOLTS)
    rig.house.calls = []
    rig.house.hook = lost
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "confirmed" and result["detail"]
    assert rig.house.calls == ["read_settings", "write", "read_settings"]


async def test_a_failed_read_back_is_unverified(rig):
    p = await rig.api.propose(*VOLTS)
    before = rig.store.latest_settings("house")
    rig.house.calls = []

    def fails(what):
        if "write" in rig.house.calls[:-1]:
            raise DriverError("away")

    rig.house.hook = fails
    result = await rig.api.apply(p["change_id"])
    assert (result["result"], result["actual"]) == ("unverified", None)
    assert "away" in result["detail"] and rig.log() == [(*LOGGED, "unverified")]
    assert rig.store.latest_settings("house") == before
    assert len(rig.announced()) == 1


async def test_a_disconnected_client_does_not_stop_the_change(rig):
    p = await rig.api.propose(*VOLTS)
    writing, go_on = asyncio.Event(), asyncio.Event()

    async def wait():
        writing.set()
        await go_on.wait()

    rig.house.hook = lambda what: wait() if what == "write" else None
    task = asyncio.create_task(rig.api.apply(p["change_id"]))
    await writing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.log() == [(*LOGGED, "started")]
    go_on.set()
    await rig.svc._end_operations()  # as shutdown() does
    assert rig.log() == [(*LOGGED, "confirmed")] and len(rig.announced()) == 1


async def test_reads_are_tracked_for_the_shutdown_too(rig):
    tracked = []
    rig.house.hook = lambda what: tracked.append(len(rig.svc._operations))
    await rig.api.propose(*VOLTS)
    await rig.api.device_settings("house", True)
    assert tracked and all(tracked)


async def test_a_busy_device(rig):
    p = await rig.api.propose(*VOLTS)
    rig.clock.advance(control_api.YOUNG_S)
    async with rig.svc.devices["house"].operation():
        for work in (rig.api.apply(p["change_id"]), rig.api.propose(*VOLTS),
                     rig.api.device_settings("house", True)):
            with pytest.raises(ApiError, match="busy"):
                await work
        assert (await rig.change("second", "charge_voltage_limit", 14.4))["result"] == "confirmed"
    assert rig.house.setting_writes == [] and len(rig.log()) == 1


async def test_a_stopping_service_takes_no_changes(rig):
    p = await rig.api.propose(*VOLTS)
    rig.svc._rt.stop.set()
    rig.clock.advance(10)
    for work in (rig.api.apply(p["change_id"]), rig.api.refresh("house")):
        with pytest.raises(ApiError, match="stopping|no new reading"):
            await work
    assert rig.house.setting_writes == [] and rig.log() == []


@pytest.mark.parametrize("at", ["read_settings", "write"])
async def test_an_operation_that_takes_too_long(rig, monkeypatch, at):
    monkeypatch.setattr(type(rig.svc._rt), "operation_s", 0.3)
    monkeypatch.setattr("bluepowmon.monitor.OP_MARGIN_S", 0)
    rig.svc._rt.driver_timeout_s = 0.05
    p = await rig.api.propose(*VOLTS)
    if at == "write":  # the settling wait never ends
        rig.api._sleep = lambda s: asyncio.Event().wait()
    else:  # so much time is gone that the write may not start
        real = rig.svc.devices["house"].call

        async def late(work):
            result = await real(work)
            if rig.house.calls[-1] == "read_settings":
                await asyncio.sleep(0.27)
            return result

        rig.svc.devices["house"].call = late
    rig.house.calls = []
    result = await rig.api.apply(p["change_id"])
    sent = at == "write"
    assert result["result"] == ("unverified" if sent else "refused")
    assert len(rig.house.setting_writes) == sent == len(rig.announced())
    assert rig.log() == [(*LOGGED, result["result"])]


# --- recording ------------------------------------------------------------------------

def broken(*args, **kwargs):
    raise sqlite3.OperationalError("disk full at /secret/path")


async def test_no_record_no_write(rig, monkeypatch):
    p = await rig.api.propose(*VOLTS)
    monkeypatch.setattr(rig.store, "add_change", broken)
    with pytest.raises(ApiError, match="nothing was sent"):
        await rig.api.apply(p["change_id"])
    assert rig.house.setting_writes == []


@pytest.mark.parametrize("name", ["finish_change", "add_settings", "add_event", "post"])
async def test_a_failure_after_the_write_does_not_hide_the_result(rig, monkeypatch, name):
    p = await rig.api.propose(*VOLTS)
    monkeypatch.setattr(rig.svc if name == "post" else rig.store, name, broken)
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "confirmed" and "/secret" not in result["detail"]
    assert bool(result["detail"]) == (name != "add_event")  # post() deals with that itself
    assert len(rig.announced()) == (name not in ("add_event", "post"))
    assert rig.log() == [(*LOGGED, "started" if name == "finish_change" else "confirmed")]


# --- special settings -----------------------------------------------------------------

@pytest.mark.parametrize("error", [None, WriteRejected("no")])
async def test_changed_cold_limits_are_forgotten_before_the_write(rig, error):
    rig.house._setting_write_error = error
    m, seen = rig.svc.devices["house"], []
    p = await rig.api.propose("house", "charge_low_temp", 3)
    rig.house.hook = lambda what: seen.append((what, m._limits_at is None, m.lock.locked()))
    await rig.api.apply(p["change_id"])
    assert seen == [("read_settings", False, True), ("write", True, True),
                    ("read_settings", True, True)]
    assert m.wake.is_set()


async def test_other_settings_keep_the_cold_limits(rig):
    await rig.change(*VOLTS)
    assert rig.svc.devices["house"]._limits_at is not None


async def test_discharge_off_is_announced_to_the_monitor_first(rig):
    m, seen = rig.svc.devices["house"], []
    p = await rig.api.propose("house", "discharge", "off")
    assert p["old"] == "on" and p["new"] == "off" and "phone app" in p["warnings"][0]
    copy = rig.store.settings_time("house")
    rig.clock.advance(5)
    rig.house.calls = []
    rig.house.hook = lambda what: seen.append(m.discharge_off_requested)
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "confirmed" and result["also_changed"] == []
    assert rig.house.calls == ["read", "write", "read"]
    assert seen == [False, True, True] and m.discharge_off_requested
    assert rig.store.settings_time("house") == copy  # a reading is no settings copy


async def test_a_refused_discharge_off_is_taken_back(rig):
    rig.house._setting_write_error = WriteRejected("no")
    assert (await rig.change("house", "discharge", False))["result"] == "not_changed"
    assert not rig.svc.devices["house"].discharge_off_requested


async def test_taking_back_does_not_undo_a_poll_in_between(rig):
    m = rig.svc.devices["house"]
    m.discharge_off_requested = True
    rig.house._setting_write_error = WriteRejected("no")
    p = await rig.api.propose("house", "discharge", False)
    async with m.lock:
        task = asyncio.create_task(rig.api.apply(p["change_id"]))
        await asyncio.sleep(0.01)
        m.discharge_off_requested = False  # a poll has seen discharge on
    await task
    assert not m.discharge_off_requested


async def test_discharge_off_rejected_and_not_read_back_is_taken_back(rig):
    p = await rig.api.propose("house", "discharge", False)
    rig.house.calls = []
    rig.house._setting_write_error = WriteRejected("no")

    def fails(what):
        if "write" in rig.house.calls[:-1]:
            raise DriverError("away")

    rig.house.hook = fails
    assert (await rig.api.apply(p["change_id"]))["result"] == "unverified"
    assert not rig.svc.devices["house"].discharge_off_requested


async def test_discharge_off_without_an_answer_stays_expected(rig):
    def fails(what):
        if "write" in rig.house.calls:
            raise DriverError("power is gone")

    p = await rig.api.propose("house", "discharge", False)
    rig.house.calls = []
    rig.house.hook = fails
    assert (await rig.api.apply(p["change_id"]))["result"] == "unverified"
    assert rig.svc.devices["house"].discharge_off_requested


async def test_a_device_write_without_the_database_warns_about_its_record(rig):
    assert (await rig.api.propose(*VOLTS))["warnings"] == []
    rig.svc.database_unavailable("gone")
    warnings = (await rig.api.propose(*VOLTS))["warnings"]
    assert len(warnings) == 1 and "record of this change is only in memory" in warnings[0]


# --- options --------------------------------------------------------------------------

async def test_an_option_is_set_and_removed(rig):
    result = await rig.change("house", "alert.soc_low", 22)
    assert result["result"] == "applied"
    assert (result["old"], result["new"], result["actual"]) == ("25 %", "22 %", "22 %")
    assert rig.svc.option_overrides() == {"house": {"alert.soc_low": 22}}
    p = await rig.api.propose("house", "alert.soc_low", None)
    assert (p["old"], p["new"]) == ("22 %", "25 %")
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "applied" and "removed" in result["detail"]
    assert rig.svc.option_overrides() == {}
    assert rig.log() == [("house", "alert.soc_low", "22 %", "25 %", "applied"),
                         ("house", "alert.soc_low", "25 %", "22 %", "applied")]
    assert [e["device"] for e in rig.announced()] == ["house", "house"]
    assert rig.house.setting_writes == []


async def test_an_option_of_the_service_and_charging(rig):
    assert (await rig.change("service", "poll_interval_s", "30"))["new"] == "30 s"
    assert rig.svc.config.poll.interval_s == 30 and rig.announced()[0]["device"] == ""
    p = await rig.api.propose("house", CHARGING, "off")
    assert p["warnings"] and p["old"] == "auto"
    await rig.api.apply(p["change_id"])
    assert rig.svc.devices["house"].charging == "off"
    assert rig.svc.devices["second"].charging == "auto"
    await rig.change("house", CHARGING, "auto")
    assert "house" not in rig.svc.option_overrides()


async def test_an_option_changed_meanwhile_or_not_saved(rig, monkeypatch):
    p = await rig.api.propose("house", "low_soc", 40)
    rig.svc.set_option("house", "low_soc", 45)
    with pytest.raises(ApiError, match="45 %"):
        await rig.api.apply(p["change_id"])
    p = await rig.api.propose("house", "low_soc", 40)
    monkeypatch.setattr(rig.store, "set_state", broken)
    with pytest.raises(ApiError, match="database") as caught:
        await rig.api.apply(p["change_id"])
    assert "/secret" not in str(caught.value)
    assert rig.svc.config.devices[0].control.low_soc == 45 and rig.log() == []


async def test_an_option_that_cannot_be_recorded_is_still_reported(rig, monkeypatch):
    monkeypatch.setattr(rig.store, "add_change", broken)
    result = await rig.change("house", "low_soc", 40)
    assert result["result"] == "applied" and "not" in result["detail"]
    assert len(rig.announced()) == 1


async def test_options_say_where_a_value_comes_from(rig):
    rig.svc.set_option("house", "low_soc", 40)
    found = rig.api.options()
    assert set(found) == {"service", "house", "second", "dcdc"}
    house = {o["key"]: o for o in found["house"]}
    low = house["low_soc"]
    assert (low["value"], low["default"], low["source"]) == (40, 50, "override")
    assert low["without_override"] == 50 and low["unit"] == "%" and low["max"] == 100
    assert (house["alert.soc_low"]["value"], house["alert.soc_low"]["source"]) == (
        25, "config file")
    assert house["mode"]["source"] == "config file" and house["high_soc"]["source"] == "default"
    assert house[CHARGING]["value"] == "auto" and house[CHARGING]["source"] == "default"
    rig.svc.set_option("house", CHARGING, "off")
    assert rig.api.options()["house"][1]["source"] == "override"
    assert [o["key"] for o in found["service"]] == ["poll_interval_s", "urgent_repeat_s"]
    assert all(o["key"].startswith("alert.") for o in found["dcdc"])


# --- reading --------------------------------------------------------------------------

async def test_status(rig):
    rig.clock.advance(30)
    status = rig.api.status()
    assert status["time"] == "2027-01-15T08:00:30Z" and list(status["devices"]) == [
        "house", "second", "dcdc"]
    house, dcdc = status["devices"]["house"], status["devices"]["dcdc"]
    assert house["reading"]["soc"] == 55 and house["reading"]["time"] == "2027-01-15T08:00:00Z"
    assert house["age_s"] == 30 and house["allow_writes"] is True and house["alerts"] == []
    assert house["mode"] == "storage" and house["charging"] == "auto"
    assert house["cold_limits"] == {"trip_c": 0.0, "recover_c": 2.0}
    assert house["decision"]["wanted_on"] is True and "storage" in house["decision"]["reason"]
    assert dcdc["kind"] == "charger" and dcdc["charges_battery"] == "house"
    assert not {"details", "registers"} & (house["reading"].keys() | dcdc["reading"].keys())


async def test_a_driver_that_reports_no_number_costs_only_that_value(rig):
    rig.house._script._items = [replace(bat(), voltage=float("inf"), mos_temp_c=float("nan"))]
    rig.dcdc._script._items = [replace(chg(), pv_voltage=float("-inf"))]
    await rig.poll()
    devices = rig.api.status()["devices"]
    json.dumps(devices, allow_nan=False)  # as the web page has it
    house, dcdc = devices["house"], devices["dcdc"]
    assert house["reading"]["voltage"] is None and "voltage" not in house["values"]
    assert house["reading"]["mos_temp_c"] is None and house["reading"]["soc"] == 55
    assert dcdc["reading"]["pv_voltage"] is None and dcdc["values"]["battery_voltage"] == 13.2
    json.dumps(await rig.api.history("house", None, 1, 0, 10), allow_nan=False)


async def test_each_start_of_the_service_has_an_id(rig):
    """By which a client sees that what the catalogue said may have changed."""
    run = rig.api.status()["run_id"]
    assert isinstance(run, str) and len(run) == 8
    rig.clock.advance(3600)
    await rig.poll()
    assert rig.api.status()["run_id"] == rig.api.catalogue()["run_id"] == run
    again = ControlApi(rig.svc, rig.store, rig.path)
    assert again.status()["run_id"] == again.catalogue()["run_id"] != run


async def test_status_says_from_which_age_on_a_reading_is_stale(rig):
    limit = rig.api.status()["stale_after_s"]
    assert limit == control_api.READING_MAX_AGE_S
    for wait, stale in ((limit, False), (1, True)):
        rig.clock.advance(wait)
        assert {d["stale"] for d in rig.api.status()["devices"].values()} == {stale}


@pytest.mark.parametrize("change,text", [
    ({"wanted_on": None}, "no recent reading"),
    ({"guard_active": True}, "load"),
    ({"calibrating": True}, "calibration"),
    ({"cold_blocked": True}, "cold"),
    ({"self_protecting": True}, "refuses"),
    ({"write_failed": True}, "does not follow"),
    ({"write_undelivered": True}, "do not reach"),
    ({"off_reversed": True}, "switched charging back on"),
    ({"wanted_on": False}, "60%"),
])
async def test_the_reason_of_a_decision(rig, change, text):
    m = rig.svc.devices["house"]
    m.decision = replace(m.decision, **change)
    assert text in rig.api.status()["devices"]["house"]["decision"]["reason"]


@pytest.mark.parametrize("charging", ["on", "off"])
async def test_the_reason_while_the_cold_limits_are_refused(rig, charging):
    m = rig.svc.devices["house"]
    rig.house._limits = ColdLimits(15.0, 17.0)
    m.forget_cold_limits()
    rig.svc.set_option("house", CHARGING, charging)
    await rig.poll()
    reason = rig.api.status()["devices"]["house"]["decision"]["reason"]
    assert "the option charging" in reason
    assert "neither on nor off" in reason and "cold limits that are not accepted" in reason


async def test_the_reason_for_charging_a_low_cell(rig):
    m = rig.svc.devices["house"]
    m.decision = replace(m.decision, wanted_on=True)
    m.controller = ChargeController(m.control, m.limits, {"low_cell": "1"})
    reason = rig.api.status()["devices"]["house"]["decision"]["reason"]
    assert "a cell was low" in reason and "60%" not in reason


@pytest.mark.parametrize("wanted,soc,mos_on,text", [
    (False, 77, True, "77% is above the band (charge at 50%, stop at 60%), "
                      "so charging should be off"),
    (False, 60, False, "60% is at the top of the band (charge at 50%, stop at 60%), "
                       "so charging is off"),
    (False, 55, False, "55% is within the band (charge at 50%, stop at 60%); "
                       "charging is off until 50%"),
    (True, 55, True, "55% is within the band (charge at 50%, stop at 60%); "
                     "charging is allowed until 60%"),
    (True, 45, False, "45% is below the band (charge at 50%, stop at 60%), "
                      "so charging should be allowed"),
    # the band has changed since the decision
    (True, 77, True, "charging is allowed up to 60%"),
    (False, 45, True, "charging stops at 60% and starts again at 50%"),
    (False, None, None, "charging stops at 60% and starts again at 50%"),
])
async def test_the_reason_in_storage_mode_goes_by_the_present_charge(
        rig, wanted, soc, mos_on, text):
    m = rig.svc.devices["house"]
    m.decision = replace(m.decision, wanted_on=wanted)
    m.reading = None if soc is None else replace(m.reading, soc=soc, charge_mos_on=mos_on)
    assert control_api._reason(m.decision, m) == f"storage mode: {text}"
    m.control = replace(m.control, allow_writes=False)
    assert control_api._reason(m.decision, m) == (
        f"storage mode: {text}; nothing is sent, because allow_writes is false")


async def test_status_before_the_first_poll(tmp_path):
    rig = Rig(tmp_path)
    house = rig.api.status()["devices"]["house"]
    assert house["reading"] is None and house["age_s"] is None and house["decision"] is None
    await rig.poll()
    m = rig.svc.devices["house"]
    m.control = replace(m.control, allow_writes=False)
    assert "nothing is sent" in rig.api.status()["devices"]["house"]["decision"]["reason"]
    m.control = replace(m.control, allow_writes=True)
    rig.store._db.execute("DELETE FROM device_settings")
    settings = await rig.api.device_settings("house", False)
    assert settings["as_of"] is None and settings["writable"][0]["value"] is None
    rig.store.close()


async def test_refresh(rig):
    stop = asyncio.Event()

    async def forever(seconds):
        await asyncio.Event().wait()

    rig.svc._rt.sleep = rig.svc._sleep = forever
    rig.svc._http = None
    run = asyncio.create_task(rig.svc.run(stop))
    await asyncio.sleep(0.05)
    reads = rig.house.reads
    rig.clock.advance(10)
    assert "house" in (await rig.api.refresh("house"))["devices"]
    assert rig.house.reads == reads + 1

    def away(what):
        raise DriverError("away")

    rig.house.hook = away
    rig.clock.advance(10)
    with pytest.raises(ApiError, match="no new reading"):
        await rig.api.refresh("house")
    stop.set()
    await run


async def test_device_settings(rig):
    rig.house.raw_settings[1] = battery_raw()[1][:36]  # later than the stored copy
    copy = await rig.api.device_settings("house", False)
    assert rig.house.calls == [] and copy["source"] == "daily copy"
    assert copy["as_of"] == "2027-01-15T08:00:00Z" and copy["allow_writes"] is True
    values = {s["key"]: s for s in copy["writable"]}
    assert values["charge_voltage_limit"] == {
        "key": "charge_voltage_limit", "title": "Charge voltage limit", "kind": "number",
        "unit": "V", "min": 13.8, "max": 14.6, "step": 0.1, "value": 14.6,
        "help": "The battery stops charging above this voltage, until it has fallen to the "
                "recover value."}
    assert values["discharge"]["value"] is True and values["parallel_mode"]["value"] is False
    assert values["discharge_low_temp"]["value"] == -20
    rig.clock.advance(300)
    live = await rig.api.device_settings("house", True)
    assert rig.house.calls == ["read_settings", "read"] and live["source"] == "read now"
    values = {s["key"]: s for s in live["writable"]}
    assert values["discharge"]["value"] is True and values["discharge_low_temp"]["value"] is None
    assert live["as_of"] == "2027-01-15T08:05:00Z"
    assert not any("DP" in row["name"] for row in live["decoded"])  # those are raw hex
    names = {row["name"] for row in live["decoded"]}
    assert "charge low temperature" in names and not names & {"firmware", "identity"}
    # a read on request must not hide a change from the daily check
    assert rig.store.settings_time("house") == WALL0
    charger = await rig.api.device_settings("dcdc", True)
    rows = {row["name"]: row["value"] for row in charger["decoded"]}
    assert "serial number" not in rows and rows["boost voltage"] == "14.2 V"
    assert not any(name.startswith("register") for name in rows)


async def test_history(rig):
    rig.clock.advance(60)
    await rig.poll()
    h = await rig.api.history("house", None, 1, 0, 10)
    assert h["start"] == "2027-01-15T07:01:00Z" and h["end"] == "2027-01-15T08:01:00Z"
    assert sum(p["n"] for p in h["points"]) == 2 and h["points"][-1]["soc"]["avg"] == 55
    assert set(h["points"][-1]) == {"time", "n", "soc", "voltage", "current", "power",
                                    "cell_temp_c"}
    assert h["truncated_before"] == "2027-01-15T08:00:00Z"
    assert h["points"][-1]["time"].endswith("Z")
    assert (await rig.api.history("house", ["soc"], 1, 5, 10))["points"] == []
    # the overview fields that are quantities: not charging_state
    charger = await rig.api.history("dcdc", None, 1, 0, 1)
    assert set(charger["points"][0]) == {"time", "n", "charge_current", "pv_power",
                                         "alternator_power"}
    charger = await rig.api.history("dcdc", ["battery_voltage", "charging_state"], 1, 0, 1)
    assert charger["points"][0]["battery_voltage"]["max"] == 13.2


async def test_history_tells_what_is_not_summarised_yet(rig):
    rig.store.add_battery("house", replace(bat(), ts=WALL0 - 60 * 86400))
    rig.store.add_battery("house", replace(bat(), ts=WALL0 - 86400))
    h = await rig.api.history("house", ["soc"], 90 * 24, 0, 90)
    assert h["not_summarised"] == {"from": "2026-11-16T08:00:00Z", "to": "2026-12-15T08:00:00Z"}
    assert (await rig.api.history("house", ["soc"], 720, 0, 90))["not_summarised"] is None


async def test_first_reading(tmp_path):
    rig = Rig(tmp_path)

    def first():
        return rig.api.status()["devices"]["house"]["first_reading"]

    try:
        assert first() is None
        rig.store.add_battery("house", replace(bat(), ts=WALL0 - 1000))
        rig.store.add_battery("house", replace(bat(), ts=WALL0 - 500))
        rig.store.add_battery("second", replace(bat(), ts=WALL0 - 5000))
        assert first() == "2027-01-15T07:43:20Z"
        looked = []
        rig.store._db.set_trace_callback(looked.append)
        assert first() == "2027-01-15T07:43:20Z"
        assert not [sql for sql in looked if "MIN(" in sql and "house" in sql]
    finally:
        rig.store.close()


async def test_the_status_is_there_when_the_first_reading_cannot_be_read(rig, monkeypatch):
    def fails(*_):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(rig.store, "first_reading", fails)
    house = rig.api.status()["devices"]["house"]
    assert house["first_reading"] is None and house["values"]["soc"] == 55


@pytest.mark.parametrize("left", ["hourly", "old"])
async def test_first_reading_with_summaries_only(tmp_path, left):
    rig = Rig(tmp_path)
    try:
        hour = 1799996400 - 86400  # a whole one
        if left == "hourly":
            rig.store.add_hourly("house", [("a", hour + 7200, 1, 1, 1, 1), ("b", hour, 1, 1, 1, 1)],
                                 hour + 10800, "fields")
        else:  # by pruning, and not taken over yet
            rig.store.add_battery("house", replace(bat(), ts=hour + 60))
            rig.store.prune(hour + 100 * 86400)
        assert rig.store.first_reading("battery", "house", 0) == hour
        assert rig.api.status()["devices"]["house"]["first_reading"] == "2027-01-14T07:00:00Z"
    finally:
        rig.store.close()


def begins(rig):
    return rig.api.status()["devices"]["house"]["first_reading"]


async def test_a_reading_dated_long_ago_is_not_the_first(rig):
    rig.store.add_battery("house", replace(bat(), ts=60.0), clock_ok=False)
    rig.store.add_battery("house", replace(bat(), ts=WALL0 - 86400))
    rig.store.add_hourly("house", [("a", 0, 1, 1, 1, 1)], 3600, "fields")
    with rig.store._db as db:
        db.execute("INSERT INTO battery_hourly (device, hour, n) VALUES ('house', 0, 1)")
    assert begins(rig) == "2027-01-14T08:00:00Z"


@pytest.mark.parametrize("off_years", [-30, 30])
async def test_the_first_reading_is_looked_up_again_when_the_clock_was_wrong(rig, monkeypatch,
                                                                              off_years):
    rig.store.add_battery("house", replace(bat(), ts=60.0), clock_ok=False)
    rig.store.add_battery("house", replace(bat(), ts=WALL0 - 86400))
    right = rig.api._wall
    monkeypatch.setattr(rig.api, "_wall", lambda: right() + off_years * 366 * 86400)
    rig.store.add_battery("house", replace(bat(), ts=rig.api._wall()), clock_ok=False)
    assert begins(rig) != "2027-01-14T08:00:00Z"
    monkeypatch.setattr(rig.api, "_wall", right)
    assert begins(rig) == "2027-01-14T08:00:00Z"


async def test_first_reading_is_of_the_present_database(rig, tmp_path):
    rig.api.status()
    other = Store(str(tmp_path / "other.db"))
    other.add_battery("house", replace(bat(), ts=WALL0 - 86400))
    rig.store.attach(other)
    assert rig.api.status()["devices"]["house"]["first_reading"] == "2027-01-14T08:00:00Z"


async def test_history_of_an_unknown_field_lists_the_fields_of_the_device(rig):
    with pytest.raises(ApiError, match="unknown battery field 'pv_voltage'.*soc.*cell_1_state"):
        await rig.api.history("house", ["soc", "pv_voltage"], 1, 0, 1)


def test_history_fields(rig):
    got = rig.api.history_fields()
    assert got["battery"] == type(rig.house).fields and got["charger"] == type(rig.dcdc).fields


@pytest.mark.parametrize("args", [
    (["nonsense"], 24, 0, 200), (None, 0, 0, 200), (None, float("nan"), 0, 200),
    (None, float("inf"), 0, 200), (None, 1e9, 0, 200), (None, 10**400, 0, 200),
    (None, 24, -1, 200), (None, 24, float("nan"), 200), (None, 24, 1e9, 200),
    (None, 24, 0, 0), (None, 24, 0, 501), (None, True, 0, 200)])
async def test_history_out_of_bounds(rig, args):
    with pytest.raises(ApiError):
        await rig.api.history("house", *args)


class SlowQuery:
    """Stands in for query_history: runs until it is told to stop."""

    def __init__(self, monkeypatch):
        self.began, self.ended = threading.Semaphore(0), threading.Semaphore(0)
        self.running = self.most = 0
        monkeypatch.setattr(control_api, "query_history", self)

    def __call__(self, *_query, stop):
        self.running += 1
        self.most = max(self.most, self.running)
        self.began.release()
        limit = time.monotonic() + 20
        while not stop() and time.monotonic() < limit:
            time.sleep(0.005)
        self.running -= 1
        if time.monotonic() < limit:
            self.ended.release()
        raise sqlite3.OperationalError("interrupted")


async def in_thread(semaphore):
    assert await asyncio.to_thread(semaphore.acquire, timeout=10)


async def test_a_history_query_ends_with_its_caller(rig, monkeypatch):
    query = SlowQuery(monkeypatch)
    asks = [asyncio.create_task(rig.api.history("house", None, 1, 0, 1)) for _ in range(5)]
    for ask in asks:
        await in_thread(query.began)
        if ask is asks[0]:
            await asyncio.sleep(0.05)
            assert query.most == 1  # the alerts need threads too
        ask.cancel()
        await in_thread(query.ended)
        with pytest.raises(asyncio.CancelledError):
            await ask


async def test_only_so_many_history_queries_wait(rig, monkeypatch):
    query = SlowQuery(monkeypatch)
    asks = [asyncio.create_task(rig.api.history("house", None, 1, 0, 1))
            for _ in range(control_api.MAX_QUERIES)]
    await in_thread(query.began)
    with pytest.raises(ApiError, match="busy with other history requests"):
        await asyncio.wait_for(rig.api.history("house", None, 1, 0, 1), 5)
    asks[-1].cancel()  # one that waits makes room
    with pytest.raises(asyncio.CancelledError):
        await asks.pop()
    asks.append(asyncio.create_task(rig.api.history("house", None, 1, 0, 1)))
    await asyncio.sleep(0.05)
    assert not asks[-1].done()
    for ask in asks:
        ask.cancel()
    await asyncio.gather(*asks, return_exceptions=True)
    await in_thread(query.ended)
    assert rig.api._history_asked == 0


async def test_a_history_query_ends_when_the_service_stops(rig, monkeypatch):
    query = SlowQuery(monkeypatch)
    ask = asyncio.create_task(rig.api.history("house", None, 1, 0, 1))
    await in_thread(query.began)
    rig.svc._rt.stop.set()
    with pytest.raises(ApiError, match="stopping"):
        await ask
    assert query.ended.acquire(timeout=10)  # by being told to, not by its own limit


async def test_events_and_changes(rig):
    rig.store.add_event(WALL0 - 7200, "house", "soc_low", "warning", "raised", "Low")
    assert rig.api.events(1, 10) == [e for e in rig.api.events(3, 10) if e["key"] != "soc_low"]
    [event] = [e for e in rig.api.events(3, 10) if e["key"] == "soc_low"]
    assert event == {"time": "2027-01-15T06:00:00Z", "device": "house", "key": "soc_low",
                     "tier": "warning", "kind": "raised", "message": "Low"}
    await rig.change(*VOLTS)
    await rig.change("house", "low_soc", 40)
    [change] = rig.api.changes(1)
    assert change["key"] == "low_soc" and change["time"] == "2027-01-15T08:00:00Z"
    for bad in (0, -1, 501, True, float("nan")):
        with pytest.raises(ApiError):
            rig.api.changes(bad)
        with pytest.raises(ApiError):
            rig.api.events(24, bad)
    for bad in (0, float("inf"), 1e9):
        with pytest.raises(ApiError):
            rig.api.events(bad, 10)


async def test_a_broken_database_gives_a_plain_message(rig, monkeypatch):
    for name in ("events", "changes", "settings_time"):
        monkeypatch.setattr(rig.store, name, broken)
    monkeypatch.setattr(control_api, "query_history", broken)
    for ask in (lambda: rig.api.events(1, 1), lambda: rig.api.changes(1),
                lambda: rig.api.device_settings("house", False),
                lambda: rig.api.history("house", None, 1, 0, 1)):
        with pytest.raises(ApiError, match="database") as caught:
            result = ask()
            await result
        assert "/secret" not in str(caught.value)


@pytest.mark.parametrize("name", ["spare", "nobody", "service", ADDRESS + "1"])
async def test_an_unknown_or_disabled_device(rig, name):
    asks = [rig.api.refresh(name), rig.api.history(name, None, 1, 0, 1),
            rig.api.device_settings(name, True)]
    if name != "service":
        asks.append(rig.api.propose(name, "low_soc", 40))
    for ask in asks:
        with pytest.raises(ApiError, match="house, second, dcdc") as caught:
            await ask
        assert ADDRESS not in str(caught.value)


# --- private data ---------------------------------------------------------------------

def assert_clean(value):
    text = json.dumps(value).lower()
    for secret in SECRETS:
        assert secret.lower() not in text, secret


async def test_no_result_holds_private_data(rig):
    """Every method, with private data planted wherever text comes from outside."""
    m = rig.svc.devices["house"]
    m.reading = replace(m.reading, warnings=(LEAK,))
    m.engine.active = lambda: [{"key": "k", "tier": "warning", "title": LEAK, "message": LEAK}]
    m.decision = replace(m.decision, events=(LEAK,))
    charger = rig.svc.devices["dcdc"]
    charger.reading = replace(charger.reading, model=LEAK)
    rig.store.add_event(WALL0, "house", LEAK, "info", "note", LEAK)
    rig.store.add_change(WALL0, "house", "k", LEAK, LEAK, "refused", LEAK)
    rig.house.describe_settings = lambda raw: [(LEAK, LEAK[-300:] + str(sorted(raw)))]
    rig.house._setting_write_error = DriverError(LEAK)
    proposal = await rig.api.propose(*VOLTS)
    applied = await rig.api.apply(proposal["change_id"])
    assert "[removed]" in applied["detail"]
    results = [
        rig.api.status(), rig.api.events(24, 100), rig.api.options(), proposal, applied,
        rig.api.changes(100), await rig.api.history("house", None, 1, 0, 10),
        await rig.api.device_settings("house", False),
        await rig.api.device_settings("house", True),
        await rig.api.device_settings("dcdc", True), await rig.change("house", "low_soc", 40)]
    for result in results:
        assert_clean(result)
    assert "146" not in results[7]["decoded"][0]["value"]
    assert_clean([e["message"] for e in rig.announced()])  # these go to the phone
    assert_clean(rig.api._clean({LEAK: [(LEAK,)]}))  # keys too
    assert results[0]["devices"]["house"]["reading"]["voltage"] == 13.2


async def test_no_error_holds_private_data(rig, monkeypatch):
    p = await rig.api.propose(*VOLTS)
    rig.clock.advance(control_api.YOUNG_S)

    def leak(what):
        raise DriverError(LEAK)

    async def refuse(*args):
        raise ValueError(LEAK)

    rig.house.hook = leak
    asks = [
        lambda: rig.api.propose(*VOLTS), lambda: rig.api.device_settings("house", True),
        lambda: rig.api.propose("house", LEAK, 1), lambda: rig.api.propose(LEAK, "x", 1),
        lambda: rig.api.propose("house", "low_soc", LEAK), lambda: rig.api.refresh(LEAK),
        lambda: rig.api.history("house", [LEAK], 1, 0, 1), lambda: rig.api.apply(LEAK),
    ]
    for ask in asks:
        with pytest.raises(ApiError) as caught:
            await ask()
        assert_clean(str(caught.value))
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "refused"
    assert_clean(result)
    assert_clean(rig.api.changes(10))


async def test_what_is_not_private_stays(rig):
    text = ("14.0 V at 2026-12-26 10:11:12, DP 1 0x1234, SERIAL, 1.2.3, on/off, private, topic, "
            "10 20 30 40 50 60, 2026.1226.1011, 26 12 26 10 11 12, -20.5 C, 3300 3301 3302 mV")
    rig.store.add_event(WALL0, "house", "k", "info", "note", text)
    assert text in [e["message"] for e in rig.api.events(1, 100)]


@pytest.mark.parametrize("text", [
    "private-topic", "to private-topic.", "12 34 56 78 9a bc", "1234.5678.9abc", "123456789012",
    ADDRESS.replace(":", " ") + "1", "AABB.CCDD.EE01", OTHER_MAC.replace(":", "-")])
async def test_other_ways_to_write_private_data(rig, text):
    found = rig.api._clean(f"see {text} here")
    assert found.startswith("see ") and found.endswith(" here") and "[removed]" in found
    assert text.strip("to .") not in found and not set("789") & set(found)


@pytest.mark.parametrize("token", [
    "12:34:56:78:9a:bc-rest-of-the-token", ADDRESS + "1-rest-of-the-token",
    "a1b2c3d4e5f6.rest-of-the-token", "ftp://x rest-of-the-token".replace(" ", "/")])
async def test_a_token_that_looks_like_something_else_goes_entirely(rig, token):
    rig.cfg = replace(rig.cfg, server=ServerConfig(token=token))
    rig.build()
    assert rig.api._clean(f"a {token} b") == "a [removed] b"
    assert "rest" not in rig.api._clean(f"{OTHER_MAC}:{token}")


async def test_a_long_text_is_cut_without_leaving_half_a_secret(rig):
    whole = control_api.MAX_TEXT
    for secret in (SERVER_TOKEN, ADDRESS + "1", OTHER_MAC, SERIAL, NTFY):
        for before in range(whole - len(secret) - 2, whole + 2):
            found = rig.api._clean("." * before + " " + secret + " " + SERVER_TOKEN * 200)
            assert len(found) < whole + 60 and not set(found) & set("ABS59")
            assert "ser" not in found.replace("removed", "").replace("shortened", "")
    # where the kept part gets short, and ends with half of what is looked at
    for tokens in range(1, 200):
        found = rig.api._clean((SERVER_TOKEN + " ") * tokens + (OTHER_MAC + " ") * 100)
        assert not set("345789") & set(found)
    assert "ken" not in rig.api._clean((SERVER_TOKEN + " ") * 500)


# --- devices whose identity is not known ----------------------------------------------

UNKNOWN = "see the service log"


async def test_error_texts_before_the_identity_is_known(rig, caplog):
    rig.store._db.execute("DELETE FROM device_settings")
    rig.build()
    p = None

    def leak(what):
        raise DriverError(f"{SERIAL} away")

    rig.house.hook = leak
    for ask in (lambda: rig.api.propose(*VOLTS), lambda: rig.api.device_settings("house", True)):
        with pytest.raises(ApiError, match=UNKNOWN) as caught:
            await ask()
        assert_clean(str(caught.value))
    assert SERIAL in caplog.text  # there it is
    # a live setting is read without the private block, so nothing is learned from it
    rig.house.hook = None
    p = await rig.api.propose("house", "discharge", False)
    rig.house.hook = lambda what: leak(what) if what == "write" else None
    result = await rig.api.apply(p["change_id"])
    assert result["result"] == "not_changed" and UNKNOWN in result["detail"]
    rig.house.hook = None
    p = await rig.api.propose("house", "discharge", False)
    rig.house.hook = leak
    refused = await rig.api.apply(p["change_id"])
    assert refused["result"] == "refused" and UNKNOWN in refused["detail"]
    assert_clean(refused)
    rig.store.add_event(WALL0, "", "internal_error", "urgent", "raised",
                        f"Internal error in house poll: DriverError('{SERIAL}')")
    stored = [rig.store.changes(), [e for e in rig.store.events(0, 99)
                                    if e["key"] == "setting_changed"]]
    for found in (result, rig.api.changes(9), rig.api.events(24, 99), stored):
        assert_clean(found)
    # once it is known, texts are given without it
    rig.house.hook = None
    await rig.api.device_settings("house", True)
    await rig.api.device_settings("second", True)
    await rig.api.device_settings("dcdc", True)
    rig.clock.advance(control_api.YOUNG_S)
    rig.house.hook = leak
    with pytest.raises(ApiError, match="away"):
        await rig.api.propose(*VOLTS)
    assert any("DriverError('[removed]')" in e["message"] for e in rig.api.events(24, 99))


@pytest.mark.parametrize("block", [
    b"\x01\x10OTHER-4711", b"\xff\xfeOTHER-4711\xff", b"SN: OTHER-4711",
    b"OTHER-4711 V1.2\x00\x00"])
async def test_the_identity_is_found_within_a_block(rig, block):
    rig.house.raw_settings[146] = block
    await rig.api.device_settings("house", True)
    for text in ("OTHER-4711", "other-4711", b"OTHER-4711".hex(" "), b"OTHER-4711".hex()):
        assert rig.api._clean(f"see {text}!") == "see [removed]!"


async def test_an_identity_that_cannot_be_recognised_counts_as_unknown(rig):
    rig.house.raw_settings[146] = b"\x01AB1"
    rig.store._db.execute("DELETE FROM device_settings")
    rig.build()
    await rig.api.device_settings("house", True)
    rig.clock.advance(control_api.YOUNG_S)

    def leak(what):
        raise DriverError("AB1 away")

    rig.house.hook = leak
    with pytest.raises(ApiError, match=UNKNOWN):
        await rig.api.propose(*VOLTS)


async def test_a_new_identity_is_learned_from_the_daily_copy(rig):
    rig.store.add_settings(WALL0 + 1, "house", {146: b"FIRST-ONE-0001".hex()})
    rig.api.status()
    rig.store.add_settings(WALL0 + 5, "house", {146: b"REPLACED-0001".hex()})
    assert rig.api._clean("a FIRST-ONE-0001 b") == "a [removed] b"  # it is in old texts
    assert rig.api._clean("a REPLACED-0001 b") == "a [removed] b"


# --- warnings -------------------------------------------------------------------------

async def test_a_limit_already_passed_is_in_the_proposal(rig):
    m = rig.svc.devices["house"]
    m.reading = replace(m.reading, voltage=11.0)
    p = await rig.api.propose("house", "discharge_cutoff_voltage", 11.5)
    assert len(p["warnings"]) == 2 and "11.0 V" in p["warnings"][1]
    assert "stop discharging at once" in p["warnings"][1]
    m.reading = replace(m.reading, voltage=13.2)
    p = await rig.api.propose("house", "discharge_cutoff_voltage", 11.5)
    assert len(p["warnings"]) == 1
    rig.clock.advance(181)
    p = await rig.api.propose("house", "discharge_cutoff_voltage", 11.5)
    assert "not known" in p["warnings"][1]


@pytest.mark.parametrize("target, key, value, dangerous", [
    ("house", "discharge", False, True), ("house", "discharge_cutoff_voltage", 10.5, False),
    ("dcdc", "battery_type", "user", True), ("house", "charging", "off", False),
])
async def test_a_proposal_says_if_it_is_dangerous(rig, target, key, value, dangerous):
    p = await rig.api.propose(target, key, value)
    assert p["warnings"] and p["dangerous"] is dangerous


async def test_a_setting_says_why_it_cannot_be_changed_now(rig):
    found = {s["key"]: s for s in (await rig.api.device_settings("dcdc", False))["writable"]}
    assert "battery type user" in found["float_voltage"]["not_applicable"]
    assert "not_applicable" not in found["boost_voltage"]
    await rig.change("dcdc", "battery_type", "user")
    found = {s["key"]: s for s in (await rig.api.device_settings("dcdc", True))["writable"]}
    assert "lithium" in found["lithium_activation"]["not_applicable"]
    assert "not_applicable" not in found["float_voltage"]


async def test_the_discharge_warning_is_for_switching_off(rig):
    p = await rig.api.propose("house", "discharge", False)
    assert "may never arrive" in p["warnings"][0]
    rig.house.discharge = False
    rig.clock.advance(control_api.YOUNG_S)
    assert (await rig.api.propose("house", "discharge", True))["warnings"] == []


# --- hostile input --------------------------------------------------------------------

MB = 1_000_000
HOSTILE = [(piece * MB)[:MB] for piece in (
    "a-", "a", "aa:", "aa ", "aa.", "aaaa.", "1", "0 ", "://", "a://", " ", "\x00", "\u00e9",
    ADDRESS + "1 ", SERIAL, SERIAL[:-1], SERVER_TOKEN[:-1], "private-topi", "https:/")]


@pytest.mark.parametrize("text", HOSTILE, ids=[repr(t[:6]) for t in HOSTILE])
async def test_long_texts_are_refused_before_any_work(rig, text):
    api = rig.api
    asks = [lambda: api.refresh(text), lambda: api.history(text, None, 1, 0, 1),
            lambda: api.history("house", [text], 1, 0, 1),
            lambda: api.device_settings(text, False), lambda: api.device_settings(text, True),
            lambda: api.propose(text, "low_soc", 1), lambda: api.propose("house", text, 1),
            lambda: api.propose("house", "low_soc", text),
            lambda: api.propose("house", "charge_voltage_limit", text),
            lambda: api.propose("service", text, text), lambda: api.apply(text),
            lambda: api.events(1, 1, text)]
    for ask in asks:
        began = time.perf_counter()
        with pytest.raises(ApiError, match="too long") as caught:
            await ask()
        # generous, as the computer can be busy; work on such a text would take far longer
        assert time.perf_counter() - began < 3 and len(str(caught.value)) < 150
    assert rig.house.calls == [] and rig.dcdc.setting_writes == []


@pytest.mark.parametrize("text", HOSTILE, ids=[repr(t[:6]) for t in HOSTILE])
async def test_the_patterns_themselves_take_linear_time(rig, text):
    rig.api.status()
    for pattern in (control_api._SHAPES, rig.api._redactor._known):
        began = time.perf_counter()
        pattern.sub("", text)
        assert time.perf_counter() - began < 3


async def test_every_text_argument_is_in_the_test_above():
    found = {(name, p.name) for name, f in inspect.getmembers(ControlApi, inspect.isfunction)
             if not name.startswith("_") for p in inspect.signature(f).parameters.values()
             if "str" in str(p.annotation) or "Value" in str(p.annotation)}
    # note is no request of a client: the Wi-Fi routes give it what the Wi-Fi service accepted
    found -= {("note", "key"), ("note", "text")}
    assert found == {("refresh", "device"), ("history", "device"), ("history", "fields"),
                     ("device_settings", "device"), ("propose", "target"), ("propose", "key"),
                     ("propose", "value"), ("apply", "change_id"), ("events", "device")}


async def test_other_oversized_arguments(rig):
    for ask in (lambda: rig.api.history("house", ["soc"] * MB, 1, 0, 1),
                lambda: rig.api.propose("house", "low_soc", 10 ** 100_000),
                lambda: rig.api.propose("house", "low_soc", -10 ** 4000),
                lambda: rig.api.history("house", None, 10 ** 100_000, 0, 1)):
        began = time.perf_counter()
        with pytest.raises(ApiError) as caught:
            await ask()
        # generous, as the computer can be busy; work on such a text would take far longer
        assert time.perf_counter() - began < 3 and len(str(caught.value)) < 150


@pytest.mark.parametrize("text", HOSTILE, ids=[repr(t[:6]) for t in HOSTILE])
async def test_long_stored_and_error_texts(rig, text):
    p = await rig.api.propose(*VOLTS)
    for _ in range(3):
        rig.store.add_event(WALL0, "house", "k", "info", "note", text)
        rig.store.add_change(WALL0, "house", "k", text, text, "refused", text)

    def fails(what):
        raise DriverError(text)

    rig.house.hook = fails
    m = rig.svc.devices["house"]
    m.reading = replace(m.reading, warnings=(text,))
    rig.house.describe_settings = lambda raw: [(text, text)]
    for ask in (lambda: rig.api.events(24, 99), lambda: rig.api.changes(99), rig.api.status,
                lambda: rig.api.device_settings("house", False), rig.api.options,
                lambda: rig.api.propose(*VOLTS), lambda: rig.api.apply(p["change_id"])):
        began = time.perf_counter()
        try:
            result = ask()
            result = await result if inspect.isawaitable(result) else result
        except ApiError as exc:
            result = str(exc)
        assert time.perf_counter() - began < 0.5
        assert_clean(result)
        assert len(json.dumps(result)) < 100_000
    assert len(rig.store.changes()[0]["detail"]) < 2000


async def test_many_long_events_do_not_hold_up_the_service(rig):
    for _ in range(500):
        rig.store.add_event(WALL0, "house", "k", "info", "note", ("a-1:b " * 1000))
    began = time.perf_counter()
    assert len(rig.api.events(24, 500)) == 500
    assert time.perf_counter() - began < 1.5


# --- limits on what clients can cause ---------------------------------------------

async def ten_changes(rig):
    for i in range(10):
        await rig.change("service", "poll_interval_s", 50 + i)


async def test_at_most_ten_changes_in_ten_minutes(rig):
    await ten_changes(rig)
    rig.clock.advance(60)
    option = await rig.api.propose("house", "low_soc", 40)
    setting = await rig.api.propose(*VOLTS)
    for p in (option, setting):
        with pytest.raises(ApiError, match=r"10 changes.*try again in 540 s"):
            await rig.api.apply(p["change_id"])
    assert len(rig.log()) == len(rig.announced()) == 10 and not rig.house.setting_writes
    rig.clock.advance(539)
    with pytest.raises(ApiError, match="try again in 1 s"):
        await rig.api.apply(option["change_id"])
    rig.clock.advance(1)  # the same proposals still work
    assert (await rig.api.apply(option["change_id"]))["result"] == "applied"
    assert (await rig.api.apply(setting["change_id"]))["result"] == "confirmed"


async def test_the_window_slides(rig):
    for _ in range(2):
        for i in range(5):
            await rig.change("service", "poll_interval_s", 50 + i)
        rig.clock.advance(300)
    for i in range(5):  # the first five are ten minutes old
        await rig.change("service", "poll_interval_s", 60 + i)
    with pytest.raises(ApiError, match="try again in 300 s"):
        await rig.change("service", "poll_interval_s", 70)


async def test_only_what_was_sent_or_changed_counts(rig, monkeypatch):
    for _ in range(11):  # read, found changed, nothing sent
        put(rig.house.raw_settings, 70, 30, 1460)
        p = await rig.api.propose(*VOLTS)
        put(rig.house.raw_settings, 70, 30, 1450)
        assert (await rig.api.apply(p["change_id"]))["result"] == "refused"
    with monkeypatch.context() as m:
        m.setattr(rig.store, "set_state", broken)
        for _ in range(11):
            with pytest.raises(ApiError, match="database"):
                await rig.change("house", "low_soc", 40)
    with pytest.raises(ApiError, match="unknown"):
        await rig.api.apply("unknown")
    await ten_changes(rig)  # all ten are still free


async def test_a_rejected_or_failed_write_counts(rig):
    for _ in range(10):
        rig.house.write_setting = failing_write
        assert (await rig.change(*VOLTS))["result"] == "not_changed"
    with pytest.raises(ApiError, match="10 changes"):
        await rig.change("house", "low_soc", 40)


async def failing_write(key, value):
    raise DriverError("no answer")


async def test_changes_in_progress_take_a_place(rig):
    for i in range(9):
        await rig.change("service", "poll_interval_s", 50 + i)
    one = await rig.api.propose(*VOLTS)
    two = await rig.api.propose("second", *VOLTS[1:])
    put(rig.house.raw_settings, 70, 30, 1450)  # so the first will send nothing
    results = await asyncio.gather(rig.api.apply(one["change_id"]),
                                   rig.api.apply(two["change_id"]), return_exceptions=True)
    assert results[0]["result"] == "refused"
    assert isinstance(results[1], ApiError) and "10 changes" in str(results[1])
    # the place is free again
    assert (await rig.api.apply(two["change_id"]))["result"] == "confirmed"
    with pytest.raises(ApiError, match="10 changes"):
        await rig.change("house", "low_soc", 40)


async def test_refresh_answers_from_a_young_reading(rig, monkeypatch):
    polls = []

    async def request_poll():
        polls.append(1)
        return True

    monkeypatch.setattr(rig.svc.devices["house"], "request_poll", request_poll)
    rig.clock.advance(9.9)
    for _ in range(50):
        assert (await rig.api.refresh("house"))["devices"]["house"]["age_s"] == 9.9
    assert polls == []
    rig.clock.advance(0.1)
    await rig.api.refresh("house")
    assert polls == [1]


async def test_refresh_after_a_change_reads_again(rig, monkeypatch):
    """The reading is young, but from before the change."""
    polls = []

    async def request_poll():
        polls.append(1)
        return True

    monkeypatch.setattr(rig.svc.devices["house"], "request_poll", request_poll)
    await rig.change(*VOLTS)
    await rig.api.refresh("house")
    assert polls == [1]


async def test_a_live_read_is_reused_for_ten_seconds(rig):
    first = await rig.api.device_settings("house", True)
    calls = list(rig.house.calls)
    rig.clock.advance(9.9)
    assert await rig.api.device_settings("house", True) == first  # with its time
    assert rig.house.calls == calls
    await rig.api.device_settings("second", True)
    assert rig.second.calls == ["read_settings", "read"]  # each device by itself
    rig.clock.advance(0.1)
    again = await rig.api.device_settings("house", True)
    assert rig.house.calls == calls * 2 and again["as_of"] != first["as_of"]


async def test_a_live_read_from_before_a_change_is_not_reused(rig):
    await rig.api.device_settings("house", True)
    await rig.change(*VOLTS)
    live = await rig.api.device_settings("house", True)
    [limit] = [s for s in live["writable"] if s["key"] == VOLTS[1]]
    assert limit["value"] == 14.4


async def test_proposals_share_a_read_for_ten_seconds_but_applying_always_reads(rig):
    rig.house.calls = []
    for value in (14.4, 14.3, 14.2):
        p = await rig.api.propose("house", "charge_voltage_limit", value)
    assert rig.house.calls == ["read_settings"]
    for _ in range(2):
        await rig.api.propose("house", "discharge", False)  # from the reading
    assert rig.house.calls == ["read_settings", "read"]
    rig.house.calls = []
    await rig.api.apply(p["change_id"])
    assert rig.house.calls == ["read_settings", "write", "read_settings"]
    # from after the write
    assert (await rig.api.propose(*VOLTS))["old"] == "14.2 V"
    rig.clock.advance(10)
    rig.house.calls = []
    await rig.api.propose(*VOLTS)
    assert rig.house.calls == ["read_settings"]


async def test_a_proposal_with_a_shared_read_has_no_older_reading_than_one_without(rig):
    rig.clock.advance(control_api.READING_MAX_AGE_S - 5)
    await rig.api.propose("house", "discharge_current_limit", 100)
    rig.clock.advance(6)  # what was read is young, but the current is from over 3 minutes ago
    with pytest.raises(ApiError, match="not known"):
        await rig.api.propose("house", "discharge_current_limit", 100)


async def test_a_proposal_uses_what_was_just_read_for_the_settings(rig):
    await rig.api.device_settings("house", True)
    rig.house.calls = []
    assert (await rig.api.propose(*VOLTS))["old"] == "14.6 V"
    assert (await rig.api.propose("house", "discharge", False))["old"] == "on"
    assert rig.house.calls == []


async def test_only_three_wait_for_a_reading_of_a_device(rig):
    rig.clock.advance(60)
    house = rig.svc.devices["house"]
    waiting = [asyncio.create_task(rig.api.refresh("house")) for _ in range(20)]
    await asyncio.sleep(0)
    refused = [t for t in waiting if t.done()]
    assert len(refused) == 17 and all(
        "busy" in str(t.exception()) and "house" in str(t.exception()) for t in refused)
    other = asyncio.create_task(rig.api.refresh("second"))  # each device by itself
    await asyncio.sleep(0)
    assert not other.done()
    left = [t for t in waiting if not t.done()]
    left[0].cancel()  # a client that goes away leaves its place
    await asyncio.gather(left[0], return_exceptions=True)
    left.append(asyncio.create_task(rig.api.refresh("house")))
    await asyncio.sleep(0)
    assert not left[-1].done()
    await house.poll()
    await rig.svc.devices["second"].poll()
    assert all("devices" in found for found in await asyncio.gather(*left[1:], other))


# --- changes cut off by the end of the service -------------------------------------

async def start(rig):
    stop = asyncio.Event()
    stop.set()
    await rig.svc.run(stop)


async def test_a_change_cut_off_is_reported_once_at_the_next_start(rig):
    rig.store.add_change(WALL0, *LOGGED, "started", "")
    rig.store.add_change(WALL0, "gone", "k", "1", "2", "started", "")
    rig.store.add_change(WALL0, *LOGGED, "confirmed", "fine")
    await start(rig)
    ended = "the service ended before the result was known"
    assert [(c["target"], c["old"], c["new"], c["result"], c["detail"])
            for c in rig.store.changes()] == [
        ("house", "14.6 V", "14.4 V", "confirmed", "fine"),
        ("gone", "1", "2", "unverified", ended),
        ("house", "14.6 V", "14.4 V", "unverified", ended)]
    events = sorted(rig.announced(), key=lambda e: e["device"], reverse=True)
    assert [(e["device"], e["tier"], e["kind"]) for e in events] == [
        ("house", "warning", "note"), ("gone", "warning", "note")]
    assert "house: Charge voltage limit: 14.6 V -> 14.4 V" in events[0]["message"]
    assert "not known whether it took effect" in events[0]["message"]
    assert "gone: k: 1 -> 2" in events[1]["message"]
    rig.build()
    await start(rig)
    assert len(rig.announced()) == 2


@pytest.mark.parametrize("name", ["unfinished_changes", "finish_change"])
async def test_a_failure_to_report_does_not_stop_the_start(rig, monkeypatch, name):
    rig.store.add_change(WALL0, *LOGGED, "started", "")
    with monkeypatch.context() as m:
        m.setattr(rig.store, name, broken)
        await start(rig)
    assert rig.svc._tasks and rig.announced() == []  # not said before it is marked
    rig.build()
    await start(rig)
    assert len(rig.announced()) == 1


async def test_one_row_that_cannot_be_marked_does_not_hide_the_others(rig, monkeypatch):
    bad = rig.store.add_change(WALL0, *LOGGED, "started", "")
    rig.store.add_change(WALL0, "dcdc", "boost_voltage", "14.2 V", "14.0 V", "started", "")
    real = rig.store.finish_change

    def finish(row_id, *args):
        if row_id == bad:
            raise sqlite3.OperationalError("disk I/O error")
        real(row_id, *args)

    monkeypatch.setattr(rig.store, "finish_change", finish)
    await start(rig)
    assert [e["device"] for e in rig.announced()] == ["dcdc"]


# --- values, estimates and the catalogue ------------------------------------------------

def use(battery, reading):
    battery._script._items = [reading]


async def test_status_has_every_value_and_an_estimate(rig):
    use(rig.house, bat(current=-2.1))
    for _ in range(3):
        rig.clock.advance(30)
        await rig.poll()
    status = rig.api.status()["devices"]
    house = status["house"]
    assert house["values"]["soc"] == 55 and house["values"]["charge_mos_on"] == 1
    assert house["values"]["power"] == pytest.approx(13.2 * -2.1)
    assert house["values"]["cell_spread"] == 0
    assert "cell_temp_1" not in house["values"]  # this reading has no details
    assert house["stale"] is False
    # 55 Ah; the last three readings at -2.1 A and the first one at 0 A: 1.575 A
    assert house["estimate"] == {"kind": "to_empty", "hours": 34.9}
    dcdc = status["dcdc"]
    assert dcdc["values"]["output_power"] == 0 and dcdc["estimate"] is None
    assert dcdc["stale"] is False
    for secret in SECRETS:
        assert secret not in json.dumps(status)


async def test_an_old_reading_is_stale_and_has_no_estimate(rig):
    use(rig.house, bat(current=-2.1))
    use(rig.second, bat(current=9.5))
    for _ in range(3):
        rig.clock.advance(30)
        await rig.poll()
    for _ in range(10):
        rig.clock.advance(30)
        await rig.svc.devices["second"].poll()
    status = rig.api.status()["devices"]
    house, second = status["house"], status["second"]
    assert house["age_s"] == 300 and house["stale"] is True and house["estimate"] is None
    assert house["values"]["soc"] == 55  # the last there is, marked as old
    assert second["stale"] is False
    assert second["estimate"] == {"kind": "to_full", "hours": 5.1}


async def test_before_a_reading_there_are_no_values(tmp_path):
    r = Rig(tmp_path)
    house = r.api.status()["devices"]["house"]
    assert (house["values"], house["estimate"], house["stale"]) == ({}, None, True)
    r.store.close()


async def test_the_record_of_currents_covers_ten_minutes(rig):
    for _ in range(40):
        rig.clock.advance(30)
        await rig.svc.devices["house"].poll()
    record = rig.svc.devices["house"].recent_currents()
    assert len(record) == 21 and record[-1][0] - record[0][0] == 600


async def test_status_does_not_read_a_device(rig):
    rig.house.calls = []
    rig.api.status()
    rig.api.catalogue()
    assert rig.house.calls == []


async def test_catalogue(rig):
    found = rig.api.catalogue()
    assert found["version"] == importlib.metadata.version("bluepowmon")
    assert [d["name"] for d in found["devices"]] == ["house", "second", "dcdc"]
    house, second, dcdc = found["devices"]
    assert (house["kind"], house["battery"], house["controllable"], house["allow_writes"]) == (
        "battery", None, True, True)
    assert second["battery"] is None
    assert (dcdc["kind"], dcdc["battery"], dcdc["controllable"]) == ("charger", "house", False)
    assert house["fields"][0] == {"key": "soc", "title": "State of charge", "unit": "%",
                                  "group": "Charge", "stepped": False, "overview": True,
                                  "states": [], "bits": [], "signed": False, "raw": False}
    state = next(f for f in dcdc["fields"] if f["key"] == "charging_state")
    assert {"value": 4, "name": "Boost"} in state["states"]
    fields = {f["key"]: f for f in (*house["fields"], *dcdc["fields"])}
    assert fields["warning_status_register_3"]["bits"] == [
        {"mask": 2, "name": "charging switch on"}, {"mask": 4, "name": "discharging switch on"}]
    assert {f["key"] for f in house["fields"] if f["signed"]} == {"current", "power"}
    assert fields["register_36"]["raw"] and not fields["total_energy"]["raw"]
    assert [f["key"] for f in dcdc["fields"]] == [f.key for f in rig.dcdc.fields]
    live = await rig.api.device_settings("house", False)
    assert house["settings"] == [{k: v for k, v in s.items() if k != "value"}
                                 for s in live["writable"]]
    present = rig.api.options()
    declared = ("key", "title", "group", "label", "kind", "unit", "min", "max",
                "step", "choices", "help", "warning")
    for target, options in (("house", house["options"]), ("dcdc", dcdc["options"]),
                            ("service", found["service_options"])):
        assert options == [{k: v for k, v in o.items() if k in declared}
                           for o in present[target]]
    text = json.dumps(found)
    for secret in SECRETS:
        assert secret not in text


async def test_a_driver_without_fields_or_settings(rig):
    rig.dcdc.fields = rig.dcdc.settings = ()
    dcdc = rig.api.catalogue()["devices"][2]
    assert dcdc["fields"] == [] and dcdc["settings"] == []
    assert rig.api.status()["devices"]["dcdc"]["values"] == {}


async def test_events_of_one_device(rig):
    now = rig.clock.wall()
    for n, device in enumerate(("house", "dcdc", "", "house")):
        rig.store.add_event(now - 10 + n, device, f"k{n}", "info", "note", "m")

    def keys(*args, **kw):
        return [e["key"] for e in rig.api.events(1, *args, **kw)]

    assert keys(10, device="house") == ["k3", "k0"]
    assert keys(1, device="house") == ["k3"]
    assert keys(10, device="dcdc") == ["k1"]
    assert keys(10, device="") == ["k2"]
    assert {"k0", "k1", "k2", "k3"} <= set(keys(10))
    with pytest.raises(ApiError, match="the devices are house, second, dcdc"):
        rig.api.events(1, 10, device="spare")


async def test_status_tells_about_bluetooth(rig):
    assert rig.api.status()["bluetooth"] is None  # no adapter to look after
    rig.svc._restarter = SimpleNamespace(status=lambda: {
        "enabled": True, "state": "silent", "silent_s": 1000.123, "reason": "x",
        "steps": ["power"], "count": 1,
        "last": {"at": WALL0, "step": "power", "reason": "x", "readings_back": False,
                 "error": f"no {ADDRESS}1"}})
    found = rig.api.status()["bluetooth"]
    assert found["silent_s"] == 1000.1 and found["last"]["at"] == "2027-01-15T08:00:00Z"
    assert ADDRESS not in found["last"]["error"]
    json.dumps(found)


# --- the faults of the service itself -------------------------------------------------

def service_of(rig):
    found = rig.api.status()["service"]
    json.dumps(found, allow_nan=False)
    return found


def faults(rig):
    return [f["key"] for f in service_of(rig)["faults"]]


def fault(rig, key):
    [found] = [f for f in service_of(rig)["faults"] if f["key"] == key]
    assert set(found) == {"key", "tier", "message", "since"}
    return found


def pass_time(rig, seconds):
    """With the looks at the clock that the heartbeat makes, and no loop that is stuck."""
    for _ in range(int(seconds // 30)):
        rig.clock.advance(30)
        rig.svc.look_at_clock()
    for m in rig.svc.devices.values():
        m.progress_at = rig.clock.mono()


class Refusing:
    """A notifier whose server does not take anything, in a way that a test chooses."""

    name = "rec"

    def __init__(self, status=500, error=None):
        self.status, self.error = status, error

    def handler(self, request):
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status)

    def notifier(self):
        return NtfyNotifier(NTFY, NTFY_TOKEN, client=self.client())

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def with_server(rig, **how):
    """The rig with a real notifier and dead-man ping, both to this server."""
    server = Refusing(**how)
    rig.svc._dispatcher._notifiers = [server.notifier()]
    rig.svc._http = server.client()
    return server


def warning(rig, key="soc_low", tier=Tier.WARNING):
    return AlertEvent(rig.clock.wall(), key, tier, "raised", "m")


async def test_a_healthy_service_has_no_faults(rig):
    with_server(rig, status=200)
    for _ in range(61):
        pass_time(rig, 60)
        await rig.svc.deliver()
    found = service_of(rig)
    assert found == {
        "faults": [],
        "delivery": {"waiting": 0, "oldest_age_s": None, "last_failure": None},
        "dead_man": {"configured": True, "last_ok": "2027-01-15T09:01:00Z", "working": True},
        "database": {"in_memory": False, "last_backup": None, "repaired": None},
        "bluetooth": None, "clock_trusted": True}


async def test_the_alerts_of_the_service_are_faults(rig):
    pass_time(rig, 300)
    rig.svc.alerts.set("backup_failed", Tier.WARNING, "t", "The backup failed")
    assert fault(rig, "backup_failed") == {
        "key": "backup_failed", "tier": "warning", "message": "The backup failed",
        "since": "2027-01-15T08:05:00Z"}
    rig.svc.alerts.set("backup_failed", Tier.WARNING, "t", None)
    assert faults(rig) == []


def fail_stage(rig, error, times=3, stages=None):
    """Once in each of so many polls."""
    for i in range(times):
        if i:
            rig.clock.advance(60)
        if stages is None:
            rig.svc.devices["house"].stages.round += 1
        with (stages or rig.svc.devices["house"].stages).stage("poll"):
            if error is not None:
                raise error


async def test_an_internal_error_is_a_fault(rig):
    rig.clock.advance(60)
    fail_stage(rig, RuntimeError("boom"), times=2)
    assert faults(rig) == []
    rig.clock.advance(60)
    fail_stage(rig, RuntimeError(f"bang {SERIAL} {NTFY} {ADDRESS}1"), times=1)
    found = fault(rig, "internal_error")
    assert found["tier"] == "urgent" and found["since"] == "2027-01-15T08:01:00Z"
    assert "house poll" in found["message"] and "bang" in found["message"]
    assert_clean(found)
    fail_stage(rig, None, times=1)
    assert faults(rig) == []
    fail_stage(rig, RuntimeError("boom"), stages=rig.svc.stages)
    assert fault(rig, "internal_error")["since"] == "2027-01-15T08:03:00Z"


async def test_an_internal_error_is_hidden_until_identities_are_known(rig):
    rig.store._db.execute("DELETE FROM device_settings")
    rig.build()
    fail_stage(rig, DriverError(f"{SERIAL} away"))
    assert fault(rig, "internal_error")["message"] == "Internal error; see the service log"
    assert_clean(rig.api.status())
    for name in rig.svc.devices:
        await rig.api.device_settings(name, True)
    assert "[removed] away" in fault(rig, "internal_error")["message"]


async def test_alerts_that_wait_are_a_fault_after_ten_minutes(rig):
    server = with_server(rig, status=500)
    rig.svc.post(warning(rig))
    rig.svc.post(warning(rig, "note", Tier.INFO))  # nobody waits for that
    await rig.svc.delivery.flush(rig.clock.mono())
    pass_time(rig, 570)
    rig.svc.post(warning(rig, "cell_high"))
    assert service_of(rig)["delivery"] == {
        "waiting": 2, "oldest_age_s": 570.0,
        "last_failure": {"time": "2027-01-15T08:00:00Z", "reason": "HTTP 500"}}
    assert "alerts_waiting" not in faults(rig)
    pass_time(rig, 60)
    found = fault(rig, "alerts_waiting")
    assert found["tier"] == "warning" and found["since"] == "2027-01-15T08:00:00Z"
    assert "2 alerts" in found["message"] and "HTTP 500" in found["message"]
    server.status = 200
    await rig.svc.delivery.flush(rig.clock.mono())
    assert "alerts_waiting" not in faults(rig)
    assert service_of(rig)["delivery"]["waiting"] == 0


async def test_alerts_of_an_earlier_run_have_waited_since_then(rig):
    with_server(rig, status=500)
    rig.svc.post(warning(rig))
    rig.clock.advance(3600)
    rig.build()
    with_server(rig, status=500)
    await rig.svc.delivery.flush(rig.clock.mono())
    # by the wall clock, so not before that can be trusted
    assert service_of(rig)["delivery"]["oldest_age_s"] == 0
    pass_time(rig, 300)
    assert service_of(rig)["delivery"]["oldest_age_s"] == 3900
    assert "1 alert " in fault(rig, "alerts_waiting")["message"]


async def test_alerts_held_in_memory_wait_too(rig, monkeypatch):
    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(rig.store, "outbox_add", broken)
    rig.svc.post(warning(rig))
    pass_time(rig, 660)
    found = fault(rig, "alerts_waiting")
    assert "failed" not in found["message"]  # no try to send it
    assert service_of(rig)["delivery"]["oldest_age_s"] == 660
    monkeypatch.undo()
    rig.svc.post(warning(rig, "cell_high"))  # now both go to the outbox
    assert service_of(rig)["delivery"] == {
        "waiting": 2, "oldest_age_s": 660.0, "last_failure": None}


async def test_a_refused_alert_is_a_fault_for_a_day(rig):
    server = with_server(rig, status=403)
    pass_time(rig, 300)
    rig.svc.post(warning(rig))
    await rig.svc.delivery.flush(rig.clock.mono())
    server.error = httpx.ConnectTimeout(NTFY)
    rig.svc.post(warning(rig))
    await rig.svc.delivery.flush(rig.clock.mono())  # another reason, for another alert
    found = fault(rig, "alerts_dropped")
    assert found["tier"] == "warning" and found["since"] == "2027-01-15T08:05:00Z"
    assert "HTTP 403" in found["message"]
    pass_time(rig, 86400 - 30)
    assert "alerts_dropped" in faults(rig)
    pass_time(rig, 60)
    assert "alerts_dropped" not in faults(rig)


async def test_a_dead_man_ping_that_does_not_work_is_a_fault(rig):
    server = with_server(rig, status=200)
    assert service_of(rig)["dead_man"] == {"configured": True, "last_ok": None, "working": None}
    await rig.svc._deadman(rig.clock.mono())
    server.status = 503
    for _ in range(3):
        pass_time(rig, 300)
        await rig.svc._deadman(rig.clock.mono())
    assert "dead_man" not in faults(rig)
    assert service_of(rig)["dead_man"] == {
        "configured": True, "last_ok": "2027-01-15T08:00:00Z", "working": False}
    pass_time(rig, 30)
    found = fault(rig, "dead_man")
    assert found["tier"] == "warning" and found["since"] == "2027-01-15T08:00:00Z"
    assert "HTTP 503" in found["message"]
    server.status = 200
    pass_time(rig, 300)
    await rig.svc._deadman(rig.clock.mono())
    assert "dead_man" not in faults(rig)


async def test_a_dead_man_ping_that_never_worked(rig):
    with_server(rig, error=httpx.ConnectTimeout(DEADMAN))
    pass_time(rig, 930)
    assert service_of(rig)["dead_man"]["working"] is False  # none was even tried
    await rig.svc._deadman(rig.clock.mono())
    found = fault(rig, "dead_man")
    assert found["since"] == "2027-01-15T08:00:00Z" and "ConnectTimeout" in found["message"]
    rig.cfg = replace(rig.cfg, notify=NotifyConfig(ntfy_url=NTFY))
    rig.build()
    pass_time(rig, 3600)
    assert "dead_man" not in faults(rig)
    assert service_of(rig)["dead_man"] == {
        "configured": False, "last_ok": None, "working": None}


async def test_pings_as_rare_as_the_polls_are_no_fault(rig):
    """They are only sent in a delivery round, so an interval below that counts as that."""
    rig.cfg = replace(rig.cfg, poll=PollConfig(interval_s=110), notify=NotifyConfig(
        deadman_url=DEADMAN, deadman_interval_s=30))
    rig.build()
    with_server(rig, status=200)
    await rig.svc._deadman(rig.clock.mono())
    pass_time(rig, 330)
    assert "dead_man" not in faults(rig)
    pass_time(rig, 30)
    assert "dead_man" in faults(rig)


@pytest.mark.parametrize("poll, deadman", [(60, 300), (110, 120), (100, 110), (110, 30)])
async def test_one_ping_that_fails_is_no_fault_but_three_are(rig, poll, deadman):
    """The real time between two pings is a whole number of delivery rounds."""
    rig.cfg = replace(rig.cfg, poll=PollConfig(interval_s=poll), notify=NotifyConfig(
        deadman_url=DEADMAN, deadman_interval_s=deadman))
    rig.build()
    server = with_server(rig, status=200)
    codes = []  # what each ping got

    def handler(request):
        codes.append(server.status)
        return httpx.Response(server.status)

    rig.svc._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def next_round():
        rig.clock.advance(poll)
        for m in rig.svc.devices.values():
            m.progress_at = rig.clock.mono()
        failed_before = codes.count(503) if "dead_man" in faults(rig) else None
        await rig.svc._deadman(rig.clock.mono())
        return failed_before

    await rig.svc._deadman(rig.clock.mono())
    server.status = 503
    while codes.count(503) < 1:
        assert await next_round() is None
    server.status = 200
    while codes.count(200) < 2:
        assert await next_round() is None
    server.status = 503
    while (failed := await next_round()) is None:
        assert codes.count(503) < 10
    assert failed == 1 + 3


async def test_a_clock_that_is_not_set_is_a_fault(rig):
    rig.clock.wall_t = 1000.0
    pass_time(rig, 600)
    assert "clock" not in faults(rig) and service_of(rig)["clock_trusted"] is False
    pass_time(rig, 30)
    assert fault(rig, "clock") == {
        "key": "clock", "tier": "warning", "since": None,
        "message": "The clock of the Pi is not set; times and calibration are affected"}
    rig.clock.wall_t = WALL0
    pass_time(rig, 360)
    assert "clock" not in faults(rig) and service_of(rig)["clock_trusted"] is True


async def test_summaries_that_cannot_be_made_are_a_fault(rig):
    pass_time(rig, 300)
    rig.svc.summaries_failing["house"] = {"since": WALL0 + 60, "error": f"disk {LEAK}"}
    found = fault(rig, "summaries_failing")
    assert found == {
        "key": "summaries_failing", "tier": "warning", "since": "2027-01-15T08:01:00Z",
        "message": "The hourly summaries of house cannot be made. Until that works, its old "
                   "readings are not being removed"}
    rig.svc.summaries_failing["dcdc"] = {"since": WALL0, "error": "x"}
    found = fault(rig, "summaries_failing")  # still one
    assert "of house, dcdc cannot" in found["message"] and "their old" in found["message"]
    assert found["since"] == "2027-01-15T08:00:00Z"
    rig.svc.summaries_failing.clear()
    assert "summaries_failing" not in faults(rig)


async def test_a_database_that_is_being_replaced_is_a_fault_until_an_alert_says_so(rig):
    pass_time(rig, 300)
    rig.svc.database_left("it is damaged and is being replaced")
    rig.clock.advance(60)
    found = fault(rig, "database_replacing")
    assert found == {
        "key": "database_replacing", "tier": "urgent", "since": "2027-01-15T08:05:00Z",
        "message": "History is not being saved: the database cannot be used (it is damaged and "
                   "is being replaced). What is recorded meanwhile is only in memory, so a "
                   "power cut would lose it"}
    rig.svc.saved_options_due = True
    assert fault(rig, "database_replacing")["message"].endswith(
        ". The mode and the other options are those of the config file, except those changed "
        "since")
    rig.svc.database_unavailable("it could not be replaced")
    assert faults(rig) == ["database_unavailable"]
    rig.svc.saved_options_due = False
    rig.svc.database_returned()
    assert faults(rig) == []


async def test_a_replaced_database_is_a_fault_for_a_week(rig):
    pass_time(rig, 300)
    restored = {"at": WALL0 + 60, "backup": WALL0 - 86400, "kept": "x", "options": False,
                "from_backup": True}
    rig.svc.backup = {"last_good": None, "last_failed": None, "error": None,
                      "restored": restored}
    found = fault(rig, "database_repaired")
    assert found == {
        "key": "database_repaired", "tier": "warning", "since": "2027-01-15T08:01:00Z",
        "message": "The database was replaced by the backup of 2027-01-14 08:00 UTC, so "
                   "readings since then may be missing"}
    assert found["since"] == service_of(rig)["database"]["repaired"]
    restored["options"] = True
    assert fault(rig, "database_repaired")["message"].endswith(
        "may be missing. The saved mode and options were those of a backup")
    restored["backup"] = None  # the name of the file did not tell
    assert fault(rig, "database_repaired")["message"] == (
        "The database was replaced by a backup of unknown date, so readings may be missing. "
        "The saved mode and options were those of a backup")
    restored |= {"from_backup": False, "options": False}
    assert fault(rig, "database_repaired")["message"] == (
        "The database was damaged and there was no good backup, so the history starts again "
        "and earlier readings are missing")
    restored["kept"] = None
    assert fault(rig, "database_repaired")["message"] == (
        "The database file was missing and there was no good backup, so the history starts "
        "again and earlier readings are missing")
    del restored["from_backup"]  # by a version that did not save it
    assert fault(rig, "database_repaired")["message"] == (
        "The database was replaced, so readings may be missing")
    rig.clock.advance(7 * 86400 - 300)
    assert "database_repaired" in faults(rig)
    rig.clock.advance(120)
    assert "database_repaired" not in faults(rig)
    restored["at"] = rig.clock.wall() + 30 * 86400  # by a clock that was wrong
    assert "database_repaired" not in faults(rig)


async def test_saved_options_that_are_not_in_force_are_a_fault(rig, monkeypatch):
    rig.store.set_state("options", json.dumps({"house": {"mode": "travel"}, "gone": {"a": 1}}))
    broken, real = [True], rig.store.get_state

    def get_state(key):
        if broken[0] and key == "options":
            raise sqlite3.OperationalError("disk I/O error")
        return real(key)

    monkeypatch.setattr(rig.store, "get_state", get_state)
    rig.build()
    pass_time(rig, 300)
    expected = {
        "key": "options_unread", "tier": "warning", "since": "2027-01-15T08:00:00Z",
        "message": "The saved options could not be read, so the mode and other options in "
                   "force may not be the saved ones. Set the mode, also if it is right, or "
                   "restart the service, which reads them again"}
    assert fault(rig, "options_unread") == expected
    broken[0] = False
    rig.svc.set_option("house", "low_soc", 31)
    # saved together with it, but in force only after a restart
    assert rig.svc.devices["house"].mode.value == "storage"
    assert fault(rig, "options_unread") == {**expected, "message": (
        "The saved options could not be read at the start, and some of them are still not in "
        "force: house: mode. Set each of them, also if the present value is right, or restart "
        "the service, which puts the saved ones in force")}
    rig.svc.set_option("house", "mode", "storage")
    assert faults(rig) == []
    rig.build()
    assert faults(rig) == []


def unread_options(rig, monkeypatch, saved, failures=2):
    """A start whose first reads of the saved options fail."""
    rig.store.set_state("options", json.dumps(saved))
    left, real = [failures], rig.store.get_state

    def get_state(key):
        if left[0] and key == "options":
            left[0] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(key)

    monkeypatch.setattr(rig.store, "get_state", get_state)
    rig.build()
    pass_time(rig, 300)


def saved_options(rig):
    return json.loads(rig.store.get_state("options"))


def unsure(rig):
    return [name for name, d in rig.api.status()["devices"].items() if d.get("mode_unsure")]


async def test_a_saved_mode_that_is_damaged_is_a_fault_until_it_is_set(rig):
    rig.store.set_state("options", json.dumps(
        {"house": {"mode": "x", "low_soc": 41}, "second": {"mode": "travel"}}))
    rig.build()
    pass_time(rig, 300)
    assert fault(rig, "options_unread") == {
        "key": "options_unread", "tier": "warning", "since": "2027-01-15T08:00:00Z",
        "message": "The saved mode of house is damaged or gone, so that of the config file "
                   "applies. Set the mode, also if it is right, and check the other options"}
    assert unsure(rig) == ["house"] and rig.svc.devices["house"].control.low_soc == 41
    await rig.change("house", "low_soc", 42)
    assert faults(rig) == ["options_unread"]
    await rig.change("house", "mode", "storage")
    assert faults(rig) == [] and unsure(rig) == []


async def test_all_saved_options_lost_is_a_fault_until_each_mode_is_set(rig):
    await rig.change("second", "mode", "travel")
    rig.store.put({"options": None})
    rig.build()
    pass_time(rig, 300)
    assert "mode of house, second is" in fault(rig, "options_unread")["message"]
    await rig.change("second", "mode", "travel")
    assert "mode of house is" in fault(rig, "options_unread")["message"]
    await rig.change("house", "mode", None)  # that of the config file is to apply
    assert faults(rig) == [] and saved_options(rig) == {"second": {"mode": "travel"}}


async def test_the_mode_in_force_can_be_confirmed_after_unread_options(rig, monkeypatch):
    unread_options(rig, monkeypatch, {"house": {"mode": "travel"}})
    assert faults(rig) == ["options_unread"] and unsure(rig) == ["house", "second"]
    assert (await rig.change("house", "mode", "storage"))["result"] == "applied"
    assert faults(rig) == [] and unsure(rig) == []
    assert saved_options(rig) == {"house": {"mode": "storage"}}
    assert rig.svc.devices["house"].mode.value == "storage"
    with pytest.raises(ApiError, match="already"):  # as always from now on
        await rig.api.propose("house", "mode", "storage")
    rig.build()
    assert rig.svc.devices["house"].mode.value == "storage" and faults(rig) == []


async def test_the_saved_mode_can_be_removed_after_unread_options(rig, monkeypatch):
    """The config file is to apply; its mode is already in force."""
    unread_options(rig, monkeypatch, {"house": {"mode": "travel"}, "second": {"low_soc": 41}})
    assert (await rig.change("house", "mode", None))["result"] == "applied"
    assert saved_options(rig) == {"second": {"low_soc": 41}}
    assert "second: low_soc" in fault(rig, "options_unread")["message"]
    assert unsure(rig) == []
    with pytest.raises(ApiError, match="no override"):
        await rig.api.propose("house", "mode", None)
    # each of the others can be confirmed too
    low = rig.svc.devices["second"].control.low_soc
    assert (await rig.change("second", "low_soc", low))["result"] == "applied"
    assert faults(rig) == [] and saved_options(rig) == {"second": {"low_soc": low}}


async def test_a_confirmation_does_not_overwrite_options_that_still_cannot_be_read(
        rig, monkeypatch):
    unread_options(rig, monkeypatch, {"house": {"mode": "travel", "low_soc": 41}}, failures=3)
    proposal = await rig.api.propose("house", "mode", "storage")
    with pytest.raises(ApiError, match="nothing was changed"):
        await rig.api.apply(proposal["change_id"])
    assert saved_options(rig) == {"house": {"mode": "travel", "low_soc": 41}}
    assert faults(rig) == ["options_unread"]
    await rig.change("house", "mode", "storage")
    assert saved_options(rig) == {"house": {"mode": "storage", "low_soc": 41}}


async def test_a_saved_option_that_no_longer_exists_does_not_keep_the_fault(rig, monkeypatch):
    unread_options(rig, monkeypatch, {
        "house": {"mode": "travel", "gone": 1, "alert.cold_blocked_long_hold_s": 5}})
    await rig.change("house", "mode", "storage")
    assert faults(rig) == []


async def test_a_confirmed_mode_wins_when_the_database_returns(rig):
    rig.svc.saved_options_due = True
    rig.svc.database_left("gone")
    assert unsure(rig) == ["house", "second"]
    await rig.change("house", "mode", "storage")
    rig.store.set_state("options", json.dumps({
        "house": {"mode": "travel", "low_soc": 41}, "second": {"mode": "travel"}}))
    rig.svc.database_returned()
    assert [rig.svc.devices[n].mode.value for n in ("house", "second")] == ["storage", "travel"]
    assert saved_options(rig)["house"] == {"mode": "storage", "low_soc": 41}
    assert unsure(rig) == []


async def test_options_read_later_end_the_fault(rig, monkeypatch):
    pass_time(rig, 300)
    rig.store.set_state("options", json.dumps({"house": {"mode": "travel"}}))
    rig.svc.saved_options_due = True
    rig.svc.database_left("gone")
    real = rig.store.get_state
    with monkeypatch.context() as patch:
        def broken(key):
            if key == "options":
                raise sqlite3.OperationalError("disk I/O error")
            return real(key)

        patch.setattr(rig.store, "get_state", broken)
        rig.svc._use_saved_options()
        assert faults(rig) == ["database_replacing"]  # which says it
        rig.svc.database_error = None
        rig.clock.advance(600)
        rig.svc.retry_saved_options()
        assert fault(rig, "options_unread")["since"] == "2027-01-15T08:05:00Z"
    rig.svc.retry_saved_options()
    assert faults(rig) == [] and rig.svc.devices["house"].mode.value == "travel"


async def test_the_order_of_the_faults(rig):
    with_server(rig, status=403)
    pass_time(rig, 300)
    rig.svc.alerts.set("a", Tier.WARNING, "t", "oldest")
    rig.clock.advance(60)
    rig.svc.post(warning(rig))
    await rig.svc.delivery.flush(rig.clock.mono())
    rig.clock.advance(60)
    rig.svc.alerts.set("b", Tier.WARNING, "t", "younger")
    fail_stage(rig, RuntimeError("boom"))
    rig.svc.alerts.set("c", Tier.URGENT, "t", "urgent")
    assert faults(rig) == ["internal_error", "c", "a", "alerts_dropped", "b"]


async def test_no_url_topic_or_address_is_in_the_status(rig):
    with_server(rig, error=httpx.ConnectTimeout(LEAK))
    rig.svc.post(warning(rig))
    for _ in range(20):
        pass_time(rig, 60)
        await rig.svc.deliver()
    status = rig.api.status()
    assert_clean(status)
    assert status["service"]["delivery"]["last_failure"]["reason"] == "ConnectTimeout"
    assert {"alerts_waiting", "dead_man"} <= set(faults(rig))
    # not only because it is cleaned: a URL that is not known could not be
    assert "removed" not in json.dumps(status["service"])


@pytest.mark.parametrize("name", ["delivery", "dead_man", "alerts", "backup", "bluetooth"])
async def test_one_broken_part_does_not_lose_the_rest(rig, monkeypatch, name):
    def broken(*args):
        raise RuntimeError(LEAK)

    pass_time(rig, 300)
    rig.svc.alerts.set("k", Tier.WARNING, "t", "m")
    if name == "delivery":
        monkeypatch.setattr(rig.svc.delivery, "waiting", broken)
    elif name == "dead_man":
        monkeypatch.setattr(rig.svc, "dead_man", broken)
    elif name == "alerts":
        monkeypatch.setattr(rig.svc.alerts, "active", broken)
    elif name == "backup":
        rig.svc.backup = {"last_good": float("nan")}
    else:
        rig.svc._restarter = SimpleNamespace(status=broken)
    status = rig.api.status()
    found = fault(rig, "status_incomplete")
    assert found["tier"] == "warning" and found["since"] is None
    label = {"delivery": "sending of alerts", "dead_man": "dead-man pings", "alerts": "alerts",
             "backup": "backups", "bluetooth": "Bluetooth"}[name]
    assert f"could not be made: {label}; see" in found["message"]  # once, whatever failed of it
    assert_clean(status)
    assert status["devices"]["house"]["values"]["soc"] == 55
    assert ("k" in faults(rig)) is (name != "alerts")
    assert set(status["service"]) == {
        "faults", "delivery", "dead_man", "database", "bluetooth", "clock_trusted"}
    if name in ("delivery", "dead_man"):
        assert status["service"][name] is None


@pytest.mark.parametrize("name", ["database_note", "summaries", "device"])
async def test_a_status_without_one_of_the_parts_beside_the_service(rig, monkeypatch, name):
    def broken(*args):
        raise RuntimeError(LEAK)

    rig.svc.database_error = "gone"
    if name == "database_note":
        monkeypatch.setattr(Service, "database_note", property(broken))
    elif name == "summaries":
        rig.svc.summaries_failing["house"] = {"error": "x"}
    else:
        monkeypatch.setattr(rig.svc.devices["house"], "status", broken)
    status = rig.api.status()
    assert_clean(status)
    [found] = [f for f in status["service"]["faults"] if f["key"] == "status_incomplete"]
    about = {"database_note": "database", "device": "device house",
             "summaries": "hourly summaries"}[name]
    assert f"could not be made: {about}; see" in found["message"]
    assert (status["database"] is None) is (name == "database_note")
    assert status["devices"].keys() == {"house", "second", "dcdc"} - (
        {"house"} if name == "device" else set())
    if name == "summaries":
        assert status["devices"]["house"]["summaries_failing"] is None
        assert status["devices"]["house"]["values"]["soc"] == 55


async def test_settings_that_cannot_be_read_are_logged_once(rig, monkeypatch, caplog):
    def broken(name):
        raise sqlite3.OperationalError("disk I/O error")

    def logged():
        found = [r.args[0] for r in caplog.records
                 if "private settings not read" in r.getMessage()]
        caplog.clear()
        return found

    for _ in range(2):  # and again when it fails again
        with monkeypatch.context() as patch:
            patch.setattr(rig.store, "settings_time", broken)
            rig.api.status()
            first = logged()
            assert first and len(set(first)) == len(first)
            for _ in range(5):
                rig.api.status()
            assert logged() == []
        rig.api.status()


def broken_parts(rig):
    """By what is broken: the owner and the name of what each part of the status asks."""
    return {
        "alerts": (rig.svc.alerts, "active"), "backup": (rig.api, "_backup_status"),
        "bluetooth": (rig.api, "_bluetooth_status"), "delivery": (rig.svc.delivery, "waiting"),
        "dead_man": (rig.svc, "dead_man"), "database": (Service, "in_memory"),
        "clock_trusted": (Service, "clock_trusted"), "clock": (Service, "clock_untrusted_s"),
        "internal_error": (rig.svc, "failing"), "alerts_dropped": (rig.svc, "last_drop"),
        "summaries_failing": (rig.svc.summaries_failing, "values"),
        "database_replacing": (Service, "database_away_s"),
        "options_unread": (Service, "options_unread_s"),
        "database_repaired": (rig.api, "_backup_status")}


@pytest.mark.parametrize("name", [
    "alerts", "backup", "bluetooth", "delivery", "dead_man", "database", "clock_trusted",
    "clock", "internal_error", "alerts_dropped", "summaries_failing", "database_replacing",
    "options_unread", "database_repaired"])
async def test_a_broken_part_is_logged_once(rig, monkeypatch, caplog, name):
    def broken(*args):
        raise RuntimeError("boom")

    def logged():
        found = [r.getMessage() for r in caplog.records
                 if r.name == "bluepowmon.service_status"]
        caplog.clear()
        return found

    class Failing(dict):
        """With a method that can be replaced."""

    rig.svc.summaries_failing = Failing(gone={"since": WALL0, "error": "x"})
    if name == "database_repaired":  # it can be read, but makes no sense
        def broken(*args):  # noqa: F811
            return {"restored": {"at": "?", "backup": None, "saved_options": False}}
    owner, what = broken_parts(rig)[name]
    for _ in range(2):  # and again when it breaks again
        with monkeypatch.context() as patch:
            patch.setattr(owner, what, property(broken) if owner is Service else broken)
            assert "status_incomplete" in faults(rig)
            first = logged()
            assert first and len(set(first)) == len(first)  # one line for each part
            for _ in range(9):
                assert "status_incomplete" in faults(rig)
            assert logged() == []
        assert "status_incomplete" not in faults(rig)


async def test_a_status_looks_for_identities_once(rig, monkeypatch):
    fail_stage(rig, RuntimeError("boom"))
    asked, settings_time = [], rig.store.settings_time
    monkeypatch.setattr(rig.store, "settings_time",
                        lambda name: asked.append(name) or settings_time(name))
    assert "boom" in fault(rig, "internal_error")["message"]
    assert asked == ["house", "second", "dcdc"]


async def test_a_status_learns_a_new_identity_before_it_quotes_an_error(rig):
    """Also one that was stored since the last status."""
    rig.house.raw_settings[146] = b"OTHER-4711"
    rig.clock.advance(monitor.SETTINGS_REFRESH_S)
    await rig.poll()
    fail_stage(rig, DriverError("OTHER-4711 away"))
    status = rig.api.status()
    assert "OTHER-4711" not in json.dumps(status)
    assert "[removed] away" in fault(rig, "internal_error")["message"]


async def test_the_service_block_agrees_with_the_rest_of_the_status(rig):
    rig.svc.backup = {"last_good": WALL0, "last_failed": None, "error": None, "restored": {
        "at": WALL0 + 60, "backup": WALL0, "kept": "x", "options": True}}
    rig.svc._restarter = SimpleNamespace(status=lambda: {
        "silent_s": 1000.123, "last": {"at": WALL0, "step": "power"}})
    status = rig.api.status()
    service = status["service"]
    assert service["database"] == {
        "in_memory": False, "repaired": status["backup"]["restored"]["at"],
        "last_backup": {"time": status["backup"]["last_good"], "good": True, "detail": None}}
    assert service["bluetooth"] == {"silent_s": 1000.1, "last_step": "power"}
    rig.svc.backup |= {"last_failed": WALL0 + 90, "error": f"no space for {NTFY}"}
    rig.svc._restarter = SimpleNamespace(status=lambda: {"silent_s": float("inf"), "last": None})
    service = service_of(rig)
    assert service["database"]["last_backup"] == {
        "time": "2027-01-15T08:01:30Z", "good": False, "detail": "no space for [removed]"}
    assert service["bluetooth"] == {"silent_s": None, "last_step": None}


async def test_status_of_a_device_that_does_not_answer(rig):
    house = rig.api.status()["devices"]["house"]
    assert house["failures"] == 0 and house["poll_interval_s"] == 60
    assert house["limits_fresh"] is True
    assert "limits_fresh" not in rig.api.status()["devices"]["dcdc"]

    def leak(what):
        raise DriverError(LEAK)

    assert (house["last_error"], house["miss"]) == (None, None)
    rig.dcdc._script._items = [DriverError(LEAK)]
    rig.house.hook = leak
    for _ in range(6):
        await rig.poll()
    status = rig.api.status()
    for name in ("house", "dcdc"):
        assert "[removed]" in status["devices"][name]["last_error"]
        assert status["devices"][name]["miss"] == "a device is found but gives no reading"
    assert status["devices"]["dcdc"]["failures"] == 6
    assert status["devices"]["dcdc"]["poll_interval_s"] == 240
    assert_clean(status)
    rig.svc.devices["house"].forget_cold_limits()
    assert rig.api.status()["devices"]["house"]["limits_fresh"] is False


async def test_why_a_device_gives_no_reading(rig, caplog):
    def refused(what):
        raise DriverError("implausible reading: cell 1 at 1.400 V")

    rig.house.hook = refused
    await rig.poll()
    caplog.clear()
    house = rig.api.status()["devices"]["house"]
    assert house["last_error"] == "implausible reading: cell 1 at 1.400 V"
    assert caplog.records == []  # the status is asked for all the time
    rig.house.hook = lambda what: (_ for _ in ()).throw(DriverError("x" * 5000 + LEAK))
    await rig.poll()
    status = rig.api.status()
    assert len(status["devices"]["house"]["last_error"]) == control_api.MAX_ERROR_TEXT
    # half a secret must not be left where it is cut
    for before in range(280, 301):
        text = "." * before + f" {SERIAL} {ADDRESS}1"
        rig.house.hook = lambda what, text=text: (_ for _ in ()).throw(DriverError(text))
        await rig.poll()
        found = rig.api.status()["devices"]["house"]["last_error"]
        assert "SER" not in found and "AA" not in found
    rig.house.hook = None
    await rig.poll()
    house = rig.api.status()["devices"]["house"]
    assert (house["last_error"], house["miss"]) == (None, None)


async def test_the_last_error_is_hidden_until_the_identity_is_known(rig):
    rig.store._db.execute("DELETE FROM device_settings")
    rig.build()

    def leak(what):
        raise DriverError(f"{SERIAL} away")

    rig.house.hook = leak
    await rig.svc.devices["house"].poll()
    house = rig.api.status()["devices"]["house"]
    assert UNKNOWN in house["last_error"] and "found" in house["miss"]
    assert_clean(house)
    rig.house.hook = None
    await rig.api.device_settings("house", True)
    assert rig.api.status()["devices"]["house"]["last_error"] == "[removed] away"


async def test_the_placeholder_of_a_disabled_device_is_no_secret(rig):
    *devices, spare = rig.cfg.devices
    for address, found in (("none", "none, 14 V"), ("x-77-away", "none, 14 V")):
        spare = replace(spare, config=replace(spare.config, address=address))
        rig.cfg = replace(rig.cfg, devices=(*devices, spare))
        rig.build()
        assert rig.api._clean("none, 14 V") == found
    assert rig.api._clean("x-77-away") == "[removed]"


async def test_limits_that_could_not_be_read_for_a_day_are_not_fresh(rig):
    m = rig.svc.devices["house"]
    rig.clock.advance(monitor.LIMITS_REFRESH_S + monitor.LIMITS_RETRY_S)
    assert m.limits_fresh
    rig.clock.advance(1)
    assert not m.limits_fresh


async def test_a_note_of_the_service(rig):
    rig.api.note("wifi_changed", f"Wi-Fi: network {SERVER_TOKEN} removed")
    [event] = rig.api.events(1, 10, "")
    assert (event["key"], event["tier"], event["kind"], event["device"]) == (
        "wifi_changed", "info", "note", "")
    assert event["message"].startswith("Wi-Fi: network ") and SERVER_TOKEN not in event["message"]
