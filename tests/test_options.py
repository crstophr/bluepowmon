import logging
import math
from dataclasses import replace

import pytest

from bluepowmon.alerts import DEFAULT_THRESHOLDS
from bluepowmon.config import Config, ConfigError, ControlConfig, Device, PollConfig
from bluepowmon.drivers import DeviceConfig
from bluepowmon.options import (
    CHARGING,
    apply_overrides,
    option_settings,
    option_values,
    valid_overrides,
)

BASE = Config(
    devices=(
        Device("battery", "battery", DeviceConfig(address="AA:BB:CC:DD:EE:01")),
        Device("charger", "charger", DeviceConfig(address="AA:BB:CC:DD:EE:02")),
    ),
)

CHANGES = {
    "mode": "storage", CHARGING: "off", "low_soc": 40, "high_soc": 70,
    "calibration_days": 0, "calibration_max_hours": 12, "shore_power_in_storage": False,
    "poll_interval_s": 30, "urgent_repeat_s": 600,
    **{f"alert.{name}": round(value + 0.001, 3) for name, value in DEFAULT_THRESHOLDS.items()},
}


def test_every_option_is_listed():
    assert set(option_settings(BASE)) == set(CHANGES)
    assert all(key == s.key and s.title for key, s in option_settings(BASE).items())


@pytest.mark.parametrize("key", CHANGES)
def test_each_option_round_trips_alone(key):
    before = option_values(BASE, "auto")
    after = option_values(*apply_overrides(BASE, {key: CHANGES[key]}))
    assert before[key] != CHANGES[key]
    assert after == {**before, key: CHANGES[key]}


def test_no_overrides_change_nothing():
    assert apply_overrides(BASE, {}) == (BASE, "auto")


def test_text_values_become_the_config_types():
    cfg, charging = apply_overrides(BASE, {
        "low_soc": "40", "shore_power_in_storage": "off", "charging": "ON",
        "alert.soc_low": "26"})
    assert cfg.control.low_soc == 40 and type(cfg.control.low_soc) is int
    assert cfg.control.shore_power_in_storage is False
    assert cfg.alerts == {"soc_low": 26.0} and type(cfg.alerts["soc_low"]) is float
    assert charging == "on"


def test_alert_values_come_from_the_config_first():
    cfg = replace(BASE, alerts={"soc_low": 33.0})
    values = option_values(cfg, "auto")
    assert values["alert.soc_low"] == 33.0
    assert values["alert.soc_urgent"] == DEFAULT_THRESHOLDS["soc_urgent"]
    assert apply_overrides(cfg, {"alert.soc_urgent": 10})[0].alerts == {
        "soc_low": 33.0, "soc_urgent": 10.0}
    assert cfg.alerts == {"soc_low": 33.0}  # the base is not changed


@pytest.mark.parametrize("overrides, word", [
    ({"low_soc": 60}, "low_soc"),
    ({"high_soc": 50}, "high_soc"),
    ({"low_soc": 101}, "low_soc"),
    ({"low_soc": 50.5}, "low_soc"),
    ({"mode": "parked"}, "mode"),
    ({"charging": "maybe"}, "charging"),
    ({"poll_interval_s": 4}, "poll_interval_s"),
    ({"poll_interval_s": 111}, "poll_interval_s"),
    ({"urgent_repeat_s": 59}, "urgent_repeat_s"),
    ({"calibration_days": -1}, "calibration_days"),
    ({"alert.soc_low": math.nan}, "alert.soc_low"),
    ({"alert.soc_low": None}, "alert.soc_low"),
    ({"alert.bogus": 1}, "alert.bogus"),
    ({"allow_writes": True}, "allow_writes"),
])
def test_bad_override_refused(overrides, word):
    with pytest.raises(ValueError, match=word.replace(".", r"\.")):
        apply_overrides(BASE, overrides)


def test_band_goes_through_the_shared_config_check():
    with pytest.raises(ConfigError, match=r"control\.low_soc"):
        apply_overrides(BASE, {"low_soc": 60})


@pytest.mark.parametrize("interval, verify", [(5, 5), (10, 10), (15, 15), (110, 15)])
def test_verify_interval_never_exceeds_the_poll_interval(interval, verify):
    cfg, _ = apply_overrides(BASE, {"poll_interval_s": interval})
    assert cfg.poll == PollConfig(interval_s=interval, verify_interval_s=verify)


@pytest.mark.parametrize("overrides, message", [
    ({"alert.soc_low": 35}, "alert.soc_low 35 must not be above alert.soc_low_clear 28; "
                            "change alert.soc_low_clear first"),
    ({"alert.soc_low_clear": 20}, "alert.soc_low 25 must not be above alert.soc_low_clear 20; "
                                  "change alert.soc_low first"),
    ({"alert.temp_high": 40}, "alert.temp_high 40 must not be below alert.temp_high_clear 43; "
                              "change alert.temp_high_clear first"),
    ({"alert.soc_low": 35, "alert.soc_low_clear": 30},
     "alert.soc_low 35 must not be above alert.soc_low_clear 30; change the other one first"),
])
def test_override_that_inverts_an_alert_pair_is_refused(overrides, message):
    with pytest.raises(ValueError) as err:
        apply_overrides(BASE, overrides)
    assert str(err.value) == message


def test_alert_pair_moves_when_the_clear_value_goes_first():
    first = {"alert.soc_low_clear": 40}
    apply_overrides(BASE, first)
    both = {**first, "alert.soc_low": 35}
    assert apply_overrides(BASE, both)[0].alerts == {"soc_low": 35.0, "soc_low_clear": 40.0}


def test_equal_alert_pair_is_allowed():
    apply_overrides(BASE, {"alert.soc_low": 28})
    # equal by default: either order is fine
    apply_overrides(BASE, {"alert.above_band": 70})
    apply_overrides(BASE, {"alert.above_band": 60})


def test_pair_inverted_in_the_config_file_is_left_alone_until_touched():
    base = replace(BASE, alerts={"soc_low": 35.0})
    assert apply_overrides(base, {"alert.temp_high": 46})[0].alerts["soc_low"] == 35.0
    with pytest.raises(ValueError, match="soc_low"):
        apply_overrides(base, {"alert.soc_low": 34})


def test_charging_warning_says_when_off_ends():
    warning = option_settings(BASE)[CHARGING].warning
    assert "low_soc or 20%, whichever is higher" in warning
    assert "Stopping the service" in warning


# --- saved overrides ---------------------------------------------------------

def test_valid_overrides_keeps_the_good_entries(caplog):
    saved = {"poll_interval_s": 30, "bogus": 1, "low_soc": "x", "mode": ["storage"], 5: 5,
             "alert.soc_low": math.nan, "charging": "off"}
    with caplog.at_level(logging.WARNING):
        assert valid_overrides(BASE, saved) == {"poll_interval_s": 30, "charging": "off"}
    assert len(caplog.records) == 5
    assert "bogus" in caplog.text and "low_soc" in caplog.text


@pytest.mark.parametrize("saved", [
    {"low_soc": 70, "high_soc": 80}, {"high_soc": 80, "low_soc": 70},
    {"high_soc": 30, "low_soc": 20}, {"low_soc": 20, "high_soc": 30},
    {"alert.soc_low": 35, "alert.soc_low_clear": 40},
    {"alert.soc_low_clear": 12, "alert.soc_low": 10},
])
def test_values_valid_only_together_are_kept_whatever_their_order(saved, caplog):
    assert valid_overrides(BASE, saved) == saved
    assert not caplog.records
    assert valid_overrides(BASE, {**saved, "bogus": 1}) == saved


def test_saved_value_that_no_longer_fits_the_config_file_is_dropped(caplog):
    base = replace(BASE, control=ControlConfig(low_soc=70, high_soc=80))
    saved = {"high_soc": 60, "urgent_repeat_s": 600}
    assert valid_overrides(base, saved) == {"urgent_repeat_s": 600}
    assert "high_soc" in caplog.text
    apply_overrides(base, valid_overrides(base, saved))


@pytest.mark.parametrize("saved", [[], "x", 3, ["low_soc"]])
def test_saved_non_dict_is_ignored_with_a_warning(saved, caplog):
    assert valid_overrides(BASE, saved) == {}
    assert len(caplog.records) == 1


def test_nothing_saved_is_no_warning(caplog):
    assert valid_overrides(BASE, None) == valid_overrides(BASE, {}) == {}
    assert not caplog.records
