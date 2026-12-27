import dataclasses
import sqlite3

import pytest

from bluepowmon.history import BATTERY_FIELDS, CHARGER_FIELDS, query_history
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.store import Store

DAY = 86400
HOUR = 3600
T0 = 100 * DAY  # aligned to an hour boundary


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


def test_field_tuples():
    assert BATTERY_FIELDS == (
        "soc", "voltage", "current", "cell_temp_c", "mos_temp_c", "pcb_temp_c",
        "remaining_ah", "full_ah", "cell_min", "cell_max", "cell_spread",
    )
    assert CHARGER_FIELDS == (
        "battery_voltage", "charge_current", "controller_temp_c", "battery_temp_c",
        "alternator_voltage", "alternator_current", "pv_voltage", "pv_current",
    )


def test_a_query_can_be_stopped(db):
    path, s = db
    for i in range(500):
        s.add_battery("battery", bat(T0 + i))
    query = (path, "battery", "battery", BATTERY_FIELDS, T0, T0 + 500)
    asked = []
    assert len(query_history(*query, stop=lambda: bool(asked.append(1)))["points"]) == 200
    assert len(asked) > 2
    with pytest.raises(sqlite3.OperationalError):
        query_history(*query, stop=lambda: True)


def test_detail_rows_are_bucketed(db):
    path, s = db
    for ts, soc in ((T0, 40), (T0 + 10, 60), (T0 + 60, 70), (T0 + 100, 90)):
        s.add_battery("battery", bat(ts, soc=soc))
    got = query_history(path, "battery", "battery", ["soc"], T0, T0 + 100, max_points=2)
    assert got == {
        "device": "battery", "start": T0, "end": T0 + 100, "bucket_s": 50.0,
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
    [b] = query_history(path, "battery", "battery", BATTERY_FIELDS, T0, T0 + 1, 1)["points"]
    assert set(b) == {"ts", "n", *BATTERY_FIELDS} - {"pcb_temp_c"}  # never measured
    assert b["cell_min"]["avg"] == 3.29
    assert b["cell_max"]["avg"] == 3.31
    assert b["cell_spread"]["max"] == pytest.approx(0.02)
    [c] = query_history(path, "charger", "charger", CHARGER_FIELDS, T0, T0 + 1, 1)["points"]
    assert set(c) == {"ts", "n", *CHARGER_FIELDS}
    assert c["pv_voltage"] == {"avg": 18.0, "min": 18.0, "max": 18.0}


def test_cell_fields_without_cells_are_absent(db):
    path, s = db
    s.add_battery("battery", bat(T0, cells=()))
    [p] = query_history(path, "battery", "battery", ["cell_min", "cell_spread"],
                        T0, T0 + 1, 1)["points"]
    assert p == {"ts": T0, "n": 1}


def test_hourly_rows_hold_only_some_fields(db):
    path, s = db
    s.add_battery("battery", bat(T0 + 10, soc=40, temp=5.0))
    s.add_battery("battery", bat(T0 + 20, soc=60, temp=15.0))
    s.add_charger("charger", chg(T0 + 10, v=13.0, a=4.0))
    s.add_charger("charger", chg(T0 + 20, v=14.0, a=8.0))
    s.prune(T0 + 200 * DAY)
    [b] = query_history(path, "battery", "battery", BATTERY_FIELDS, T0, T0 + HOUR, 1)["points"]
    assert b == {
        "ts": T0, "n": 2,
        "soc": {"avg": 50.0, "min": 40, "max": 60},
        "voltage": {"avg": pytest.approx(13.2), "min": 13.2, "max": 13.2},
        "current": {"avg": -1.5, "min": -1.5, "max": -1.5},
        "cell_temp_c": {"avg": None, "min": 5.0, "max": 15.0},
        "full_ah": {"avg": None, "min": None, "max": 100.0},
    }
    [c] = query_history(path, "charger", "charger", CHARGER_FIELDS, T0, T0 + HOUR, 1)["points"]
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
    got = query_history(path, "battery", "battery", ["soc", "mos_temp_c"], T0, T0 + HOUR, 1)
    assert got["points"] == [{
        "ts": T0, "n": 4,
        "soc": {"avg": 50.0, "min": 40, "max": 80},
        "mos_temp_c": {"avg": 25.0, "min": 25.0, "max": 25.0},
    }]
    got = query_history(path, "battery", "battery", ["soc"], T0, cutoff + 1, max_points=2)
    assert [(p["n"], p["soc"]["avg"]) for p in got["points"]] == [(3, 40.0), (1, 80.0)]


def test_an_hour_that_overlaps_the_start_is_included(db):
    path, s = db
    s.add_battery("battery", bat(T0 + 1800, soc=40))
    s.prune(T0 + 200 * DAY)
    [p] = query_history(path, "battery", "battery", ["soc"], T0 + 900, T0 + 2 * HOUR, 10)["points"]
    assert p["ts"] == T0 + 900 and p["n"] == 1
    got = query_history(path, "battery", "battery", ["soc"], T0 + HOUR, T0 + 2 * HOUR)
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
        points = query_history(path, "battery", "battery", ["soc", "cell_max"], T0, T0 + 299_970,
                               max_points)["points"]
        assert len(points) <= max_points
        assert sum(p["n"] for p in points) == 10_000
        assert [p["ts"] for p in points] == sorted(p["ts"] for p in points)


def test_empty_range_has_no_points(db):
    path, s = db
    s.add_battery("battery", bat(T0))
    assert query_history(path, "battery", "battery", ["soc"], T0 + 1, T0 + 2)["points"] == []


def test_devices_do_not_mix(db):
    path, s = db
    for ts in (T0, T0 + 10):
        s.add_battery("house", bat(ts, soc=40))
        s.add_battery("trailer", bat(ts, soc=80))
        s.add_charger("solar", chg(ts, v=13.0))
        s.add_charger("dcdc", chg(ts, v=14.0))

    def averages():
        got = [query_history(path, name, kind, [field], T0, T0 + HOUR, 1)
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
    assert query_history(path, "nobody", "battery", ["soc"], T0, T0 + HOUR)["points"] == []
    # a name is only looked up among the devices of its kind
    assert query_history(path, "solar", "battery", ["soc"], T0, T0 + HOUR)["points"] == []


@pytest.mark.parametrize(("kind", "fields", "start", "end", "max_points"), [
    ("solar", ["soc"], 0, 1, 10),
    ("battery", ["nope"], 0, 1, 10),
    ("battery", ["pv_voltage"], 0, 1, 10),
    ("charger", ["soc"], 0, 1, 10),
    ("battery", ["soc; DROP TABLE battery"], 0, 1, 10),
    ("battery", ["soc"], 1, 1, 10),
    ("battery", ["soc"], 2, 1, 10),
    ("battery", ["soc"], float("nan"), 1, 10),
    ("battery", ["soc"], 0, float("inf"), 10),
    ("battery", ["soc"], 0, 1, 0),
    ("battery", ["soc"], 0, 1, 501),
])
def test_bad_arguments_never_reach_the_database(tmp_path, kind, fields, start, end,
                                                max_points):
    # no such file: anything but ValueError would mean it was opened
    with pytest.raises(ValueError):
        query_history(str(tmp_path / "missing.db"), "house", kind, fields, start, end, max_points)


def test_path_with_space_and_hash(tmp_path):
    folder = tmp_path / "a b#c%20"
    folder.mkdir()
    path = str(folder / "my #1.db")
    s = Store(path)
    s.add_battery("battery", bat(T0))
    try:
        assert len(query_history(path, "battery", "battery", ["soc"], T0, T0 + 1)["points"]) == 1
    finally:
        s.close()


def test_the_connection_is_read_only(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        query_history(str(path), "battery", "battery", ["soc"], 0, 1)
    assert not path.exists()


def test_averages_of_integers_are_not_truncated(db):
    path, s = db
    s.add_battery("battery", bat(T0, soc=40))
    s.add_battery("battery", bat(T0 + 1, soc=41))
    s.add_charger("charger", dataclasses.replace(chg(T0), controller_temp_c=-40))
    s.add_charger("charger", dataclasses.replace(chg(T0 + 1), controller_temp_c=-41))
    [c] = query_history(path, "charger", "charger", ["controller_temp_c"], T0, T0 + 10, 1)["points"]
    assert c["controller_temp_c"] == {"avg": -40.5, "min": -41, "max": -40}
    [b] = query_history(path, "battery", "battery", ["soc"], T0, T0 + 10, 1)["points"]
    assert b["soc"]["avg"] == 40.5
    s.prune(T0 + 200 * DAY)
    [b] = query_history(path, "battery", "battery", ["soc"], T0, T0 + 10, 1)["points"]
    assert b["soc"]["avg"] == 40.5
