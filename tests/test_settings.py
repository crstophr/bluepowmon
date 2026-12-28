"""One writable device setting: what it accepts and how it is shown."""
import math
from dataclasses import replace

import pytest

from bluepowmon.settings import Setting, same

VOLTS = Setting(key="limit", title="Charge voltage limit", kind="number", unit="V",
                lo=13.8, hi=14.6, step=0.1)
AMPS = Setting(key="current", title="Charge current limit", kind="number", unit="A",
               lo=10, hi=210, step=1)
TENS = Setting(key="max_current", title="Max current", kind="number", unit="A",
               lo=10.0, hi=30.0, step=10.0)
ANY = Setting(key="any", title="Any", kind="number", lo=0, hi=10)
KIND = Setting(key="battery_type", title="Battery type", kind="choice",
               choices=("lithium", "User"), warning="loads presets")
SWITCH = Setting(key="discharge", title="Discharge", kind="switch", live=True)


@pytest.mark.parametrize("value", [14, 14.0, "14", "14.0", " 14.0 "])
def test_number_accepts_numbers_and_numeric_strings(value):
    parsed = VOLTS.parse(value)
    assert parsed == 14.0 and type(parsed) is float


@pytest.mark.parametrize("value", [True, False, None, "", "high", "14 V", [14], {}])
def test_number_rejects_what_is_not_a_number(value):
    with pytest.raises(ValueError, match="limit: .*number"):
        VOLTS.parse(value)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, "NaN", "inf", 10**400])
def test_number_rejects_non_finite(value):
    with pytest.raises(ValueError, match="limit: .*number"):
        VOLTS.parse(value)


def test_number_range_is_inclusive():
    assert VOLTS.parse(13.8) == 13.8
    assert VOLTS.parse(14.6) == 14.6
    for value in (13.7, 14.7):
        with pytest.raises(ValueError, match=r"limit: .*13\.8 V to 14\.6 V"):
            VOLTS.parse(value)


def test_number_step_grid_is_counted_from_lo():
    assert VOLTS.parse(13.8 + 3 * 0.1) == 14.1  # float error is within tolerance
    assert type(VOLTS.parse(14.1000000001)) is float
    with pytest.raises(ValueError, match="limit: .*steps of 0.1 V"):
        VOLTS.parse(14.05)
    odd = Setting(key="k", title="K", kind="number", lo=5, hi=25, step=10)
    assert odd.parse(15) == 15
    with pytest.raises(ValueError, match="steps of 10"):
        odd.parse(20)


@pytest.mark.parametrize("setting, value, expected", [
    (AMPS, "11", 11), (AMPS, 11.0, 11), (TENS, 20.0, 20),
])
def test_number_is_an_int_when_step_and_lo_are_whole(setting, value, expected):
    parsed = setting.parse(value)
    assert parsed == expected and type(parsed) is int


def test_number_without_step_takes_any_value_rounded():
    assert ANY.parse(1.23456) == 1.235
    assert type(ANY.parse(2)) is float


@pytest.mark.parametrize("value", ["lithium", "LITHIUM", "Lithium"])
def test_choice_is_case_insensitive(value):
    assert KIND.parse(value) == "lithium"
    assert KIND.parse("user") == "User"  # the listed spelling


@pytest.mark.parametrize("value", ["gel", "", 4, True, None])
def test_choice_rejects_others(value):
    with pytest.raises(ValueError, match="battery_type: .*lithium, User"):
        KIND.parse(value)


@pytest.mark.parametrize("value, expected", [
    (True, True), (False, False), ("on", True), ("off", False),
    ("true", True), ("false", False), ("ON", True), ("False", False),
])
def test_switch(value, expected):
    assert SWITCH.parse(value) is expected


@pytest.mark.parametrize("value", [1, 0, "yes", "", None, 1.0])
def test_switch_rejects_others(value):
    with pytest.raises(ValueError, match="discharge: .*on or off"):
        SWITCH.parse(value)


@pytest.mark.parametrize("setting, value, text", [
    (VOLTS, 14.0, "14.0 V"), (VOLTS, 14, "14.0 V"), (VOLTS, 14.05, "14.05 V"),
    (AMPS, 10, "10 A"), (AMPS, 100.0, "100 A"), (AMPS, 99.5, "99.5 A"),
    (ANY, 2.5, "2.5"), (ANY, 10.0, "10"),
    (SWITCH, True, "on"), (SWITCH, False, "off"),
    (KIND, "lithium", "lithium"), (KIND, "gel", "gel"),
    (VOLTS, None, "unknown"), (SWITCH, None, "unknown"),
])
def test_show(setting, value, text):
    assert setting.show(value) == text


def test_describe_leaves_out_empty_fields():
    assert VOLTS.describe() == {
        "key": "limit", "title": "Charge voltage limit", "kind": "number",
        "unit": "V", "min": 13.8, "max": 14.6, "step": 0.1}
    assert KIND.describe() == {
        "key": "battery_type", "title": "Battery type", "kind": "choice",
        "choices": ["lithium", "User"], "warning": "loads presets"}
    assert SWITCH.describe() == {"key": "discharge", "title": "Discharge", "kind": "switch"}
    assert ANY.describe()["min"] == 0  # zero is a value, not empty


def test_describe_has_the_group_and_the_label():
    found = replace(ANY, group="Alert", label="Raise above").describe()
    assert (found["group"], found["label"]) == ("Alert", "Raise above")


def test_describe_has_the_help():
    assert replace(VOLTS, help="Stops charging.").describe()["help"] == "Stops charging."


def test_dangerous_goes_with_the_warning():
    off = Setting(key="k", title="K", kind="switch", warning="cuts the power",
                  warning_value=False, dangerous=True)
    assert off.is_dangerous(False) and not off.is_dangerous(True)
    assert replace(off, warning_value=None).is_dangerous(True)
    assert not replace(off, dangerous=False).is_dangerous(False)
    assert not replace(off, warning="").is_dangerous(False)
    assert off.describe()["dangerous"] is True
    assert "dangerous" not in KIND.describe()


def test_same():
    assert same(14.0, 14)
    assert same(13.8 + 3 * 0.1, 14.1)
    assert not same(14.0, 14.1)
    assert same("lithium", "lithium") and not same("lithium", "user")
    assert same(True, True) and not same(True, False)
    assert not same(None, None)
    assert not same(None, 0) and not same(0, None)
