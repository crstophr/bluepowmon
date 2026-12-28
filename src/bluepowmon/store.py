"""SQLite persistence: readings, hourly summaries, service state, alert outbox,
past events and applied changes.

Timestamps are wall-clock UTC seconds (the readings' ``ts``). The store never
reads a clock; callers pass ``now`` to :meth:`Store.prune`. One connection,
to be used from a single thread.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path

from bluepowmon.readings import BatteryReading, ChargerReading

log = logging.getLogger(__name__)

# Every row of a reading carries the name of its device. The defaults are the names
# that [battery] and [charger] have, and that all rows had before 2026-12-26; with
# them the version before that can still add and read readings, but not prune old ones.
_TABLES = {
    "battery": """
        device TEXT NOT NULL DEFAULT 'battery', ts REAL NOT NULL,
        soc INTEGER NOT NULL, voltage REAL NOT NULL,
        current REAL NOT NULL, cell_voltages TEXT NOT NULL, cell_temp_c REAL,
        mos_temp_c REAL, pcb_temp_c REAL, remaining_ah REAL NOT NULL,
        full_ah REAL NOT NULL, design_ah REAL NOT NULL, cycles INTEGER NOT NULL,
        charge_mos_on INTEGER NOT NULL, discharge_mos_on INTEGER NOT NULL,
        protections TEXT NOT NULL, faults TEXT NOT NULL, warnings TEXT NOT NULL,
        details TEXT, PRIMARY KEY (device, ts)""",
    "charger": """
        device TEXT NOT NULL DEFAULT 'charger', ts REAL NOT NULL,
        battery_voltage REAL NOT NULL, charge_current REAL NOT NULL,
        controller_temp_c INTEGER, battery_temp_c INTEGER,
        alternator_voltage REAL NOT NULL, alternator_current REAL NOT NULL,
        pv_voltage REAL NOT NULL, pv_current REAL NOT NULL,
        charging_state INTEGER NOT NULL, fault_bits INTEGER NOT NULL,
        model TEXT NOT NULL, registers TEXT, details TEXT, PRIMARY KEY (device, ts)""",
    "battery_hourly": """
        device TEXT NOT NULL DEFAULT 'battery', hour INTEGER NOT NULL, n INTEGER NOT NULL,
        soc_avg REAL, soc_min INTEGER, soc_max INTEGER,
        voltage_avg REAL, voltage_min REAL, voltage_max REAL,
        current_avg REAL, current_min REAL, current_max REAL,
        cell_temp_min REAL, cell_temp_max REAL, full_ah_max REAL,
        PRIMARY KEY (device, hour)""",
    "charger_hourly": """
        device TEXT NOT NULL DEFAULT 'charger', hour INTEGER NOT NULL, n INTEGER NOT NULL,
        voltage_avg REAL, voltage_min REAL, voltage_max REAL,
        current_avg REAL, current_max REAL, PRIMARY KEY (device, hour)""",
}

_SCHEMA = "".join(
    f"CREATE TABLE IF NOT EXISTS {name} ({columns});\n" for name, columns in _TABLES.items()
) + """
-- max_full_ah() at start-up must not scan years of readings
CREATE INDEX IF NOT EXISTS battery_device_full_ah ON battery (device, full_ah);
-- prune() looks for old rows of all devices
CREATE INDEX IF NOT EXISTS battery_ts ON battery (ts);
CREATE INDEX IF NOT EXISTS charger_ts ON charger (ts);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS device_settings (
    ts REAL NOT NULL, device TEXT NOT NULL, address INTEGER NOT NULL,
    raw TEXT NOT NULL, PRIMARY KEY (device, address, ts)
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    ts REAL NOT NULL, device TEXT NOT NULL, key TEXT NOT NULL, tier TEXT NOT NULL,
    kind TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS changes (
    ts REAL NOT NULL, target TEXT NOT NULL, key TEXT NOT NULL, old TEXT NOT NULL,
    new TEXT NOT NULL, result TEXT NOT NULL, detail TEXT NOT NULL
);
-- see rollup.py; "field" is the key of a Field of the device's driver
CREATE TABLE IF NOT EXISTS hourly (
    device TEXT NOT NULL, field TEXT NOT NULL, hour INTEGER NOT NULL,
    n INTEGER NOT NULL, avg REAL, min REAL, max REAL,
    PRIMARY KEY (device, field, hour)) WITHOUT ROWID;
-- done_to: the start of the first hour that is not summarised; fields: the
-- rollup.signature of the fields that the summaries are of
CREATE TABLE IF NOT EXISTS hourly_progress (
    device TEXT PRIMARY KEY, done_to INTEGER NOT NULL, fields TEXT NOT NULL);
-- hours before done_to that have got another reading since they were summarised
CREATE TABLE IF NOT EXISTS hourly_redo (
    device TEXT NOT NULL, hour INTEGER NOT NULL, PRIMARY KEY (device, hour)) WITHOUT ROWID;
"""

HOUR_S = 3600
DAY_S = 86400
BACKUP_KEY = "backup"  # state key; see keeper.py
DROP_ROWS = 2000  # summaries deleted at a time


def hour_of(ts: float) -> int:
    """The start of its hour."""
    return int(ts // HOUR_S) * HOUR_S


def _piece_end(oldest: float, limit: float, max_days: int | None) -> float:
    """Up to where to prune in one go. An hour is never pruned in part."""
    return limit if max_days is None else min(limit, hour_of(oldest) + max_days * DAY_S)


def intact_from(db: sqlite3.Connection, device: str, before: int | None = None) -> int:
    """The hour after the last one of which readings have been pruned. What is summarised
    before it cannot be made again, so it is never replaced or removed. Pruning always
    leaves its own summary of an hour, so this is known for good, whatever the clock and
    the oldest reading say. before: not looking at later hours, which a clock that was
    ahead has left."""
    until = 2**62 if before is None else before
    last = db.execute(
        "SELECT MAX(h) FROM (SELECT MAX(hour) AS h FROM battery_hourly WHERE device = ? "
        "AND hour < ? UNION ALL SELECT MAX(hour) FROM charger_hourly WHERE device = ? "
        "AND hour < ?)", (device, until, device, until)).fetchone()[0]
    return 0 if last is None else last + HOUR_S


# Whether readings of an hour have been pruned; "{}" is the hour. See intact_from
_PRUNED = " OR ".join(
    f"EXISTS (SELECT 1 FROM {t}_hourly AS old WHERE old.device = :device AND old.hour = {{0}})"
    for t in ("battery", "charger"))


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    return [col[1] for col in db.execute(f"PRAGMA table_info({table})")]


class NeedsConversion(sqlite3.OperationalError):
    """The database has the old format, and converting it was not allowed."""


class ConversionBrokenOff(sqlite3.OperationalError):
    """The disk failed during the conversion; the database is unchanged. That can pass, but
    each try rewrites most of the file."""


class ConversionFailed(sqlite3.OperationalError):
    """The database has the old format and is unchanged. Trying it again rewrites most of
    the file again."""


def _migrate(db: sqlite3.Connection, convert: bool) -> None:
    """Rebuild the reading tables of a database from before readings carried a
    device name, keeping every row. All tables or, on any failure, none."""
    old = {t: cols for t in _TABLES if (cols := _columns(db, t)) and "device" not in cols}
    if not old:
        return
    if not convert:
        raise NeedsConversion("the database has the old format")
    log.info("converting the database to readings per device; this can take a while")
    script = ["BEGIN;"]
    try:
        for table, have in old.items():
            script.append(f"ALTER TABLE {table} RENAME TO {table}_old;")
            script.append(f"CREATE TABLE {table} ({_TABLES[table]});")
            keep = ", ".join(c for c in _columns_of(table) if c in have)
            script.append(f"INSERT INTO {table} ({keep}) SELECT {keep} FROM {table}_old;")
            script.append(f"DROP TABLE {table}_old;")
        db.executescript("\n".join([*script, "COMMIT;"]))
    except BaseException as exc:
        if db.in_transaction:
            db.rollback()  # the renames must not survive a failed rebuild
        if isinstance(exc, sqlite3.DatabaseError) and is_corrupt(exc, _DISK_CODES):
            if not is_corrupt(exc):
                raise ConversionBrokenOff(
                    f"its conversion to the present format was broken off: {exc}") from exc
            raise
        # these can pass, so that is tried again
        if isinstance(exc, sqlite3.DatabaseError) and not is_corrupt(exc, _PASSING_CODES):
            raise ConversionFailed(
                f"its conversion to the present format failed: {exc}; that is tried again "
                "only after a restart of the service") from exc
        raise


def _columns_of(table: str) -> list[str]:
    """Column names of a current table, from its definition."""
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"CREATE TABLE {table} ({_TABLES[table]})")
        return _columns(db, table)


_BATTERY_COLS = (
    "ts, soc, voltage, current, cell_voltages, cell_temp_c, mos_temp_c, "
    "pcb_temp_c, remaining_ah, full_ah, design_ah, cycles, charge_mos_on, "
    "discharge_mos_on, protections, faults, warnings, details"
)
_CHARGER_NAMES = [  # also the ChargerReading field names
    "ts", "battery_voltage", "charge_current", "controller_temp_c", "battery_temp_c",
    "alternator_voltage", "alternator_current", "pv_voltage", "pv_current",
    "charging_state", "fault_bits", "model", "registers", "details",
]
_CHARGER_COLS = ", ".join(_CHARGER_NAMES)


_EVENT_NAMES = ("ts", "device", "key", "tier", "kind", "message")
_CHANGE_NAMES = ("ts", "target", "key", "old", "new", "result", "detail")


def _lo(col: str) -> str:
    # NULL-tolerant min/max of existing and incoming summary values
    return f"MIN(COALESCE({col}, excluded.{col}), COALESCE(excluded.{col}, {col}))"


def _hi(col: str) -> str:
    return f"MAX(COALESCE({col}, excluded.{col}), COALESCE(excluded.{col}, {col}))"


def _avg(col: str) -> str:
    return f"({col} * n + excluded.{col} * excluded.n) / (n + excluded.n)"


class _Cursor(sqlite3.Cursor):
    """Reports a damaged file to its connection, then raises the error as usual."""

    connection: _Connection

    def execute(self, *args):  # type: ignore[override]
        with self.connection.watched():
            return super().execute(*args)

    def executemany(self, *args):  # type: ignore[override]
        with self.connection.watched():
            return super().executemany(*args)

    def executescript(self, *args):  # type: ignore[override]
        with self.connection.watched():
            return super().executescript(*args)

    def fetchone(self):
        with self.connection.watched():
            return super().fetchone()

    def fetchmany(self, *args):
        with self.connection.watched():
            return super().fetchmany(*args)

    def fetchall(self):
        with self.connection.watched():
            return super().fetchall()

    def __next__(self):
        with self.connection.watched():
            return super().__next__()


class _Connection(sqlite3.Connection):
    """All errors of its methods and cursors pass through watched()."""

    on_damage: Callable[[sqlite3.DatabaseError], None] | None = None

    @contextlib.contextmanager
    def watched(self) -> Iterator[None]:
        try:
            yield
        except sqlite3.DatabaseError as exc:
            if is_corrupt(exc) and self.on_damage is not None:
                self.on_damage(exc)
            raise

    def cursor(self, factory=_Cursor):  # type: ignore[override]
        return super().cursor(factory)

    def execute(self, *args):  # type: ignore[override]
        return self.cursor().execute(*args)

    def executemany(self, *args):  # type: ignore[override]
        return self.cursor().executemany(*args)

    def executescript(self, *args):  # type: ignore[override]
        return self.cursor().executescript(*args)

    def commit(self) -> None:
        with self.watched():
            super().commit()

    def __exit__(self, *args):  # type: ignore[override]
        with self.watched():
            return super().__exit__(*args)


class Store:
    def __init__(self, path: str, convert: bool = True, existing: bool = False) -> None:
        """existing: DatabaseDamaged if the file is not a database of this program. Without
        it such a file, also an empty one, is made into one."""
        self.in_memory = path == ":memory:"
        # the first error that says the file is damaged; the caller got it as well
        self.damaged: sqlite3.DatabaseError | None = None
        self.on_damage: Callable[[], None] = lambda: None  # called when that is set
        self.generation = 0  # raised by attach(): what was read before is of another database
        # devices whose readings prune() leaves alone until they are summarised, with the
        # signature of the fields of which there must be summaries
        self.keep_until_summarised: Mapping[str, str] = {}
        self._forget_hourly()
        self._db = sqlite3.connect(path, factory=_Connection)
        self._db.on_damage = self.note_damage
        try:
            self._db.execute("PRAGMA busy_timeout=2000")
            if existing:
                _check_ours(self._db)
            if path != ":memory:":
                self._db.execute("PRAGMA journal_mode=WAL")
                # NORMAL is safe in WAL mode (a power cut can lose the last
                # commits, never corrupt) and avoids an fsync per commit
                self._db.execute("PRAGMA synchronous=NORMAL")
            _migrate(self._db, convert)
            self._db.executescript(_SCHEMA)
            self._db.commit()
        except BaseException:
            self._db.close()  # release the file so it can be moved aside
            raise

    def close(self) -> None:
        self._db.close()

    # --- exchanging the database --------------------------------------------

    def attach(self, other: Store) -> None:
        """Go on with the database of ``other``, which cannot be used afterwards. The own
        one is closed. Row ids from before mean nothing after this: see Service.quiet."""
        self._db, other._db = other._db, self._db
        self._db.on_damage, other._db.on_damage = self.note_damage, None
        self.in_memory, self.damaged = other.in_memory, other.damaged
        self.generation += 1
        self._forget_hourly()
        other.close()

    def note_damage(self, exc: sqlite3.DatabaseError) -> None:
        """The file is damaged, as a method here or another connection to it found."""
        if self.damaged is None:
            log.error("the database is damaged: %s", exc)
            self.damaged = exc
            self.on_damage()

    def states(self) -> dict[str, str]:
        return dict(self._db.execute("SELECT key, value FROM state").fetchall())

    def put(self, state: Mapping[str, str | None], changes: Sequence[tuple] = (),
            outbox: Sequence[str] = ()) -> None:
        """Add rows, all or none. None removes a state. A change takes the place of those
        with the same time, target and key."""
        with self._durable():
            self._put_state(state)
            self._put_changes(changes)
            self._db.executemany("INSERT INTO outbox (event) VALUES (?)", [(e,) for e in outbox])

    def _put_state(self, state: Mapping[str, str | None]) -> None:
        self._db.executemany("DELETE FROM state WHERE key = ?", [(k,) for k in state])
        self._db.executemany("INSERT INTO state (key, value) VALUES (?, ?)",
                             [(k, v) for k, v in state.items() if v is not None])

    def _put_changes(self, changes: Sequence[tuple]) -> None:
        new = {c[:3] for c in changes}
        if new:
            known = self._db.execute("SELECT rowid, ts, target, key FROM changes").fetchall()
            self._db.executemany("DELETE FROM changes WHERE rowid = ?",
                                 [(row[0],) for row in known if row[1:] in new])
        self._db.executemany(
            f"INSERT INTO changes ({', '.join(_CHANGE_NAMES)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
            changes)

    def clear_outbox(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM outbox")

    def add_rows_of(self, other: Store, state: Collection[str] = (),
                    sent: Collection[str] = ()) -> None:
        """Copy the readings, events, changes and outbox of ``other``, the last three with
        new ids, and those of its states whose keys are in ``state``: all or, on a failure,
        nothing. ``sent``: queued events that ``other`` has taken over before, so they are
        removed here. The hours that readings are added to are summarised again."""
        reopen = other._db.execute("SELECT device, hour FROM hourly_redo").fetchall()
        if not other.in_memory:  # else it has noted each hour, see _reopen
            for table in ("battery", "charger"):
                reopen += other._db.execute(
                    f"SELECT DISTINCT device, CAST(ts / {HOUR_S} AS INTEGER) * {HOUR_S} "
                    f"FROM {table}").fetchall()
        with self._durable():
            # a write even if there is nothing to copy: a read-only file must fail here
            self._db.execute("DELETE FROM outbox WHERE id < 0")
            self._db.executemany("DELETE FROM outbox WHERE event = ?", [(e,) for e in sent])
            self._put_state({k: v for k, v in other.states().items() if k in state})
            self._put_changes(other._db.execute(
                f"SELECT {', '.join(_CHANGE_NAMES)} FROM changes ORDER BY rowid").fetchall())
            for table, columns in (
                ("battery", _columns_of("battery")), ("charger", _columns_of("charger")),
                ("events", _EVENT_NAMES), ("outbox", ("event",)),
            ):
                names, marks = ", ".join(columns), ", ".join("?" * len(columns))
                self._db.executemany(
                    f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({marks})",
                    other._db.execute(f"SELECT {names} FROM {table} ORDER BY rowid"))
            for device, hour in reopen:
                self._reopen(device, hour)

    def trim(self, before: float) -> None:
        """Drop readings and events older than ``before`` without a summary."""
        with self._db:
            for table in ("battery", "charger", "events"):
                self._db.execute(f"DELETE FROM {table} WHERE ts < ?", (before,))

    @contextlib.contextmanager
    def _durable(self) -> Iterator[None]:
        """One transaction whose commit is synced to disk: a power cut right after
        it does not lose it."""
        self._db.commit()  # the pragma is refused inside a transaction
        self._db.execute("PRAGMA synchronous=FULL")
        try:
            with self._db:
                yield
        finally:
            self._db.execute("PRAGMA synchronous=NORMAL")

    # --- readings ---------------------------------------------------------

    def add_battery(self, device: str, r: BatteryReading, clock_ok: bool = True) -> None:
        """clock_ok: whether the clock that gave ``r.ts`` can be trusted. If not, and the
        hour is summarised already, the summary stays as it is."""
        self._add_reading(
            device, hour_of(r.ts) if clock_ok else None,
            f"INSERT OR REPLACE INTO battery (device, {_BATTERY_COLS}) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                device, r.ts, r.soc, r.voltage, r.current, json.dumps(r.cell_voltages),
                r.cell_temp_c, r.mos_temp_c, r.pcb_temp_c, r.remaining_ah,
                r.full_ah, r.design_ah, r.cycles, int(r.charge_mos_on),
                int(r.discharge_mos_on), json.dumps(r.protections),
                json.dumps(r.faults), json.dumps(r.warnings), json.dumps(r.details),
            ),
        )

    def add_charger(self, device: str, r: ChargerReading, clock_ok: bool = True) -> None:
        """clock_ok: see add_battery."""
        self._add_reading(
            device, hour_of(r.ts) if clock_ok else None,
            f"INSERT OR REPLACE INTO charger (device, {_CHARGER_COLS}) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                device, r.ts, r.battery_voltage, r.charge_current, r.controller_temp_c,
                r.battery_temp_c, r.alternator_voltage, r.alternator_current,
                r.pv_voltage, r.pv_current, r.charging_state, r.fault_bits,
                r.model, json.dumps(r.registers), json.dumps(r.details),
            ),
        )

    def _add_reading(self, device: str, hour: int | None, sql: str, values: tuple) -> None:
        """hour: that of the reading, None if its time is not to be relied on."""
        with self._db:
            self._db.execute(sql, values)
            if hour is not None:
                if device in self._watched:
                    self._watched[device].add(hour)
                self._reopen(device, hour)

    def latest_battery(self, device: str) -> BatteryReading | None:
        row = self._db.execute(
            f"SELECT {_BATTERY_COLS} FROM battery WHERE device = ? ORDER BY ts DESC LIMIT 1",
            (device,),
        ).fetchone()
        if row is None:
            return None
        return BatteryReading(
            ts=row[0], soc=row[1], voltage=row[2], current=row[3],
            cell_voltages=tuple(json.loads(row[4])), cell_temp_c=row[5],
            mos_temp_c=row[6], pcb_temp_c=row[7], remaining_ah=row[8],
            full_ah=row[9], design_ah=row[10], cycles=row[11],
            charge_mos_on=bool(row[12]), discharge_mos_on=bool(row[13]),
            protections=tuple(json.loads(row[14])),
            faults=tuple(json.loads(row[15])),
            warnings=tuple(json.loads(row[16])),
            details=json.loads(row[17]) if row[17] else {},
        )

    def latest_charger(self, device: str) -> ChargerReading | None:
        row = self._db.execute(
            f"SELECT {_CHARGER_COLS} FROM charger WHERE device = ? ORDER BY ts DESC LIMIT 1",
            (device,),
        ).fetchone()
        if row is None:
            return None
        fields = dict(zip(_CHARGER_NAMES, row, strict=True))
        fields["registers"] = tuple(json.loads(fields["registers"] or "[]"))
        fields["details"] = json.loads(fields["details"] or "{}")
        return ChargerReading(**fields)

    def devices_in(self, table: str) -> list[str]:
        """The names with readings, one step in the index for each."""
        found: list[str] = []
        query = f"SELECT MIN(device) FROM {table}"
        name = self._db.execute(query).fetchone()[0]
        while name is not None:
            found.append(name)
            name = self._db.execute(query + " WHERE device > ?", (name,)).fetchone()[0]
        return found

    # --- hourly summaries: the Keeper has them made, see rollup.py -----------------

    def _forget_hourly(self) -> None:
        self._done: dict[str, tuple[int, str] | None] = {}  # what hourly_done has read
        self._watched: dict[str, set[int]] = {}  # hours with new readings since watch_hourly

    def hourly_done(self, device: str) -> tuple[int, str] | None:
        """The start of the first hour that has not been summarised yet, and the signature of
        the fields that the summaries are of. See also hours_to_redo."""
        if device not in self._done:
            self._done[device] = self._db.execute(
                "SELECT done_to, fields FROM hourly_progress WHERE device = ?",
                (device,)).fetchone()
        return self._done[device]

    def hours_to_redo(self, device: str) -> list[int]:
        """Hours that were summarised and then got another reading, the earliest first."""
        return [hour for hour, in self._db.execute(
            "SELECT hour FROM hourly_redo WHERE device = ? ORDER BY hour", (device,))]

    def intact_from(self, device: str, before: int | None = None) -> int:
        return intact_from(self._db, device, before)

    def next_reading(self, table: str, device: str, ts: float) -> float | None:
        """The time of the first one at or after ``ts``."""
        return self._db.execute(f"SELECT MIN(ts) FROM {table} WHERE device = ? AND ts >= ?",
                                (device, ts)).fetchone()[0]

    def first_reading(self, table: str, device: str, since: float) -> float | None:
        """When the data of a device begins: the time of its oldest reading or summary, apart
        from any before ``since``. Some steps in the indexes for each field."""
        found = [self._db.execute(f"SELECT MIN(ts) FROM {table} WHERE device = ? AND ts >= ?",
                                  (device, since)),
                 # not all of these need be taken over yet
                 self._db.execute(f"SELECT MIN(hour) FROM {table}_hourly WHERE device = ? "
                                  "AND hour >= ?", (device, since)),
                 *(self._db.execute("SELECT MIN(hour) FROM hourly WHERE device = ? "
                                    "AND field = ? AND hour >= ?", (device, field, since))
                   for field in self.hourly_fields(device))]
        return min((ts for row in found for ts in row.fetchone() if ts is not None), default=None)

    def has_old_summaries(self, table: str, device: str, start: int, end: int) -> bool:
        """Whether pruning has left any of the hours start <= hour < end."""
        return self._db.execute(
            f"SELECT 1 FROM {table}_hourly WHERE device = ? AND hour >= ? AND hour < ? LIMIT 1",
            (device, start, end)).fetchone() is not None

    def watch_hourly(self, device: str) -> None:
        """Call this before reading what is summarised: add_hourly then notes the hours that
        have got another reading in between."""
        self._watched[device] = set()

    def add_hourly(self, device: str, rows: Sequence[tuple], done_to: int, fields: str,
                   replaces: tuple[int, int] | None = None, keys: Collection[str] = ()) -> None:
        """Rows as rollup.summarise gives them, and the progress: all or, on a failure,
        nothing. They are of the hours from the first to before the second of ``replaces``
        and take the place of all that ``keys`` have there. Apart from that, and always
        for an hour of which readings have been pruned, a summary that exists stays."""
        added = self._watched.pop(device, set())
        try:
            with self._db:
                if replaces is not None:
                    start, end = replaces
                    self._db.executemany(
                        "DELETE FROM hourly WHERE device = :device AND field = :key "
                        "AND hour >= :start AND hour < :end "
                        f"AND NOT ({_PRUNED.format('hourly.hour')})",
                        [{"device": device, "key": key, "start": start, "end": end}
                         for key in keys])
                    self._db.execute("DELETE FROM hourly_redo WHERE device = ? AND hour >= ? "
                                     "AND hour < ?", (device, start, end))
                self._db.executemany(
                    "INSERT INTO hourly (device, field, hour, n, avg, min, max) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    [(device, *row) for row in rows])
                self._db.execute(
                    "INSERT OR REPLACE INTO hourly_progress (device, done_to, fields) "
                    "VALUES (?, ?, ?)", (device, done_to, fields))
                self._done.pop(device, None)
                for hour in added:
                    self._reopen(device, hour)
        finally:
            self._done.pop(device, None)

    def hourly_fields(self, device: str) -> list[str]:
        """The keys that have summaries, one step in the primary key for each."""
        found: list[str] = []
        field = ""
        while True:
            field = self._db.execute(
                "SELECT MIN(field) FROM hourly WHERE device = ? AND field > ?",
                (device, field)).fetchone()[0]
            if field is None:
                return found
            found.append(field)

    def drop_hourly(self, device: str, field: str) -> None:
        """Delete the oldest DROP_ROWS summaries of a field."""
        with self._db:
            self._db.execute(
                "DELETE FROM hourly WHERE device = ? AND field = ? AND hour IN (SELECT hour "
                "FROM hourly WHERE device = ? AND field = ? ORDER BY hour LIMIT ?)",
                (device, field, device, field, DROP_ROWS))

    def _reopen(self, device: str, hour: int) -> None:
        """An hour has got another reading; in the caller's transaction. If it is summarised
        already, have that done again, unless other readings of it are gone. The database in
        memory has no summaries; it notes every hour for the file, see add_rows_of."""
        done = self.hourly_done(device)
        # that hour itself: after a clock that was ahead, intact_from can be in the future
        if self.in_memory and done is None or (
                done is not None and hour < done[0] and not self._db.execute(
                    f"SELECT {_PRUNED.format(':hour')}",
                    {"device": device, "hour": hour}).fetchone()[0]):
            self._db.execute("INSERT OR IGNORE INTO hourly_redo (device, hour) VALUES (?, ?)",
                             (device, hour))

    # --- settings snapshots (about ten rows a day; never pruned) ----------

    def add_settings(self, ts: float, device: str, values: dict[int, str]) -> None:
        """One snapshot: hex text per data point or start register."""
        with self._db:  # one transaction
            self._db.executemany(
                "INSERT OR REPLACE INTO device_settings (ts, device, address, raw) "
                "VALUES (?, ?, ?, ?)",
                [(ts, device, address, raw) for address, raw in values.items()],
            )

    def latest_settings(self, device: str) -> dict[int, str]:
        """The newest stored value of each address for this device."""
        rows = self._db.execute(
            "SELECT address, raw FROM device_settings AS d WHERE device = ? AND ts = "
            "(SELECT MAX(ts) FROM device_settings WHERE device = d.device "
            "AND address = d.address)",
            (device,),
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def settings_time(self, device: str) -> float | None:
        """When the newest snapshot of this device was stored."""
        row = self._db.execute(
            "SELECT MAX(ts) FROM device_settings WHERE device = ?", (device,)
        ).fetchone()
        return row[0]

    # --- events (pruned with the readings) and changes (kept for good) ----

    def add_event(
        self, ts: float, device: str, key: str, tier: str, kind: str, message: str
    ) -> None:
        """``device`` is empty for an event about the service itself."""
        with self._db:
            self._db.execute(
                "INSERT INTO events (ts, device, key, tier, kind, message) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ts, device, key, tier, kind, message),
            )

    def add_change(
        self, ts: float, target: str, key: str, old: str, new: str, result: str, detail: str
    ) -> int:
        """Record a change and return its id. ``target`` is a device name or
        "service".

        Call with result "started" before writing to a device, then
        :meth:`finish_change`. The write can cut the Pi's own power, so this
        commit is synced to disk.
        """
        with self._durable():
            cur = self._db.execute(
                "INSERT INTO changes (ts, target, key, old, new, result, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, target, key, old, new, result, detail),
            )
        if cur.lastrowid is None:
            raise RuntimeError("change insert returned no row id")
        return cur.lastrowid

    def finish_change(self, change_id: int, old: str, result: str, detail: str) -> None:
        with self._db:
            cur = self._db.execute(
                "UPDATE changes SET old = ?, result = ?, detail = ? WHERE rowid = ?",
                (old, result, detail, change_id),
            )
        if cur.rowcount == 0:
            raise ValueError(f"no change with id {change_id}")

    def unfinished_changes(self) -> list[tuple[int, dict[str, str]]]:
        """Those still "started", with their ids, oldest first."""
        rows = self._db.execute(
            "SELECT rowid, target, key, old, new FROM changes WHERE result = 'started' "
            "ORDER BY rowid").fetchall()
        return [(r[0], dict(zip(("target", "key", "old", "new"), r[1:], strict=True)))
                for r in rows]

    def changes(self, limit: int = 50) -> list[dict[str, object]]:
        """Newest first."""
        rows = self._db.execute(
            f"SELECT {', '.join(_CHANGE_NAMES)} FROM changes "
            "ORDER BY ts DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(zip(_CHANGE_NAMES, row, strict=True)) for row in rows]

    def applied_changes(self) -> set[tuple[str, str]]:
        """(target, key) of all options that were ever set or removed on request."""
        return set(self._db.execute(
            "SELECT DISTINCT target, key FROM changes WHERE result = 'applied'"))

    def events(
        self, since: float, limit: int = 100, device: str | None = None
    ) -> list[dict[str, object]]:
        """Newest first, from ``since`` on: those of all devices, of one, or with
        ``device`` "" those about the service itself."""
        where, args = "ts >= ?", [since]
        if device is not None:
            where, args = where + " AND device = ?", [since, device]
        rows = self._db.execute(
            f"SELECT {', '.join(_EVENT_NAMES)} FROM events WHERE {where} "
            "ORDER BY ts DESC, rowid DESC LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [dict(zip(_EVENT_NAMES, row, strict=True)) for row in rows]

    # --- queries for the alert engine -------------------------------------

    def soc_at_or_before(
        self, device: str, ts: float, max_gap_s: float | None = None
    ) -> int | None:
        """SOC of the newest reading at or before ``ts``; None if there is none,
        or (with ``max_gap_s``) if it is older than ``ts - max_gap_s``."""
        row = self._db.execute(
            "SELECT ts, soc FROM battery WHERE device = ? AND ts <= ? "
            "ORDER BY ts DESC LIMIT 1", (device, ts),
        ).fetchone()
        if row is None or (max_gap_s is not None and row[0] < ts - max_gap_s):
            return None
        return row[1]

    def cell_temp_at_or_before(self, device: str, ts: float) -> float | None:
        row = self._db.execute(
            "SELECT cell_temp_c FROM battery WHERE device = ? AND ts <= ? "
            "ORDER BY ts DESC LIMIT 1",
            (device, ts),
        ).fetchone()
        return None if row is None else row[0]

    def max_full_ah(self, device: str) -> float | None:
        row = self._db.execute(
            "SELECT MAX(m) FROM (SELECT MAX(full_ah) AS m FROM battery WHERE device = ? "
            "UNION ALL SELECT MAX(full_ah_max) FROM battery_hourly WHERE device = ?)",
            (device, device),
        ).fetchone()
        return row[0]

    # --- state ------------------------------------------------------------

    def get_state(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set_state(self, key: str, value: str, *, durable: bool = False) -> None:
        """``durable`` is for what must survive a power cut right after it. It costs
        a sync of the SD card, so not for what is written often."""
        # one transaction: a value whose commit failed must not be kept by a later one
        with self._durable() if durable else self._db:
            self._set_states({key: value})

    def set_cold_state(self, latch: tuple[str, str], limits: tuple[str, str]) -> None:
        """The state (key, value) with the cold latch of a battery and the one with its cold
        limits: both or none, and synced to the disk. The latch was judged by these limits,
        so a start that finds one without the other could end it too early."""
        with self._durable():
            self._set_states(dict((latch, limits)))

    def _set_states(self, state: Mapping[str, str]) -> None:
        self._db.executemany(
            "INSERT INTO state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", state.items())

    # --- outbox -----------------------------------------------------------

    def outbox_add(self, event_json: str) -> int:
        cur = self._db.execute("INSERT INTO outbox (event) VALUES (?)", (event_json,))
        self._db.commit()
        if cur.lastrowid is None:
            raise RuntimeError("outbox insert returned no row id")
        return cur.lastrowid

    def outbox_pending(self) -> list[tuple[int, str]]:
        """Every row, oldest first."""
        rows = self._db.execute("SELECT id, event FROM outbox ORDER BY id").fetchall()
        return [(r[0], r[1]) for r in rows]

    def outbox_count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def outbox_done(self, row_id: int) -> None:
        self._db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
        self._db.commit()

    def outbox_done_many(self, row_ids: Sequence[int]) -> None:
        with self._db:  # one transaction
            self._delete_outbox(row_ids)

    def outbox_replace(self, event_json: str, drop: Sequence[int]) -> int:
        """Add an event and remove the rows ``drop``: both or, on a failure, neither.
        Returns the id of the new row."""
        with self._db:
            self._delete_outbox(drop)
            cur = self._db.execute("INSERT INTO outbox (event) VALUES (?)", (event_json,))
        if cur.lastrowid is None:
            raise RuntimeError("outbox insert returned no row id")
        return cur.lastrowid

    def _delete_outbox(self, row_ids: Sequence[int]) -> None:
        self._db.executemany("DELETE FROM outbox WHERE id = ?", [(i,) for i in row_ids])

    # --- retention --------------------------------------------------------

    def prune(self, now: float, keep_days: int = 90, *, max_days: int | None = None,
              least_days: int = 0) -> bool:
        """prune_one for everything that prune_due names. True if there is more that could be
        removed at once."""
        return any([self.prune_one(table, device, now, keep_days, max_days=max_days,
                                   least_days=least_days)
                    for table, device in self.prune_due(now, keep_days, least_days=least_days)])

    def prune_due(self, now: float, keep_days: int, *,
                  least_days: int = 0) -> list[tuple[str, str]]:
        """What prune_one has something to remove of now: tables and devices, and "events"
        for no device in particular. ``keep_days`` 0 keeps every reading and event."""
        if keep_days == 0:
            return []
        found = [(table, device) for table in ("battery", "charger")
                 for device in self.devices_in(table)]
        return [(table, device) for table, device in [*found, ("events", "")]
                if self._to_prune(table, device, now, keep_days, least_days) is not None]

    def prune_one(self, table: str, device: str, now: float, keep_days: int, *,
                  max_days: int | None = None, least_days: int = 0) -> bool:
        """Roll the readings of a device from before the cutoff, a whole hour, into the
        summaries of pruning, or drop events that old: in one transaction.

        With ``max_days`` only that many days go, from the oldest on. True if there is more
        that could be removed at once. With ``least_days`` each device keeps its readings of
        the last so many days that have any, whatever ``now`` says: a clock that is far ahead
        must not cost them all. See also keep_until_summarised."""
        with self._db:
            due = self._to_prune(table, device, now, keep_days, least_days)
            if due is None:
                return False
            oldest, limit = due
            end = _piece_end(oldest, limit, max_days)
            if table == "events":
                self._db.execute("DELETE FROM events WHERE ts < ?", (end,))
            else:
                (self._prune_battery if table == "battery" else self._prune_charger)(device, end)
            return self._to_prune(table, device, now, keep_days, least_days) is not None

    def _to_prune(self, table: str, device: str, now: float, keep_days: int,
                  least_days: int) -> tuple[float, float] | None:
        """The time of the oldest, and before which they can go; None if none can."""
        limit: float = hour_of(now - keep_days * DAY_S)
        if table == "events":
            oldest = self._db.execute("SELECT MIN(ts) FROM events").fetchone()[0]
        else:
            oldest = self.next_reading(table, device, 0)
            limit = self._prune_to(device, limit, now)
        if least_days and oldest is not None and oldest < limit:
            if table == "events":  # as long as the readings of the device that has the newest
                limit = min(limit, max((self._last_days(t, d, least_days)
                                        for t in ("battery", "charger")
                                        for d in self.devices_in(t)), default=limit))
            else:
                limit = min(limit, self._last_days(table, device, least_days))
        return (oldest, limit) if oldest is not None and oldest < limit else None

    def _last_days(self, table: str, device: str, days: int) -> int:
        """Where the last ``days`` days that have readings begin, 0 if there are fewer: one
        step in the index for each."""
        start: int | None = None
        for _ in range(days):
            last = self._db.execute(
                f"SELECT MAX(ts) FROM {table} WHERE device = ?"
                + ("" if start is None else " AND ts < ?"),
                (device,) if start is None else (device, start)).fetchone()[0]
            if last is None:
                return 0
            start = int(last // DAY_S) * DAY_S
        return start or 0

    def _prune_to(self, device: str, cutoff: float, now: float) -> float:
        """What is not summarised yet stays: afterwards only a few of the values are left."""
        if device not in self.keep_until_summarised:
            return cutoff
        done = self.hourly_done(device)
        if done is None or done[1] != self.keep_until_summarised[device]:
            return 0
        # Pruning has gone further before, by a clock that was ahead. Readings that came
        # since then, of hours before that, are in no summary.
        if self.intact_from(device, hour_of(now)) > cutoff:
            return 0
        return min(cutoff, done[0], *self.hours_to_redo(device)[:1])

    def _prune_battery(self, device: str, cutoff: float) -> None:
        self._db.execute(
            "INSERT INTO battery_hourly (device, hour, n, soc_avg, soc_min, soc_max, "
            "voltage_avg, voltage_min, voltage_max, current_avg, current_min, "
            "current_max, cell_temp_min, cell_temp_max, full_ah_max) "
            "SELECT device, CAST(ts / 3600 AS INTEGER) * 3600 AS h, COUNT(*), "
            "AVG(soc), MIN(soc), MAX(soc), AVG(voltage), MIN(voltage), "
            "MAX(voltage), AVG(current), MIN(current), MAX(current), "
            "MIN(cell_temp_c), MAX(cell_temp_c), MAX(full_ah) "
            "FROM battery WHERE device = ? AND ts < ? GROUP BY device, h "
            "ON CONFLICT(device, hour) DO UPDATE SET "
            f"soc_avg = {_avg('soc_avg')}, soc_min = {_lo('soc_min')}, "
            f"soc_max = {_hi('soc_max')}, "
            f"voltage_avg = {_avg('voltage_avg')}, "
            f"voltage_min = {_lo('voltage_min')}, voltage_max = {_hi('voltage_max')}, "
            f"current_avg = {_avg('current_avg')}, "
            f"current_min = {_lo('current_min')}, current_max = {_hi('current_max')}, "
            f"cell_temp_min = {_lo('cell_temp_min')}, "
            f"cell_temp_max = {_hi('cell_temp_max')}, "
            f"full_ah_max = {_hi('full_ah_max')}, "
            "n = n + excluded.n",
            (device, cutoff),
        )
        self._db.execute("DELETE FROM battery WHERE device = ? AND ts < ?", (device, cutoff))

    def _prune_charger(self, device: str, cutoff: float) -> None:
        self._db.execute(
            "INSERT INTO charger_hourly (device, hour, n, voltage_avg, voltage_min, "
            "voltage_max, current_avg, current_max) "
            "SELECT device, CAST(ts / 3600 AS INTEGER) * 3600 AS h, COUNT(*), "
            "AVG(battery_voltage), MIN(battery_voltage), MAX(battery_voltage), "
            "AVG(charge_current), MAX(charge_current) "
            "FROM charger WHERE device = ? AND ts < ? GROUP BY device, h "
            "ON CONFLICT(device, hour) DO UPDATE SET "
            f"voltage_avg = {_avg('voltage_avg')}, "
            f"voltage_min = {_lo('voltage_min')}, voltage_max = {_hi('voltage_max')}, "
            f"current_avg = {_avg('current_avg')}, "
            f"current_max = {_hi('current_max')}, "
            "n = n + excluded.n",
            (device, cutoff),
        )
        self._db.execute("DELETE FROM charger WHERE device = ? AND ts < ?", (device, cutoff))


# Only these mean the file itself is damaged; locked, full or I/O errors must
# not cost the owner their state and history.
_CORRUPT_CODES = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})
_DISK_CODES = frozenset({sqlite3.SQLITE_IOERR})
_PASSING_CODES = frozenset({
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN})


def is_corrupt(exc: sqlite3.DatabaseError, extra: frozenset[int] = frozenset()) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and is_corrupt_code(code, extra)


def is_corrupt_code(code: int, extra: frozenset[int] = frozenset()) -> bool:
    return (code & 0xFF) in (_CORRUPT_CODES | extra)


MISSING = "it is missing"


class DatabaseDamaged(sqlite3.DatabaseError):
    """The file cannot be used and must be replaced; it is still there, or was put aside
    without anything taking its place, or is MISSING although there are backups."""


def _check_ours(db: sqlite3.Connection) -> None:
    """An empty file is a sound database to SQLite, but to us one that was lost: with new
    tables in it, it would look as if there had never been a cold cell. Every version of
    this program has made the table ``state``."""
    found = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "state" not in found and not any(
            t in found and "device" not in _columns(db, t) for t in _TABLES):
        raise DatabaseDamaged("it is empty" if not found else
                              "it does not have the tables of this program")


def files_put_aside(path: str, labels: str = "corrupt|before-restore") -> list[Path]:
    """Databases that were at ``path`` before, the newest first."""
    name = re.compile(re.escape(os.path.basename(path)) + rf"\.(?:{labels})-(\d+)")
    try:
        found = [(int(m[1]), p) for p in Path(path).parent.iterdir()
                 if (m := name.fullmatch(p.name))]
    except FileNotFoundError:
        return []
    return [p for _, p in sorted(found, reverse=True)]


def is_missing(path: str) -> bool:
    """OSError if that cannot be told: a card that fails must not look like an empty one."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    return False


def checkpoint(path: str) -> None:
    """Take the WAL into the database, for a thread. Otherwise a commit of the Store does it,
    each time the WAL has 1000 pages, and the event loop waits for the disk. Nobody waits
    for this one."""
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()


def remove_partial(partial: str) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(partial + suffix)


def complete(partial: str, fill: Callable[[Store], None]) -> None:
    """Fill the database ``partial``, which is made if it is not there, and sync it. Rename
    it only after this: nobody may ever find it half done under its final name."""
    with contextlib.closing(Store(partial)) as store:
        fill(store)
    if os.path.exists(partial + "-wal"):  # closing takes it into the file, or fails silently
        raise OSError(f"{partial} could not be completed")
    fd = os.open(partial, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _create(path: str, state: Mapping[str, str | None]) -> None:
    partial = path + ".partial"
    try:
        remove_partial(partial)
        # the backups in the folder, if there are any, are of another database
        complete(partial, lambda store: store.put({BACKUP_KEY: '{"own": []}', **state}))
        for suffix in ("-wal", "-shm"):  # never let a stale WAL meet the new file
            with contextlib.suppress(FileNotFoundError):
                os.remove(path + suffix)
        os.replace(partial, path)
    except BaseException:
        with contextlib.suppress(OSError):
            remove_partial(partial)
        raise


def open_store(path: str, convert: bool = True,
               new: Mapping[str, str | None] | None = None,
               backups: Callable[[], bool] = lambda: False) -> Store:
    """Open the database, or make one if there is none. ``new`` is the state that such a
    one has from its first moment on. DatabaseDamaged if the file must be replaced: see
    backup.restore. Without ``convert``, NeedsConversion for one in the old format.
    ``backups``: whether there are any. Then a file that is not there was lost, and with it
    the saved mode: it is no first start. An OSError of it is passed on.
    """
    if is_missing(path):
        if files_put_aside(path):
            raise DatabaseDamaged("it was put aside, and nothing has taken its place")
        # without the folder the card is not there, and _create says so
        if os.path.isdir(os.path.dirname(os.path.abspath(path))) and backups():
            raise DatabaseDamaged(MISSING)
        _create(path, new or {})
    try:
        store = Store(path, convert, existing=True)
    except sqlite3.DatabaseError as exc:
        if is_corrupt(exc):
            raise DatabaseDamaged(str(exc)) from exc
        raise
    try:
        _try_reading(store)
    except BaseException as exc:
        store.close()
        # reading our own tables failing with a plain SQL error (no such
        # table/column) means an unusable schema
        if isinstance(exc, sqlite3.DatabaseError) and is_corrupt(
                exc, frozenset({sqlite3.SQLITE_ERROR})):
            raise DatabaseDamaged(str(exc)) from exc
        raise
    return store


def _try_reading(store: Store) -> None:
    """The state and the newest readings: that is what the service needs at once, and where
    a power cut does its damage."""
    for key in ("alerts", "controller"):
        store.get_state(key)
    for table, latest in (("battery", store.latest_battery), ("charger", store.latest_charger)):
        for device in store.devices_in(table):
            try:
                latest(device)
            except (ValueError, TypeError):
                pass  # a value that makes no sense is no damage to the file
            except sqlite3.DatabaseError as exc:
                if getattr(exc, "sqlite_errorcode", None) is not None:  # else as above
                    raise
