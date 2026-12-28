"""Hourly summaries, as numbers: they must be those that history shows for the same hour."""
import dataclasses
import random
import sqlite3
from contextlib import closing

import pytest
from test_history import DECLARED, HOUR, T0, bat, chg, field

from bluepowmon.history import query_history
from bluepowmon.rollup import complete_to, old_summaries, signature, summarise
from bluepowmon.store import Store


def never():
    return False


@pytest.fixture
def db(tmp_path):
    store = Store(str(tmp_path / "x #1.db"))  # a name that an URI must escape
    store.path = str(tmp_path / "x #1.db")
    yield store
    store.close()


def irregular(count=2 * HOUR, seed=1):
    """Times of readings in two hours, among them the first moment of each."""
    times = random.Random(seed).sample(range(1, count), 70)
    return [T0, T0 + HOUR, *(T0 + t + 0.25 for t in times)]


def by_key(rows):
    return {(key, hour): values for key, hour, *values in rows}


def compare(path, kind, fields, declared=None):
    """The rows for the two hours, which must be the points that history gives for them."""
    declared = declared or fields
    rows = by_key(summarise(path, kind, kind, fields, T0, T0 + 2 * HOUR, never))
    expected = {}
    for hour in (T0, T0 + HOUR):
        # BETWEEN takes both ends, so the last moment of the hour
        got = query_history(path, kind, kind, fields, declared, hour, hour + HOUR - 0.001, 1)
        for point in got["points"]:
            for key, value in point.items():
                if isinstance(value, dict):
                    expected[key, hour] = [value["avg"], value["min"], value["max"]]
    assert {k: v[1:] for k, v in rows.items()} == {k: pytest.approx(v) for k, v in expected.items()}
    return rows


def test_every_declared_battery_value_is_as_history_shows_it(db):
    rng = random.Random(2)
    for ts in irregular():
        cells = tuple(round(rng.uniform(3.2, 3.4), 3) for _ in range(4))
        details = {"warning": {"battery_mode": rng.choice([1, 2]), "cell_states": [0, 1, 0, 0]},
                   "analog": {"cell_temperatures": [rng.uniform(10, 20)]}}
        db.add_battery("battery", dataclasses.replace(
            bat(ts, soc=rng.randrange(100), cells=cells), voltage=rng.uniform(12, 14),
            current=rng.uniform(-9, 9), details=details, charge_mos_on=rng.random() < 0.5))
    rows = compare(db.path, "battery", DECLARED["battery"])
    keys = {key for key, _ in rows}
    # a column, a product, per cell, over the cells, a JSON value, stepped ones
    assert keys >= {"soc", "power", "cell_3", "cell_spread", "cell_temp_1", "charge_mos_on",
                    "warning_battery_mode"}
    assert "pcb_temp_c" not in keys and "cell_temp_2" not in keys  # never had a value


def test_every_declared_charger_value_is_as_history_shows_it(db):
    rng = random.Random(3)
    for ts in irregular():
        db.add_charger("charger", dataclasses.replace(
            chg(ts, v=rng.uniform(12, 14), a=rng.uniform(0, 30)),
            charging_state=rng.choice([0, 2, 5]),
            registers=tuple(rng.randrange(200) for _ in range(37))))
    rows = compare(db.path, "charger", DECLARED["charger"])
    assert {key for key, _ in rows} >= {"output_power", "min_battery_voltage_today",
                                        "charging_state", "register_36"}


def test_scaled_factors_of_a_product(db):
    fields = (field("a", "json", "registers", "$[0]", scale=0.1),
              field("b", "column", "charge_current", scale=-2.0),
              field("ab", "product", "a", "b"))
    for ts in irregular():
        db.add_charger("charger", dataclasses.replace(chg(ts, a=ts % 7), registers=(int(ts) % 90,)))
    assert len(compare(db.path, "charger", fields)) == 6


def test_two_words_make_one_number(db):
    fields = (field("high", "json", "registers", "$[0]"), field("low", "json", "registers", "$[1]"),
              field("both", "words", "high", "low"))
    for ts in irregular():
        db.add_charger("charger", dataclasses.replace(
            chg(ts), registers=(1, 18_000 + int(ts) % 90)))
    rows = compare(db.path, "charger", fields)
    assert rows["both", T0][2] >= 65536 + 18_000


def test_the_number_of_values_and_the_last_one_of_a_stepped_field(db):
    fields = DECLARED["battery"]
    for minute, temp, on in ((0, 10.0, True), (20, None, True), (59, 20.0, False), (60, 1.0, True)):
        db.add_battery("battery", dataclasses.replace(
            bat(T0 + minute * 60, temp=temp), charge_mos_on=on))
    db.add_battery("other", bat(T0 + 5, temp=-40.0))
    rows = by_key(summarise(db.path, "battery", "battery", fields, T0, T0 + HOUR, never))
    assert rows["cell_temp_c", T0] == [2, 15.0, 10.0, 20.0]
    assert rows["charge_mos_on", T0] == [3, 0, 0, 1]
    assert {hour for _, hour in rows} == {T0}  # not the next hour


def test_the_last_value_of_a_stepped_field_is_not_the_last_reading(db):
    mode = field("mode", "json", "details", "$.m", stepped=True)
    for second, details in ((1, {"m": 3}), (2, {"m": 7}), (3, {}), (4, {"m": "text"})):
        db.add_battery("battery", dataclasses.replace(bat(T0 + second), details=details))
    assert summarise(db.path, "battery", "battery", (mode,), T0, T0 + HOUR, never) == [
        ("mode", T0, 2, 7, 3, 7)]


def test_text_is_skipped_also_with_a_scale_or_in_a_product(db):
    fields = (field("a", "json", "details", '$."x{1}"'),  # braces are allowed
              field("b", "json", "details", '$."x{1}"', scale=0.1),
              field("c", "column", "soc"), field("d", "product", "b", "c"))
    db.add_battery("battery", dataclasses.replace(bat(T0 + 1), details={"x{1}": "12"}))
    db.add_battery("battery", dataclasses.replace(bat(T0 + 2, soc=50), details={"x{1}": 10}))
    rows = by_key(summarise(db.path, "battery", "battery", fields, T0, T0 + HOUR, never))
    assert rows == {("a", T0): [1, 10, 10, 10], ("b", T0): [1, 1, 1, 1],
                    ("c", T0): [2, 50, 50, 50], ("d", T0): [1, 50, 50, 50]}


def test_no_readings_and_no_fields(db):
    assert summarise(db.path, "battery", "battery", DECLARED["battery"], T0, T0 + HOUR,
                     never) == []
    db.add_battery("battery", bat(T0))
    assert summarise(db.path, "battery", "battery", (), T0, T0 + HOUR, never) == []


def test_stop_ends_it(db):
    with closing(sqlite3.connect(db.path)) as raw:
        db.add_battery("battery", bat(T0))
        raw.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000)"
                    " INSERT INTO battery SELECT device, ts + i, soc, voltage, current, "
                    "cell_voltages, cell_temp_c, mos_temp_c, pcb_temp_c, remaining_ah, full_ah, "
                    "design_ah, cycles, charge_mos_on, discharge_mos_on, protections, faults, "
                    "warnings, details FROM battery, n")
        raw.commit()
    asked = []
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        summarise(db.path, "battery", "battery", DECLARED["battery"], T0, T0 + HOUR,
                  lambda: asked.append(1) or True)
    assert len(asked) == 1


def test_the_signature_changes_with_what_changes_the_numbers():
    a, b = field("a", "column", "soc"), field("b", "column", "voltage")
    first = signature((a, b))
    assert signature((b, a)) == first
    assert signature((dataclasses.replace(a, title="T", unit="V", group="H", overview=True),
                      b)) == first
    for other in ((a,), (dataclasses.replace(a, key="c"), b),
                  (dataclasses.replace(a, source=("column", "current")), b),
                  (dataclasses.replace(a, scale=0.1), b),
                  (dataclasses.replace(a, stepped=True), b)):
        assert signature(other) != first


def test_an_hour_is_complete_five_minutes_after_its_end():
    assert complete_to(T0 + HOUR + 299) == T0
    assert complete_to(T0 + HOUR + 300) == T0 + HOUR


def test_old_summaries_come_in_pieces(db, monkeypatch):
    monkeypatch.setattr("bluepowmon.rollup.OLD_HOURS", 2)
    fields = (field("soc", "column", "soc", scale=2.0), field("cap", "column", "full_ah"),
              field("power", "column", "remaining_ah"), field("low", "json_min", "cell_voltages"))
    for hour in (0, 1, 5):
        for soc in (10, 20):
            db.add_battery("battery", bat(T0 + hour * HOUR + soc, soc=soc))
    db.prune(T0 + 200 * 86400)

    def ask(start, end):
        return old_summaries(db.path, "battery", "battery", fields, start, end, never)

    rows, done = ask(0, T0 + 9 * HOUR)
    assert rows == [("soc", T0, 2, 30.0, 20.0, 40.0), ("cap", T0, 2, None, None, 100.0),
                    ("soc", T0 + HOUR, 2, 30.0, 20.0, 40.0),
                    ("cap", T0 + HOUR, 2, None, None, 100.0)]
    assert done == T0 + 2 * HOUR
    rows, done = ask(done, T0 + 9 * HOUR)
    assert [r[1] for r in rows] == [T0 + 5 * HOUR] * 2 and done == T0 + 9 * HOUR
    assert ask(T0 + 2 * HOUR, T0 + 5 * HOUR) == ([], T0 + 5 * HOUR)
