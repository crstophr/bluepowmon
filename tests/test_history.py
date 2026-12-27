import dataclasses
import sqlite3

import pytest

from bluepowmon import demo_data
from bluepowmon.drivers import Field, field_values
from bluepowmon.drivers.renogy import RenogyCharger
from bluepowmon.drivers.wattcycle import WattcycleBattery
from bluepowmon.history import query_history
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.store import Store

DAY = 86400
HOUR = 3600
T0 = 100 * DAY  # aligned to an hour boundary

DECLARED = {"battery": WattcycleBattery.fields, "charger": RenogyCharger.fields}
# the columns of the two detail tables that history could show before fields were declared
BATTERY_FIELDS = ("soc", "voltage", "current", "cell_temp_c", "mos_temp_c", "pcb_temp_c",
                  "remaining_ah", "full_ah", "cell_min", "cell_max", "cell_spread")
CHARGER_FIELDS = ("battery_voltage", "charge_current", "controller_temp_c", "battery_temp_c",
                  "alternator_voltage", "alternator_current", "pv_voltage", "pv_current")


def ask(path, device, kind, keys, start, end, max_points=200, **options):
    by_key = {f.key: f for f in DECLARED[kind]}
    return query_history(path, device, kind, [by_key[k] for k in keys], DECLARED[kind],
                         start, end, max_points, **options)


def field(key, *source, **options):
    return Field(key, key, "", "G", source, **options)


def bat(ts, soc=50, temp=20.0, cells=(3.3, 3.31, 3.29, 3.3)):
    return BatteryReading(
        ts=ts, soc=soc, voltage=13.2, current=-1.5, cell_voltages=cells,
        cell_temp_c=temp, mos_temp_c=25.0, pcb_temp_c=None, remaining_ah=50.0,
        full_ah=100.0, design_ah=100.0, cycles=7, charge_mos_on=True,
        discharge_mos_on=True, protections=(), faults=(), warnings=(),
    )


def chg(ts, v=13.5, a=10.0):
    return ChargerReading(
        ts=ts, battery_voltage=v, charge_current=a, controller_temp_c=30,
        battery_temp_c=20, alternator_voltage=14.0, alternator_current=5.0,
        pv_voltage=18.0, pv_current=2.0, charging_state=3, fault_bits=0, model="X",
    )


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "h.db")
    s = Store(path)
    yield path, s
    s.close()


def test_a_query_can_be_stopped(db):
    path, s = db
    for i in range(500):
        s.add_battery("battery", bat(T0 + i))
    query = (path, "battery", "battery", BATTERY_FIELDS, T0, T0 + 500)
    asked = []
    assert len(ask(*query, stop=lambda: bool(asked.append(1)))["points"]) == 200
    assert len(asked) > 2
    with pytest.raises(sqlite3.OperationalError):
        ask(*query, stop=lambda: True)


def test_detail_rows_are_bucketed(db):
    path, s = db
    for ts, soc in ((T0, 40), (T0 + 10, 60), (T0 + 60, 70), (T0 + 100, 90)):
        s.add_battery("battery", bat(ts, soc=soc))
    got = ask(path, "battery", "battery", ["soc"], T0, T0 + 100, max_points=2)
    assert got == {
        "device": "battery", "start": T0, "end": T0 + 100, "bucket_s": 50.0,
        "truncated_before": None,
        "points": [
            {"ts": T0, "n": 2, "soc": {"avg": 50.0, "min": 40, "max": 60}},
            # a reading exactly at the end belongs to the last bucket
            {"ts": T0 + 50, "n": 2, "soc": {"avg": 80.0, "min": 70, "max": 90}},
        ],
    }


def test_every_field_of_both_devices(db):
    path, s = db
    s.add_battery("battery", bat(T0))
    s.add_charger("charger", chg(T0))
    [b] = ask(path, "battery", "battery", BATTERY_FIELDS, T0, T0 + 1, 1)["points"]
    assert set(b) == {"ts", "n", *BATTERY_FIELDS} - {"pcb_temp_c"}  # never measured
    assert b["cell_min"]["avg"] == 3.29
    assert b["cell_max"]["avg"] == 3.31
    assert b["cell_spread"]["max"] == pytest.approx(0.02)
    [c] = ask(path, "charger", "charger", CHARGER_FIELDS, T0, T0 + 1, 1)["points"]
    assert set(c) == {"ts", "n", *CHARGER_FIELDS}
    assert c["pv_voltage"] == {"avg": 18.0, "min": 18.0, "max": 18.0}


def test_cell_fields_without_cells_are_absent(db):
    path, s = db
    s.add_battery("battery", bat(T0, cells=()))
    [p] = ask(path, "battery", "battery", ["cell_min", "cell_spread"],
                        T0, T0 + 1, 1)["points"]
    assert p == {"ts": T0, "n": 1}


def test_hourly_rows_hold_only_some_fields(db):
    path, s = db
    s.add_battery("battery", bat(T0 + 10, soc=40, temp=5.0))
    s.add_battery("battery", bat(T0 + 20, soc=60, temp=15.0))
    s.add_charger("charger", chg(T0 + 10, v=13.0, a=4.0))
    s.add_charger("charger", chg(T0 + 20, v=14.0, a=8.0))
    s.prune(T0 + 200 * DAY)
    [b] = ask(path, "battery", "battery", BATTERY_FIELDS, T0, T0 + HOUR, 1)["points"]
    assert b == {
        "ts": T0, "n": 2,
        "soc": {"avg": 50.0, "min": 40, "max": 60},
        "voltage": {"avg": pytest.approx(13.2), "min": 13.2, "max": 13.2},
        "current": {"avg": -1.5, "min": -1.5, "max": -1.5},
        "cell_temp_c": {"avg": None, "min": 5.0, "max": 15.0},
        "full_ah": {"avg": None, "min": None, "max": 100.0},
    }
    [c] = ask(path, "charger", "charger", CHARGER_FIELDS, T0, T0 + HOUR, 1)["points"]
    assert c == {
        "ts": T0, "n": 2,
        "battery_voltage": {"avg": 13.5, "min": 13.0, "max": 14.0},
        "charge_current": {"avg": 6.0, "min": None, "max": 8.0},
    }


def test_hourly_and_detail_rows_combine_weighted_by_n(db):
    path, s = db
    for i in range(3):
        s.add_battery("battery", bat(T0 + i, soc=40))
    cutoff = T0 + 100
    s.add_battery("battery", bat(cutoff + 1, soc=80))
    s.prune(cutoff + 90 * DAY)
    got = ask(path, "battery", "battery", ["soc", "mos_temp_c"], T0, T0 + HOUR, 1)
    assert got["points"] == [{
        "ts": T0, "n": 4,
        "soc": {"avg": 50.0, "min": 40, "max": 80},
        "mos_temp_c": {"avg": 25.0, "min": 25.0, "max": 25.0},
    }]
    got = ask(path, "battery", "battery", ["soc"], T0, cutoff + 1, max_points=2)
    assert [(p["n"], p["soc"]["avg"]) for p in got["points"]] == [(3, 40.0), (1, 80.0)]


def test_an_hour_that_overlaps_the_start_is_included(db):
    path, s = db
    s.add_battery("battery", bat(T0 + 1800, soc=40))
    s.prune(T0 + 200 * DAY)
    [p] = ask(path, "battery", "battery", ["soc"], T0 + 900, T0 + 2 * HOUR, 10)["points"]
    assert p["ts"] == T0 + 900 and p["n"] == 1
    got = ask(path, "battery", "battery", ["soc"], T0 + HOUR, T0 + 2 * HOUR)
    assert got["points"] == []


def test_many_rows_give_at_most_max_points(db):
    path, s = db
    s._db.executemany(
        "INSERT INTO battery (ts, soc, voltage, current, cell_voltages, remaining_ah, "
        "full_ah, design_ah, cycles, charge_mos_on, discharge_mos_on, protections, "
        "faults, warnings) VALUES (?,50,13.2,0,'[3.3]',50,100,100,7,1,1,'[]','[]','[]')",
        [(T0 + i * 30,) for i in range(10_000)],
    )
    s._db.commit()
    for max_points in (1, 7, 200, 500):
        points = ask(path, "battery", "battery", ["soc", "cell_max"], T0, T0 + 299_970,
                               max_points)["points"]
        assert len(points) <= max_points
        assert sum(p["n"] for p in points) == 10_000
        assert [p["ts"] for p in points] == sorted(p["ts"] for p in points)


def test_empty_range_returns_no_points(db):
    path, s = db
    s.add_battery("battery", bat(T0))
    assert ask(path, "battery", "battery", ["soc"], T0 + 1, T0 + 2)["points"] == []


def test_devices_do_not_mix(db):
    path, s = db
    for ts in (T0, T0 + 10):
        s.add_battery("house", bat(ts, soc=40))
        s.add_battery("trailer", bat(ts, soc=80))
        s.add_charger("solar", chg(ts, v=13.0))
        s.add_charger("dcdc", chg(ts, v=14.0))

    def averages():
        got = [ask(path, name, kind, [field], T0, T0 + HOUR, 1)
               for name, kind, field in (
                   ("house", "battery", "soc"), ("trailer", "battery", "soc"),
                   ("solar", "charger", "battery_voltage"),
                   ("dcdc", "charger", "battery_voltage"))]
        return {g["device"]: (p["n"], p.get("soc", p.get("battery_voltage"))["avg"])
                for g in got for p in g["points"]}

    expected = {"house": (2, 40.0), "trailer": (2, 80.0), "solar": (2, 13.0), "dcdc": (2, 14.0)}
    assert averages() == expected
    s.prune(T0 + 200 * DAY)  # only the hourly summaries are left
    assert s.latest_battery("house") is None
    assert averages() == expected
    assert ask(path, "nobody", "battery", ["soc"], T0, T0 + HOUR)["points"] == []
    # a name is only looked up among the devices of its kind
    assert ask(path, "solar", "battery", ["soc"], T0, T0 + HOUR)["points"] == []


SOC = WattcycleBattery.fields[0]


@pytest.mark.parametrize(("kind", "fields", "declared", "start", "end", "max_points"), [
    ("solar", [SOC], [SOC], 0, 1, 10),
    ("battery", [field("nope", "column", "soc")], [SOC], 0, 1, 10),
    ("battery", [field("soc", "column", "voltage")], [SOC], 0, 1, 10),  # not as declared
    ("battery", [field("x", "column", "soc; DROP TABLE battery")],
     [field("x", "column", "soc; DROP TABLE battery")], 0, 1, 10),
    ("battery", [SOC], [SOC, field("x", "json", "details", "$') --")], 0, 1, 10),
    ("battery", [SOC], [SOC, field("x", "column", "soc", scale=10**400)], 0, 1, 10),
    ("battery", [SOC], [SOC], 1, 1, 10),
    ("battery", [SOC], [SOC], 2, 1, 10),
    ("battery", [SOC], [SOC], float("nan"), 1, 10),
    ("battery", [SOC], [SOC], 0, float("inf"), 10),
    ("battery", [SOC], [SOC], 0, 1, 0),
    ("battery", [SOC], [SOC], 0, 1, 501),
])
def test_bad_arguments_never_reach_the_database(tmp_path, kind, fields, declared, start, end,
                                                max_points):
    # no such file: anything but ValueError would mean it was opened
    with pytest.raises(ValueError):
        query_history(str(tmp_path / "missing.db"), "house", kind, fields, declared, start, end,
                      max_points)


def test_path_with_space_and_hash(tmp_path):
    folder = tmp_path / "a b#c%20"
    folder.mkdir()
    path = str(folder / "my #1.db")
    s = Store(path)
    s.add_battery("battery", bat(T0))
    try:
        assert len(ask(path, "battery", "battery", ["soc"], T0, T0 + 1)["points"]) == 1
    finally:
        s.close()


def test_the_connection_is_read_only(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        ask(str(path), "battery", "battery", ["soc"], 0, 1)
    assert not path.exists()


def test_averages_of_integers_are_not_truncated(db):
    path, s = db
    s.add_battery("battery", bat(T0, soc=40))
    s.add_battery("battery", bat(T0 + 1, soc=41))
    s.add_charger("charger", dataclasses.replace(chg(T0), controller_temp_c=-40))
    s.add_charger("charger", dataclasses.replace(chg(T0 + 1), controller_temp_c=-41))
    [c] = ask(path, "charger", "charger", ["controller_temp_c"], T0, T0 + 10, 1)["points"]
    assert c["controller_temp_c"] == {"avg": -40.5, "min": -41, "max": -40}
    [b] = ask(path, "battery", "battery", ["soc"], T0, T0 + 10, 1)["points"]
    assert b["soc"]["avg"] == 40.5
    s.prune(T0 + 200 * DAY)
    [b] = ask(path, "battery", "battery", ["soc"], T0, T0 + 10, 1)["points"]
    assert b["soc"]["avg"] == 40.5


def test_json_path_and_product_fields_are_averaged(db):
    path, s = db
    for ts, volts, amps, sensor in ((T0, 13.0, 2.0, 10.0), (T0 + 10, 13.4, 4.0, 20.0),
                                    (T0 + 60, 12.0, -5.0, 30.0)):
        s.add_battery("battery", dataclasses.replace(
            bat(ts, cells=(3.0, sensor / 10)), voltage=volts, current=amps,
            details={"analog": {"cell_temperatures": [sensor]}}))
    first, second = ask(path, "battery", "battery", ["cell_temp_1", "cell_2", "power"],
                        T0, T0 + 100, 2)["points"]
    assert first["cell_temp_1"] == {"avg": 15.0, "min": 10.0, "max": 20.0}
    assert first["cell_2"] == {"avg": 1.5, "min": 1.0, "max": 2.0}
    # the average of the products, not the product of the averages
    assert first["power"] == {"avg": pytest.approx(39.8), "min": 26.0,
                              "max": pytest.approx(53.6)}
    assert second["power"] == {"avg": -60.0, "min": -60.0, "max": -60.0}


def test_field_never_stored_is_null(db):
    path, s = db
    s.add_battery("battery", dataclasses.replace(
        bat(T0), details={"analog": {"cell_temperatures": [21.0]}}))
    s.add_battery("battery", bat(T0 + 1))  # no details at all
    got = ask(path, "battery", "battery", ["cell_temp_2", "cell_1_state", "pcb_temp_c"],
              T0, T0 + 10, 1)
    assert got["points"] == [{"ts": T0, "n": 2}]


def test_scale_applies_to_values_and_factors(db):
    path, s = db
    registers = [0] * 37
    for ts, raw in ((T0, 120), (T0 + 1, 130)):
        registers[10] = raw
        s.add_charger("charger", dataclasses.replace(chg(ts), registers=tuple(registers)))
    low = field("low", "json", "registers", "$[10]", scale=0.1)
    amps = field("amps", "column", "charge_current", scale=-2.0)
    declared = (low, amps, field("both", "product", "low", "amps"))
    [p] = query_history(path, "charger", "charger", declared, declared, T0, T0 + 10, 1)["points"]
    assert p["low"] == {"avg": 12.5, "min": 12.0, "max": 13.0}
    assert p["amps"] == {"avg": -20.0, "min": -20.0, "max": -20.0}
    assert p["both"] == {"avg": -250.0, "min": -260.0, "max": -240.0}


def test_scale_applies_to_hourly_rows(db):
    path, s = db
    s.add_battery("battery", bat(T0, soc=40))
    s.add_battery("battery", bat(T0 + 1, soc=60))
    s.prune(T0 + 200 * DAY)
    up = field("up", "column", "soc", scale=2.0)
    down = field("down", "column", "soc", scale=-1.0)
    [p] = query_history(path, "battery", "battery", [up, down], [up, down], T0, T0 + 10, 1)[
        "points"]
    assert p["up"] == {"avg": 100.0, "min": 80.0, "max": 120.0}
    assert p["down"] == {"avg": -50.0, "min": -60.0, "max": -40.0}


def test_two_devices_do_not_mix(db):
    path, s = db
    for name, volts, state in (("house", 13.0, 1), ("trailer", 12.0, 2)):
        s.add_battery(name, dataclasses.replace(
            bat(T0), voltage=volts, details={"warning": {"cell_states": [state]}}))
    for name, volts, state in (("house", 13.0, 1), ("trailer", 12.0, 2)):
        [p] = ask(path, name, "battery", ["power", "cell_1_state"], T0, T0 + 1, 1)["points"]
        assert p["power"]["avg"] == pytest.approx(volts * -1.5)
        assert p["cell_1_state"] == {"avg": state, "min": state, "max": state}


def test_stepped_field_is_not_averaged(db):
    path, s = db
    for ts, state in ((T0, 5), (T0 + 10, 9), (T0 + 20, 2), (T0 + 60, 7), (T0 + 70, None)):
        warning = {} if state is None else {"cell_states": [state]}
        s.add_battery("battery", dataclasses.replace(bat(ts), details={"warning": warning}))
    first, second = ask(path, "battery", "battery", ["cell_1_state", "charge_mos_on"],
                        T0, T0 + 100, 2)["points"]
    assert first["cell_1_state"] == {"avg": 2, "min": 2, "max": 9}
    assert first["charge_mos_on"] == {"avg": 1, "min": 1, "max": 1}
    assert second["cell_1_state"] == {"avg": 7, "min": 7, "max": 7}  # the last one there is


def test_truncated_before(db):
    path, s = db
    s.add_battery("battery", bat(T0, soc=40))
    s.add_battery("battery", bat(T0 + 2 * HOUR, soc=60))
    s.add_battery("other", bat(T0 + 3 * HOUR))
    s.prune(T0 + HOUR + 90 * DAY)
    oldest = T0 + 2 * HOUR

    def truncated(keys, start, device="battery"):
        return ask(path, device, "battery", keys, start, T0 + DAY)["truncated_before"]

    assert truncated(["mos_temp_c"], T0) == oldest
    assert truncated(["soc", "power"], T0) == oldest  # one field without hourly rows is enough
    assert truncated(["soc", "voltage", "full_ah"], T0) is None  # the hourly table holds these
    assert truncated(["mos_temp_c"], oldest) is None
    assert truncated(["mos_temp_c"], T0, "nobody") is None
    got = ask(path, "battery", "battery", ["soc"], T0, T0 + DAY, 1)
    assert got["points"][0]["soc"] == {"avg": 50.0, "min": 40, "max": 60}


def test_demo_data_fills_every_declared_field(tmp_path):
    path = str(tmp_path / "demo.db")
    demo_data.make(path, days=1, interval_s=1800, end=T0 + DAY)
    for device, kind in (("battery", "battery"), ("battery-2", "battery"),
                         ("charger", "charger")):
        declared = DECLARED[kind]
        got = query_history(path, device, kind, declared, declared, T0, T0 + DAY, 1)
        [p] = got["points"]
        assert p["n"] == 48
        assert {f.key for f in declared} <= set(p)


def test_demo_data_leaves_an_existing_database_alone(tmp_path):
    path = tmp_path / "real.db"
    path.write_bytes(b"real readings")
    with pytest.raises(FileExistsError, match="new database only"):
        demo_data.make(str(path), days=1)
    assert path.read_bytes() == b"real readings"


SPARSE_BATTERY = dataclasses.replace(bat(T0), cell_voltages=(), cell_temp_c=None,
                                     charge_mos_on=False)
ODD_DETAILS = dataclasses.replace(bat(T0), details={
    "analog": {"cell_temperatures": [None, True]}, "warning": None})


@pytest.mark.parametrize(("kind", "reading"), [
    ("battery", demo_data.battery(T0 + 40_000, 1)),
    ("battery", SPARSE_BATTERY),
    ("battery", ODD_DETAILS),
    ("charger", demo_data.charger(T0 + 40_000)),
    ("charger", chg(T0)),  # no registers
    ("charger", dataclasses.replace(chg(T0), controller_temp_c=None,
                                    registers=tuple(range(100, 137)))),
])
def test_present_values_are_those_of_history(db, kind, reading):
    path, s = db
    reading = dataclasses.replace(reading, ts=T0)
    (s.add_battery if kind == "battery" else s.add_charger)("d", reading)
    fields = DECLARED[kind]
    [point] = query_history(path, "d", kind, fields, fields, T0, T0 + 1, 1)["points"]
    stored = {key: v["avg"] for key, v in point.items()
              if isinstance(v, dict) and v["avg"] is not None}
    assert field_values(fields, reading) == pytest.approx(stored)


def test_present_values_follow_scale_and_quoted_paths():
    fields = (field("low", "json", "registers", "$[1]", scale=0.1),
              field("named", "json", "details", '$."a b".c'),
              field("both", "product", "low", "named"),
              field("state", "json", "details", "$.word", stepped=True),
              field("word", "json", "details", "$.word"))
    reading = dataclasses.replace(chg(T0), registers=(0, 120),
                                  details={"a b": {"c": 2}, "word": "idle"})
    assert field_values(fields, reading) == {
        "low": pytest.approx(12.0), "named": 2, "both": pytest.approx(24.0), "state": "idle"}
