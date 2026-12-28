"""Readings over a time range, averaged into a limited number of points.

Each call opens its own read-only connection, so it can run in a thread while
the service keeps writing through :class:`bluepowmon.store.Store`.
"""
from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from pathlib import Path

from bluepowmon.drivers import Field, check_fields

STOP_CHECK_STEPS = 10_000  # SQLite instructions between two looks at ``stop``
_KINDS = ("battery", "charger")  # each is also the name of its detail table
# the source forms that look through the items of a JSON array
_OVER_ITEMS = {"json_min": "MIN(value)", "json_max": "MAX(value)",
               "json_spread": "MAX(value) - MIN(value)"}

# what the hourly tables still hold of a column: avg, min, max
_HOURLY = {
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


def _where(time_range: str) -> str:
    """The row filter of the detail and the hourly table."""
    return f"WHERE device = :device AND {time_range}"


def value_sql(field: Field, declared: Mapping[str, Field]) -> str:
    """SQL for the shown value of ``field`` in one reading row."""
    form, *args = field.source
    if form == "product":
        return " * ".join(f"({value_sql(declared[key], declared)})" for key in args)
    column = args[0]
    if form == "column":
        sql = column
    elif form == "json":
        sql = f"json_extract({column}, '{args[1]}')"
    else:
        sql = f"(SELECT {_OVER_ITEMS[form]} FROM json_each({column}))"
    return sql if field.scale == 1 else f"({sql}) * {float(field.scale)!r}"


def hourly_sql(kind: str, field: Field) -> tuple[str, str, str] | None:
    """SQL for avg, min and max of ``field`` in an hourly row; None if not held."""
    if field.stepped or field.source[0] != "column":
        return None
    stored = _HOURLY[kind].get(field.source[1])
    if stored is None or field.scale == 1:
        return stored
    avg, low, high = (c if c == "NULL" else f"{c} * {float(field.scale)!r}" for c in stored)
    return (avg, high, low) if field.scale < 0 else (avg, low, high)


def _sql(kind: str, fields: Sequence[Field], declared: Mapping[str, Field]) -> str:
    """One statement, so a prune during the query cannot count a reading twice.

    ``kind``, ``fields`` and ``declared`` are interpolated: they must have been checked.
    """
    raw = detail = hourly = totals = picked = ""
    for i, field in enumerate(fields):
        value = value_sql(field, declared)
        raw += f", {value} AS v{i}"
        detail += f", v{i} AS a{i}, v{i} AS lo{i}, v{i} AS hi{i}"
        avg, low, high = hourly_sql(kind, field) or ("NULL", "NULL", "NULL")
        hourly += f", {avg} AS a{i}, {low} AS lo{i}, {high} AS hi{i}"
        if field.stepped:
            # the time of the last value in the bucket; the value is looked up there
            totals += f", MAX(CASE WHEN a{i} IS NOT NULL THEN ts END) AS x{i}"
            picked += (f", (SELECT {value} FROM {kind} "
                       f"{_where(f'ts = g.x{i}')})")
        else:
            # * 1.0: SQLite divides two integer sums as integers
            totals += (f", SUM(a{i} * n) * 1.0 / "
                       f"SUM(CASE WHEN a{i} IS NOT NULL THEN n END) AS x{i}")
            picked += f", g.x{i}"
        totals += f", MIN(lo{i}) AS lo{i}, MAX(hi{i}) AS hi{i}"
        picked += f", g.lo{i}, g.hi{i}"
    return (
        f"SELECT g.b, g.n{picked} FROM ("
        "SELECT MAX(0, MIN(:last, CAST((ts - :start) / :bucket AS INTEGER))) AS b, "
        f"SUM(n) AS n{totals} FROM ("
        # LIMIT -1 stops SQLite flattening this, which would parse the JSON
        # once for each of avg, min and max
        f"SELECT ts, 1 AS n{detail} FROM (SELECT ts{raw} FROM {kind} "
        f"{_where('ts BETWEEN :start AND :end')} LIMIT -1) "
        f"UNION ALL SELECT hour, n{hourly} FROM {kind}_hourly "
        f"{_where('hour > :start - 3600 AND hour <= :end')}"
        ") GROUP BY b) AS g ORDER BY g.b"
    )


def query_history(
    db_path: str, device: str, kind: str, fields: Sequence[Field],
    all_fields: Sequence[Field], start: float, end: float, max_points: int = 200,
    stop: Callable[[], bool] = lambda: False,
) -> dict[str, object]:
    """``fields`` of one device between ``start`` and ``end`` (both included).

    ``kind`` is the device's, "battery" or "charger". A name without readings of
    that kind gives no points; whether it exists is for the caller to know.
    ``all_fields`` are those its driver declares: ``fields`` must be among them,
    and products take their factors from them.

    A point holds ``ts`` (start of its bucket), ``n`` (readings in it) and
    avg/min/max of each field that has data; for a stepped field avg is the last
    value. Pruned readings survive only as hourly summaries, which lack most
    fields and some statistics (None). If a field has no hourly summary and the
    range starts before the oldest reading, ``truncated_before`` is the time of
    that reading, else None.

    ``stop`` is asked all the time; when it says True, the query ends at once with
    sqlite3.OperationalError.
    """
    if kind not in _KINDS:
        raise ValueError(f"unknown device kind {kind!r}; use one of {', '.join(_KINDS)}")
    check_fields(all_fields)
    declared = {f.key: f for f in all_fields}
    for field in fields:
        if not isinstance(field, Field) or declared.get(field.key) != field:
            raise ValueError(f"{field!r} is not one of the declared fields")
    # the checked objects, each once
    wanted = [declared[key] for key in dict.fromkeys(f.key for f in fields)]
    if not (math.isfinite(start) and math.isfinite(end) and end > start):
        raise ValueError("end must be after start")
    if not 1 <= max_points <= 500:
        raise ValueError("max_points must be from 1 to 500")
    bucket_s = (end - start) / max_points
    params = {"device": device, "start": start, "end": end, "bucket": bucket_s,
              "last": max_points - 1}
    # as_uri() escapes characters such as # and ? that would end the path
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    oldest = None
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.set_progress_handler(stop, STOP_CHECK_STEPS)
        db.execute("BEGIN")  # both statements see the database as it was at one time
        rows = db.execute(_sql(kind, wanted, declared), params).fetchall()
        if any(hourly_sql(kind, field) is None for field in wanted):
            [oldest] = db.execute(f"SELECT MIN(ts) FROM {kind} WHERE device = ?",
                                  (device,)).fetchone()
    points = []
    for row in rows:
        point: dict[str, object] = {"ts": start + row[0] * bucket_s, "n": row[1]}
        for i, field in enumerate(wanted):
            avg, low, high = row[2 + 3 * i:5 + 3 * i]
            if (avg, low, high) != (None, None, None):
                point[field.key] = {"avg": avg, "min": low, "max": high}
        points.append(point)
    return {"device": device, "start": start, "end": end, "bucket_s": bucket_s, "points": points,
            "truncated_before": oldest if oldest is not None and start < oldest else None}
