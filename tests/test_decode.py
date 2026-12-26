from bluepowmon.drivers.renogy import decode_charger_live, decode_charger_settings
from bluepowmon.drivers.wattcycle import decode_battery_settings

CHARGER_E001 = [
    3000, 200, 3084, 4, 158, 154, 142, 142, 142, 133, 126, 120, 111, 106, 0, 5, 0, 120, 28, 3,
    135, 138, 154, 123, 0, 1, 1, 0, 0, 0, 0, 132, 132, 2026, 12, 21, 2, 59, 24, 127, 120, 115,
    0, 0, 0, 100, 100,
]
DP1 = bytes.fromhex(
    "0cd00d660bd60c9e0c9e0b720aaa0adc0a460abe0b0e0adc0d020d980c3a0cd00cd00b7209e20a46091a"
    "0a140b0e0a140e600e920d020e2e0e2e0b72"
)
DP70 = bytes.fromhex(
    "0e420f3c0bb80d160f3c0bb80a640009c40dac07d00b86119407d00a640005b4061804b0053c061804b0"
    "0a640003e805780320049c057803200a640003e8083403e84834538840320c6400c834d388c06464c800"
    "c9c4e710c0960ac800"
)


def charger_settings():
    return {
        0x000C: [0x5242, 0x4333, 0x3044, 0x3153, 0x2D47, 0x3500, 0, 0],
        0x0014: [1, 515],
        0x001F: [0x5445, 0x5354, 0x5345, 0x5249, 0x414C, 0x3031, 0, 0, 0],
        0xE001: CHARGER_E001,
        0xE034: [0, 0, 0, 0, 700],
    }


def rows(pairs):
    return dict(pairs)


def test_charger_settings_named():
    r = decode_charger_settings(charger_settings())
    assert ("max charging current", "30.00 A") in r
    assert ("battery type", "lithium") in r
    assert ("boost voltage", "14.2 V") in r
    assert ("equalization interval", "28 days") in r
    assert ("low solar current shutdown", "7.00 A") in r
    assert ("clock", "2026-12-21 02:59:24") in r
    assert ("battery capacity", "200 Ah") in r
    assert ("boost duration", "120 min") in r
    assert ("over-discharge delay", "5 s") in r
    assert ("serial number", "TESTSERIAL01") in r
    assert ("model", "RBC30D1S-G5") in r


def test_software_version():
    r = decode_charger_settings({0x0014: [1, 515]})
    assert ("software version", "1.2.3") in r


def test_battery_dp1_items():
    r = rows(decode_battery_settings({1: DP1}))
    assert r["charge low temperature"] == "trip 0.0 C, recover 2.0 C"
    assert r["charge high temperature"] == "trip 55.0 C, recover 50.0 C"


def test_battery_dp70_items():
    r = rows(decode_battery_settings({70: DP70}))
    assert r["cell over-voltage"] == "trip 3.650 V, recover 3.350 V"
    assert r["cell under-voltage"] == "trip 2.500 V, recover 2.950 V"
    assert r["pack over-voltage"] == "trip 14.60 V, recover 13.40 V"
    assert r["pack under-voltage"] == "trip 10.00 V, recover 11.80 V"
    assert any(k.startswith("DP 70 from byte 60") for k in r)


def test_battery_dp146_strings():
    raw = b"V1.2.3-test" + b"\x00" * 5 + b"TESTSERIAL01" + b"\x00 " * 3
    r = decode_battery_settings({146: raw})
    assert ("firmware", "V1.2.3-test") in r
    assert ("identity", "TESTSERIAL01") in r


def test_unknown_settings_are_raw_hex():
    r = decode_battery_settings({30: b"\x00\x01", 999: b"\xab\xcd"})
    assert ("DP 30", "0001") in r
    assert ("DP 999", "abcd") in r
    e001 = [0] * 14 + [15]
    c = decode_charger_settings({0xE001: e001, 0x1234: [7], 0xE034: []})
    assert ("register 0xE00F", "0x000F") in c
    assert ("register 0x1234", "0x0007") in c


def test_malformed_never_raises():
    assert decode_battery_settings({1: b"\x01", 70: b"\x00" * 5, 146: b""})
    assert decode_charger_settings({0xE001: [1, 2, 3], 0x0014: [1], 0x000C: []}) is not None


def test_charger_live():
    regs = (132, 0, 6169, 0, 0, 0, 0, 0, 0, 0, 126, 132, 0, 0, 0, 0, 0, 0, 0, 0, 2) + (0,) * 16
    r = decode_charger_live(regs)
    assert ("min battery voltage today", "12.6 V") in r
    assert ("max battery voltage today", "13.2 V") in r
    assert ("working days", "2") in r
    assert ("live register 2", "0x1819") in r
