import ast
import asyncio
import contextlib
import dataclasses
import getpass
import json
import logging
import os
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import tomllib
import types
from pathlib import Path

import httpx
import pytest

from bluepowmon import backup, cli, demo, demo_data, entry, lockfile
from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config, ConfigError, NotifyConfig, validate_config
from bluepowmon.drivers import DriverError
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.net import cli as net_cli
from bluepowmon.net.client import WifiClient, WifiTimeout, WifiUnavailable
from bluepowmon.notify import NtfyNotifier, deadman_ping
from bluepowmon.readings import BatteryReading, ChargerReading
from bluepowmon.service import Service
from bluepowmon.store import Store, open_store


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
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: drivers)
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


@pytest.mark.parametrize("command", ["run", "snapshot", "restore"])
def test_a_database_in_use_is_refused(tmp_path, monkeypatch, capsys, command):
    db = (tmp_path / "x.db").as_posix()

    @contextlib.contextmanager
    def held(path):
        assert path == db
        raise lockfile.InUse(path)
        yield

    built = []
    monkeypatch.setattr(lockfile, "hold", held)
    monkeypatch.setattr(cli, "build_drivers", lambda cfg, *_: built.append(cfg) or {})
    assert cli.main([command, "--config", write_config(tmp_path)]) == cli.EXIT_IN_USE == 75
    err = capsys.readouterr().err
    # the service is refused by a snapshot, and stopping the service would be wrong advice
    assert db in err and ("systemctl stop" in err) is (command != "run")
    assert ("snapshot" in err) is (command == "run")
    assert not built and not Path(db).exists()


@pytest.mark.parametrize("command", ["_run", "_snapshot"])
def test_the_lock_is_held_while_the_command_runs(tmp_path, monkeypatch, command):
    order = []

    @contextlib.contextmanager
    def hold(_path):
        order.append("lock")
        yield
        order.append("unlock")

    async def ran(*_args):
        order.append("ran")
        return 0

    monkeypatch.setattr(lockfile, "hold", hold)
    monkeypatch.setattr(cli, command, ran)
    assert cli.main([command[1:], "--config", write_config(tmp_path)]) == 0
    assert order == ["lock", "ran", "unlock"]


# --- check ------------------------------------------------------------------------------


@pytest.fixture
def only_reads(tmp_path, monkeypatch):
    """The database, its lock and the network must not be touched."""
    def refused(*_args, **_kw):
        raise AssertionError("check must not get here")

    monkeypatch.setattr(lockfile, "hold", refused)
    monkeypatch.setattr(cli, "open_store", refused)
    monkeypatch.setattr(cli, "serve", refused)
    monkeypatch.setattr(httpx.AsyncClient, "send", refused)


def test_check_accepts_a_good_config_and_touches_nothing(tmp_path, only_reads, capsys):
    path = write_config(tmp_path)
    assert cli.main(["check", "--config", path]) == 0
    assert "good" in capsys.readouterr().out
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]


@pytest.mark.parametrize("wifi", ['mode = "off"', 'mode = "nonsense"', "no_such = 1"])
def test_check_does_not_judge_the_wifi_section(tmp_path, only_reads, wifi):
    """It is the Wi-Fi service's: a mistake there must not stop the monitoring."""
    path = write_config(tmp_path)
    with open(path, "a", encoding="utf-8") as config:
        config.write(f"\n[wifi]\n{wifi}\n")
    assert cli.main(["check", "--config", path]) == 0


@pytest.mark.parametrize(("old", "new"), [
    ('[battery]', '[battery'),  # no TOML
    ('[battery]', '[battery]\nadress = "x"'),
    ('[battery]', '[battery]\nenabled = false'),
    ('[battery]', '[alerts]\nno_such = 1\n[battery]'),  # found when the service is made
    ('[battery]', '[battery]\ndriver = "no_such"'),
    ('[battery]', '[control]\nlow_soc = 101\n[battery]'),
])
def test_check_refuses_what_run_refuses_with_the_same_words(
        tmp_path, monkeypatch, capsys, old, new):
    path = Path(write_config(tmp_path))
    path.write_text(path.read_text().replace(old, new))
    said = []
    for command in ("check", "run"):
        assert cli.main([command, "--config", str(path)]) == cli.EXIT_CONFIG == 78
        said.append([line for line in capsys.readouterr().err.splitlines()
                     if line.startswith("error:")])
        if command == "check":
            assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]
    assert said[0] == said[1] and len(said[0]) == 1


# --- what the log shows --------------------------------------------------------------


@pytest.fixture
def library_loggers():
    """The loggers that setup_logging() quiets, at their default level, restored afterwards."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore", "wattcycle_ble")]
    before = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
    yield loggers
    for logger, level in zip(loggers, before, strict=True):
        logger.setLevel(level)


async def test_a_send_does_not_log_the_url(library_loggers, caplog):
    caplog.set_level(logging.INFO)
    cli.setup_logging()
    event = AlertEvent(wall=1.0, key="k", tier=Tier.URGENT, kind="raised", message="m")
    url = "https://ntfy.example/made-up-topic"
    transport = httpx.MockTransport(lambda _request: httpx.Response(200))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await NtfyNotifier(url, client=client).send(event) is True
        assert await deadman_ping(url, client) is None
    assert "made-up-topic" not in caplog.text


def test_libraries_log_only_warnings(library_loggers, caplog):
    caplog.set_level(logging.INFO)
    cli.setup_logging()
    assert [logger.level for logger in library_loggers] == [logging.WARNING] * 3
    assert logging.getLogger("wattcycle_ble.client").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("bluepowmon").isEnabledFor(logging.INFO)


@pytest.mark.parametrize("key", ["ntfy_url", "deadman_url"])
def test_plain_http_is_warned_about_without_the_url(key, caplog):
    def warned(url):
        caplog.clear()
        cli.warn_insecure(Config(devices=(), notify=NotifyConfig(**{key: url})))
        return [(r.levelname, r.getMessage()) for r in caplog.records]

    [(level, message)] = warned("http://push.example/made-up-topic")
    assert level == "WARNING" and f"notify.{key}" in message
    assert "push.example" not in message and "made-up-topic" not in message
    assert warned("https://push.example/made-up-topic") == []
    assert warned("HTTPS://push.example/made-up-topic") == []
    assert warned("") == []


def test_run_does_not_log_the_url_but_warns_about_plain_http(
        service_run, library_loggers, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    pinged = []

    def answer(request):
        pinged.append(str(request.url))
        return httpx.Response(200)

    fake = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(cli, "httpx", types.SimpleNamespace(AsyncClient=lambda **_kw: fake))

    async def serve(*_args):
        pass

    extra = '[notify]\ndeadman_url = "http://ping.example/made-up"\n'
    assert service_run[0](serve, extra=extra) == 0
    assert pinged == ["http://ping.example/made-up"]
    assert caplog.text.count("notify.deadman_url") == 1
    assert "ping.example" not in caplog.text


# --- the network interface beside the service ----------------------------------------


@pytest.fixture
def service_run(tmp_path, monkeypatch):
    """`bluepowmon run` with one poll in place of the loops. Gives a function that runs it
    and the order in which things ended; ``serve`` stands in for the listener, and gets
    MCP and the web page as "mcp app" and "web app". ``extra`` is added to the config."""
    order = []
    monkeypatch.setattr(cli, "_load_mcp", lambda: lambda _api: "mcp app")
    monkeypatch.setattr(cli, "_load_web", lambda: lambda _api: "web app")

    def run(serve, after_poll=None, extra=""):
        called = []
        if not (tmp_path / "x.db").exists():
            open_store(str(tmp_path / "x.db")).close()  # not one of those noted below

        def noted_serve(*args):
            called.append(args)
            return serve(*args)

        battery = FakeBattery([dataclasses.replace(bat(), soc=61)])
        monkeypatch.setattr(cli, "build_drivers", lambda _cfg, *_: {
            "battery": battery, "charger": FakeCharger([chg()])})
        monkeypatch.setattr(cli, "serve", noted_serve)

        async def once(self, stop):
            await self.poll_once()
            async with asyncio.timeout(20):  # the apps are built meanwhile
                while not called and any(t.get_name() == "network" for t in asyncio.all_tasks()):
                    await asyncio.sleep(0.01)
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
            f.write('[control]\nmode = "storage"\nallow_writes = true\n' + extra)
        return cli.main(["run", "--config", path])

    return run, order


SAFE = "safe [False, True]"


def test_the_store_closes_after_the_listener_has_ended(service_run):
    run, order = service_run

    async def serve(_cfg, _apps, stop):
        await stop.wait()
        while SAFE not in order:  # the batteries do not wait for this
            await asyncio.sleep(0)
        order.append("network ended")

    assert run(serve) == 0
    assert order == [SAFE, "network ended", "store closed"]


def test_a_listener_that_does_not_end_is_cancelled(service_run, monkeypatch, caplog):
    run, order = service_run
    assert cli.NETWORK_END_S + cli.NETWORK_CANCEL_S <= 10
    monkeypatch.setattr(cli, "NETWORK_END_S", 0.05)

    async def serve(*_args):
        try:
            await asyncio.Event().wait()
        finally:
            order.append("network cancelled")

    assert run(serve) == 0
    assert order == [SAFE, "network cancelled", "store closed"]
    assert "did not end in time" in caplog.text


@pytest.mark.parametrize("broken", ["api", "serve"])
def test_a_fault_in_the_listener_costs_only_the_network(service_run, monkeypatch, caplog, broken):
    run, order = service_run

    def fail(*_args):
        raise RuntimeError("broken")

    async def serve(*_args):
        fail()

    if broken == "api":
        monkeypatch.setattr(cli, "ControlApi", fail)
    assert run(serve) == 0
    assert order == [SAFE, "store closed"]
    assert "network interface is off" in caplog.text


@pytest.fixture
def served(service_run):
    """Runs the service and gives the apps that would have been served, or None."""
    def run(extra=""):
        got = []

        async def serve(_cfg, apps, _stop):
            got.append(apps)

        assert service_run[0](serve, extra=extra) == 0
        assert service_run[1] == [SAFE, "store closed"]
        return got[0] if got else None

    return run


MCP_OFF, WEB_OFF = "[mcp]\nenabled = false\n", "[web]\nenabled = false\n"


@pytest.mark.parametrize("extra, apps", [
    ("", {"/mcp": "mcp app", "/": "web app"}),
    (WEB_OFF, {"/mcp": "mcp app"}),
    (MCP_OFF, {"/": "web app"}),
    (MCP_OFF + WEB_OFF, None),
])
def test_what_is_switched_on_is_served(served, caplog, extra, apps):
    assert served(extra) == apps
    assert ("The network interface is open: anyone who can reach port 8765 can read this system "
            "and change it. Set server.token to require a token" in caplog.text) == bool(apps)


def test_both_share_one_control_api(served, monkeypatch):
    apis = []
    for load in ("_load_mcp", "_load_web"):
        monkeypatch.setattr(cli, load, lambda: lambda api: apis.append(api) or "app")
    served()
    assert len(apis) == 2 and apis[0] is apis[1]


class Panic(BaseException):
    """What a crash in a compiled (Rust) module raises."""


@pytest.mark.parametrize("stage", ["import", "build"])
@pytest.mark.parametrize("error", [ImportError("h11"), RuntimeError("broken"), SystemExit(3),
                                   Panic()])
@pytest.mark.parametrize("load, name, left", [
    ("_load_mcp", "MCP", {"/": "web app"}), ("_load_web", "The web page", {"/mcp": "mcp app"})])
def test_a_fault_in_one_leaves_the_other(served, monkeypatch, caplog, load, name, left, stage,
                                         error):
    def fail(*_args):
        raise error

    monkeypatch.setattr(cli, load, fail if stage == "import" else lambda: fail)
    assert served() == left
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage().startswith(f"{name} is off")


def test_a_fault_in_both_serves_nothing(served, monkeypatch, caplog):
    def fail():
        raise ImportError("h11")

    monkeypatch.setattr(cli, "_load_mcp", fail)
    monkeypatch.setattr(cli, "_load_web", fail)
    assert served() is None
    assert "MCP is off" in caplog.text and "The web page is off" in caplog.text


@pytest.mark.parametrize("module, load", [
    ("mcp.server.mcpserver", cli._load_mcp), ("bluepowmon.web", cli._load_web)])
async def test_a_missing_module_is_logged(monkeypatch, caplog, module, load):
    monkeypatch.setitem(sys.modules, module, None)
    assert await cli._build_app("It", load, None, asyncio.Event()) is None
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert "It is off: its libraries cannot be loaded" in caplog.text


async def test_the_web_app_comes_from_its_module(monkeypatch):
    web = types.ModuleType("bluepowmon.web")
    web.build_app = lambda api: ("web", api)
    monkeypatch.setitem(sys.modules, "bluepowmon.web", web)
    app = await cli._build_app("It", cli._load_web, "the api", asyncio.Event())
    assert app == ("web", "the api")


@pytest.mark.parametrize("error", [KeyboardInterrupt, asyncio.CancelledError])
async def test_interrupts_while_an_app_is_built_are_not_swallowed(error):
    def interrupted(_api):
        raise error

    with pytest.raises(error):  # not in a task, which would end the test's loop
        await cli._build_app("It", lambda: interrupted, None, asyncio.Event())


async def test_a_slow_import_does_not_hold_up_the_stop():
    release, stop = threading.Event(), asyncio.Event()
    task = asyncio.create_task(cli._build_app("It", lambda: release.wait(20), None, stop))
    try:
        await asyncio.sleep(0.05)
        assert not task.done()
        stop.set()
        assert await asyncio.wait_for(task, 1) is None
    finally:
        release.set()


def test_failure_of_the_service_ends_the_listener_too(service_run):
    run, order = service_run

    async def serve(_cfg, _apps, stop):
        await stop.wait()
        order.append("network ended")

    def fail():
        raise RuntimeError("broken")

    with pytest.raises(RuntimeError, match="broken"):
        run(serve, after_poll=fail)
    assert sorted(order[:2]) == ["network ended", SAFE] and order[2:] == ["store closed"]


def stored(tmp_path, column, table):
    db = sqlite3.connect(tmp_path / "x.db")
    try:
        return [text for text, in db.execute(f"SELECT {column} FROM {table}")]
    finally:
        db.close()


@pytest.mark.parametrize("fault", ["driver", "service"])
def test_a_damaged_database_stays_when_the_service_cannot_be_built(tmp_path, monkeypatch, fault):
    """So the next start finds it, and tells of it."""
    garbage = b"not a database\n" * 200
    (tmp_path / "x.db").write_bytes(garbage)

    def build(_cfg, _scanner):
        if fault == "driver":
            raise ConfigError("no such adapter")
        return {"battery": FakeBattery([bat()]), "charger": FakeCharger([chg()])}

    monkeypatch.setattr(cli, "build_drivers", build)
    path = write_config(tmp_path)
    with open(path, "a") as f:
        f.write("[alerts]\nno_such_alert = 3.0\n")
    assert cli.main(["run", "--config", path]) == cli.EXIT_CONFIG
    assert (tmp_path / "x.db").read_bytes() == garbage
    # The empty lock file beside the database stays (Linux); nothing else may appear.
    assert [p.name for p in tmp_path.glob("x.db?*")] in ([], ["x.db.lock"])


# --- the command restore --------------------------------------------------------------


NOW = 1_800_000_000.0


@pytest.fixture
def backups(tmp_path):
    """Two good ones and a newer one that is damaged; the database says "now"."""
    made = []
    for days, mark in ((7, "old"), (1, "new")):
        store = Store(str(tmp_path / f"{mark}.db"))
        store.put({"mark": mark, "limits": "{}", "cold_seen": "none",
                   "backup": '{"last": [1, false, "x"], "alerts": {"backup_failed": "x"}}'},
                  outbox=["{}"])
        store.close()
        made.append(backup.make(
            str(tmp_path / f"{mark}.db"), tmp_path / "backups", NOW - days * 86400, lambda: False))
    (tmp_path / "backups" / backup.file_name(NOW)).write_bytes(b"no database " * 999)
    store = Store(str(tmp_path / "x.db"))
    store.set_state("mark", "now")
    store.close()
    return made


def mark_of(tmp_path):
    return stored(tmp_path, "value", "state WHERE key = 'mark'")


def test_restore_takes_the_newest_good_backup(tmp_path, backups, capsys, monkeypatch):
    old, new = backups
    monkeypatch.setattr(cli, "build_drivers", None)  # no device is touched
    assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    assert mark_of(tmp_path) == ["new"]
    [aside] = tmp_path.glob("x.db.before-restore-*")
    out = capsys.readouterr().out
    assert str(new) in out and str(aside) in out and "2027-01-14 08:00 UTC" in out
    with contextlib.closing(Store(str(aside))) as store:
        assert store.get_state("mark") == "now"
    with contextlib.closing(Store(str(tmp_path / "x.db"))) as store:
        assert store.get_state("cold_seen") == "unknown" and store.get_state("limits") is None
        assert store.outbox_count() == 0
        saved = json.loads(store.get_state("backup"))
    assert saved["last"] == [NOW - 86400, True, str(new)] and saved["alerts"] == {}
    assert len(list(new.parent.iterdir())) == 3


def history(tmp_path, days, readings, **options):
    """A backup of a database of its own, made so many days ago."""
    path = tmp_path / f"{days}.db"
    store = Store(str(path))
    for n in range(readings):
        store.add_battery("house", dataclasses.replace(
            demo_data.battery(NOW), ts=float(n), details={"x": f"READING-{n}-"}))
    store.set_state("mark", str(days))
    if options:
        store.set_state("options", json.dumps(options))
    store.close()
    return backup.make(str(path), tmp_path / "backups", NOW - days * 86400, lambda: False)


def lose_a_page(path):
    data = path.read_bytes()
    at = data.index(b"READING-") // 4096 * 4096
    path.write_bytes(data[:at] + b"\xa5" * 4096 + data[at + 4096:])


TENTH = "a newer one has less than a tenth of the readings"


def test_restore_says_why_it_does_not_take_the_newest(tmp_path, capsys):
    old = history(tmp_path, 7, 20, battery={"mode": "storage", "low_soc": 41},
                  service={"poll_interval_s": 30})
    new = history(tmp_path, 1, 0, battery={"mode": "travel"})
    newest = tmp_path / "backups" / backup.file_name(NOW)
    newest.write_bytes(b"no database " * 999)
    assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    assert mark_of(tmp_path) == ["7"]
    out = capsys.readouterr().out
    assert "It is not the newest: " + TENTH in out and "--from" in out
    assert "The mode of battery is now storage\n" in out
    assert "battery low_soc = 41, service poll_interval_s = 30" in out
    assert f"taken: {old.name}, 20 readings\n" in out
    assert f"other: {new.name}, 0 readings, mode of battery: travel\n" in out
    assert f"other: {newest.name}, damaged" in out


def test_restore_tells_the_mode_of_the_config_file_and_of_a_chosen_file(tmp_path, capsys):
    old = history(tmp_path, 7, 5, battery={"mode": "storage"})
    history(tmp_path, 1, 5)
    assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "It is the newest one that is good" in out and "storage" not in out
    assert "The mode of battery is now travel (config file)\n" in out
    assert "other options" not in out
    assert cli.main(["restore", "--config", write_config(tmp_path), "--from", str(old)]) == 0
    assert "The mode of battery is now storage\n" in capsys.readouterr().out


def test_one_that_cannot_be_counted_keeps_its_place(tmp_path, capsys, monkeypatch):
    history(tmp_path, 8, 30)
    new = history(tmp_path, 1, 33)
    real = backup._readings
    monkeypatch.setattr(
        backup, "_readings", lambda path, stop: None if path == new else real(path, stop))
    assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert mark_of(tmp_path) == ["1"] and "It is the newest one that is good" in out
    assert f"taken: {new.name}, cannot be counted" in out


@pytest.mark.parametrize("damaged", [True, False])
def test_a_damaged_backup_does_not_put_others_last(tmp_path, capsys, damaged):
    large, middle, newest = (
        history(tmp_path, days, n) for days, n in ((15, 400), (8, 44), (1, 36)))
    if damaged:
        lose_a_page(large)
    assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert mark_of(tmp_path) == (["1"] if damaged else ["8"])
    assert ("It is the newest one that is good" in out) == damaged
    assert (TENTH in out) != damaged
    assert (f"other: {large.name}, damaged" in out) == damaged


def test_restore_from_a_file(tmp_path, backups, capsys):
    assert cli.main(["restore", "--config", write_config(tmp_path), "--from",
                     str(backups[0])]) == 0
    assert mark_of(tmp_path) == ["old"]
    [aside] = tmp_path.glob("x.db.before-restore-*")  # and back again
    assert cli.main(["restore", "--config", write_config(tmp_path), "--from", str(aside)]) == 0
    assert mark_of(tmp_path) == ["now"]


@pytest.mark.parametrize("source", ["damaged", "missing", "itself", "empty", None])
def test_restore_without_a_good_backup_changes_nothing(tmp_path, backups, capsys, source):
    args = ["restore", "--config", write_config(tmp_path)]
    (tmp_path / "empty").write_bytes(b"")
    if source is None:
        for path in backups:
            path.write_bytes(b"")
    else:
        args += ["--from", str({
            "damaged": tmp_path / "backups" / backup.file_name(NOW), "itself": tmp_path / "x.db",
            "missing": tmp_path / "none.db", "empty": tmp_path / "empty"}[source])]
    def files():  # without the empty lock file, which the command makes on Linux
        return {p.name: p.read_bytes() for p in tmp_path.iterdir()
                if p.is_file() and p.name != "x.db.lock"}

    before = files()
    assert cli.main(args) == 1
    assert files() == before
    assert not (tmp_path / "x.db.lock").exists() or (tmp_path / "x.db.lock").read_bytes() == b""
    captured = capsys.readouterr()
    assert "error: " in captured.err and captured.out == ""


def test_restore_without_a_database(tmp_path, backups, capsys):
    (tmp_path / "x.db").unlink()
    assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    assert mark_of(tmp_path) == ["new"] and "kept as" not in capsys.readouterr().out
    with contextlib.closing(Store(str(tmp_path / "x.db"))) as store:
        assert json.loads(store.get_state("backup"))["restored"]["kept"] is None


# --- the demonstration ----------------------------------------------------------------


@pytest.mark.parametrize("args", [
    ["--host", "0.0.0.0"], ["--port", "0"], ["--port", "65536"], ["--port", "x"],
    ["--offline", "shed"], ["--proposal-ttl", "0"], ["--config", "config.toml"],
])
def test_demo_refuses(args, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_run_demo", None)
    with pytest.raises(SystemExit) as refused:
        cli.main(["demo", *args])
    assert refused.value.code == 2
    assert "error:" in capsys.readouterr().err


@pytest.mark.parametrize("args, wanted", [
    ([], (8765, None, 600, None, False)),
    (["--port", "9000", "--offline", "roof", "--proposal-ttl", "20", "--read-only", "house",
      "--fault"], (9000, "roof", 20, "house", True)),
])
def test_demo_flags(args, wanted, monkeypatch):
    got = []
    monkeypatch.setattr(cli, "_run_demo", lambda *a: got.append(a) or 0)
    assert cli.main(["demo", *args]) == 0
    assert got == [wanted]


@pytest.mark.parametrize("args, full", [
    (["run", "--config", "x.toml"], None), (["--config", "x.toml", "run"], None),
    (["snapshot", "--config", "x.toml", "--full"], True),
    (["--config", "x.toml", "snapshot", "--full"], True),
])
def test_config_goes_before_or_after_the_command(args, full, monkeypatch, tmp_path):
    got = []
    cfg = types.SimpleNamespace(db_path=str(tmp_path / "x.db"))
    monkeypatch.setattr(cli, "load_config", lambda path: got.append(path) or cfg)

    async def ran(*with_args):
        got.append(with_args)
        return 0

    monkeypatch.setattr(cli, "_run", ran)
    monkeypatch.setattr(cli, "_snapshot", ran)
    assert cli.main(args) == 0
    assert got == ["x.toml", (cfg,) if full is None else (cfg, full)]


@pytest.mark.parametrize("args", [["run"], ["check"], ["snapshot"], ["--config", "x.toml"],
                                  ["restore"], ["restore", "--from", "x.db"],
                                  ["--config", "x.toml", "demo"]])
def test_config_is_for_run_and_snapshot_only(args, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_run_demo", None)
    with pytest.raises(SystemExit) as refused:
        cli.main(args)
    assert refused.value.code == 2 and "error:" in capsys.readouterr().err


def no_bluetooth(*_args, **_kwargs):
    raise AssertionError("the demonstration must not use Bluetooth")


@pytest.mark.parametrize("args, tiers", [([], []), (["--fault"], ["urgent", "warning"])])
def test_demo_can_show_faults_of_the_service(args, tiers, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(demo, "HISTORY_DAYS", 1)
    monkeypatch.setattr(cli, "_load_mcp", lambda: lambda _api: "mcp app")
    monkeypatch.setattr(cli, "_load_web", lambda: lambda api, wifi=None: api)
    seen = []

    async def serve(server, apps, stop):
        seen.append(apps["/"].status()["service"]["faults"])
        raise KeyboardInterrupt  # as Ctrl+C on Windows

    monkeypatch.setattr(cli, "serve", serve)
    assert cli.main(["demo", *args]) == 0
    [faults] = seen
    assert [f["tier"] for f in faults] == tiers
    assert all(f["message"] and f["since"] for f in faults)


def test_demo_runs_on_made_up_devices_and_leaves_nothing(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(demo, "HISTORY_DAYS", 1)
    monkeypatch.setattr("bleak.BleakScanner.__init__", no_bluetooth)
    monkeypatch.setattr("bleak.BleakClient.__init__", no_bluetooth)
    monkeypatch.setattr(cli, "build_drivers", no_bluetooth)
    monkeypatch.setattr(cli, "_load_mcp", lambda: lambda _api: "mcp app")
    monkeypatch.setattr(cli, "_load_web", lambda: lambda api, wifi=None: (api, wifi))
    seen = []

    async def serve(server, apps, stop):
        api, wifi = apps["/"]
        async with asyncio.timeout(20):
            while (await wifi.request("state"))["state"]["phase"] != "joined":  # it ticks
                await asyncio.sleep(0.01)
            while any(d["reading"] is None for d in api.status()["devices"].values()):
                await asyncio.sleep(0.01)
        seen.append((server, api.status()["devices"], api.catalogue()["devices"],
                     await api.history("house", ["soc"], 24, 0, 24),
                     await api.propose("trailer", "mode", "travel"),
                     [p.name for p in tmp_path.iterdir()]))
        raise KeyboardInterrupt  # as Ctrl+C on Windows

    monkeypatch.setattr(cli, "serve", serve)
    assert cli.main(["demo", "--port", "9000", "--proposal-ttl", "20"]) == 0
    [(server, status, catalogue, history, proposal, folders)] = seen
    # asyncio may report here what it still finds of the tests before
    made_up, writes = [r.getMessage() for r in caplog.records if r.name == "bluepowmon"][:2]
    assert "made up" in made_up and "writes are allowed" in writes
    assert (server.host, server.port, server.token) == ("127.0.0.1", 9000, "")
    assert list(status) == list(demo.DEVICES) == ["house", "trailer", "dc-dc", "roof"]
    assert [d["battery"] for d in catalogue] == [None, None, "house", None]
    assert {d["driver"] for d in catalogue} == {"fake"}
    assert [len(d["alerts"]) for d in status.values()] == [0, 1, 0, 0]
    assert status["house"]["values"]["current"] > 1 > -1 > status["trailer"]["values"]["current"]
    assert len(history["points"]) >= 24
    assert proposal["new"] == "travel"
    assert len(folders) == 1 and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGBREAK"])
def test_demo_leaves_nothing_when_it_is_ended_by_a_signal(tmp_path, monkeypatch, name):
    if (sig := getattr(signal, name, None)) is None:
        pytest.skip("not on this platform")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    before, seen = signal.getsignal(sig), []

    def prepare(db_path, *_args):
        Path(db_path).write_bytes(b"")
        seen.append(len(list(tmp_path.iterdir())))
        signal.raise_signal(sig)

    monkeypatch.setattr(demo, "prepare", prepare)
    assert cli.main(["demo"]) == 0
    assert seen == [1] and list(tmp_path.iterdir()) == []
    assert signal.getsignal(sig) == before


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGBREAK"])
def test_demo_does_not_end_by_a_signal_that_is_ignored(tmp_path, monkeypatch, name):
    """As under nohup."""
    if (sig := getattr(signal, name, None)) is None:
        pytest.skip("not on this platform")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    before, seen = signal.signal(sig, signal.SIG_IGN), []

    def prepare(*_args):
        signal.raise_signal(sig)
        seen.append(signal.getsignal(sig))
        raise KeyboardInterrupt

    monkeypatch.setattr(demo, "prepare", prepare)
    try:
        assert cli.main(["demo"]) == 0
        assert seen == [signal.SIG_IGN] and signal.getsignal(sig) == signal.SIG_IGN
    finally:
        signal.signal(sig, before)


NOW = 1_800_000_000.0


def age(path, seconds=90000):
    os.utime(path, (NOW - seconds, NOW - seconds))


def leftover(tmp_path, name="bluepowmon-demo-ab12_xyz", files=("demo.db",), marker=None):
    made = tmp_path / name
    made.mkdir()
    for f in files:
        (made / f).write_bytes(b"x")
    if marker is None:
        marker = demo.MARKER_TEXT
    if marker:
        (made / demo.MARKER).write_bytes(marker.encode())
    for f in [*made.iterdir(), made]:
        age(f)
    return made


@pytest.mark.parametrize("files", [
    (), ("demo.db",), ("demo.db", "demo.db-wal", "demo.db-shm", "demo.db-journal"),
    ("demo.db", "wifi-options.json", "wifi-state.json")])
def test_demo_removes_what_an_earlier_one_left(tmp_path, files):
    leftover(tmp_path, files=files)
    demo.remove_leftovers(tmp_path, NOW)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("how", [
    {"marker": ""}, {"marker": "something else"}, {"marker": demo.MARKER_TEXT + "more"},
    {"files": ("demo.db", "notes.txt")}, {"files": ("demo.db.backup-2025.zip",)},
    {"files": ("demo.db", "demo.db-wal2")}, {"name": "bluepowmon-demo-mine"},
    {"name": "bluepowmon-demo-ab12_xyz9"}, {"name": "bluepowmon-demo-AB12_XYZ"},
    {"name": "my-bluepowmon-demo-ab12_xyz"}])
def test_demo_leaves_alone_what_it_did_not_make(tmp_path, how):
    made = leftover(tmp_path, **how)
    there = sorted(p.name for p in made.iterdir())
    demo.remove_leftovers(tmp_path, NOW)
    assert sorted(p.name for p in made.iterdir()) == there


@pytest.mark.parametrize("young", ["", "demo.db", "demo.db-wal", demo.MARKER])
def test_demo_leaves_alone_what_changed_within_a_day(tmp_path, young):
    """Another one can have been running for days."""
    made = leftover(tmp_path, files=("demo.db", "demo.db-wal"))
    age(made / young, 86000)
    demo.remove_leftovers(tmp_path, NOW)
    assert len(list(made.iterdir())) == 3


@pytest.mark.parametrize("name", ["demo.db-wal", demo.MARKER])
def test_demo_leaves_alone_a_folder_in_place_of_a_file(tmp_path, name):
    made = leftover(tmp_path, marker="" if name == demo.MARKER else None)
    (made / name).mkdir()
    age(made / name)
    age(made)
    demo.remove_leftovers(tmp_path, NOW)
    assert (made / name).is_dir() and (made / "demo.db").exists()


def test_demo_leaves_alone_a_file_with_the_name_of_a_folder(tmp_path):
    (tmp_path / "bluepowmon-demo-ab12_xyz").write_bytes(b"x")
    age(tmp_path / "bluepowmon-demo-ab12_xyz")
    demo.remove_leftovers(tmp_path, NOW)
    assert len(list(tmp_path.iterdir())) == 1


def link_folder(link, target):
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def test_demo_does_not_follow_a_link_to_a_folder(tmp_path):
    (tmp_path / "temp").mkdir()
    real = leftover(tmp_path, name="kept")  # with all that the clean-up asks for
    link = tmp_path / "temp" / "bluepowmon-demo-junction"
    link_folder(link, real)
    demo.remove_leftovers(tmp_path / "temp", NOW)
    assert len(list(real.iterdir())) == 2 and os.path.lexists(link)


def test_demo_does_not_take_a_link_for_one_of_its_files(tmp_path):
    made, real = leftover(tmp_path, files=()), tmp_path / "real"
    real.write_bytes(b"x")
    age(real)
    try:
        os.symlink(real, made / "demo.db")
    except OSError:
        pytest.skip("links to files need a right here")
    age(made)
    demo.remove_leftovers(tmp_path, NOW)
    assert len(list(made.iterdir())) == 2 and real.exists()


def test_demo_removes_the_folder_that_it_makes_itself(tmp_path, monkeypatch):
    """If it was killed: here by a copy of the folder while it runs."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(demo, "HISTORY_DAYS", 1)
    left, prepare = tmp_path / "bluepowmon-demo-copy0000", demo.prepare

    def stopped(db_path, *args):
        prepare(db_path, *args)
        shutil.copytree(Path(db_path).parent, left)
        for f in [*left.iterdir(), left]:
            os.utime(f, (1e9, 1e9))
        raise KeyboardInterrupt

    monkeypatch.setattr(demo, "prepare", stopped)
    assert cli.main(["demo"]) == 0
    assert (left / "demo.db").exists() and [p for p in tmp_path.iterdir()] == [left]
    monkeypatch.setattr(demo, "prepare", lambda *_args: (_ for _ in ()).throw(KeyboardInterrupt))
    assert cli.main(["demo"]) == 0
    assert list(tmp_path.iterdir()) == []


async def test_demo_devices_change_and_one_can_go_offline(tmp_path):
    now = [1_800_000_000.0]
    clock = lambda: now[0]  # noqa: E731
    drivers = demo.prepare(str(tmp_path / "demo.db"), "dc-dc", clock, clock)
    before = [await d.read() for d in drivers.values()]
    now[0] += 29
    after = [await d.read() for d in drivers.values()]
    assert [r.ts for r in after] == [now[0]] * 4
    assert before[0].current != after[0].current and before[2].pv_current != after[2].pv_current
    now[0] += 1
    for name, driver in drivers.items():
        if name != "dc-dc":
            await driver.read()
            continue
        for call in (driver.read, driver.read_settings):
            with pytest.raises(DriverError, match="offline"):
                await call()
        with pytest.raises(DriverError, match="offline"):
            await driver.write_setting("max_charging_current", 10)
        assert driver.setting_writes == []


# one valid other value of every setting; user type first, as most of the charger's need it
_OTHER_VALUES = {
    "house": {
        "charge_voltage_limit": 14.2, "charge_current_limit": 100, "discharge_current_limit": 150,
        "discharge_cutoff_voltage": 10.5, "charge_high_temp": 52, "charge_low_temp": 1,
        "discharge_high_temp": 58, "discharge_low_temp": -18, "sleep_timeout": 10,
        "parallel_mode": True, "discharge": False},
    "roof": {
        "battery_type": "user", "max_charging_current": 20, "over_voltage_protection": 15.5,
        "equalization_voltage": 14.6, "boost_voltage": 14.4, "float_voltage": 13.6,
        "low_voltage_recover": 12.8, "low_voltage_warning": 12.2, "low_voltage_disconnect": 11.0,
        "equalization_duration": 60, "boost_duration": 60, "equalization_interval": 14,
        "low_solar_cutoff": 2}}


@pytest.mark.parametrize("name", _OTHER_VALUES)
async def test_demo_settings_are_plausible_and_writes_stick(name, tmp_path):
    driver = demo.prepare(str(tmp_path / "demo.db"))[name]

    async def present():
        return driver.setting_values(await driver.read_settings(), await driver.read())

    before = await present()
    for s in driver.settings:
        assert s.parse(before[s.key]) == before[s.key]
    for key, value in _OTHER_VALUES[name].items():
        setting = next(s for s in driver.settings if s.key == key)
        driver.check_setting(key, setting.parse(value), await present())
        await driver.write_setting(key, value)
        assert (await present())[key] == value != before[key]
    if name == "house":
        assert (await driver.read_cold_limits()).trip_c == 1
        await driver.set_charge_mos(False)
        assert (await driver.read()).current == 0
        assert set(_OTHER_VALUES[name]) == {s.key for s in driver.settings}
    else:
        await driver.write_setting("battery_type", "lithium")
        await driver.write_setting("boost_voltage", 14.0)
        values = await present()
        assert values["float_voltage"] == 14.0 and values["lithium_activation"] is True


@pytest.mark.parametrize("read_only", [None, *demo.BATTERIES])
def test_demo_config_is_one_that_a_file_could_have(read_only):
    cfg = demo.config("x.db", 8765, read_only)
    validate_config(cfg)
    assert [d.name for d in cfg.devices if d.kind == "battery" and not d.control.allow_writes
            ] == ([read_only] if read_only else [])
    with pytest.raises(FileExistsError):
        demo.prepare(str(Path(__file__)))


def test_run_passes_the_adapter_on_and_what_the_scan_hears(tmp_path, monkeypatch):
    released, scanners, heard, checked = [], [], [], []

    class Adapter:
        async def release(self, addresses):
            released.append(sorted(addresses))
            return []

    def build(_cfg, scanner):
        scanners.append(scanner)
        return {"battery": FakeBattery([bat()]), "charger": FakeCharger([chg()])}

    async def run_once(self, stop):
        monkeypatch.setattr(self.devices["charger"], "heard", lambda: heard.append(1))
        scanners[0].on_heard("AA:BB:CC:DD:EE:02")
        await self._rt.release(["x"])
        assert self.bluetooth["state"] == "ok"
        checked.append(1)

    monkeypatch.setattr(cli, "build_drivers", build)
    monkeypatch.setattr(cli.adapter, "system_adapter", Adapter)
    monkeypatch.setattr(Service, "run", run_once)
    path = write_config(tmp_path)
    with open(path, "a") as f:
        f.write("[mcp]\nenabled = false\n[web]\nenabled = false\n")
    assert cli.main(["run", "--config", path]) == 0
    assert heard == checked == [1] and released == [["x"]]


# --- the Wi-Fi service and its commands ------------------------------------------------

_SOURCE = Path(cli.__file__).parent


def imports(path):
    """Every module the file imports anywhere, with relative imports resolved."""
    package = ["bluepowmon", *path.relative_to(_SOURCE).parts[:-1]]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            module = ".".join(base + ([node.module] if node.module else []))
            # a name after "from package" can be a module of its own
            yield from (f"{module}.{alias.name}" if module in ("bluepowmon", "bluepowmon.net")
                        else module for alias in node.names)


def test_net_run_without_nmcli_exits_78(monkeypatch, caplog):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert cli.main(["net", "run", "--config", "does-not-exist.toml"]) == 78
    assert "NetworkManager is needed" in caplog.text


def test_main_service_modules_do_not_import_net():
    for path in _SOURCE.rglob("*.py"):
        if path.relative_to(_SOURCE).parts[0] == "net" or path.name in ("demo.py", "entry.py"):
            continue
        used = {m for m in imports(path) if m.startswith("bluepowmon.net")}
        if path == _SOURCE / "cli.py":  # the net command, imported when it is asked for
            used -= {"bluepowmon.net.cli"}
            top = ast.parse(path.read_text(encoding="utf-8")).body
            assert not [n for n in top if "bluepowmon.net" in ast.dump(n)
                        and isinstance(n, ast.Import | ast.ImportFrom)]
        assert used <= {"bluepowmon.net.client"}, path


def test_run_does_not_load_the_net_command():
    code = ("import sys; from bluepowmon import cli; "
            "cli._arguments(['run', '--config', 'x']); "
            "print([m for m in sys.modules if m.startswith('bluepowmon.net')])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert out.strip() == "[]"


def test_net_client_imports_only_the_standard_library():
    used = set(imports(_SOURCE / "net" / "client.py")) - {"__future__.annotations"}
    assert used and all(m.split(".")[0] in sys.stdlib_module_names | {"__future__"}
                        for m in used), used


def test_net_imports_no_bluetooth_database_or_web():
    banned = ("bleak", "uvicorn", "bluepowmon.store", "bluepowmon.service", "bluepowmon.web",
              "bluepowmon.mcp_server", "mcp")
    for path in (_SOURCE / "net").rglob("*.py"):
        for module in imports(path):
            assert not any(module == b or module.startswith(f"{b}.") for b in banned), (
                path, module)


@pytest.mark.parametrize("args", [
    ["net", "run", "--config", "x"], ["net", "--config", "x", "run"],
    ["--config", "x", "net", "run"]])
def test_net_takes_config_like_run(args):
    parsed = cli._arguments(args)
    assert (parsed.config, parsed.net_command) == ("x", "run")


def net(*args):
    return entry.main(["net", *args])


class Answers:
    """In place of the client of the Wi-Fi service."""

    def __init__(self, monkeypatch, answer=None, error=None):
        self.asked = []

        async def request(_client, op, **fields):
            self.asked.append((op, fields))
            if error is not None:
                raise error
            return answer or {"ok": True}

        monkeypatch.setattr(WifiClient, "request", request)


def test_net_status_prints_the_state(monkeypatch, capsys):
    state = {"phase": "trial", "ssid": "Camp", "uuid": "u", "addresses": ["10.0.0.2/24"],
             "signal": 61, "hotspot_clients": None, "in_range": ["Camp"], "trial_left_s": 90,
             "last_join": {"ssid": "", "ok": False, "reason": "could not join: no"},
             "problem": "nmcli did not answer in time"}
    Answers(monkeypatch, {
        "ok": True, "state": state, "problem": "wifi.mode: bad", "allow_changes": False,
        "hotspot": {"name": "camper", "secured": False}, "country": "",
        "hostname": "camper", "networks": [
            {"ssid": "Camp", "in_range": True, "autoconnect": False, "current": True}]})
    assert net("status") == 0
    out = capsys.readouterr().out
    for line in ("state: trial", "network: Camp", "address: 10.0.0.2", "signal: 61%",
                 "confirm within: 90 s", "last join: could not join: no", "hotspot: camper (open)",
                 "changes from the page: off", "Wi-Fi country: not set",
                 "saved: Camp (in range, connected)", "problem: nmcli did not answer in time",
                 "config: wifi.mode: bad"):
        assert line in out.splitlines()


@pytest.mark.parametrize("args", [["status"], ["hotspot-password", "--remove"]])
def test_net_commands_without_the_service(args, monkeypatch, capsys):
    Answers(monkeypatch, error=WifiUnavailable("nothing"))
    assert net(*args) == 1
    assert capsys.readouterr().err == "the Wi-Fi service is not running\n"


def test_net_commands_say_when_sudo_is_needed(monkeypatch, capsys):
    error = WifiUnavailable("denied")
    error.__cause__ = PermissionError()
    Answers(monkeypatch, error=error)
    assert net("status") == 1
    assert "sudo" in capsys.readouterr().err


def typed(monkeypatch, *answers):
    said = iter(answers)
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: next(said))


@pytest.mark.parametrize("password", ["hunter2secret", ""])
def test_net_hotspot_password_is_asked_twice_and_sent(password, monkeypatch, capsys):
    service = Answers(monkeypatch)
    typed(monkeypatch, password, password)
    assert net("hotspot-password") == 0
    assert service.asked == [("hotspot", {"password": password})]
    out = capsys.readouterr()
    assert "hunter2secret" not in out.out + out.err
    assert ("open" in out.out) == (password == "")


def test_net_hotspot_password_remove(monkeypatch):
    service = Answers(monkeypatch)
    typed(monkeypatch)
    assert net("hotspot-password", "--remove") == 0
    assert service.asked == [("hotspot", {"password": ""})]


@pytest.mark.parametrize("first, second", [
    ("hunter2secret", "hunter2secreT"), ("short77", "short77"), ("x" * 64, "x" * 64)])
def test_net_hotspot_password_sends_nothing_wrong(first, second, monkeypatch, capsys):
    service = Answers(monkeypatch)
    typed(monkeypatch, first, second)
    assert net("hotspot-password") == 1
    assert service.asked == []
    err = capsys.readouterr().err
    assert err and first not in err


def test_net_hotspot_password_refused(monkeypatch, capsys):
    Answers(monkeypatch, {"ok": False, "code": "busy", "error": "another join is under way"})
    assert net("hotspot-password", "--remove") == 1
    assert "another join is under way" in capsys.readouterr().err


@pytest.mark.parametrize("args, message", [
    (["status"], "the Wi-Fi service did not answer in time"),
    (["hotspot-password", "--remove"], "the Wi-Fi service did not answer in time; "
                                       "the change may still have been made")])
def test_net_commands_say_when_the_answer_is_late(args, message, monkeypatch, capsys):
    Answers(monkeypatch, error=WifiTimeout("late"))
    assert net(*args) == 1
    assert capsys.readouterr().err == message + "\n"


@pytest.mark.parametrize("main", [cli.main, entry.main])
def test_net_run_needs_config_and_the_others_do_not(main, monkeypatch, capsys):
    Answers(monkeypatch, error=WifiUnavailable("nothing"))
    assert main(["net", "status"]) == 1
    assert main(["net", "hotspot-password", "--remove"]) == 1
    with pytest.raises(SystemExit) as refused:
        main(["net", "run"])
    assert refused.value.code == 2 and "--config" in capsys.readouterr().err


@pytest.mark.parametrize("args", [
    ["net", "run", "--config", "x"], ["net", "--config", "x", "run"],
    ["--config", "x", "net", "run"], ["--config=x", "net", "run"],
    ["--config", "net", "net", "run"]])
def test_the_entry_runs_the_wifi_service(args, monkeypatch):
    got = []
    monkeypatch.setattr(net_cli, "main", lambda parsed: got.append(parsed.config) or 0)
    monkeypatch.setattr(cli, "main", None)
    assert entry.main(args) == 0
    assert got == ["net" if args[:2] == ["--config", "net"] else "x"]


def test_the_entry_passes_the_other_commands_on(monkeypatch, capsys, tmp_path):
    got = []
    cfg = types.SimpleNamespace(db_path=str(tmp_path / "db.sqlite"))

    async def ran(*_args):
        got.append("ran")
        return 0

    monkeypatch.setattr(cli, "load_config", lambda path: got.append(path) or cfg)
    monkeypatch.setattr(cli, "_run", ran)
    monkeypatch.setattr(cli, "_snapshot", ran)
    monkeypatch.setattr(cli, "_run_demo", lambda *_args: got.append("demo") or 0)
    for args in (["run", "--config", "net"], ["--config", "x", "snapshot"], ["demo"]):
        assert entry.main(args) == 0
    assert got == ["net", "ran", "x", "ran", "demo"]
    with pytest.raises(SystemExit) as helped:
        entry.main(["--help"])
    assert helped.value.code == 0
    out = capsys.readouterr().out
    assert all(command in out for command in ("run", "snapshot", "demo", "net"))


@pytest.mark.parametrize("args", [["net", "status"], ["net", "run", "--config", "x"]])
def test_the_wifi_commands_do_not_load_the_main_service(args):
    # a broken or half upgraded library of the main service must not stop the fallback
    code = ("import shutil, sys; shutil.which = lambda name: None; "
            "from bluepowmon.entry import main; "
            f"main({args!r}); "
            "print([m for m in ('bleak', 'sqlite3', 'httpx', 'uvicorn', 'bluepowmon.cli', "
            "'bluepowmon.service', 'bluepowmon.store') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert out.strip().splitlines()[-1] == "[]"


def test_the_installed_command_is_the_entry():
    project = tomllib.loads((_SOURCE.parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["scripts"]["bluepowmon"] == "bluepowmon.entry:main"


def test_the_service_does_not_load_the_demonstration_wifi():
    code = ("import sys; from bluepowmon import cli; cli._load_web(); "
            "print([m for m in sys.modules if m.startswith('bluepowmon.net')])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert out.strip() == "['bluepowmon.net', 'bluepowmon.net.client']"
