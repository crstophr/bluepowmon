"""Readings over a time range, averaged into a limited number of points.

Each call opens its own read-only connection, so it can run in a thread while
the service keeps writing through :class:`bluepowmon.store.Store`.
"""
from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path

BATTERY_FIELDS: tuple[str, ...] = (
    "soc", "voltage", "current", "cell_temp_c", "mos_temp_c", "pcb_temp_c",
    "remaining_ah", "full_ah", "cell_min", "cell_max", "cell_spread",
)
CHARGER_FIELDS: tuple[str, ...] = (
    "battery_voltage", "charge_current", "controller_temp_c", "battery_temp_c",
    "alternator_voltage", "alternator_current", "pv_voltage", "pv_current",
)
STOP_CHECK_STEPS = 10_000  # SQLite instructions between two looks at ``stop``
# the kind is also the name of its detail table
_FIELDS = {"battery": BATTERY_FIELDS, "charger": CHARGER_FIELDS}

# fields that are not a column of the detail table
_DERIVED = {
    "cell_min": "(SELECT MIN(value) FROM json_each(cell_voltages))",
    "cell_max": "(SELECT MAX(value) FROM json_each(cell_voltages))",
    "cell_spread": "(SELECT MAX(value) - MIN(value) FROM json_each(cell_voltages))",
}

# what the hourly tables still hold of a field: avg, min, max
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


def _sql(kind: str, fields: Sequence[str]) -> str:
    """One statement, so a prune during the query cannot count a reading twice.

    ``kind`` and ``fields`` are interpolated: they must have been checked.
    """
    raw = "".join(f", {_DERIVED.get(f, f)} AS v{i}" for i, f in enumerate(fields))
    detail = "".join(f", v{i} AS a{i}, v{i} AS lo{i}, v{i} AS hi{i}" for i in range(len(fields)))
    hourly = ""
    for i, field in enumerate(fields):
        avg, low, high = _HOURLY[kind].get(field, ("NULL", "NULL", "NULL"))
        hourly += f", {avg} AS a{i}, {low} AS lo{i}, {high} AS hi{i}"
    # * 1.0: SQLite divides two integer sums as integers
    totals = "".join(
        f", SUM(a{i} * n) * 1.0 / SUM(CASE WHEN a{i} IS NOT NULL THEN n END)"
        f", MIN(lo{i}), MAX(hi{i})"
        for i in range(len(fields))
    )
    return (
        "SELECT MAX(0, MIN(:last, CAST((ts - :start) / :bucket AS INTEGER))) AS b, SUM(n)"
        f"{totals} FROM ("
        # LIMIT -1 stops SQLite flattening this, which would parse the cell
        # voltages once for each of avg, min and max
        f"SELECT ts, 1 AS n{detail} FROM (SELECT ts{raw} FROM {kind} "
        f"{_where('ts BETWEEN :start AND :end')} LIMIT -1) "
        f"UNION ALL SELECT hour, n{hourly} FROM {kind}_hourly "
        f"{_where('hour > :start - 3600 AND hour <= :end')}"
        ") GROUP BY b ORDER BY b"
    )


def query_history(
    db_path: str, device: str, kind: str, fields: Sequence[str], start: float, end: float,
    max_points: int = 200, stop: Callable[[], bool] = lambda: False,
) -> dict[str, object]:
    """``fields`` of one device between ``start`` and ``end`` (both included).

    ``kind`` is the device's, "battery" or "charger". A name without readings of
    that kind gives no points; whether it exists is for the caller to know.

    A point holds ``ts`` (start of its bucket), ``n`` (readings in it) and
    avg/min/max of each field that has data. Pruned readings survive only as
    hourly summaries, which lack some fields and statistics (None).

    ``stop`` is asked all the time; when it says True, the query ends at once with
    sqlite3.OperationalError.
    """
    if kind not in _FIELDS:
        raise ValueError(f"unknown device kind {kind!r}; use one of {', '.join(_FIELDS)}")
    allowed = _FIELDS[kind]
    unknown = [f for f in fields if f not in allowed]
    if unknown:
        raise ValueError(f"unknown {kind} field {unknown[0]!r}; use one of {', '.join(allowed)}")
    if not (math.isfinite(start) and math.isfinite(end) and end > start):
        raise ValueError("end must be after start")
    if not 1 <= max_points <= 500:
        raise ValueError("max_points must be from 1 to 500")
    fields = tuple(dict.fromkeys(fields))
    bucket_s = (end - start) / max_points
    params = {"device": device, "start": start, "end": end, "bucket": bucket_s,
              "last": max_points - 1}
    # as_uri() escapes characters such as # and ? that would end the path
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.set_progress_handler(stop, STOP_CHECK_STEPS)
        rows = db.execute(_sql(kind, fields), params).fetchall()
    points = []
    for row in rows:
        point: dict[str, object] = {"ts": start + row[0] * bucket_s, "n": row[1]}
        for i, field in enumerate(fields):
            avg, low, high = row[2 + 3 * i:5 + 3 * i]
            if (avg, low, high) != (None, None, None):
                point[field] = {"avg": avg, "min": low, "max": high}
        points.append(point)
    return {"device": device, "start": start, "end": end, "bucket_s": bucket_s, "points": points}
