import logging
import math
from dataclasses import replace

import pytest
from example_drivers import ExampleBattery
from test_alerts import S, bat, engine, kinds, run

from bluepowmon.alerts import DEFAULT_THRESHOLDS, RULES
from bluepowmon.config import (
    Config,
    ConfigError,
    ControlConfig,
    Device,
    PollConfig,
    ServerConfig,
    load_config,
)
from bluepowmon.drivers import DeviceConfig, registry
from bluepowmon.options import (
    ALERT_PAIRS,
    CHARGING,
    RESERVED_KEYS,
    apply_device,
    apply_service,
    device_settings,
    option_values,
    service_settings,
    valid_overrides,
)

BATTERY = Device("house", "battery", DeviceConfig(address="AA:BB:CC:DD:EE:01"))
OTHER = Device("trailer", "battery", DeviceConfig(address="AA:BB:CC:DD:EE:03"))
CHARGER = Device("solar", "charger", DeviceConfig(address="AA:BB:CC:DD:EE:02"), battery="house")
BASE = Config(devices=(BATTERY, OTHER, CHARGER))

CHARGER_ALERTS = {
    "charger_fault_hold_s", "charger_hot", "charger_hot_clear", "charger_hot_hold_s",
    "charger_silent", "charger_silent_hold_s", "voltage_mismatch", "voltage_mismatch_clear",
    "voltage_mismatch_hold_s",
}
SERVICE_CHANGES = {"poll_interval_s": 30, "urgent_repeat_s": 600}
CONTROL_CHANGES = {
    "mode": "storage", CHARGING: "off", "low_soc": 40, "high_soc": 70,
    "calibration_days": 0, "calibration_max_hours": 12, "shore_power_in_storage": False,
}
ALERT_CHANGES = {name: round(value + 0.001, 3) for name, value in DEFAULT_THRESHOLDS.items()}
for _name in ("no_charge_current", "above_band_clear"):  # up would cross the other half
    ALERT_CHANGES[_name] = DEFAULT_THRESHOLDS[_name] - 0.25
ALERT_CHANGES["above_band_hold_s"] = 86400  # its default is the longest allowed
BATTERY_ALERT_CHANGES = {f"alert.{name}": value for name, value in ALERT_CHANGES.items()
                         if name not in {*CHARGER_ALERTS, "cold_blocked_long_hold_s"}}
CHARGER_ALERT_CHANGES = {f"alert.{name}": ALERT_CHANGES[name] for name in CHARGER_ALERTS}


def battery(overrides, device=BATTERY):
    return apply_device(device, overrides, True)


# --- which options there are ---------------------------------------------------

@pytest.mark.parametrize("settings, changes", [
    (service_settings(), SERVICE_CHANGES),
    (device_settings(BATTERY, True), {**CONTROL_CHANGES, **BATTERY_ALERT_CHANGES}),
    (device_settings(BATTERY, False), BATTERY_ALERT_CHANGES),
    (device_settings(CHARGER, False), CHARGER_ALERT_CHANGES),
    (device_settings(CHARGER, True), CHARGER_ALERT_CHANGES),  # a charger has no control
])
def test_options_of_each_target(settings, changes):
    assert [s.key for s in settings] == list(dict.fromkeys(s.key for s in settings))
    assert {s.key for s in settings} == set(changes)
    assert all(s.title for s in settings)


def test_reserved_keys_are_all_options():
    assert RESERVED_KEYS == {*SERVICE_CHANGES, *CONTROL_CHANGES, *BATTERY_ALERT_CHANGES,
                             *CHARGER_ALERT_CHANGES}


def test_charging_warning_says_when_off_ends():
    [warning] = [s.warning for s in device_settings(BATTERY, True) if s.key == CHARGING]
    assert "low_soc or 20%, whichever is higher" in warning
    assert "Stopping the service" in warning


# --- applying -------------------------------------------------------------------

@pytest.mark.parametrize("key", SERVICE_CHANGES)
def test_each_service_option_round_trips_alone(key):
    before = option_values(BASE)
    assert before[key] != SERVICE_CHANGES[key]
    after = option_values(apply_service(BASE, {key: SERVICE_CHANGES[key]}))
    assert after == {**before, key: SERVICE_CHANGES[key]}


@pytest.mark.parametrize("device, key, value", [
    *((BATTERY, *item) for item in {**CONTROL_CHANGES, **BATTERY_ALERT_CHANGES}.items()),
    *((CHARGER, *item) for item in CHARGER_ALERT_CHANGES.items()),
])
def test_each_device_option_round_trips_alone(device, key, value):
    before = option_values(device, "auto", True)
    assert before[key] != value
    changed, charging = apply_device(device, {key: value}, True)
    assert option_values(changed, charging, True) == {**before, key: value}


def test_no_overrides_change_nothing():
    assert apply_service(BASE, {}) == BASE
    for device in BASE.devices:
        assert apply_device(device, {}, True) == (device, "auto")


def test_text_values_become_the_config_types():
    device, charging = battery({
        "low_soc": "40", "shore_power_in_storage": "off", "charging": "ON",
        "alert.soc_low": "26"})
    assert device.control.low_soc == 40 and type(device.control.low_soc) is int
    assert device.control.shore_power_in_storage is False
    assert device.alerts == {"soc_low": 26.0} and type(device.alerts["soc_low"]) is float
    assert charging == "on"


def test_only_what_was_overridden_changes():
    device, _ = battery({"mode": "storage"})
    assert device == replace(BATTERY, control=replace(BATTERY.control, mode="storage"))
    cfg = apply_service(BASE, {"urgent_repeat_s": 600})
    assert cfg == replace(BASE, notify=replace(BASE.notify, urgent_repeat_s=600))


def test_alert_values_come_from_the_config_first():
    base = replace(BATTERY, alerts={"soc_low": 33.0, "soc_low_clear": 34.0})
    values = option_values(base)
    assert values["alert.soc_low"] == 33.0
    assert values["alert.soc_urgent"] == DEFAULT_THRESHOLDS["soc_urgent"]
    assert battery({"alert.soc_urgent": 10}, base)[0].alerts == {
        "soc_low": 33.0, "soc_low_clear": 34.0, "soc_urgent": 10.0}
    assert base.alerts == {"soc_low": 33.0, "soc_low_clear": 34.0}  # the base is not changed


def test_devices_have_values_of_their_own(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("""
[control]
low_soc = 40
[alerts]
soc_low = 26
[batteries.house]
address = "AA:BB:CC:DD:EE:01"
[batteries.trailer]
address = "AA:BB:CC:DD:EE:02"
[batteries.trailer.control]
high_soc = 80
[batteries.trailer.alerts]
soc_low = 27
""", encoding="utf-8")
    house, trailer = load_config(path).devices
    changed, _ = battery({"low_soc": 70, "alert.soc_urgent": 12}, trailer)
    # what is not overridden comes from the device's own part of the file
    assert (changed.control.low_soc, changed.control.high_soc) == (70, 80)
    assert changed.alerts == {"soc_low": 27.0, "soc_urgent": 12.0}
    assert (trailer.control.low_soc, trailer.alerts) == (40, {"soc_low": 27.0})
    assert (house.control.low_soc, house.control.high_soc) == (40, 60)
    assert house.alerts == {"soc_low": 26.0}
    with pytest.raises(ValueError, match="low_soc"):  # its own band ends at 60
        battery({"low_soc": 70}, house)


SERVICE_BAD = [
    ({"poll_interval_s": 4}, "poll_interval_s"),
    ({"poll_interval_s": 111}, "poll_interval_s"),
    ({"urgent_repeat_s": 59}, "urgent_repeat_s"),
    ({"mode": "storage"}, "mode"),  # belongs to a battery
    ({"alert.soc_low": 20}, "alert.soc_low"),
    ({"allow_writes": True}, "allow_writes"),
]
BATTERY_BAD = [
    ({"low_soc": 60}, "low_soc"),
    ({"high_soc": 50}, "high_soc"),
    ({"low_soc": 101}, "low_soc"),
    ({"low_soc": 50.5}, "low_soc"),
    ({"mode": "parked"}, "mode"),
    ({"charging": "maybe"}, "charging"),
    ({"calibration_days": -1}, "calibration_days"),
    ({"alert.soc_low": math.nan}, "alert.soc_low"),
    ({"alert.soc_low": None}, "alert.soc_low"),
    ({"alert.battery_silent": 0}, "alert.battery_silent"),
    ({"alert.battery_silent_urgent": -5}, "alert.battery_silent_urgent"),
    ({"alert.limits_unread": 0}, "alert.limits_unread"),
    ({"alert.limits_unread_urgent": 0}, "alert.limits_unread_urgent"),
    ({"alert.soc_low_hold_s": -1}, "alert.soc_low_hold_s"),
    ({"alert.bogus": 1}, "alert.bogus"),
    ({"allow_writes": True}, "allow_writes"),
    ({"poll_interval_s": 30}, "poll_interval_s"),  # belongs to the service
    ({"alert.charger_hot": 61}, "alert.charger_hot"),  # belong to a charger
    ({"alert.voltage_mismatch": 1}, "alert.voltage_mismatch"),
]


@pytest.mark.parametrize("overrides, word", SERVICE_BAD)
def test_bad_service_override_refused(overrides, word):
    with pytest.raises(ValueError, match=word.replace(".", r"\.")):
        apply_service(BASE, overrides)


@pytest.mark.parametrize("overrides, word", BATTERY_BAD)
def test_bad_battery_override_refused(overrides, word):
    with pytest.raises(ValueError, match=word.replace(".", r"\.")):
        battery(overrides)


@pytest.mark.parametrize("key, value", CONTROL_CHANGES.items())
@pytest.mark.parametrize("device, controllable", [(BATTERY, False), (CHARGER, False),
                                                  (CHARGER, True)])
def test_control_option_refused_without_charge_control(device, controllable, key, value):
    with pytest.raises(ValueError, match=f"unknown option: {key}"):
        apply_device(device, {key: value}, controllable)


def test_battery_alert_refused_for_a_charger():
    with pytest.raises(ValueError, match=r"unknown option: alert\.soc_low"):
        apply_device(CHARGER, {"alert.soc_low": 20}, False)


def test_band_goes_through_the_shared_config_check():
    with pytest.raises(ConfigError, match=r"batteries\.house\.control\.low_soc"):
        battery({"low_soc": 60})


def test_service_goes_through_the_shared_config_check():
    with pytest.raises(ConfigError, match=r"server\.port"):
        apply_service(replace(BASE, server=ServerConfig(port=0)), {"poll_interval_s": 30})


@pytest.mark.parametrize("interval, verify", [(5, 5), (10, 10), (15, 15), (110, 15)])
def test_verify_interval_never_exceeds_the_poll_interval(interval, verify):
    cfg = apply_service(BASE, {"poll_interval_s": interval})
    assert cfg.poll == PollConfig(interval_s=interval, verify_interval_s=verify)


# --- alert pairs ------------------------------------------------------------------

@pytest.mark.parametrize("device, overrides, message", [
    (BATTERY, {"alert.soc_low": 35},
     "alert.soc_low 35 % must not be above alert.soc_low_clear 28 %; "
     "change alert.soc_low_clear first"),
    (BATTERY, {"alert.soc_low_clear": 20},
     "alert.soc_low 25 % must not be above alert.soc_low_clear 20 %; change alert.soc_low first"),
    (BATTERY, {"alert.temp_high": 40},
     "alert.temp_high 40 C must not be below alert.temp_high_clear 43 C; "
     "change alert.temp_high_clear first"),
    (BATTERY, {"alert.soc_low": 35, "alert.soc_low_clear": 30},
     "alert.soc_low 35 % must not be above alert.soc_low_clear 30 %; change the other one first"),
    (BATTERY, {"alert.cell_high_sustained": 3.55},
     "alert.cell_high_sustained 3.55 V must not be below alert.cell_high_clear 3.6 V; "
     "change alert.cell_high_clear first"),
    (BATTERY, {"alert.cell_high_clear": 3.68},  # still below cell_high
     "alert.cell_high_sustained 3.65 V must not be below alert.cell_high_clear 3.68 V; "
     "change alert.cell_high_sustained first"),
    (CHARGER, {"alert.charger_hot": 50},
     "alert.charger_hot 50 C must not be below alert.charger_hot_clear 55 C; "
     "change alert.charger_hot_clear first"),
])
def test_override_that_inverts_an_alert_pair_is_refused(device, overrides, message):
    with pytest.raises(ValueError) as err:
        apply_device(device, overrides, False)
    assert str(err.value) == message


def test_alert_pair_moves_when_the_clear_value_goes_first():
    first = {"alert.soc_low_clear": 40}
    battery(first)
    both = {**first, "alert.soc_low": 35}
    assert battery(both)[0].alerts == {"soc_low": 35.0, "soc_low_clear": 40.0}


def test_equal_alert_pair_is_allowed():
    battery({"alert.soc_low": 28})
    battery({"alert.cell_high_sustained": 3.6})
    battery({"alert.above_band": 60, "alert.above_band_clear": 60})
    battery({"alert.no_charge_current": 1, "alert.no_charge_current_clear": 1})


def test_every_alert_pair_has_a_stated_direction():
    named = {(name, f"{name}_clear") for name in DEFAULT_THRESHOLDS
             if f"{name}_clear" in DEFAULT_THRESHOLDS}
    assert set(ALERT_PAIRS) == {*named, ("cell_high_sustained", "cell_high_clear")}
    for (name, clear), above in ALERT_PAIRS.items():
        gap = DEFAULT_THRESHOLDS[name] - DEFAULT_THRESHOLDS[clear]
        assert gap == 0 or (gap > 0) is above, name


@pytest.mark.parametrize("key, crossed, good, reading", [
    ("no_charge_current", 1.0, 0.4, bat(current=0.7)),
    ("above_band", 60, 70, bat(soc=62)),
])
def test_pair_with_equal_defaults_may_not_be_crossed(key, crossed, good, reading):
    battery({f"alert.{key}": good})
    # why: the engine raises, then clears at the next poll although nothing changed
    hold = DEFAULT_THRESHOLDS[f"{key}_hold_s"]
    times = [0, hold, hold + 60]
    events = run(engine(**{key: crossed}), times, mode=S, battery=reading)
    assert kinds(events, key) == ["raised", "cleared"]
    with pytest.raises(ValueError, match=f"alert.{key}_clear first"):
        battery({f"alert.{key}": crossed})
    both = {f"alert.{key}": crossed, f"alert.{key}_clear": crossed}
    device, _ = battery(both)
    events = run(engine(**device.alerts), times, mode=S, battery=reading)
    assert kinds(events, key) == ["raised"]


def test_silence_and_hold_limits_do_not_apply_to_the_config_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[battery]\naddress = "AA:BB:CC:DD:EE:01"\n[alerts]\nbattery_silent = 0\n'
                    'soc_low_hold_s = 1000000\n', encoding="utf-8")
    [device] = load_config(path).devices
    assert battery({"alert.temp_high": 46}, device)[0].alerts["battery_silent"] == 0
    battery({"alert.soc_low_hold_s": 0}, device)
    with pytest.raises(ValueError, match="charger_silent"):
        apply_device(CHARGER, {"alert.charger_silent": 0}, False)


def test_pair_inverted_in_the_config_file_is_left_alone_until_touched():
    base = replace(BATTERY, alerts={"soc_low": 35.0})
    assert battery({"alert.temp_high": 46}, base)[0].alerts["soc_low"] == 35.0
    with pytest.raises(ValueError, match="soc_low"):
        battery({"alert.soc_low": 34}, base)


def test_a_pair_is_checked_against_the_devices_own_values():
    own = replace(OTHER, alerts={"soc_low": 35.0, "soc_low_clear": 40.0})
    assert battery({"alert.soc_low": 38}, own)[0].alerts["soc_low"] == 38.0
    with pytest.raises(ValueError, match="soc_low_clear 28"):
        battery({"alert.soc_low": 38})


def test_driver_alert_defaults_are_the_base_of_the_config():
    driver = {"cell_spread": 0.08, "cell_spread_clear": 0.06}
    assert option_values(BATTERY, alert_defaults=driver)["alert.cell_spread"] == 0.08
    own = replace(BATTERY, alerts={"cell_spread": 0.09})
    assert option_values(own, alert_defaults=driver)["alert.cell_spread"] == 0.09
    # fine against the general clear value 0.04, not against the one in force
    override = {"alert.cell_spread": 0.05}
    apply_device(BATTERY, override, True)
    with pytest.raises(ValueError, match="cell_spread_clear 0.06"):
        apply_device(BATTERY, override, True, alert_defaults=driver)
    assert valid_overrides(BATTERY, override, True, alert_defaults=driver) == {}
    # the driver's values do not become the user's
    device, _ = apply_device(BATTERY, {"alert.cell_spread": 0.07}, True, alert_defaults=driver)
    assert device.alerts == {"cell_spread": 0.07}


# --- saved overrides ---------------------------------------------------------

def test_valid_overrides_keeps_the_good_entries(caplog):
    saved = {"calibration_days": 7, "bogus": 1, "low_soc": "x", "mode": ["storage"], 5: 5,
             "alert.soc_low": math.nan, "charging": "off"}
    with caplog.at_level(logging.WARNING):
        assert valid_overrides(BATTERY, saved, True) == {
            "calibration_days": 7, "charging": "off"}
    assert len(caplog.records) == 5
    assert "bogus" in caplog.text and "low_soc" in caplog.text
    assert all(r.getMessage().startswith("house: ") for r in caplog.records)


@pytest.mark.parametrize("saved", [
    {"low_soc": 70, "high_soc": 80}, {"high_soc": 80, "low_soc": 70},
    {"high_soc": 30, "low_soc": 20}, {"low_soc": 20, "high_soc": 30},
    {"alert.soc_low": 35, "alert.soc_low_clear": 40},
    {"alert.soc_low_clear": 12, "alert.soc_low": 10},
    {"alert.cell_high_clear": 3.66, "alert.cell_high_sustained": 3.67},
])
def test_values_valid_only_together_are_kept_whatever_their_order(saved, caplog):
    assert valid_overrides(BATTERY, saved, True) == saved
    assert not caplog.records
    assert valid_overrides(BATTERY, {**saved, "bogus": 1}, True) == saved


def test_pair_crossed_in_the_config_file_is_kept_beside_a_bad_override(caplog):
    base = replace(BATTERY, alerts={"temp_high": 40.0, "temp_high_clear": 43.0})
    pair = {"alert.temp_high": 42, "alert.temp_high_clear": 41}
    assert valid_overrides(base, {**pair, "alert.soc_low": 35}, True) == pair
    assert [r.getMessage() for r in caplog.records] == [
        "house: saved option alert.soc_low ignored: alert.soc_low 35 % must not be above "
        "alert.soc_low_clear 28 %; change alert.soc_low_clear first"]


def test_saved_value_that_no_longer_fits_the_config_file_is_dropped(caplog):
    base = replace(BATTERY, control=ControlConfig(low_soc=70, high_soc=80))
    saved = {"high_soc": 60, "calibration_days": 7}
    assert valid_overrides(base, saved, True) == {"calibration_days": 7}
    assert "high_soc" in caplog.text
    battery(valid_overrides(base, saved, True), base)
    assert valid_overrides(BATTERY, saved, True) == saved  # another battery's file values


def test_saved_overrides_of_the_service_and_a_charger(caplog):
    assert valid_overrides(BASE, {"poll_interval_s": 30, "mode": "storage"}) == {
        "poll_interval_s": 30}
    assert valid_overrides(CHARGER, {"alert.charger_hot": 65, "alert.soc_low": 20}) == {
        "alert.charger_hot": 65}
    assert [r.getMessage() for r in caplog.records] == [
        "service: saved option ignored: unknown option: mode",
        "solar: saved option ignored: unknown option: alert.soc_low"]


def test_saved_control_options_dropped_when_the_battery_can_no_longer_be_switched(caplog):
    saved = {"charging": "off", "low_soc": 40, "alert.soc_low": 20}
    assert valid_overrides(BATTERY, saved, False) == {"alert.soc_low": 20}
    assert "charging" in caplog.text and "low_soc" in caplog.text


@pytest.mark.parametrize("saved", [[], "x", 3, ["low_soc"]])
def test_saved_non_dict_is_ignored_with_a_warning(saved, caplog):
    assert valid_overrides(BASE, saved) == {}
    assert len(caplog.records) == 1


def test_nothing_saved_is_no_warning(caplog):
    assert valid_overrides(BASE, None) == valid_overrides(BASE, {}) == {}
    assert not caplog.records


def test_thresholds_in_degrees_say_so():
    units = {s.key.removeprefix("alert."): s.unit
             for device in (BATTERY, CHARGER) for s in device_settings(device, False)}
    temperatures = {name for name, unit in units.items() if unit == "C"}
    assert temperatures == {
        "protection_cold_warm_c", "cell_temp_high", "cell_temp_high_clear", "mos_temp_high",
        "mos_temp_high_clear", "cell_temp_low", "cell_temp_low_clear", "temp_high",
        "temp_high_clear", "mos_warm_charge_off", "mos_warm_charge_off_clear", "charger_hot",
        "charger_hot_clear"}
    # no temperatures: a client must not convert them as such
    assert units["temp_rising"] == units["temp_rising_clear"] == "C/min"
    assert units["balancing_temp_gap"] == units["balancing_temp_gap_clear"] == "C difference"
    in_degrees = {name for name in units if not name.endswith("_s") and (
        "temp" in name or "warm" in name or "hot" in name)}
    assert all(units[name].startswith("C") for name in in_degrees)


# by unit, and whether the highest is below 3: V is for cells and for differences
LIMITS = {
    ("%", False): (0, 100), ("V", False): (2, 4.5), ("V", True): (0, 2), ("A", False): (0, 100),
    ("C", False): (-40, 120), ("C/min", False): (0, 20), ("C difference", False): (0, 50),
    ("", True): (0, 1)}


@pytest.mark.parametrize("setting", [
    s for device in (BATTERY, CHARGER) for s in device_settings(device, False)],
    ids=lambda s: s.key)
def test_alert_thresholds_are_bounded(setting):
    name = setting.key.removeprefix("alert.")
    is_time = name.endswith("_s") or name in (
        "battery_silent", "battery_silent_urgent", "charger_silent",
        "limits_unread", "limits_unread_urgent")
    assert (setting.unit == "s") == is_time
    if is_time:
        assert setting.hi == 7 * 86400
    else:
        assert (setting.lo, setting.hi) == LIMITS[setting.unit, setting.hi < 3]
    assert setting.unit or name.startswith("capacity_drop")
    for value in (1e300, -1e300, setting.hi + 1, setting.lo - 1):
        with pytest.raises(ValueError):
            setting.parse(value)
    assert setting.parse(DEFAULT_THRESHOLDS[name]) == DEFAULT_THRESHOLDS[name]


def test_the_defaults_of_the_drivers_are_within_the_bounds():
    settings = {s.key.removeprefix("alert."): s
                for device in (BATTERY, CHARGER) for s in device_settings(device, False)}
    drivers = [registry.load_driver(kind, name)
               for kind, names in registry.BUILT_IN.items() for name in names]
    for driver in (*drivers, ExampleBattery):
        for name, value in driver.alert_defaults.items():
            assert settings[name].parse(value) == value, (driver, name)


def test_every_threshold_belongs_to_the_alert_that_uses_it():
    settings = {s.key.removeprefix("alert."): s
                for device in (BATTERY, CHARGER) for s in device_settings(device, False)}
    # the one that is accepted but no longer used is not offered
    assert settings.keys() == DEFAULT_THRESHOLDS.keys() - {"cold_blocked_long_hold_s"}
    for s in settings.values():
        assert s.label and s.group
        assert s.title.lower() == f"{s.group}: {s.label}".lower()
    # nothing missing: a hold time is in the group of the rule that has it as a trigger
    for rule in RULES:
        title = rule.title.partition(" (")[0]
        for trigger in rule.triggers:
            assert settings[trigger.hold].group.startswith(title)
    assert {name: settings[name].group for name in (
        "protection_full_soc", "cell_high_sustained_hold_s", "battery_silent_urgent",
        "battery_silent_hold_s", "balancing_spread", "cold_blocked_long_soc",
        "no_charge_current")} == {
        "protection_full_soc": "Battery protection (urgent)",
        "cell_high_sustained_hold_s": "High cell voltage (urgent)",
        "battery_silent_urgent": "Battery silent (urgent)",
        "battery_silent_hold_s": "Battery silent (warning)",
        "balancing_spread": "Cell balancing, likely (info)",
        "cold_blocked_long_soc": "Charging blocked by cold and the charge is low (warning)",
        "no_charge_current": "No charge current (warning with shore power, else info)"}


@pytest.mark.parametrize("device", [BATTERY, CHARGER], ids=lambda d: d.kind)
def test_titles_and_labels_tell_the_options_apart(device):
    settings = device_settings(device, True)
    assert len({s.title for s in settings}) == len(settings)
    alerts = [(s.group, s.label) for s in settings if s.group]
    assert len(set(alerts)) == len(alerts)


@pytest.mark.parametrize("name,title", [
    ("soc_urgent", "Very low state of charge (urgent): raise below"),
    ("soc_urgent_clear", "Very low state of charge (urgent): clear at or above"),
    ("soc_urgent_hold_s", "Very low state of charge (urgent): must last"),
    ("temp_high", "High temperature (warning): raise above"),
    ("temp_high_clear", "High temperature (warning): clear at or below"),
    ("cell_spread_clear", "Cell imbalance (warning): clear below"),
    ("battery_silent", "Battery silent (warning): raise after no data for"),
])
def test_title_of_an_alert_threshold(name, title):
    settings = {s.key: s for s in device_settings(BATTERY, False)}
    assert settings[f"alert.{name}"].title == title


def test_the_config_file_may_go_beyond_the_bounds_of_an_override():
    device = replace(BATTERY, alerts={"battery_silent": 1e7, "temp_high": 2000.0})
    values = option_values(apply_device(device, {}, True)[0])
    assert values["alert.battery_silent"] == 1e7 and values["alert.temp_high"] == 2000.0


def test_urgent_repeats_cannot_be_put_off_for_ever():
    setting = next(s for s in service_settings() if s.key == "urgent_repeat_s")
    assert setting.parse(86400) == 86400
    with pytest.raises(ValueError):
        setting.parse(86401)


def test_a_threshold_that_is_no_longer_used_is_not_offered(caplog):
    """It may still be in a config file or among the saved options."""
    name = "cold_blocked_long_hold_s"
    device = Device("b", "battery", DeviceConfig("AA:BB:CC:DD:EE:01"), alerts={name: 5.0})
    assert "alert." + name not in {s.key for s in device_settings(device, True)}
    assert "alert." + name not in option_values(device, controllable=True)
    saved = {"alert." + name: 5.0, "low_soc": 41}
    assert valid_overrides(device, saved, True) == {"low_soc": 41} and caplog.text == ""
