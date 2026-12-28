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
from typing import Any, NamedTuple

from bluepowmon.drivers import Field, check_fields
from bluepowmon.rollup import read_only, signature, value_sql
from bluepowmon.store import HOUR_S, hour_of, intact_from

# Of the time that is not summarised yet, at most so much is read, the newest; a year would
# take a small Pi a minute. Points of less than an hour cover less than this in any case
RAW_MAX_S = 31 * 86400
OLDEST_S = 10 * 366 * 86400  # a reading older than this has its time from a wrong clock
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
    intact = intact_from(db, device, hour_of(end) + HOUR_S)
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


# What is known of one field in one bucket: how many values and their sum, or for a stepped
# field the time of the last value and that value; then the lowest and the highest
_Part = tuple[float | None, float | None, float | None, float | None]

_REDO = ("SELECT hour FROM hourly_redo WHERE device = :device "
         "AND hour >= :redo_from AND hour < :split")
_OVERLAPPING = "hour > :start - 3600 AND hour <= :end"
_SUMMARISED = (f"device = :device AND hour < :split AND {_OVERLAPPING} "
               f"AND hour NOT IN ({_REDO})")


def _bucket(ts: str) -> str:
    return f"MAX(0, MIN(:last, CAST(({ts} - :start) / :bucket AS INTEGER)))"


def _readings_sql(kind: str, fields: Sequence[Field], declared: Mapping[str, Field],
                  only_numbers: bool) -> str:
    """Bucket, number of readings, and a _Part for each field. ``kind``, ``fields`` and
    ``declared`` are interpolated: they must have been checked. only_numbers: what is not one
    is no value, as in the summaries. That takes a quarter longer."""
    raw = numbers = totals = picked = ""
    for i, field in enumerate(fields):
        value = value_sql(field, declared)
        raw += f", {value} AS r{i}"
        numbers += (f", CASE WHEN typeof(r{i}) IN ('integer', 'real') THEN r{i} END AS v{i}"
                    if only_numbers else f", r{i} AS v{i}")
        if field.stepped:
            totals += f", MAX(CASE WHEN v{i} IS NOT NULL THEN ts END) AS w{i}"
            picked += (f", w{i}, (SELECT {value} FROM {kind} "
                       f"WHERE device = :device AND ts = g.w{i})")
        else:
            totals += f", COUNT(v{i}) AS w{i}, SUM(v{i}) AS s{i}"
            picked += f", w{i}, s{i}"
        totals += f", MIN(v{i}) AS lo{i}, MAX(v{i}) AS hi{i}"
        picked += f", lo{i}, hi{i}"
    return (
        f"SELECT b, n{picked} FROM (SELECT {_bucket('ts')} AS b, COUNT(*) AS n{totals} "
        # LIMIT -1 stops SQLite flattening this, which would parse the JSON
        # once for each use of a value
        f"FROM (SELECT ts{numbers} FROM (SELECT ts{raw} FROM {kind} "
        "WHERE device = :device AND ts BETWEEN :raw_from AND :end "
        f"UNION ALL SELECT ts{raw} FROM ({_REDO} AND {_OVERLAPPING}) AS redo CROSS JOIN {kind} "
        "WHERE device = :device AND ts >= MAX(redo.hour, :start) AND ts < redo.hour + 3600 "
        "AND ts <= :end LIMIT -1)) GROUP BY b) AS g"
    )


def _summaries_sql(stepped: bool) -> str:
    """Bucket and _Part of the field :key."""
    known = "CASE WHEN avg IS NOT NULL THEN {} END"
    if not stepped:
        return (f"SELECT {_bucket('hour')} AS b, SUM({known.format('n')}), SUM(avg * n), "
                f"MIN(min), MAX(max) FROM hourly WHERE field = :key AND {_SUMMARISED} GROUP BY b")
    return (f"SELECT b, w, (SELECT avg FROM hourly WHERE device = :device AND field = :key "
            f"AND hour = g.w), lo, hi FROM (SELECT {_bucket('hour')} AS b, "
            f"MAX({known.format('hour')}) AS w, MIN(min) AS lo, MAX(max) AS hi "
            f"FROM hourly WHERE field = :key AND {_SUMMARISED} GROUP BY b) AS g")


def _counts_sql(count: int) -> str:
    """Bucket and number of readings: in each hour that of the field with the most values."""
    keys = ", ".join(f":k{i}" for i in range(count))
    return (f"SELECT {_bucket('hour')} AS b, SUM(n) FROM (SELECT hour, MAX(n) AS n FROM hourly "
            f"WHERE field IN ({keys}) AND {_SUMMARISED} GROUP BY hour) GROUP BY b")


def _together(stepped: bool, one: _Part, other: _Part) -> _Part:
    def of(pick: Callable, i: int) -> float | None:
        return pick((p[i] for p in (one, other) if p[i] is not None), default=None)

    if stepped:
        last = max(one, other, key=lambda p: -math.inf if p[0] is None else p[0])
        return last[0], last[1], of(min, 2), of(max, 3)
    return (one[0] or 0) + (other[0] or 0), (one[1] or 0) + (other[1] or 0), of(min, 2), of(max, 3)


def _points(db: sqlite3.Connection, kind: str, fields: Sequence[Field],
            declared: Mapping[str, Field], params: Mapping[str, Any]) -> list[dict[str, object]]:
    """The points in order. Several statements, as one that puts
    many fields side by side costs the square of their number."""
    counts: dict[int, int] = {}
    parts: list[dict[int, _Part]] = [{} for _ in fields]
    rows = db.execute(_readings_sql(kind, fields, declared, False), params).fetchall()
    # to SQLite a text is more than any number, so if there is one it is a highest value
    if any(isinstance(value, str | bytes) for row in rows for value in row):
        rows = db.execute(_readings_sql(kind, fields, declared, True), params).fetchall()
    for b, n, *values in rows:
        counts[b] = n
        for i, found in enumerate(parts):
            found[b] = tuple(values[4 * i:4 * i + 4])
    keys = {f"k{i}": f.key for i, f in enumerate(fields)}
    for b, n in db.execute(_counts_sql(len(fields)), {**params, **keys}):
        counts[b] = counts.get(b, 0) + n
    for field, found in zip(fields, parts, strict=True):
        for b, *part in db.execute(_summaries_sql(field.stepped), {**params, "key": field.key}):
            found[b] = _together(field.stepped, found[b], part) if b in found else tuple(part)
    points = []
    for b in sorted(counts):
        point: dict[str, object] = {"ts": params["start"] + b * params["bucket"], "n": counts[b]}
        for field, found in zip(fields, parts, strict=True):
            weight, value, low, high = found.get(b, (None,) * 4)
            avg = value if field.stepped else value / weight if weight else None
            if (avg, low, high) != (None, None, None):
                point[field.key] = {"avg": avg, "min": low, "max": high}
        points.append(point)
    return points


def _truncated_before(db: sqlite3.Connection, device: str, kind: str, fields: Sequence[Field],
                      start: float, end: float) -> float | None:
    since = end - OLDEST_S
    oldest = db.execute(f"SELECT MIN(ts) FROM {kind} WHERE device = ? AND ts >= ?",
                        (device, since)).fetchone()[0]
    if oldest is None or start >= oldest:
        return None
    older = ("SELECT 1 FROM hourly WHERE device = ? AND field = ? AND hour >= ? AND hour < ? "
             "LIMIT 1")
    if all(db.execute(older, (device, f.key, since, hour_of(oldest))).fetchone()
           for f in fields):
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
    and products and words take their parts from them.

    A point holds ``ts`` (start of its bucket), ``n`` (readings in it, about) and
    avg/min/max of each field that has data; for a stepped field avg is the last
    value. A summarised hour belongs to the bucket in which it begins. Summaries from
    before there were any of all fields lack most of them and some statistics (None).

    If a field has no summary from before the oldest reading and the range starts before
    that, ``truncated_before`` is the time of that reading, else None; readings and summaries
    from more than OLDEST_S before ``end`` do not count there. ``not_summarised``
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
        points = _points(db, kind, wanted, declared, {
            "device": device, "start": start, "end": end, "bucket": bucket_s,
            "last": max_points - 1, "split": split, "redo_from": redo_from,
            "raw_from": raw_from})
        truncated = _truncated_before(db, device, kind, wanted, start, end)
    return {"device": device, "start": start, "end": end, "bucket_s": bucket_s, "points": points,
            "truncated_before": truncated,
            "not_summarised": left_out and dict(zip(("from", "to"), left_out, strict=True))}
