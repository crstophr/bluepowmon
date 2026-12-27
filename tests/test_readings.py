import pytest

from bluepowmon.readings import blocks_charge, classify_flag, is_low_voltage

# every protection name wattcycle_ble's WarningInfo.protections can report
REAL_FLAGS = {
    "cell_overcharge": "over_voltage",
    "cell_overdischarge": "other",
    "total_overcharge": "over_voltage",
    "total_overdischarge": "other",
    "charge_overcurrent": "other",
    "discharge_overcurrent": "other",
    "hardware": "other",
    "charge_voltage_high": "over_voltage",
    "charge_high_temp": "other",
    "discharge_high_temp": "other",
    "charge_low_temp": "cold_charge",
    "discharge_low_temp": "other",
    "mos_high_temp": "other",
    "env_high_temp": "other",
    "env_low_temp": "other",
}


@pytest.mark.parametrize("flag,expected", sorted(REAL_FLAGS.items()))
def test_classify_flag_real_names(flag, expected):
    assert classify_flag(flag) == expected


def test_classify_flag_case_insensitive():
    assert classify_flag("CHARGE_LOW_TEMP") == "cold_charge"
    assert classify_flag("Cell_OverCharge") == "over_voltage"


# I2: which protection flags mean the battery itself is refusing to charge
BLOCKS_CHARGE = {
    "cell_overcharge": True,
    "cell_overdischarge": False,
    "total_overcharge": True,
    "total_overdischarge": False,
    "charge_overcurrent": True,
    "discharge_overcurrent": False,
    "hardware": True,
    "charge_voltage_high": True,
    "charge_high_temp": True,
    "discharge_high_temp": False,
    "charge_low_temp": True,
    "discharge_low_temp": False,
    "mos_high_temp": True,
    "env_high_temp": True,
    "env_low_temp": False,
}


def test_blocks_charge_covers_every_real_flag():
    assert set(BLOCKS_CHARGE) == set(REAL_FLAGS)


@pytest.mark.parametrize("flag,expected", sorted(BLOCKS_CHARGE.items()))
def test_blocks_charge_real_names(flag, expected):
    assert blocks_charge(flag) is expected


def test_is_low_voltage_real_names():
    assert {f for f in REAL_FLAGS if is_low_voltage(f)} == {
        "cell_overdischarge", "total_overdischarge"}
    assert is_low_voltage("Cell_OverDischarge")
