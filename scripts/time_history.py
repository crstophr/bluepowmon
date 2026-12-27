"""Time history queries on a database. It is opened read-only; nothing is written.

    python scripts/time_history.py <database> [device]

For one device (default: the first battery) this times a plain column, a value
inside a JSON column and a product, each over the last 24 hours, the last 30
days and everything, counted back from the newest reading.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from bluepowmon.drivers.renogy import RenogyCharger
from bluepowmon.drivers.wattcycle import WattcycleBattery
from bluepowmon.history import query_history

_DRIVERS = {"battery": WattcycleBattery, "charger": RenogyCharger}


def _find(path: str, device: str | None) -> tuple[str, str, float, float]:
    """Kind and name of the device, and the times of its oldest and newest data."""
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for kind in _DRIVERS:
            name = device
            if name is None:
                row = db.execute(f"SELECT MIN(device) FROM {kind}").fetchone()
                name = row[0]
            newest, = db.execute(
                f"SELECT MAX(ts) FROM {kind} WHERE device = ?", (name,)).fetchone()
            if newest is None:
                continue
            oldest, = db.execute(
                f"SELECT MIN(t) FROM (SELECT MIN(ts) AS t FROM {kind} WHERE device = ? "
                f"UNION ALL SELECT MIN(hour) FROM {kind}_hourly WHERE device = ?)",
                (name, name)).fetchone()
            return kind, name, oldest, newest
    sys.exit(f"no readings of {device or 'any device'} in {path}")


def main() -> None:
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    path = sys.argv[1]
    kind, device, oldest, newest = _find(path, sys.argv[2] if len(sys.argv) == 3 else None)
    fields = _DRIVERS[kind].fields
    print(f"{device} ({kind}), {(newest - oldest) / 86400:.0f} days of data")
    for form in ("column", "json", "product"):
        field = next(f for f in fields if f.source[0] == form)
        for label, start in (("24 h", newest - 86400), ("30 d", newest - 30 * 86400),
                             ("all", oldest)):
            began = time.perf_counter()
            got = query_history(path, device, kind, [field], fields,
                                min(start, newest - 1), newest)
            print(f"  {form:8} {field.key:16} {label:5} {time.perf_counter() - began:7.3f} s"
                  f"  {len(got['points'])} points")


if __name__ == "__main__":
    main()
