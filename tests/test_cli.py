import asyncio
import dataclasses
import logging
import sqlite3
import struct

import pytest

from bluepowmon import cli
from bluepowmon.config import ConfigError
from bluepowmon.drivers import DriverError
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.service import Service
from bluepowmon.store import Store


def bat():
    return BatteryReading(
        ts=1.0, soc=55, voltage=13.2, current=0.0, cell_voltages=(3.3,) * 4, cell_temp_c=20.0,
        mos_temp_c=25.0, pcb_temp_c=25.0, remaining_ah=55.0, full_ah=100.0, design_ah=100.0,
        cycles=7, charge_mos_on=True, discharge_mos_on=True, protections=(), faults=(),
        warnings=(),
    )


def chg():
    return ChargerReading(
        ts=1.0, battery_voltage=13.2, charge_current=0.0, controller_temp_c=25,
        battery_temp_c=20, alternator_voltage=0.0, alternator_current=0.0, pv_voltage=0.0,
        pv_current=0.0, charging_state=0, fault_bits=0, model="TEST-MODEL",
    )


def write_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        f'db_path = "{(tmp_path / "x.db").as_posix()}"\n'
        '[battery]\naddress = "AA:BB:CC:DD:EE:01"\n'
        '[charger]\naddress = "AA:BB:CC:DD:EE:02"\n'
    )
    return str(path)


CHARGER_SETTINGS = {
    0xE001: struct.pack(">4H", 3000, 200, 3084, 4),
    0xE034: struct.pack(">5H", 0, 0, 0, 0, 700),
}


def run(tmp_path, monkeypatch, b, c, *flags):
    drivers = {"battery": b, "charger": c} if c else {"battery": b}
    monkeypatch.setattr(cli, "build_drivers", lambda cfg: drivers)
    return cli.main(["snapshot", "--config", write_config(tmp_path), *flags])


def test_snapshot_full_prints_settings(tmp_path, monkeypatch, capsys):
    b = FakeBattery([bat()], settings={30: b"\x00\x01"})
    c = FakeCharger([dataclasses.replace(chg(), registers=(0,) * 37)], settings=CHARGER_SETTINGS)
    assert run(tmp_path, monkeypatch, b, c, "--full") == 0
    out = capsys.readouterr().out
    assert "max charging current = 30.00 A" in out
    assert "DP 30 = 0001" in out
    assert "[charger live]" in out
    assert b.settings_reads == 1 and c.settings_reads == 1


def test_snapshot_without_full_unchanged(tmp_path, monkeypatch, capsys):
    b = FakeBattery([bat()])
    c = FakeCharger([chg()])
    assert run(tmp_path, monkeypatch, b, c) == 0
    out = capsys.readouterr().out
    assert "max charging current" not in out and "settings" not in out
    assert b.settings_reads == 0 and c.settings_reads == 0


def test_snapshot_full_settings_failure_exits_1(tmp_path, monkeypatch, capsys):
    b = FakeBattery([bat()], settings_failures=1)
    assert run(tmp_path, monkeypatch, b, None, "--full") == 1
    assert "settings read failed" in capsys.readouterr().err


def test_build_drivers_passes_hold_open(tmp_path):
    from bluepowmon.config import load_config

    path = write_config(tmp_path)
    assert cli.build_drivers(load_config(path))["charger"]._hold_open is False
    with open(path, "a") as f:
        f.write("hold_open = true\n")
    assert cli.build_drivers(load_config(path))["charger"]._hold_open is True


@pytest.mark.parametrize("item", [chg(), DriverError("away")])
def test_snapshot_closes_the_drivers(tmp_path, monkeypatch, item):
    # with hold_open the charger driver would otherwise keep its connection
    b, c = FakeBattery([bat()]), FakeCharger([item])
    run(tmp_path, monkeypatch, b, c, "--full")
    assert b.closes == 1 and c.closes == 1


# --- MCP beside the service -----------------------------------------------------------


@pytest.fixture
def service_run(tmp_path, monkeypatch):
    """`bluepowmon run` with one poll in place of the loops. Gives a function that runs it
    and the order in which things ended; ``serve`` stands in for the MCP server."""
    order = []

    def run(serve, after_poll=None):
        battery = FakeBattery([dataclasses.replace(bat(), soc=61)])
        monkeypatch.setattr(cli, "build_drivers", lambda _cfg: {
            "battery": battery, "charger": FakeCharger([chg()])})
        monkeypatch.setattr(cli, "serve", serve)

        async def once(self, stop):
            await self.poll_once()
            if after_poll is not None:
                after_poll()

        shutdown, close = Service.shutdown, Store.close

        async def noted_shutdown(self):
            await shutdown(self)
            order.append(f"safe {battery.writes}")

        def noted_close(self):
            order.append("store closed")
            close(self)

        monkeypatch.setattr(Service, "run", once)
        monkeypatch.setattr(Service, "shutdown", noted_shutdown)
        monkeypatch.setattr(Store, "close", noted_close)
        path = write_config(tmp_path)
        with open(path, "a") as f:
            f.write('[control]\nmode = "storage"\nallow_writes = true\n')
        return cli.main(["run", "--config", path])

    return run, order


SAFE = "safe [False, True]"


def test_the_store_closes_after_mcp_has_ended(service_run):
    run, order = service_run

    async def serve(_cfg, _api, stop):
        await stop.wait()
        while SAFE not in order:  # the batteries do not wait for this
            await asyncio.sleep(0)
        order.append("mcp ended")

    assert run(serve) == 0
    assert order == [SAFE, "mcp ended", "store closed"]


def test_mcp_that_does_not_end_is_cancelled(service_run, monkeypatch, caplog):
    run, order = service_run
    assert cli.MCP_END_S + cli.MCP_CANCEL_S <= 10
    monkeypatch.setattr(cli, "MCP_END_S", 0.05)

    async def serve(*_args):
        try:
            await asyncio.Event().wait()
        finally:
            order.append("mcp cancelled")

    assert run(serve) == 0
    assert order == [SAFE, "mcp cancelled", "store closed"]
    assert "did not end in time" in caplog.text


@pytest.mark.parametrize("broken", ["api", "serve"])
def test_a_fault_in_mcp_costs_only_mcp(service_run, monkeypatch, caplog, broken):
    run, order = service_run

    def fail(*_args):
        raise RuntimeError("broken")

    async def serve(*_args):
        fail()

    if broken == "api":
        monkeypatch.setattr(cli, "ControlApi", fail)
    assert run(serve) == 0
    assert order == [SAFE, "store closed"]
    assert "MCP is off" in caplog.text


def test_failure_of_the_service_ends_mcp_too(service_run):
    run, order = service_run

    async def serve(_cfg, _api, stop):
        await stop.wait()
        order.append("mcp ended")

    def fail():
        raise RuntimeError("broken")

    with pytest.raises(RuntimeError, match="broken"):
        run(serve, after_poll=fail)
    assert sorted(order[:2]) == ["mcp ended", SAFE] and order[2:] == ["store closed"]


def stored(tmp_path, column, table):
    db = sqlite3.connect(tmp_path / "x.db")
    try:
        return [text for text, in db.execute(f"SELECT {column} FROM {table}")]
    finally:
        db.close()


def test_database_reset_is_in_the_history(tmp_path, service_run, caplog):
    caplog.set_level(logging.INFO)
    (tmp_path / "x.db").write_bytes(b"not a database\n" * 200)

    async def serve(*_args):
        pass

    assert service_run[0](serve) == 0
    assert stored(tmp_path, "key", "events").count("database_reset") == 1
    assert caplog.text.count("alert [urgent] database_reset") == 1


@pytest.mark.parametrize("fault", ["driver", "service"])
def test_database_reset_is_kept_when_the_service_cannot_be_built(tmp_path, monkeypatch, fault):
    (tmp_path / "x.db").write_bytes(b"not a database\n" * 200)

    def build(_cfg):
        if fault == "driver":
            raise ConfigError("no such adapter")
        return {"battery": FakeBattery([bat()]), "charger": FakeCharger([chg()])}

    monkeypatch.setattr(cli, "build_drivers", build)
    path = write_config(tmp_path)
    with open(path, "a") as f:
        f.write("[alerts]\nno_such_alert = 3.0\n")
    assert cli.main(["run", "--config", path]) == cli.EXIT_CONFIG
    assert stored(tmp_path, "key", "events") == ["database_reset"]
    [waiting] = stored(tmp_path, "event", "outbox")  # sent by the next start
    assert "database_reset" in waiting
