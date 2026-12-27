"""The fields drivers declare: valid, refused when not, and present in real replies."""
import contextlib
import sqlite3
from importlib.metadata import EntryPoint

import pytest
import test_renogy
import test_wattcycle

from bluepowmon.drivers import Field, check_fields, registry
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.drivers.registry import DriverLoadError, load_driver
from bluepowmon.drivers.renogy import RenogyCharger
from bluepowmon.drivers.wattcycle import WattcycleBattery
from bluepowmon.history import BATTERY_FIELDS, CHARGER_FIELDS
from bluepowmon.store import Store

DRIVERS = [WattcycleBattery, RenogyCharger, FakeBattery, FakeCharger]


def by_key(cls):
    return {f.key: f for f in cls.fields}


def field(key="a", source=("column", "a"), **kw):
    return Field(key=key, title="T", unit="", group="G", source=source, **kw)


@pytest.mark.parametrize("cls", DRIVERS)
def test_fields_are_valid(cls):
    assert cls.fields
    check_fields(cls.fields)
    for f in cls.fields:
        assert f.title and f.group, f.key


def test_fakes_declare_the_real_fields():
    assert FakeBattery.fields is WattcycleBattery.fields
    assert FakeCharger.fields is RenogyCharger.fields


def test_battery_fields():
    fields = by_key(WattcycleBattery)
    assert set(BATTERY_FIELDS) <= set(fields)
    for key in set(BATTERY_FIELDS) - {"cell_min", "cell_max", "cell_spread"}:
        assert fields[key].source == ("column", key)
    for key, form in (("cell_min", "json_min"), ("cell_max", "json_max"),
                      ("cell_spread", "json_spread")):
        assert fields[key].source == (form, "cell_voltages")
    for n in range(4):
        assert fields[f"cell_{n + 1}"].source == ("json", "cell_voltages", f"$[{n}]")
    assert fields["power"].source == ("product", "voltage", "current")
    assert fields["power"].unit == "W"
    assert fields["charge_mos_on"].stepped and fields["discharge_mos_on"].stepped
    assert {k for k, f in fields.items() if f.overview} == {
        "soc", "voltage", "current", "power", "cell_temp_c"}


def test_charger_fields():
    fields = by_key(RenogyCharger)
    for key in CHARGER_FIELDS:
        assert fields[key].source == ("column", key)
    assert fields["pv_power"].source == ("product", "pv_voltage", "pv_current")
    assert fields["alternator_power"].source == (
        "product", "alternator_voltage", "alternator_current")
    assert fields["output_power"].source == ("product", "battery_voltage", "charge_current")
    assert fields["charging_state"].stepped
    assert {k for k, f in fields.items() if f.overview} == {
        "charging_state", "charge_current", "pv_power", "alternator_power"}


BAD_FIELDS = {
    "repeat": (field(), field()),
    "bad key": (field(key="Cell 1"),),
    "newline in key": (field(key="a\n"),),
    "bad path": (field(source=("json", "details", "$; DROP")),),
    "quote in path": (field(source=("json", "details", '$."a\'"')),),
    "bad column": (field(source=("column", "a; DROP TABLE battery")),),
    "bad json column": (field(source=("json_min", "a)")),),
    "unknown form": (field(source=("sum", "a")),),
    "empty source": (field(source=()),),
    "too many parts": (field(source=("column", "a", "b")),),
    "not text": (field(source=("column", 1)),),
    "missing factor": (field(), field(key="p", source=("product", "a", "b"))),
    "product of a product": (
        field(), field(key="p", source=("product", "a", "a")),
        field(key="q", source=("product", "p", "a"))),
    "not a field": ("soc",),
}


@pytest.mark.parametrize("fields", BAD_FIELDS.values(), ids=BAD_FIELDS)
def test_bad_fields_are_refused(fields):
    with pytest.raises(ValueError):
        check_fields(fields)


def test_good_paths_and_a_product_before_its_factors():
    check_fields((
        field(key="p", source=("product", "a", "b")),
        field(), field(key="b", source=("json", "details", '$.a_1."two words"[10]')),
    ))


class BadField(FakeBattery):
    pass


@pytest.mark.parametrize("fields", BAD_FIELDS.values(), ids=BAD_FIELDS)
def test_registry_refuses_bad_field(monkeypatch, fields):
    monkeypatch.setattr(BadField, "fields", fields)
    point = EntryPoint("bad", "test_fields:BadField", "bluepowmon.battery_drivers")
    monkeypatch.setattr(registry, "entry_points", lambda group, name=None: [point])
    with pytest.raises(DriverLoadError, match="'bad'.*field"):
        load_driver("battery", "bad")


@pytest.mark.parametrize("kind", ["battery", "charger"])
def test_driver_without_fields(monkeypatch, kind):
    cls = f"Example{kind.title()}"
    point = EntryPoint("example", f"example_drivers:{cls}", f"bluepowmon.{kind}_drivers")
    monkeypatch.setattr(registry, "entry_points", lambda group, name=None: [point])
    assert load_driver(kind, "example").fields == ()


# --- against recorded replies -------------------------------------------------------

async def battery_reading():
    battery, _ = test_wattcycle.make(test_wattcycle.good_replies())
    return await battery.read()


async def charger_reading():
    stub = test_renogy.StubClient({
        test_renogy.build_read(0x60, 0x000C, 8): [test_renogy.MODEL],
        test_renogy.build_read(0x60, 0x0101, 37): [test_renogy.LIVE37],
    })
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    return await charger.read()


def value(db, table, fields, key):
    """What a field's source yields for the one stored row."""
    form, *args = fields[key].source
    if form == "product":
        a, b = (value(db, table, fields, k) for k in args)
        return None if a is None or b is None else a * b
    column, params = args[0], ()
    if form == "column":
        sql = column
    elif form == "json":
        sql, params = f"json_extract({column}, ?)", (args[1],)
    else:
        pick = {"json_min": "MIN(value)", "json_max": "MAX(value)",
                "json_spread": "MAX(value) - MIN(value)"}[form]
        sql = f"(SELECT {pick} FROM json_each({column}))"
    return db.execute(f"SELECT {sql} FROM {table}", params).fetchone()[0]


@pytest.mark.parametrize("cls, table, read", [
    (WattcycleBattery, "battery", battery_reading),
    (RenogyCharger, "charger", charger_reading),
])
async def test_every_declared_field_is_in_a_recorded_reading(tmp_path, cls, table, read):
    path = str(tmp_path / "x.db")
    store = Store(path)
    getattr(store, f"add_{table}")(table, await read())
    store.close()
    fields = by_key(cls)
    with contextlib.closing(sqlite3.connect(path)) as db:
        missing = [k for k in fields
                   if not isinstance(value(db, table, fields, k), int | float)]
    assert missing == []


async def test_every_number_in_the_battery_details_is_declared():
    details = (await battery_reading()).details
    present = {f"$.{part}.{key}" for part, values in details.items() if part != "raw"
               for key, v in values.items() if isinstance(v, int | float)}
    declared = {f.source[2] for f in WattcycleBattery.fields
                if f.source[:2] == ("json", "details")}
    assert declared == present


async def test_every_live_register_is_declared():
    reading = await charger_reading()
    direct = {int(f.source[2][2:-1]) for f in RenogyCharger.fields
              if f.source[:2] == ("json", "registers")}
    # these are decoded into columns of their own
    covered = {0, 1, 2, 3, 4, 6, 7, 31, 32}
    assert direct == set(range(len(reading.registers))) - covered
    assert "fault_bits" in by_key(RenogyCharger)
