"""The fields drivers declare: valid, refused when not, and present in real replies."""
import contextlib
import math
import sqlite3
from importlib.metadata import EntryPoint

import pytest
import test_renogy
import test_wattcycle
from test_history import BATTERY_FIELDS, CHARGER_FIELDS
from wattcycle_ble.models import WarningInfo

from bluepowmon.drivers import Field, check_fields, registry
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.drivers.registry import DriverLoadError, load_driver
from bluepowmon.drivers.renogy import RenogyCharger
from bluepowmon.drivers.wattcycle import WattcycleBattery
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


@pytest.mark.parametrize("cls", DRIVERS)
def test_no_field_reaches_identity(cls):
    for f in cls.fields:
        form, *args = f.source
        if form in ("product", "words"):
            continue
        column = args[0]
        if column == "details":
            # not $.raw, the replies as received: they hold the serial number
            assert form == "json" and args[1].startswith(("$.analog.", "$.warning.")), f.key
        else:
            assert column not in ("device", "model"), f.key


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
    assert {k for k, f in fields.items() if f.signed} == {"current", "power"}


def test_charger_fields():
    fields = by_key(RenogyCharger)
    for key in CHARGER_FIELDS:
        assert fields[key].source == ("column", key)
    assert fields["pv_power"].source == ("product", "pv_voltage", "pv_current")
    assert fields["alternator_power"].source == (
        "product", "alternator_voltage", "alternator_current")
    assert fields["output_power"].source == ("product", "battery_voltage", "charge_current")
    assert fields["charging_state"].stepped
    assert {k: (f.unit, f.scale) for k, f in fields.items() if f.scale != 1.0} == {
        "min_battery_voltage_today": ("V", 0.1),
        "max_battery_voltage_today": ("V", 0.1),
        "max_charge_current_today": ("A", 0.01),
    }
    # the two words stay, for the links to their charts
    assert fields["total_energy"].source == ("words", "total_energy_high", "total_energy_low")
    assert fields["total_energy"].unit == "Wh" and not fields["total_energy"].raw
    assert {k for k, f in fields.items() if f.overview} == {
        "charging_state", "charge_current", "pv_power", "alternator_power"}
    assert not any(f.signed for f in fields.values())  # its registers are unsigned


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
    "one word": (field(), field(key="w", source=("words", "a"))),
    "missing word": (field(), field(key="w", source=("words", "a", "b"))),
    "words of a product": (
        field(), field(key="p", source=("product", "a", "a")),
        field(key="w", source=("words", "p", "a"))),
    "product of words": (
        field(), field(key="w", source=("words", "a", "a")),
        field(key="p", source=("product", "w", "a"))),
    "scaled words": (field(), field(key="w", source=("words", "a", "a"), scale=0.1)),
    "not a field": ("soc",),
    "bits of a quantity": (field(bits=((1, "Hot"),)),),
    "bits and states": (field(stepped=True, bits=((1, "Hot"),), states=((0, "Off"),)),),
    "bits without names": (field(stepped=True, bits=(1, 2)),),
    "bits in a list": (field(stepped=True, bits=[(1, "Hot")]),),
    "bit twice": (field(stepped=True, bits=((1, "Hot"), (1, "Cold"))),),
    "empty bit name": (field(stepped=True, bits=((1, ""),)),),
    "no bit": (field(stepped=True, bits=((0, "Hot"),)),),
    "two bits": (field(stepped=True, bits=((3, "Hot"),)),),
    "negative bit": (field(stepped=True, bits=((-1, "Hot"),)),),
    "bit too high for the page": (field(stepped=True, bits=((1 << 31, "Hot"),)),),
    "text bit": (field(stepped=True, bits=(("1", "Hot"),)),),
    "states of a quantity": (field(states=((0, "Off"),)),),
    "states without names": (field(stepped=True, states=(0, 1)),),
    "states in a list": (field(stepped=True, states=[(0, "Off")]),),
    "state twice": (field(stepped=True, states=((1, "On"), (1, "Off"))),),
    "empty state name": (field(stepped=True, states=((1, " "),)),),
    "state name no text": (field(stepped=True, states=((1, 2),)),),
    "boolean state": (field(stepped=True, states=((True, "On"),)),),
    "nan state": (field(stepped=True, states=((math.nan, "On"),)),),
    "zero scale": (field(scale=0.0),),
    "nan scale": (field(scale=math.nan),),
    "infinite scale": (field(scale=math.inf),),
    "text scale": (field(scale="0.1"),),
    "boolean scale": (field(scale=True),),
    "scaled step": (field(scale=0.1, stepped=True),),
    "huge scale": (field(scale=10**400),),
    "scaled product": (field(), field(key="p", source=("product", "a", "a"), scale=0.1)),
}


@pytest.mark.parametrize("fields", BAD_FIELDS.values(), ids=BAD_FIELDS)
def test_bad_fields_are_refused(fields):
    with pytest.raises(ValueError):
        check_fields(fields)


def test_states_of_numbers_and_texts_are_good():
    check_fields((field(stepped=True, states=((0, "Off"), (2, "Boost"), ("idle", "Idle"))),))


def test_bits_are_good():
    check_fields((field(stepped=True, bits=((1, "Hot"), (1 << 30, "Cold"))),))


def test_states_are_named_where_their_meaning_is_known():
    """As docs/protocols.md and docs/app-commands.md have them, and no others."""
    battery, charger = (
        {k: f.states for k, f in by_key(cls).items() if f.states}
        for cls in (WattcycleBattery, RenogyCharger))
    assert charger == {"charging_state": (
        (0, "Not charging"), (2, "MPPT"), (3, "Equalization"), (4, "Boost"), (5, "Float"),
        (6, "Output limited"), (8, "Alternator only"), (9, "Reverse charging"),
        (10, "Hybrid"))}
    switches = {"charge_mos_on", "discharge_mos_on",
                *(f"cell_{n}_balancing" for n in range(1, 5))}
    normal = {"cell_temp_1_state", "cell_temp_2_state", *(f"warning_{name}_state" for name in (
        "voltage", "charge_current", "discharge_current", "mos_temperature", "pcb_temperature"))}
    assert battery == {
        **dict.fromkeys(switches, ((0, "off"), (1, "on"))),
        **dict.fromkeys(normal, ((0, "normal"),)),
        **{f"cell_{n}_state": ((0, "normal"), (2, "over-voltage warning"))
           for n in range(1, 5)},
        "warning_battery_mode": ((0, "not charging"), (1, "charging"))}


# how the library names what our bits are called
LIBRARY_NAMES = {
    "cell over-voltage": "cell_overcharge", "cell under-voltage": "cell_overdischarge",
    "pack over-voltage": "total_overcharge", "pack under-voltage": "total_overdischarge",
    "charge over-current": "charge_overcurrent",
    "discharge over-current": "discharge_overcurrent", "hardware": "hardware",
    "charge voltage high": "charge_voltage_high", "charge too hot": "charge_high_temp",
    "discharge too hot": "discharge_high_temp", "charge too cold": "charge_low_temp",
    "discharge too cold": "discharge_low_temp", "MOS too hot": "mos_high_temp",
    "surroundings too hot": "env_high_temp", "surroundings too cold": "env_low_temp",
    "cell": "cell", "charge MOS": "charge_mos", "discharge MOS": "discharge_mos",
    "temperature sensor": "temperature"}


@pytest.mark.parametrize("register, said", [
    ("status_register_1", "protections"), ("status_register_2", "protections"),
    ("status_register_5", "faults"), ("warning_register_1", "warnings"),
    ("warning_register_2", "warnings")])
def test_battery_bits_are_those_of_the_library(register, said):
    names = dict(by_key(WattcycleBattery)[f"warning_{register}"].bits)
    for bit in range(16):
        flags = getattr(WarningInfo(**{register: 1 << bit}), said)
        assert flags == [LIBRARY_NAMES[names[1 << bit]]] if 1 << bit in names else not flags


def test_charger_fault_bits():
    """As docs/app-commands.md has them."""
    fields = by_key(RenogyCharger)
    first, second = dict(fields["fault_bits"].bits), dict(fields["fault_bits_2"].bits)
    assert first[1 << 1] == "starter battery low voltage" and first[1 << 11] == "low temperature"
    assert second[1 << 0] == "battery over-discharge" and second[1 << 12] == "solar reversed"
    assert (len(first), len(second)) == (7, 11)


def test_raw_fields():
    battery, charger = ({k for k, f in by_key(cls).items() if f.raw}
                        for cls in (WattcycleBattery, RenogyCharger))
    assert battery == {f"{part}_{name}_count" for part in ("analog", "warning")
                       for name in ("cell", "temperature")}
    assert charger == {"solar_power_reported", "charge_power_reported", "total_energy_high",
                       "total_energy_low", *(k for k in by_key(RenogyCharger)
                                             if k.startswith("register_"))}
    assert "register_36" in charger


def test_good_paths_and_a_product_before_its_factors():
    check_fields((
        field(key="p", source=("product", "a", "b")),
        field(scale=-0.1), field(key="b", source=("json", "details", '$.a_1."two words"[10]')),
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
    if form in ("product", "words"):
        a, b = (value(db, table, fields, k) for k in args)
        if a is None or b is None:
            return None
        return a * b if form == "product" else a * 65536 + b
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


# details that only repeat a column of the reading
REPEATS = {f"$.analog.{key}" for key in (
    "soc", "module_voltage", "current", "remaining_capacity", "total_capacity",
    "mos_temperature", "pcb_temperature", "cell_voltages")}


def leaves(values, path):
    """The JSON paths of every number and boolean."""
    if isinstance(values, dict):
        return {p for k, v in values.items() for p in leaves(v, f"{path}.{k}")}
    if isinstance(values, list):
        return {p for i, v in enumerate(values) for p in leaves(v, f"{path}[{i}]")}
    return {path} if isinstance(values, int | float) else set()


async def test_every_number_in_the_battery_details_is_declared():
    details = (await battery_reading()).details
    present = leaves({k: v for k, v in details.items() if k != "raw"}, "$")
    present = {p for p in present if p.split("[")[0] not in REPEATS}
    declared = {f.source[2] for f in WattcycleBattery.fields
                if f.source[:2] == ("json", "details")}
    assert declared == present


def test_cell_sensors_and_states():
    fields = by_key(WattcycleBattery)
    for n in range(2):
        sensor = fields[f"cell_temp_{n + 1}"]
        assert sensor.source == ("json", "details", f"$.analog.cell_temperatures[{n}]")
        assert (sensor.group, sensor.unit, sensor.stepped) == ("Temperatures", "C", False)
    for n in range(4):
        balance = fields[f"cell_{n + 1}_balancing"]
        assert balance.source == ("json", "details", f"$.warning.balance_states[{n}]")
        assert balance.group == "Cells" and balance.stepped
        assert fields[f"cell_{n + 1}_state"].stepped


async def test_every_live_register_is_declared():
    reading = await charger_reading()
    direct = {int(f.source[2][2:-1]) for f in RenogyCharger.fields
              if f.source[:2] == ("json", "registers")}
    # these are decoded into columns of their own
    covered = {0, 1, 2, 3, 4, 6, 7, 31, 32}
    assert direct == set(range(len(reading.registers))) - covered
    assert "fault_bits" in by_key(RenogyCharger)
