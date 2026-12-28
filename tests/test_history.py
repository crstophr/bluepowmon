import contextlib
import dataclasses
import random
import sqlite3

import pytest

from bluepowmon import demo_data, rollup
from bluepowmon.drivers import Field, field_values
from bluepowmon.drivers.renogy import RenogyCharger
from bluepowmon.drivers.wattcycle import WattcycleBattery
from bluepowmon.history import RAW_MAX_S, query_history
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


def summarise(s, path, kind, device, start, done_to, fields=None):
    """What the Keeper does with the hours from ``start`` to ``done_to``."""
    fields = fields or DECLARED[kind]
    rows = rollup.summarise(path, kind, device, fields, start, done_to, lambda: False)
    s.add_hourly(device, rows, done_to, rollup.signature(fields), replaces=(start, done_to),
                 keys=[f.key for f in fields])


def take_over(s, path, kind, device, fields=None):
    """What it does with the summaries that pruning left before there were others."""
    fields = fields or DECLARED[kind]
    rows, end = rollup.old_summaries(path, kind, device, fields, 0, s.intact_from(device),
                                     lambda: False)
    s.add_hourly(device, rows, end, rollup.signature(fields))


def drop_readings(s, before, table="battery"):
    """As if they had never been there: only for showing that they are not looked at."""
    with s._db:
        s._db.execute(f"DELETE FROM {table} WHERE ts < ?", (before,))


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
        "truncated_before": None, "not_summarised": None,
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


def test_summaries_from_pruning_hold_only_some_fields(db):
    path, s = db
    s.add_battery("battery", bat(T0 + 10, soc=40, temp=5.0))
    s.add_battery("battery", bat(T0 + 20, soc=60, temp=15.0))
    s.add_charger("charger", chg(T0 + 10, v=13.0, a=4.0))
    s.add_charger("charger", chg(T0 + 20, v=14.0, a=8.0))
    s.prune(T0 + 200 * DAY)
    take_over(s, path, "battery", "battery")
    take_over(s, path, "charger", "charger")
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


def test_summaries_and_readings_combine_weighted_by_n(db):
    path, s = db
    for i in range(3):
        s.add_battery("battery", bat(T0 + i, soc=40))
    s.add_battery("battery", bat(T0 + HOUR + 1, soc=80))
    summarise(s, path, "battery", "battery", T0, T0 + HOUR)
    got = ask(path, "battery", "battery", ["soc", "mos_temp_c"], T0, T0 + 2 * HOUR, 1)
    assert got["points"] == [{
        "ts": T0, "n": 4,
        "soc": {"avg": 50.0, "min": 40, "max": 80},
        "mos_temp_c": {"avg": 25.0, "min": 25.0, "max": 25.0},
    }]
    got = ask(path, "battery", "battery", ["soc"], T0, T0 + 2 * HOUR, max_points=2)
    assert [(p["n"], p["soc"]["avg"]) for p in got["points"]] == [(3, 40.0), (1, 80.0)]


def test_an_hour_that_overlaps_the_start_is_included(db):
    path, s = db
    s.add_battery("battery", bat(T0 + 1800, soc=40))
    summarise(s, path, "battery", "battery", T0, T0 + HOUR)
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
    for name, kind in (("house", "battery"), ("trailer", "battery"),
                       ("solar", "charger"), ("dcdc", "charger")):
        summarise(s, path, kind, name, T0, T0 + HOUR)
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
    take_over(s, path, "battery", "battery")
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


def test_words_are_put_together_before_averaging(db):
    path, s = db
    # the low word starts again at 0 when the high one goes up
    for ts, high, low in ((T0, 0, 65535), (T0 + 1, 1, 1)):
        s.add_charger("charger", dataclasses.replace(chg(ts), registers=(high, low)))
    s.add_charger("charger", dataclasses.replace(chg(T0 + 2), registers=(1,)))  # half of it
    declared = (field("all", "words", "high", "low"), field("high", "json", "registers", "$[0]"),
                field("low", "json", "registers", "$[1]"))
    [p] = query_history(path, "charger", "charger", declared[:1], declared, T0, T0 + 10, 1)[
        "points"]
    assert p["all"] == {"avg": 65536.0, "min": 65535, "max": 65537}
    assert field_values(declared, dataclasses.replace(chg(T0), registers=(1, 1)))["all"] == 65537
    assert "all" not in field_values(declared, dataclasses.replace(chg(T0), registers=(1,)))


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


def test_scale_applies_to_summaries_from_pruning(db):
    path, s = db
    s.add_battery("battery", bat(T0, soc=40))
    s.add_battery("battery", bat(T0 + 1, soc=60))
    s.prune(T0 + 200 * DAY)
    up = field("up", "column", "soc", scale=2.0)
    down = field("down", "column", "soc", scale=-1.0)
    take_over(s, path, "battery", "battery", [up, down])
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
    take_over(s, path, "battery", "battery")
    oldest = T0 + 2 * HOUR

    def truncated(keys, start, device="battery"):
        return ask(path, device, "battery", keys, start, T0 + DAY)["truncated_before"]

    assert truncated(["mos_temp_c"], T0) == oldest
    assert truncated(["soc", "power"], T0) == oldest  # one field without summaries is enough
    assert truncated(["soc", "voltage", "full_ah"], T0) is None  # pruning has kept these
    assert truncated(["mos_temp_c"], oldest) is None
    assert truncated(["mos_temp_c"], T0, "nobody") is None
    got = ask(path, "battery", "battery", ["soc"], T0, T0 + DAY, 1)
    assert got["points"][0]["soc"] == {"avg": 50.0, "min": 40, "max": 60}
    # a summary of the hour of the oldest reading is not an older one
    summarise(s, path, "battery", "battery", oldest, oldest + HOUR)
    assert truncated(["mos_temp_c"], T0) == oldest


def test_a_reading_from_1970_does_not_hide_where_the_data_begins(tmp_path):
    path, now = str(tmp_path / "x.db"), 20_000 * DAY
    with contextlib.closing(Store(path)) as s:
        s.add_battery("battery", bat(5.0))
        summarise(s, path, "battery", "battery", 0, HOUR)
        s.add_battery("battery", bat(now - 2 * DAY))
        got = ask(path, "battery", "battery", ["soc"], now - 30 * DAY, now)
    assert got["truncated_before"] == now - 2 * DAY


def test_a_text_in_a_point_with_summaries_is_left_out(db):
    path, s = db
    fields = [field("soc", "column", "soc"), field("state", "column", "soc", stepped=True)]
    for hour, soc in ((0, 40), (1, 60), (2, "?"), (3, 80), (3.5, "?")):
        s.add_battery("battery", bat(T0 + hour * HOUR, soc=soc))
    summarise(s, path, "battery", "battery", T0, T0 + 2 * HOUR, fields)

    def points(end, count):
        return query_history(path, "battery", "battery", fields, fields, T0, T0 + end, count)[
            "points"]

    [point] = points(DAY, 1)
    assert point["soc"] == {"avg": 60, "min": 40, "max": 80}
    assert point["state"] == {"avg": 80, "min": 40, "max": 80} and point["n"] == 5
    assert "soc" not in points(4 * HOUR, 8)[2]  # also without summaries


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


def test_demo_data_shows_flags_states_and_raw_values():
    battery = field_values(DECLARED["battery"], demo_data.battery(T0 + 40_000))
    assert battery["warning_status_register_3"] == 2 * battery["charge_mos_on"] + 4
    assert battery["warning_battery_mode"] in (0, 1)
    charger = field_values(DECLARED["charger"], demo_data.charger(T0 + 40_000))
    assert charger["register_36"] == 3 and charger["total_energy"] > 65536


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


# --- where the points come from -------------------------------------------------

FORMS = {"battery": ("soc", "cell_2", "cell_spread", "power", "cell_1_state", "charge_mos_on",
                     "cell_temp_1"),
         "charger": ("charge_current", "pv_power", "charging_state", "charge_power_reported")}


def irregular(s, kind, start, hours, seed=1):
    """Readings at odd times, none in some of the hours."""
    rng = random.Random(seed)
    for hour in range(hours):
        for at in sorted(rng.sample(range(HOUR), rng.choice([0, 1, 5, 12]))):
            ts = start + hour * HOUR + at
            if kind == "charger":
                s.add_charger("d", dataclasses.replace(
                    demo_data.charger(ts), charging_state=rng.randrange(6)))
                continue
            details = {"warning": {"cell_states": [rng.randrange(4)]}} if rng.random() < 0.7 else {}
            if rng.random() < 0.5:
                details["analog"] = {"cell_temperatures": [rng.uniform(5, 25)]}
            s.add_battery("d", dataclasses.replace(
                demo_data.battery(ts), details=details, charge_mos_on=rng.random() < 0.5))


def values(got):
    """The points without n: a summary counts the values, not the readings."""
    return [{k: v if k == "ts" else pytest.approx(v) for k, v in p.items() if k != "n"}
            for p in got["points"]]


@pytest.mark.parametrize("kind", ["battery", "charger"])
@pytest.mark.parametrize("bucket_h", [1, 6])
def test_summaries_and_later_readings_give_what_readings_alone_give(db, kind, bucket_h):
    path, s = db
    irregular(s, kind, T0, 72)
    asked = (path, "d", kind, FORMS[kind], T0, T0 + 72 * HOUR, 72 // bucket_h)
    alone = ask(*asked)
    assert {k for p in alone["points"] for k in p} >= set(FORMS[kind])
    for done_h in (1, 31, 48, 72):
        summarise(s, path, kind, "d", T0, T0 + done_h * HOUR)
        got = ask(*asked)
        assert [p["ts"] for p in got["points"]] == [p["ts"] for p in alone["points"]]
        assert [{k: v for k, v in p.items() if k != "n"} for p in got["points"]] == values(alone)
    # the first of them always have a value
    steady = asked[:3] + (FORMS[kind][:1],) + asked[4:]
    assert [p["n"] for p in ask(*steady)["points"]] == [p["n"] for p in alone["points"]]
    drop_readings(s, T0 + 72 * HOUR, kind)
    assert len(ask(*asked)["points"]) == len(alone["points"])  # so they came from summaries


def test_nothing_counts_twice_where_the_summaries_end(db):
    path, s = db
    done = T0 + 2 * HOUR
    for ts in (done - 1, done, done + 1):
        s.add_battery("battery", bat(ts))
    summarise(s, path, "battery", "battery", T0, done)
    for start in (T0, done - 1, done):
        got = ask(path, "battery", "battery", ["soc"], start, start + 4 * HOUR, 1)
        assert [p["n"] for p in got["points"]] == [3 if start < done else 2]


def test_the_newest_part_is_there(db):
    path, s = db
    for minute in range(0, 200):
        s.add_battery("battery", bat(T0 + 60 * minute, soc=minute % 100))
    summarise(s, path, "battery", "battery", T0, T0 + 2 * HOUR)
    end = T0 + 199 * 60
    got = ask(path, "battery", "battery", ["soc"], end - 100 * HOUR, end, 100)
    assert sum(p["n"] for p in got["points"]) == 200
    assert got["points"][-1]["soc"]["max"] == 99


def test_a_late_reading_is_seen_before_its_hour_is_summarised_again(db):
    path, s = db
    for hour in range(4):
        s.add_battery("battery", bat(T0 + hour * HOUR + 60, soc=50))
    summarise(s, path, "battery", "battery", T0, T0 + 4 * HOUR)
    s.add_battery("battery", dataclasses.replace(
        bat(T0 + HOUR + 600, soc=90), charge_mos_on=False))
    assert s.hours_to_redo("battery") == [T0 + HOUR]
    keys = ["soc", "charge_mos_on"]
    got = ask(path, "battery", "battery", keys, T0, T0 + 4 * HOUR, 4)["points"]
    assert [p["n"] for p in got] == [1, 2, 1, 1]
    assert got[1]["soc"] == {"avg": 70.0, "min": 50, "max": 90}
    assert got[1]["charge_mos_on"] == {"avg": 0, "min": 0, "max": 1}
    # part of that hour only, at either end
    [p] = ask(path, "battery", "battery", ["soc"], T0 + HOUR + 300, T0 + HOUR + 300 + HOUR,
              1)["points"]
    assert (p["n"], p["soc"]["max"]) == (2, 90)  # that reading, and the next hour
    drop_readings(s, T0 + 4 * HOUR)
    got = ask(path, "battery", "battery", keys, T0, T0 + 4 * HOUR, 4)["points"]
    assert [p["ts"] for p in got] == [T0, T0 + 2 * HOUR, T0 + 3 * HOUR]


def test_a_reading_at_the_start_of_an_hour_is_not_taken_for_a_summary(db):
    # the last value of a stepped field is looked up by its time
    path, s = db
    s.add_battery("battery", dataclasses.replace(bat(T0), charge_mos_on=True))
    s.add_battery("battery", dataclasses.replace(bat(T0 + 5), charge_mos_on=False))
    asked = (path, "battery", "battery", ["charge_mos_on"], T0, T0 + HOUR, 1)
    summarise(s, path, "battery", "battery", T0, T0 + HOUR)
    assert ask(*asked)["points"][0]["charge_mos_on"]["avg"] == 0
    s._db.execute("DELETE FROM battery WHERE ts = ?", (T0 + 5,))
    s._db.execute("INSERT INTO hourly_redo VALUES ('battery', ?)", (T0,))
    s._db.commit()
    assert ask(*asked)["points"][0]["charge_mos_on"]["avg"] == 1


def test_short_buckets_use_summaries_only_before_the_oldest_reading(db):
    path, s = db
    for minute in range(0, 6 * 60, 5):
        s.add_battery("battery", bat(T0 + 60 * minute))
    summarise(s, path, "battery", "battery", T0, T0 + 6 * HOUR)
    asked = (path, "battery", "battery", ["soc"], T0, T0 + 6 * HOUR, 36)
    assert [p["n"] for p in ask(*asked)["points"]] == [2] * 36
    with s._db:
        s._prune_battery("battery", T0 + 2 * HOUR + 1200)  # as earlier versions did
    got = ask(*asked)["points"]
    # the hour in which pruning stopped is summarised as a whole
    assert [(p["ts"] - T0, p["n"]) for p in got] == [
        (0, 12), (HOUR, 12), (2 * HOUR, 12), *((3 * HOUR + 600 * i, 2) for i in range(18))]


def test_a_reading_dated_long_ago_does_not_hide_the_summaries(db):
    path, s = db
    for hour in range(5):
        s.add_battery("battery", bat(T0 + hour * HOUR + 1))
    summarise(s, path, "battery", "battery", T0, T0 + 5 * HOUR)
    s.prune(T0 + 3 * HOUR + 90 * DAY)
    s.add_battery("battery", bat(T0 - 50 * DAY), clock_ok=False)
    for points in (5, 50):
        got = ask(path, "battery", "battery", ["soc"], T0, T0 + 5 * HOUR, points)
        assert [p["n"] for p in got["points"]] == [1] * 5


@pytest.mark.parametrize("change", ["other fields", "no progress"])
def test_readings_are_used_while_there_are_no_summaries_of_these_fields(db, change):
    path, s = db
    for hour in range(3):
        s.add_battery("battery", bat(T0 + hour * HOUR, soc=40))
    summarise(s, path, "battery", "battery", T0, T0 + 3 * HOUR)
    with s._db:
        s._db.execute("UPDATE hourly SET avg = 0, min = 0, max = 0")
        s._db.execute("UPDATE hourly_progress SET fields = 'other'" if change == "other fields"
                      else "DELETE FROM hourly_progress")
    got = ask(path, "battery", "battery", ["soc"], T0, T0 + 3 * HOUR, 1)
    assert got["points"] == [{"ts": T0, "n": 3, "soc": {"avg": 40.0, "min": 40, "max": 40}}]


def test_a_missing_average_is_missing_not_zero(db):
    path, s = db
    old = [("cell_temp_c", T0, 5, None, 5.0, 15.0), ("soc", T0, 5, 50.0, 40, 60),
           ("cell_temp_c", T0 + HOUR, 60, 11.0, 10.0, 12.0), ("soc", T0 + HOUR, 60, 50.0, 50, 50)]
    s.add_hourly("battery", old, T0 + 2 * HOUR, rollup.signature(DECLARED["battery"]))
    keys = ["cell_temp_c", "soc"]
    first, second = ask(path, "battery", "battery", keys, T0, T0 + 2 * HOUR, 2)["points"]
    assert first["cell_temp_c"] == {"avg": None, "min": 5.0, "max": 15.0}
    [both] = ask(path, "battery", "battery", keys, T0, T0 + 2 * HOUR, 1)["points"]
    assert both["cell_temp_c"] == {"avg": 11.0, "min": 5.0, "max": 15.0} and both["n"] == 65


def test_a_field_without_a_value_does_not_count_in_n(db):
    path, s = db
    s.add_hourly("battery", [("soc", T0, 60, 50.0, 40, 60), ("cell_temp_1", T0, 7, 9.0, 9.0, 9.0)],
                 T0 + HOUR, rollup.signature(DECLARED["battery"]))
    [p] = ask(path, "battery", "battery", ["cell_temp_1", "soc", "cell_2"], T0, T0 + HOUR,
              1)["points"]
    assert p["n"] == 60 and set(p) == {"ts", "n", "soc", "cell_temp_1"}


def test_a_year_reads_no_readings_that_are_summarised(db):
    path, s = db
    end = T0 + 365 * DAY
    rows = [(f.key, T0 + hour * HOUR, 60, 1.0, 0.0, 2.0)
            for f in DECLARED["battery"][:3] for hour in range(365 * 24 - 1)]
    s.add_hourly("battery", rows, end - HOUR, rollup.signature(DECLARED["battery"]))
    # each of these would fail the query if it were looked at: it is not JSON
    s._db.executemany(
        "INSERT INTO battery (device, ts, soc, voltage, current, cell_voltages, remaining_ah, "
        "full_ah, design_ah, cycles, charge_mos_on, discharge_mos_on, protections, faults, "
        "warnings) VALUES ('battery',?,50,13.2,0,'broken',50,100,100,7,1,1,'','','')",
        [(T0 + day * DAY + 5,) for day in range(365)])
    s._db.commit()
    s.add_battery("battery", bat(end - 60))
    got = ask(path, "battery", "battery", ["soc", "cell_2"], T0, end, 500)
    assert len(got["points"]) == 500 and got["points"][-1]["cell_2"]["avg"] == 3.31
    with pytest.raises(sqlite3.OperationalError):  # so does a short time, which reads them
        ask(path, "battery", "battery", ["cell_2"], T0, T0 + DAY, 500)


def test_only_so_much_that_is_not_summarised_is_read(db):
    path, s = db
    end = T0 + 100 * DAY
    for day in range(100):
        s.add_battery("battery", bat(T0 + day * DAY + 5))
    s.add_battery("battery", bat(end))

    def points():
        got = ask(path, "battery", "battery", ["soc"], T0, end, 100)
        return {round((p["ts"] - T0) / DAY) for p in got["points"]}, got["not_summarised"]

    unread = end - RAW_MAX_S
    assert RAW_MAX_S == 31 * DAY
    assert points() == (set(range(69, 100)), {"from": T0 + 5, "to": unread})
    summarise(s, path, "battery", "battery", T0, T0 + 40 * DAY)  # it is getting there
    assert points() == ({*range(40), *range(69, 100)}, {"from": T0 + 40 * DAY + 5, "to": unread})
    summarise(s, path, "battery", "battery", T0 + 40 * DAY, T0 + 69 * DAY)
    assert points() == (set(range(100)), None)
    # a range of a month needs no summaries
    got = ask(path, "battery", "battery", ["soc"], T0, T0 + 31 * DAY, 31)
    assert len(got["points"]) == 31 and got["not_summarised"] is None


@pytest.mark.parametrize("points", [2, 40])
def test_summaries_of_pruning_that_are_not_taken_over_yet_are_told(db, points):
    path, s = db
    for hour in range(4):
        s.add_battery("battery", bat(T0 + hour * HOUR + 5))
    s.prune(T0 + 2 * HOUR + 90 * DAY)
    asked = (path, "battery", "battery", ["soc"], T0, T0 + 4 * HOUR, points)
    got = ask(*asked)
    assert got["not_summarised"] == {"from": T0, "to": T0 + 2 * HOUR}
    assert sum(p["n"] for p in got["points"]) == 2
    assert ask(*asked[:4], T0 + 2 * HOUR, T0 + 4 * HOUR)["not_summarised"] is None
    take_over(s, path, "battery", "battery")
    got = ask(*asked)
    assert got["not_summarised"] is None and sum(p["n"] for p in got["points"]) == 4


def test_a_time_without_readings_is_not_one_without_summaries(db):
    path, s = db
    s.add_battery("battery", bat(T0))
    summarise(s, path, "battery", "battery", T0, T0 + HOUR)
    s.add_battery("battery", bat(T0 + 100 * DAY))  # the service was off
    got = ask(path, "battery", "battery", ["soc"], T0, T0 + 100 * DAY, 100)
    assert got["not_summarised"] is None and len(got["points"]) == 2
