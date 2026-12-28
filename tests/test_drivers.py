"""The driver contract: the registry, every built-in driver, and the service
running with drivers it has never heard of."""
import math
import struct
from dataclasses import MISSING, dataclass, fields, replace
from importlib.metadata import EntryPoint
from pathlib import Path
from types import SimpleNamespace
from typing import get_type_hints

import example_drivers
import pytest
from example_drivers import ExampleBattery, ExampleCharger
from test_service import Rig, bat, chg, clock, config, store  # noqa: F401

from bluepowmon import cli
from bluepowmon.alerts import DEFAULT_THRESHOLDS, OPTIONAL_RULES
from bluepowmon.config import ConfigError, load_config
from bluepowmon.drivers import (
    BatteryDriver,
    DeviceConfig,
    DriverError,
    WriteRejected,
    registry,
)
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.drivers.registry import BUILT_IN, DriverLoadError, available, load_driver
from bluepowmon.drivers.renogy import RenogyCharger
from bluepowmon.drivers.wattcycle import WattcycleBattery
from bluepowmon.readings import ColdLimits
from bluepowmon.settings import Setting

SRC = Path(__file__).resolve().parents[1] / "src" / "bluepowmon"
ALL_DRIVERS = [(kind, name) for kind, names in BUILT_IN.items() for name in names]


@pytest.fixture
def plugins(monkeypatch):
    """Pretend a package with entry points is installed; returns the list to fill."""
    points = [
        EntryPoint("example", "example_drivers:ExampleBattery", "bluepowmon.battery_drivers"),
        EntryPoint("example", "example_drivers:ExampleCharger", "bluepowmon.charger_drivers"),
    ]

    def entry_points(group, name=None):
        return [p for p in points if p.group == group and name in (None, p.name)]

    monkeypatch.setattr(registry, "entry_points", entry_points)
    return points


# --- every built-in driver ------------------------------------------------------

@pytest.mark.parametrize("kind, name", ALL_DRIVERS)
def test_built_in_driver_meets_the_contract(kind, name):
    cls = load_driver(kind, name)
    assert issubclass(cls.config_type, DeviceConfig)
    hints = get_type_hints(cls.config_type)
    for f in fields(cls.config_type):
        assert hints[f.name] in (str, int, float, bool), f.name
    assert set(cls.alert_defaults) <= set(DEFAULT_THRESHOLDS)
    assert cls.alert_rules <= OPTIONAL_RULES
    required = {f.name: hints[f.name]() for f in fields(cls.config_type) if f.default is MISSING}

    async def find(address):
        raise DriverError("not here")

    driver = cls.from_config(cls.config_type(**{**required, "address": "x"}), find)
    assert driver.describe_settings({}) == []
    assert driver.describe_settings({0xFFF1: b"\x00\x01"})  # unknown is shown, not dropped
    for address in driver.watched_settings:
        assert driver.comparable_setting(address, b"\x01") == b"\x01"  # short data neither


@pytest.mark.parametrize("kind, name", ALL_DRIVERS)
async def test_built_in_driver_uses_the_shared_scan_and_raises_driver_error(kind, name):
    asked = []

    async def find(address):
        asked.append(address)
        raise OSError("adapter gone")

    cls = load_driver(kind, name)
    driver = cls.from_config(cls.config_type(address="AA:BB:CC:DD:EE:0F"), find)
    assert asked == []  # building must not connect
    calls = [driver.read, driver.read_settings]
    if kind == "battery" and cls.controls_charge:
        calls += [driver.read_cold_limits, lambda: driver.set_charge_mos(True)]
    for call in calls:
        with pytest.raises(DriverError):
            await call()
    assert asked == ["AA:BB:CC:DD:EE:0F"] * len(calls)
    await driver.close()


def test_only_the_drivers_package_names_a_make():
    makes = [name for names in BUILT_IN.values() for name in names]
    for path in SRC.glob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "import" in line:
                assert not any(make in line for make in makes), f"{path.name}: {line}"


# --- registry ---------------------------------------------------------------------

def test_plugin_is_found_and_listed(plugins):
    assert load_driver("battery", "example") is ExampleBattery
    assert load_driver("charger", "example") is ExampleCharger
    assert available("battery") == ["example", "wattcycle"]


def test_plugin_cannot_replace_a_built_in(plugins):
    plugins.append(EntryPoint("wattcycle", "example_drivers:ExampleBattery",
                              "bluepowmon.battery_drivers"))
    assert load_driver("battery", "wattcycle") is not ExampleBattery


class NoRead(BatteryDriver):
    @classmethod
    def from_config(cls, cfg, find):
        return cls()


class NoLimits(ExampleBattery):
    controls_charge = True

    async def set_charge_mos(self, on):
        pass


@dataclass(frozen=True, kw_only=True)
class OddConfig(DeviceConfig):
    pin: str | None = None


class OptionalKey(ExampleBattery):
    config_type = OddConfig


@dataclass(frozen=True, kw_only=True)
class LooseConfig(DeviceConfig):
    capacity_ah: float = 100  # an int default for a float key

    def validate(self):
        if self.capacity_ah > 1000:
            raise KeyError("driver bug")


class Loose(ExampleBattery):
    config_type = LooseConfig

    @classmethod
    def from_config(cls, cfg, find):
        raise ValueError("no such adapter")


_SETTING = Setting(key="float_voltage", title="Float voltage", kind="number")


class NoWrite(ExampleBattery):
    settings = (_SETTING,)

    def setting_values(self, raw, reading=None):
        return {}


class NoValues(ExampleBattery):
    settings = (_SETTING,)

    async def write_setting(self, key, value):
        pass


class Writable(NoWrite):
    async def write_setting(self, key, value):
        pass


class TwiceTheKey(Writable):
    settings = (_SETTING, _SETTING)


@pytest.mark.parametrize("target, message", [
    ("example_drivers:Missing", "cannot be loaded"),
    ("no_such_module_here:X", "cannot be loaded"),
    ("example_drivers:ExampleCharger", "is not a BatteryDriver"),
    ("example_drivers:struct", "is not a BatteryDriver"),
    ("test_drivers:NoRead", "does not provide read"),
    ("test_drivers:NoLimits", "does not provide read_cold_limits"),
    ("test_drivers:OptionalKey", "config key pin must be"),
    ("test_drivers:NoWrite", "does not provide write_setting"),
    ("test_drivers:NoValues", "does not provide setting_values"),
    ("test_drivers:TwiceTheKey", "setting key float_voltage is declared twice"),
])
def test_bad_plugin_is_refused(plugins, target, message):
    plugins[:] = [EntryPoint("bad", target, "bluepowmon.battery_drivers")]
    with pytest.raises(DriverLoadError, match=message):
        load_driver("battery", "bad")


@pytest.mark.parametrize("key", [
    "mode", "charging", "low_soc", "poll_interval_s", "alert.soc_low", "alert.x"])
def test_setting_named_like_an_option_is_refused(plugins, monkeypatch, key):
    monkeypatch.setattr(Writable, "settings", (Setting(key=key, title="T", kind="switch"),))
    plugins[:] = [EntryPoint("bad", "test_drivers:Writable", "bluepowmon.battery_drivers")]
    with pytest.raises(DriverLoadError, match=f"setting key {key} is reserved"):
        load_driver("battery", "bad")


def test_driver_with_settings_it_can_write_is_accepted(plugins):
    plugins[:] = [EntryPoint("ok", "test_drivers:Writable", "bluepowmon.battery_drivers")]
    assert load_driver("battery", "ok") is Writable


async def test_a_driver_has_no_settings_unless_it_says_so():
    driver = ExampleCharger(None, None)
    assert driver.settings == () and driver.private_settings == frozenset()
    assert driver.setting_values({1: b"\x00"}) == {}
    assert driver.not_applicable("x", {}) == ""
    assert driver.check_setting("x", 1, {}) is None
    with pytest.raises(DriverError, match="cannot write settings"):
        await driver.write_setting("x", 1)


@pytest.mark.parametrize("fake, real", [(FakeBattery, WattcycleBattery),
                                        (FakeCharger, RenogyCharger)])
async def test_fake_drivers_record_setting_writes(fake, real):
    for member in ("settings", "setting_values", "check_setting", "not_applicable"):
        assert getattr(fake, member) is getattr(real, member)
    assert fake([bat()]).settings is real.settings  # not shadowed by the raw bytes
    written = []
    driver = fake([bat()], on_setting_write=lambda *args: written.append(args))
    await driver.write_setting("k", 2)
    assert driver.setting_writes == [("k", 2)] and written == [(driver, "k", 2)]
    driver = fake([bat()], setting_write_error=WriteRejected("no"),
                  on_setting_write=lambda *args: written.append(args))
    with pytest.raises(WriteRejected):
        await driver.write_setting("k", 3)
    assert driver.setting_writes == [("k", 3)] and len(written) == 1


def test_two_packages_with_one_name_are_refused(plugins):
    plugins.append(plugins[0])
    with pytest.raises(DriverLoadError, match="more than one"):
        load_driver("battery", "example")


# --- config -----------------------------------------------------------------------

PLUGIN_CONFIG = """
[battery]
driver = "example"
address = "AA:BB:CC:DD:EE:01"
capacity_ah = 100

[charger]
driver = "example"
address = "AA:BB:CC:DD:EE:02"
"""


def write(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_driver_keys_are_read_and_typed(tmp_path, plugins):
    cfg = load_config(write(tmp_path, PLUGIN_CONFIG))
    assert cfg.devices[0].config == example_drivers.ExampleBatteryConfig(
        "AA:BB:CC:DD:EE:01", driver="example", capacity_ah=100.0)
    assert isinstance(cfg.devices[0].config.capacity_ah, float)


def test_a_third_party_driver_checks_its_own_address(tmp_path, plugins):
    text = PLUGIN_CONFIG.replace("AA:BB:CC:DD:EE:01", "/dev/made-up")
    assert load_config(write(tmp_path, text)).devices[0].config.address == "/dev/made-up"


def test_no_driver_named_means_the_first_devices(tmp_path):
    cfg = load_config(write(tmp_path, '[battery]\naddress = "AA:BB:CC:DD:EE:01"\n'
                                      '[charger]\naddress = "AA:BB:CC:DD:EE:02"\n'))
    assert tuple(d.config.driver for d in cfg.devices) == ("wattcycle", "renogy")


@pytest.mark.parametrize("old, new, message", [
    ('driver = "example"\naddress = "AA:BB:CC:DD:EE:01"', 'driver = "nope"\naddress = "x"',
     r"battery\.driver: unknown battery driver 'nope'; available: example, wattcycle"),
    ('driver = "example"\naddress = "AA:BB:CC:DD:EE:01"', 'driver = 3\naddress = "x"',
     r"battery\.driver: expected str"),
    ("capacity_ah = 100", "", r"missing required key battery\.capacity_ah"),
    ("capacity_ah = 100", "capacity_ah = 0", r"battery\.capacity_ah: must be above 0"),
    ("capacity_ah = 100", "capacity_ah = nan", r"battery\.capacity_ah: must be a finite"),
    ("capacity_ah = 100", "capacity_ah = 100\npin = 1234", r"battery\.pin: expected str"),
    # a key of another driver is unknown here
    ('address = "AA:BB:CC:DD:EE:02"', 'address = "x"\ndevice_id = 96',
     r"unknown key charger\.device_id"),
])
def test_driver_config_errors(tmp_path, plugins, old, new, message):
    assert old in PLUGIN_CONFIG
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, PLUGIN_CONFIG.replace(old, new)))


def test_writes_refused_for_a_monitor_only_battery(tmp_path, plugins):
    text = PLUGIN_CONFIG + "\n[control]\nallow_writes = true\n"
    with pytest.raises(ConfigError, match="example battery driver cannot switch charging"):
        load_config(write(tmp_path, text))


# --- the service with drivers it does not know --------------------------------------

def example_rig(tmp_path, clock, store):  # noqa: F811
    cfg = load_config(write(tmp_path, PLUGIN_CONFIG + '\n[control]\nmode = "storage"\n'))
    replies = {b"status": struct.pack(">BHh?", 80, 13200, -250, True),
               b"live": struct.pack(">HH", 13200, 480), b"float voltage": b"\x35\xe8"}

    async def find(address):
        return SimpleNamespace(replies=replies)

    battery = load_driver("battery", "example").from_config(cfg.devices[0].config, find)
    charger = load_driver("charger", "example").from_config(cfg.devices[1].config, find)
    return Rig(clock, store, cfg, battery, charger=charger), replies


async def test_service_runs_with_plugin_drivers(tmp_path, plugins, clock, store):  # noqa: F811
    rig, replies = example_rig(tmp_path, clock, store)
    await rig.polls(3)
    assert store.latest_battery("battery").remaining_ah == 80.0
    assert store.latest_battery("battery").current == -2.5
    assert store.latest_charger("charger").details == {"yield_today_wh": 480}
    assert store.latest_settings("charger") == {1: "35e8"}
    assert store.latest_settings("battery") == {}
    assert rig.bat.controller is None  # nothing to switch, so nothing decides
    assert rig.raised() == []
    replies[b"float voltage"] = b"\x36\xb0"
    clock.advance(86400)
    await rig.svc.poll_once()
    assert [e.message for e in rig.rec.events if e.key == "settings_changed"] == [
        "charger setting 0x0001 changed"]
    await rig.svc.shutdown()


def test_snapshot_prints_plugin_settings(tmp_path, plugins, clock, store,  # noqa: F811
                                         monkeypatch, capsys):
    rig, _ = example_rig(tmp_path, clock, store)
    drivers = {name: m.driver for name, m in rig.svc.devices.items()}
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: drivers)
    path = write(tmp_path, PLUGIN_CONFIG)
    assert cli.main(["snapshot", "--config", str(path), "--full"]) == 0
    out = capsys.readouterr().out
    assert "float voltage = 13.80 V" in out and "'yield_today_wh': 480" in out


def test_build_drivers_uses_the_named_drivers(tmp_path, plugins):
    drivers = cli.build_drivers(load_config(write(tmp_path, PLUGIN_CONFIG)))
    assert {n: type(d) for n, d in drivers.items()} == {
        "battery": ExampleBattery, "charger": ExampleCharger}


# --- what a driver may and may not influence ------------------------------------------

@pytest.mark.parametrize("bad", [
    ColdLimits(math.nan, math.nan), ColdLimits(-273.0, -273.0), ColdLimits(0.0, -5.0),
    ColdLimits(0.0, math.nan),
])
async def test_implausible_cold_limits_from_any_driver_block_control(
        clock, store, bad):  # noqa: F811
    b = FakeBattery([bat(30, on=False, temp=-10.0)], limits=bad)
    rig = Rig(clock, store, config(), b)
    await rig.polls(3)
    assert rig.bat.controller is None and b.writes == []


async def test_implausible_limits_on_re_read_keep_the_old_ones(clock, store):  # noqa: F811
    b = FakeBattery([bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(1)
    b._limits = ColdLimits(math.nan, math.nan)
    clock.advance(86400)
    await rig.svc.poll_once()
    assert b.limit_reads == 2
    assert rig.bat.controller._limits == ColdLimits(0.0, 2.0)


class TouchyBattery(FakeBattery):
    alert_defaults = {"soc_low": 70, "soc_low_clear": 75}


async def test_driver_alert_defaults_apply_and_the_user_wins(clock, store):  # noqa: F811
    rig = Rig(clock, store, config(), TouchyBattery([bat(60)]))
    await rig.polls(3)
    assert len(rig.raised("soc_low")) == 1
    cfg = config()
    battery = replace(cfg.devices[0], alerts={"soc_low": 25.0})
    cfg = replace(cfg, devices=(battery, *cfg.devices[1:]))
    store.set_state("alerts", "{}")
    rig = Rig(clock, store, cfg, TouchyBattery([bat(60)]))
    await rig.polls(3)
    assert rig.raised("soc_low") == []


class PlainBattery(FakeBattery):
    alert_rules = frozenset()


@pytest.mark.parametrize("cls, count", [(FakeBattery, 1), (PlainBattery, 0)])
async def test_balancing_rule_runs_only_for_drivers_that_ask(clock, store, cls, count):  # noqa: F811
    warm = replace(bat(55), cell_voltages=(3.45, 3.40, 3.45, 3.45), pcb_temp_c=32.0)
    rig = Rig(clock, store, config(), cls([warm]))
    await rig.polls(4)
    assert len(rig.raised("balancing")) == count


def test_unknown_names_in_a_driver_stop_the_start(clock, store):  # noqa: F811
    class Typo(FakeBattery):
        alert_rules = frozenset({"balancng"})

    class Typo2(FakeCharger):
        alert_defaults = {"charger_hott": 1.0}

    with pytest.raises(ValueError, match="balancng"):
        Rig(clock, store, config(), Typo([bat()]))
    with pytest.raises(ValueError, match="charger_hott"):
        Rig(clock, store, config(charger=True), FakeBattery([bat()]), charger=Typo2([chg()]))


async def test_shutdown_closes_both_drivers_after_charge_on(clock, store):  # noqa: F811
    b, c = FakeBattery([bat(55, on=False)]), FakeCharger([chg()])
    order = []
    b.set_charge_mos = lambda on, real=b.set_charge_mos: (order.append("on"), real(on))[1]
    b.close = lambda real=b.close: (order.append("close"), real())[1]
    rig = Rig(clock, store, config(charger=True), b, charger=c)
    await rig.polls(1)
    order.clear()
    b._charge_on = False
    await rig.svc.shutdown()
    assert order == ["on", "close"]
    assert b.closes == 1 and c.closes == 1


def test_charger_driver_cannot_change_battery_alerts(clock, store):  # noqa: F811
    class Reaching(FakeCharger):
        alert_defaults = {"cell_high": 4.3}

    with pytest.raises(ValueError, match="cell_high"):
        Rig(clock, store, config(charger=True), FakeBattery([bat()]), charger=Reaching([chg()]))


def test_key_type_comes_from_the_annotation(tmp_path, plugins):
    plugins[0] = EntryPoint("example", "test_drivers:Loose", "bluepowmon.battery_drivers")
    path = write(tmp_path, PLUGIN_CONFIG.replace("= 100", "= 100.5"))
    assert load_config(path).devices[0].config.capacity_ah == 100.5
    path = write(tmp_path, PLUGIN_CONFIG.replace("= 100", "= 1001"))
    with pytest.raises(ConfigError, match="driver's check failed"):
        load_config(path)


@pytest.mark.parametrize("command", ["run", "snapshot"])
def test_driver_that_cannot_be_built_is_a_config_error(tmp_path, plugins, capsys, command):
    plugins[0] = EntryPoint("example", "test_drivers:Loose", "bluepowmon.battery_drivers")
    db = (tmp_path / "x.db").as_posix()
    path = write(tmp_path, f'db_path = "{db}"\n' + PLUGIN_CONFIG)
    assert cli.main([command, "--config", str(path)]) == cli.EXIT_CONFIG
    assert "no such adapter" in capsys.readouterr().err


class MonitorOnly(FakeBattery):
    controls_charge = False


async def test_monitor_only_battery_reports_discharge_off_and_back(clock, store):  # noqa: F811
    off = replace(bat(55), discharge_mos_on=False)
    b = MonitorOnly([off, off, off, off, bat(55)])
    rig = Rig(clock, store, config(), b)
    await rig.polls(4)
    assert len(rig.raised("unrequested_mos_off")) == 1
    await rig.polls(2)
    assert [e.kind for e in rig.rec.events if e.key == "unrequested_mos_off"] == [
        "raised", "cleared"]
    assert b.writes == [] and b.limit_reads == 0


def test_monitor_only_battery_beside_one_that_can_be_switched(tmp_path, plugins):
    text = PLUGIN_CONFIG + (
        '[batteries.switched]\naddress = "AA:BB:CC:DD:EE:03"\n[control]\nallow_writes = true\n')
    cfg = load_config(write(tmp_path, text))
    assert {d.name: d.control.allow_writes for d in cfg.enabled("battery")} == {
        "battery": False, "switched": True}
    own = PLUGIN_CONFIG + "[battery.control]\nallow_writes = true\n"
    with pytest.raises(ConfigError, match=r"battery\.control\.allow_writes: the example"):
        load_config(write(tmp_path, own))
