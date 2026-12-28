"""Readings over a time range, averaged into a limited number of points.

Points of an hour or more are made from the hourly summaries (see rollup.py) where there
are any, so a chart of a year does not read every reading.

Each call opens its own read-only connection, so it can run in a thread while
the service keeps writing through :class:`bluepowmon.store.Store`.
"""
from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import NamedTuple

from bluepowmon.drivers import Field, check_fields
from bluepowmon.rollup import read_only, signature, value_sql
from bluepowmon.store import HOUR_S, hour_of

# Of the time that is not summarised yet, at most so much is read, the newest; a year would
# take a small Pi a minute. Points of less than an hour cover less than this in any case
RAW_MAX_S = 31 * 86400
_KINDS = ("battery", "charger")  # each is also the name of its detail table


class Sources(NamedTuple):
    """Which hours are taken from the summaries, and which from the readings."""
    split: int  # the hours before this from the summaries...
    redo_from: int  # ...except those from here on that have got another reading since
    raw_from: float  # the readings from here on
    left_out: tuple[float, float] | None  # from when to when there is data that is not used


def sources(db: sqlite3.Connection, device: str, kind: str, declared: Sequence[Field],
            start: float, end: float, bucket_s: float) -> Sources:
    """A few steps in the indexes. ``db`` must be in the transaction of the query itself."""
    done_to, fields = db.execute("SELECT done_to, fields FROM hourly_progress WHERE device = ?",
                                 (device,)).fetchone() or (0, None)
    pruned = db.execute(f"SELECT MAX(hour) FROM {kind}_hourly WHERE device = ?",
                        (device,)).fetchone()[0]
    # as Store.intact_from: before this, readings have been removed
    intact = 0 if pruned is None else pruned + HOUR_S
    # rounded: 500 hours in 500 points can be a little less than an hour each
    if round(bucket_s, 3) >= HOUR_S and fields == signature(declared):
        split, redo_from = done_to, min(intact, done_to)
    else:  # summaries only where there is nothing better
        oldest = db.execute(f"SELECT MIN(ts) FROM {kind} WHERE device = ?",
                            (device,)).fetchone()[0]
        # an older reading than those removed is there only because of a wrong clock
        split = done_to if oldest is None else min(done_to, max(intact, hour_of(oldest)))
        redo_from = split
    begin = max(start, split)
    raw_from = max(begin, end - RAW_MAX_S)
    left_out = []
    if raw_from > begin:
        left_out.append((db.execute(
            f"SELECT MIN(ts) FROM {kind} WHERE device = ? AND ts >= ? AND ts < ?",
            (device, begin, raw_from)).fetchone()[0], raw_from))
    # what pruning kept, before the Keeper has taken it over
    left_out.append((db.execute(
        f"SELECT MIN(hour) FROM {kind}_hourly WHERE device = ? AND hour >= ? AND hour > ? "
        "AND hour <= ?", (device, done_to, start - HOUR_S, end)).fetchone()[0], intact))
    left_out = [(first, to) for first, to in left_out if first is not None]
    return Sources(split, redo_from, raw_from, (
        min(first for first, _ in left_out), max(to for _, to in left_out)) if left_out else None)


def _sql(kind: str, fields: Sequence[Field], declared: Mapping[str, Field]) -> str:
    """``kind``, ``fields`` and ``declared`` are interpolated: they must have been checked.
    The key of field i is the parameter k<i>."""
    raw = detail = hourly = totals = picked = ""
    redo = ("SELECT hour FROM hourly_redo WHERE device = :device "
            "AND hour >= :redo_from AND hour < :split")
    summarised = f"device = :device AND hour < :split AND hour NOT IN ({redo})"
    for i, field in enumerate(fields):
        value = value_sql(field, declared)
        raw += f", {value} AS v{i}"
        detail += f", 1 AS w{i}, v{i} AS a{i}, v{i} AS lo{i}, v{i} AS hi{i}"
        for column, name in (("n", "w"), ("avg", "a"), ("min", "lo"), ("max", "hi")):
            hourly += f", MAX(CASE WHEN field = :k{i} THEN {column} END) AS {name}{i}"
        if field.stepped:
            # the time of the last value in the bucket; the value is looked up there
            totals += f", MAX(CASE WHEN a{i} IS NOT NULL THEN ts END) AS x{i}"
            picked += (f", COALESCE((SELECT avg FROM hourly WHERE field = :k{i} "
                       f"AND hour = g.x{i} AND {summarised}), "
                       f"(SELECT {value} FROM {kind} WHERE device = :device AND ts = g.x{i}))")
        else:
            # * 1.0: SQLite divides two integer sums as integers
            totals += (f", SUM(a{i} * w{i}) * 1.0 / "
                       f"SUM(CASE WHEN a{i} IS NOT NULL THEN w{i} END) AS x{i}")
            picked += f", g.x{i}"
        totals += f", MIN(lo{i}) AS lo{i}, MAX(hi{i}) AS hi{i}"
        picked += f", g.lo{i}, g.hi{i}"
    keys = ", ".join(f":k{i}" for i in range(len(fields)))
    overlapping = "hour > :start - 3600 AND hour <= :end"
    return (
        f"SELECT g.b, g.n{picked} FROM ("
        "SELECT MAX(0, MIN(:last, CAST((ts - :start) / :bucket AS INTEGER))) AS b, "
        f"SUM(n) AS n{totals} FROM ("
        # LIMIT -1 stops SQLite flattening this, which would parse the JSON
        # once for each of avg, min and max
        f"SELECT ts, 1 AS n{detail} FROM (SELECT ts{raw} FROM {kind} "
        "WHERE device = :device AND ts BETWEEN :raw_from AND :end "
        f"UNION ALL SELECT ts{raw} FROM ({redo} AND {overlapping}) AS redo CROSS JOIN {kind} "
        "WHERE device = :device AND ts >= MAX(redo.hour, :start) AND ts < redo.hour + 3600 "
        "AND ts <= :end LIMIT -1) "
        f"UNION ALL SELECT hour, MAX(n){hourly} FROM hourly "
        f"WHERE {summarised} AND field IN ({keys}) AND {overlapping} GROUP BY hour"
        ") GROUP BY b) AS g ORDER BY g.b"
    )


def _truncated_before(db: sqlite3.Connection, device: str, kind: str, fields: Sequence[Field],
                      start: float) -> float | None:
    oldest = db.execute(f"SELECT MIN(ts) FROM {kind} WHERE device = ?", (device,)).fetchone()[0]
    if oldest is None or start >= oldest:
        return None
    older = "SELECT 1 FROM hourly WHERE device = ? AND field = ? AND hour < ? LIMIT 1"
    if all(db.execute(older, (device, f.key, hour_of(oldest))).fetchone() for f in fields):
        return None
    return oldest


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

    A point holds ``ts`` (start of its bucket), ``n`` (readings in it, about) and
    avg/min/max of each field that has data; for a stepped field avg is the last
    value. A summarised hour belongs to the bucket in which it begins. Summaries from
    before there were any of all fields lack most of them and some statistics (None).

    If a field has no summary from before the oldest reading and the range starts before
    that, ``truncated_before`` is the time of that reading, else None. ``not_summarised``
    is None, or the time ("from", "to") that is left out until the Keeper has got there: its
    readings have no summaries yet and are too many to read (see RAW_MAX_S), or are gone.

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
    # one transaction: what is summarised or pruned meanwhile cannot count twice
    with read_only(db_path, stop) as db:
        split, redo_from, raw_from, left_out = sources(
            db, device, kind, all_fields, start, end, bucket_s)
        rows = db.execute(_sql(kind, wanted, declared), {
            "device": device, "start": start, "end": end, "bucket": bucket_s,
            "last": max_points - 1, "split": split, "redo_from": redo_from,
            "raw_from": raw_from, **{f"k{i}": f.key for i, f in enumerate(wanted)}}).fetchall()
        truncated = _truncated_before(db, device, kind, wanted, start)
    points = []
    for row in rows:
        point: dict[str, object] = {"ts": start + row[0] * bucket_s, "n": row[1]}
        for i, field in enumerate(wanted):
            avg, low, high = row[2 + 3 * i:5 + 3 * i]
            if (avg, low, high) != (None, None, None):
                point[field.key] = {"avg": avg, "min": low, "max": high}
        points.append(point)
    return {"device": device, "start": start, "end": end, "bucket_s": bucket_s, "points": points,
            "truncated_before": truncated,
            "not_summarised": left_out and dict(zip(("from", "to"), left_out, strict=True))}
