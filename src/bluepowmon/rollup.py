"""Hourly summaries of every value a device reports, made from its readings.

They let a chart of a year read some thousand rows instead of every reading. The table
``hourly`` has one row per device, field and hour: the number of values, their average,
lowest and highest. In rows taken over from the summaries of pruning (old_summaries) the
number is that of the readings, with or without a value, and the average or an extreme can
be missing. The values are those that history shows, so scales and products are
applied. For a stepped field the average is the last value of the hour.

The functions here only read, each with a connection of its own, so that they can run in a
thread. The Keeper decides what is due and has the Store write it.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

from bluepowmon.drivers import DERIVED, Field, check_fields
from bluepowmon.store import HOUR_S, hour_of

SETTLE_S = 300  # after its end an hour is complete
SLICE_HOURS = 24  # summarised at a time
OLD_HOURS = 240  # of old summaries, taken over at a time
STOP_CHECK_STEPS = 10_000  # SQLite instructions between two looks at ``stop``
_VERSION = 1  # raise it when the same fields would give other numbers
# the source forms that look through the items of a JSON array
_OVER_ITEMS = {"json_min": "MIN(value)", "json_max": "MAX(value)",
               "json_spread": "MAX(value) - MIN(value)"}
# what the summaries of pruning (battery_hourly, charger_hourly) hold of a column: avg, min, max
_OLD = {
    "battery": {
        "soc": ("soc_avg", "soc_min", "soc_max"),
        "voltage": ("voltage_avg", "voltage_min", "voltage_max"),
        "current": ("current_avg", "current_min", "current_max"),
        "cell_temp_c": ("NULL", "cell_temp_min", "cell_temp_max"),
        "full_ah": ("NULL", "NULL", "full_ah_max"),
    },
    "charger": {
        "battery_voltage": ("voltage_avg", "voltage_min", "voltage_max"),
        "charge_current": ("current_avg", "NULL", "current_max"),
    },
}


def complete_to(now: float) -> int:
    """The start of the first hour that is not complete."""
    return hour_of(now - SETTLE_S)


def signature(fields: Sequence[Field]) -> str:
    """Another one if summaries made before do not fit these fields any more."""
    what = [_VERSION, sorted([f.key, f.source, float(f.scale), f.stepped] for f in fields)]
    return hashlib.sha256(json.dumps(what).encode()).hexdigest()[:16]


@contextmanager
def read_only(db_path: str, stop: Callable[[], bool]) -> Iterator[sqlite3.Connection]:
    """A connection in one transaction. ``stop`` is asked all the time; when it says True,
    the statement ends at once with sqlite3.OperationalError."""
    # as_uri() escapes characters such as # and ? that would end the path
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.set_progress_handler(stop, STOP_CHECK_STEPS)
        db.execute("BEGIN")  # all statements see the database as it was at one time
        yield db


def _derived(form: str, a: str, b: str) -> str:
    """SQL for a field that is made of two others, whose SQL is ``a`` and ``b``."""
    return f"({a}) * ({b})" if form == "product" else f"({a}) * 65536 + ({b})"


def value_sql(field: Field, declared: Mapping[str, Field]) -> str:
    """SQL for the shown value of ``field`` in one reading row."""
    form, *args = field.source
    if form in DERIVED:
        return _derived(form, *(value_sql(declared[key], declared) for key in args))
    column = args[0]
    if form == "column":
        sql = column
    elif form == "json":
        sql = f"json_extract({column}, '{args[1]}')"
    else:
        sql = f"(SELECT {_OVER_ITEMS[form]} FROM json_each({column}))"
    return sql if field.scale == 1 else f"({sql}) * {float(field.scale)!r}"


def _old_sql(kind: str, field: Field) -> tuple[str, str, str] | None:
    """SQL for avg, min and max of ``field`` in a summary of pruning; None if
    not held."""
    if field.stepped or field.source[0] != "column":
        return None
    stored = _OLD[kind].get(field.source[1])
    if stored is None or field.scale == 1:
        return stored
    avg, low, high = (c if c == "NULL" else f"{c} * {float(field.scale)!r}" for c in stored)
    return (avg, high, low) if field.scale < 0 else (avg, low, high)


def _values(kind: str, fields: Sequence[Field], times: str) -> str:
    """A subquery with ts and the shown value of each field, v0, v1, ..., of some readings
    of one device, those that the SQL ``times`` picks. NULL for what is not a number."""
    index = {f.key: i for i, f in enumerate(fields)}

    def number(i: int) -> str:
        field = fields[i]
        if field.source[0] in DERIVED:
            return _derived(field.source[0], *(number(index[key]) for key in field.source[1:]))
        scale = "" if field.scale == 1 else f" * {float(field.scale)!r}"
        return f"CASE WHEN typeof(r{i}) IN ('integer', 'real') THEN r{i}{scale} END"

    # unscaled: a text times a number would be a number
    raw = "".join(f", {value_sql(replace(f, scale=1.0), {})} AS r{i}"
                  for i, f in enumerate(fields) if f.source[0] not in DERIVED)
    shown = "".join(f", {number(i)} AS v{i}" for i in range(len(fields)))
    # LIMIT -1 stops SQLite flattening these, which would look every value up several times
    return (f"(SELECT ts{shown} FROM (SELECT ts{raw} FROM {kind} "
            f"WHERE device = ? AND {times} LIMIT -1) LIMIT -1)")


def summarise(db_path: str, kind: str, device: str, fields: Sequence[Field],
              start: int, end: int, stop: Callable[[], bool]) -> list[tuple]:
    """Rows for ``hourly``, without the device: field, hour, n, avg, min, max, from the
    readings with start <= ts < end; both are whole hours. ``kind`` is the device's, "battery"
    or "charger"; ``fields`` are all that its driver declares. A field without a number in an
    hour has no row.

    ``stop`` is asked all the time; when it says True, this ends at once with
    sqlite3.OperationalError."""
    check_fields(fields)  # they are put into the SQL
    if not fields:
        return []
    picked = ""
    for i, field in enumerate(fields):
        # of a stepped field the time of the last value, which is looked up there
        avg = f"MAX(CASE WHEN v{i} IS NOT NULL THEN ts END)" if field.stepped else f"AVG(v{i})"
        picked += f", COUNT(v{i}), {avg}, MIN(v{i}), MAX(v{i})"
    with read_only(db_path, stop) as db:
        hours = db.execute(
            f"SELECT CAST(ts / {HOUR_S} AS INTEGER) * {HOUR_S} AS h{picked} "
            f"FROM {_values(kind, fields, 'ts >= ? AND ts < ?')} GROUP BY h",
            (device, start, end)).fetchall()
        found = [(i, hour[0], *hour[1 + 4 * i:5 + 4 * i])
                 for hour in hours for i in range(len(fields)) if hour[1 + 4 * i]]
        times = sorted({row[3] for row in found if fields[row[0]].stepped})
        marks = ", ".join("?" * len(times))
        last = {row[0]: row[1:] for row in db.execute(
            f"SELECT * FROM {_values(kind, fields, f'ts IN ({marks})')}", (device, *times))}
    return [(fields[i].key, hour, n, last[avg][i] if fields[i].stepped else avg, low, high)
            for i, hour, n, avg, low, high in found]


def old_summaries(db_path: str, kind: str, device: str, fields: Sequence[Field],
                  start: int, end: int, stop: Callable[[], bool]) -> tuple[list[tuple], int]:
    """What pruning has kept of the hours start <= hour < end, in the form of summarise, but
    of at most OLD_HOURS; and up to where that is all."""
    check_fields(fields)
    held = [(f.key, sql) for f in fields if (sql := _old_sql(kind, f)) is not None]
    picked = "".join(f", {part}" for _, sql in held for part in sql)
    with read_only(db_path, stop) as db:
        hours = db.execute(
            f"SELECT hour, n{picked} FROM {kind}_hourly "
            "WHERE device = ? AND hour >= ? AND hour < ? ORDER BY hour LIMIT ?",
            (device, start, end, OLD_HOURS)).fetchall()
    rows = [(key, hour[0], hour[1], *values) for hour in hours for i, (key, _) in enumerate(held)
            if (values := hour[2 + 3 * i:5 + 3 * i]) != (None, None, None)]
    return rows, end if len(hours) < OLD_HOURS else hours[-1][0] + HOUR_S
