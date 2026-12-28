"""The whole service as the command line runs it: config file, database, two fake
batteries, a fake charger, and MCP on a loopback port with the SDK's own client."""
import asyncio
import json
import shutil
import signal
import socket
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from mcp import Client
from test_control_api import SERIAL, Battery, SlowQuery, battery_raw, charger_raw, takes_effect
from test_service import bat, chg

from bluepowmon import cli, control_api, keeper, listener
from bluepowmon.config import load_config
from bluepowmon.drivers.fake import FakeCharger
from bluepowmon.store import Store, open_store

LIMIT_S = 30  # for whatever a test waits for; reached only when it fails
TOKEN = "test-token-0123456789"
CONFIG = """
db_path = "{db}"
[control]
mode = "{mode}"
allow_writes = {writes}
[batteries.house]
address = "AA:BB:CC:DD:EE:01"
[batteries.trailer]
address = "AA:BB:CC:DD:EE:02"
[chargers.dcdc]
address = "AA:BB:CC:DD:EE:03"
battery = "house"
[mcp]
enabled = {enabled}
[web]
enabled = false
[server]
host = "127.0.0.1"
port = {port}
token = "{token}"
"""


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


async def until(condition):
    async with asyncio.timeout(LIMIT_S):
        while not condition():
            await asyncio.sleep(0.01)


def answer(result):
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


class System:
    """The running service. Its batteries are above the storage band, so charging has
    been switched off, and stopping must switch it on again."""

    def __init__(self, tmp_path, monkeypatch, writes=True, enabled=True, token="",
                 mode="storage"):
        self.port, self.db = free_port(), str(tmp_path / "x.db")
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        path = tmp_path / "config.toml"
        path.write_text(CONFIG.format(
            db=(tmp_path / "x.db").as_posix(), writes=str(writes).lower(),
            enabled=str(enabled).lower(), port=self.port, token=token, mode=mode))
        self.cfg = load_config(str(path))
        self.log = []  # what matters about the order at the end
        self.house, self.trailer = (
            Battery([bat(61)], clock=time.time, settings=battery_raw(),
                    on_setting_write=takes_effect) for _ in range(2))
        self.dcdc = FakeCharger([chg()], clock=time.time, settings=charger_raw(),
                                on_setting_write=takes_effect)
        for battery in (self.house, self.trailer):
            self._note(battery)
        monkeypatch.setattr(cli, "build_drivers", lambda _cfg, *_: {
            "house": self.house, "trailer": self.trailer, "dcdc": self.dcdc})
        monkeypatch.setattr(control_api, "OP_SETTLE_S", 0.0)
        # signals are not available to a loop on every platform
        self.handlers = {}
        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler",
                            lambda sig, callback: self.handlers.__setitem__(sig, callback))
        open_store(self.db).close()  # so that only the service's own store is noted
        close = Store.close

        def closing(store):
            self.log.append("store closed")
            close(store)

        monkeypatch.setattr(Store, "close", closing)
        serve = listener.serve

        async def serving(*args):
            try:
                await serve(*args)
            finally:
                self.log.append("mcp ended")

        monkeypatch.setattr(cli, "serve", serving)

    def _note(self, battery):
        switch = battery.set_charge_mos

        async def noted(on):
            await switch(on)
            self.log.append(f"charge {'on' if on else 'off'}")

        battery.set_charge_mos = noted

    def start(self):
        self.task = asyncio.create_task(cli._run(self.cfg))

    def stop(self):
        self.handlers[signal.SIGTERM]()

    async def ended(self):
        async with asyncio.timeout(LIMIT_S):
            return await self.task

    @property
    def polled(self):
        return self.house.writes == self.trailer.writes == [False] and self.dcdc.reads > 0

    def rows(self, sql):
        db = sqlite3.connect(self.db)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def assert_safe_end(self, mcp=True):
        """Charge on for both, MCP ended, and the database closed last."""
        assert self.house.writes == self.trailer.writes == [False, True]
        assert self.log.count("charge on") == 2 and self.log[-1] == "store closed"
        assert self.log.count("store closed") == 1 and ("mcp ended" in self.log) == mcp
        assert self.house.closes == self.trailer.closes == self.dcdc.closes == 1
        socket.create_server(("127.0.0.1", self.port)).close()  # the port is free


@asynccontextmanager
async def running(tmp_path, monkeypatch, **options):
    """A System that has polled every device; stops it at the end."""
    system = System(tmp_path, monkeypatch, **options)
    system.start()
    try:
        await until(lambda: system.polled or system.task.done())
        yield system
        if not system.task.done():
            system.stop()
            assert await system.ended() == 0
    finally:
        system.task.cancel()
        await asyncio.gather(system.task, return_exceptions=True)


@asynccontextmanager
async def client_of(system):
    async def listening():
        async with asyncio.timeout(LIMIT_S):
            while True:
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", system.port)
                except OSError:
                    await asyncio.sleep(0.02)
                else:
                    writer.close()
                    return

    await listening()
    async with Client(system.url) as client:
        async def ask(tool, **arguments):
            return answer(await client.call_tool(tool, arguments))

        ask.client = client
        yield ask


async def test_reading(tmp_path, monkeypatch, caplog):
    async with running(tmp_path, monkeypatch) as system, client_of(system) as ask:
        await until(lambda: system.house.settings_reads and system.trailer.settings_reads
                    and system.dcdc.settings_reads)
        status = await ask("get_status")
        assert {n: d["kind"] for n, d in status["devices"].items()} == {
            "house": "battery", "trailer": "battery", "dcdc": "charger"}
        house = status["devices"]["house"]
        assert house["reading"]["soc"] == 61 and house["allow_writes"] is True
        assert house["decision"]["wanted_on"] is False
        history = await ask("get_history", device="trailer", hours=1)
        assert history["points"][-1]["soc"]["avg"] == 61
        events = await ask("get_events")
        assert isinstance(events["events"], list)
        options = await ask("get_options")
        assert set(options) == {"service", "house", "trailer", "dcdc"}
        settings = await ask("get_device_settings", device="house")
        [volts] = [s for s in settings["writable"] if s["key"] == "charge_voltage_limit"]
        assert volts["value"] == 14.6 and settings["source"] == "daily copy"
        live = await ask("get_device_settings", device="dcdc", live=True)
        assert live["source"] == "read now"
        assert (await ask("get_changes")) == {"changes": []}
        reads = system.house.reads
        await ask("refresh", device="house")
        assert system.house.reads == reads  # the first poll was a moment ago
        monkeypatch.setattr(control_api, "YOUNG_S", 0)
        await ask("refresh", device="house")
        assert system.house.reads > reads
        texts = json.dumps([status, history, events, options, settings, live])
        assert "AA:BB:CC" not in texts and SERIAL not in texts
    system.assert_safe_end()
    assert (f"The network interface is open: anyone who can reach port {system.port} can read this "
            "system and change it. Set server.token to require a token") in caplog.text


async def test_changing(tmp_path, monkeypatch):
    changes = [("house", "charge_voltage_limit", 14.4, "14.4 V", "confirmed"),
               ("dcdc", "boost_voltage", 14.0, "14.0 V", "confirmed"),
               ("trailer", "low_soc", 40, "40 %", "applied")]
    async with running(tmp_path, monkeypatch) as system, client_of(system) as ask:
        for target, key, value, shown, result in changes:
            proposal = await ask("propose_change", target=target, key=key, value=value)
            assert proposal["new"] == shown
            assert (key,) not in system.rows("SELECT key FROM changes")
            done = await ask("apply_change", change_id=proposal["change_id"])
            assert done["result"] == result
            again = await ask.client.call_tool("apply_change",
                                               {"change_id": proposal["change_id"]})
            assert again.is_error
        logged = (await ask("get_changes"))["changes"]
        assert [(c["target"], c["key"], c["new"], c["result"]) for c in reversed(logged)] == [
            (target, key, shown, result) for target, key, _, shown, result in changes]
        events = [e for e in (await ask("get_events"))["events"] if e["key"] == "setting_changed"]
        assert {e["device"] for e in events} == {"house", "dcdc", "trailer"}
        [low] = [o for o in (await ask("get_options"))["trailer"] if o["key"] == "low_soc"]
        assert low["value"] == 40 and low["source"] == "override"
    assert system.house.setting_writes == [("charge_voltage_limit", 14.4)]
    assert system.dcdc.setting_writes == [("boost_voltage", 14.0)]
    assert system.trailer.setting_writes == []
    system.assert_safe_end()


async def test_a_dry_run_refuses_device_settings(tmp_path, monkeypatch):
    system = System(tmp_path, monkeypatch, writes=False)
    system.start()
    try:
        async with client_of(system) as ask:
            for target, key, value in (("house", "charge_voltage_limit", 14.4),
                                       ("dcdc", "boost_voltage", 14.0)):
                refused = await ask.client.call_tool(
                    "propose_change", {"target": target, "key": key, "value": value})
                assert refused.is_error and "allow_writes" in refused.content[0].text
        system.stop()
        assert await system.ended() == 0
    finally:
        system.task.cancel()
        await asyncio.gather(system.task, return_exceptions=True)
    for device in (system.house, system.trailer, system.dcdc):
        assert device.setting_writes == []
    assert system.house.writes == system.trailer.writes == []


async def test_token(tmp_path, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    async with running(tmp_path, monkeypatch, token=TOKEN) as system:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        accept = {"Accept": "application/json, text/event-stream"}
        async with httpx.AsyncClient() as http:
            await until(lambda: "Network interface: listening" in caplog.text)
            for token, code in ((None, 401), ("wrong", 401), (TOKEN, 200)):
                headers = accept | ({"Authorization": f"Bearer {token}"} if token else {})
                assert (await http.post(system.url, json=body, headers=headers)
                        ).status_code == code
    system.assert_safe_end()
    ours = [r.getMessage() for r in caplog.records if not r.name.startswith("http")]
    assert not any(TOKEN in text or "interface is open" in text for text in ours)


@pytest.mark.parametrize("answered", [False, True])
async def test_stop_during_an_apply(tmp_path, monkeypatch, answered):
    """The write is finished and recorded, whether or not the client hears of it."""
    if not answered:
        monkeypatch.setattr(listener, "SHUTDOWN_S", 0)  # its call is cancelled at once
    else:
        monkeypatch.setattr(listener, "SHUTDOWN_S", LIMIT_S)
        monkeypatch.setattr(cli, "NETWORK_END_S", LIMIT_S)
    writing, go_on = asyncio.Event(), asyncio.Event()

    def hook(what):
        if what == "write":
            writing.set()
            return go_on.wait()
        return None

    async with running(tmp_path, monkeypatch) as system:
        async with client_of(system) as ask:
            proposal = await ask("propose_change", target="house", key="charge_voltage_limit",
                                 value=14.4)
            system.house.hook = hook
            call = asyncio.create_task(
                ask("apply_change", change_id=proposal["change_id"]))
            await asyncio.wait_for(writing.wait(), LIMIT_S)
            system.stop()
            system.stop()  # a second signal changes nothing
            # the other battery is safe although this write goes on
            await until(lambda: system.trailer.writes == [False, True])
            if not answered:
                await asyncio.wait({call}, timeout=LIMIT_S)
                assert call.done() and call.exception() is not None
                await until(lambda: "mcp ended" in system.log)
            assert system.rows("SELECT result FROM changes") == [("started",)]
            assert not system.task.done() and "store closed" not in system.log
            assert system.house.writes == [False]
            go_on.set()
            if answered:
                assert (await asyncio.wait_for(call, LIMIT_S))["result"] == "confirmed"
        assert await system.ended() == 0
    assert system.house.setting_writes == [("charge_voltage_limit", 14.4)]
    assert system.rows("SELECT new, result FROM changes") == [("14.4 V", "confirmed")]
    assert system.rows("SELECT device FROM events WHERE key = 'setting_changed'") == [("house",)]
    system.assert_safe_end()


async def test_stop_during_a_history_query(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as system, client_of(system) as ask:
        query = SlowQuery(monkeypatch)
        call = asyncio.create_task(ask.client.call_tool("get_history", {"device": "house"}))
        await until(lambda: query.running)
        system.stop()
        assert await system.ended() == 0
        assert query.ended.acquire(timeout=10)  # else the process would wait for its thread
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
    system.assert_safe_end()


async def test_a_taken_port_does_not_stop_the_monitoring(tmp_path, monkeypatch, caplog):
    system = System(tmp_path, monkeypatch)
    system.cfg = replace(system.cfg, poll=replace(system.cfg.poll, interval_s=0.02,
                                                  verify_interval_s=0.02))
    with socket.create_server(("127.0.0.1", system.port)):
        system.start()
        try:
            await until(lambda: "Network interface: cannot listen" in caplog.text)
            before = [d.reads for d in (system.house, system.trailer, system.dcdc)]
            await until(lambda: system.polled and all(
                d.reads > n + 3 for d, n in
                zip((system.house, system.trailer, system.dcdc), before, strict=True)))
            system.stop()
            assert await system.ended() == 0
        finally:
            system.task.cancel()
            await asyncio.gather(system.task, return_exceptions=True)
    system.assert_safe_end()


async def test_mcp_and_the_web_page_can_be_switched_off(tmp_path, monkeypatch, caplog):
    def no_port(*_args):
        raise AssertionError("listened")

    monkeypatch.setattr(listener, "_listen", no_port)
    async with running(tmp_path, monkeypatch, enabled=False) as system:
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", system.port)
        assert not [t for t in asyncio.all_tasks() if t.get_name() == "network"]
    system.assert_safe_end(mcp=False)
    assert "MCP" not in caplog.text and "etwork interface" not in caplog.text


async def test_cancelling_the_service_still_ends_it_well(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as system, client_of(system) as ask:
        await ask("get_status")
        system.task.cancel()  # Ctrl-C where signal handlers are not available
        with pytest.raises(asyncio.CancelledError):
            await system.ended()
    system.assert_safe_end()


@asynccontextmanager
async def deciding(system):
    """The running service with a client, once both batteries have a decision."""
    system.start()
    try:
        async with client_of(system) as ask:
            async with asyncio.timeout(LIMIT_S):
                while None in [d["decision"] for d in (await batteries(ask)).values()]:
                    await asyncio.sleep(0.02)
            yield ask
        system.stop()
        assert await system.ended() == 0
    finally:
        system.task.cancel()
        await asyncio.gather(system.task, return_exceptions=True)


async def batteries(ask):
    devices = (await ask("get_status"))["devices"]
    return {name: devices[name] for name in ("house", "trailer")}


@pytest.mark.parametrize(("in_file", "chosen"), [("storage", "travel"), ("travel", "storage")])
@pytest.mark.parametrize("power_cut", [False, True])
async def test_the_mode_holds_after_a_restart(tmp_path, monkeypatch, in_file, chosen, power_cut):
    """Also when the power is cut right after the change: the second service then finds
    the files as they were at that moment, with the database still open."""
    first = System(tmp_path, monkeypatch, mode=in_file)
    folder = tmp_path
    async with deciding(first) as ask:
        proposal = await ask("propose_change", target="house", key="mode", value=chosen)
        assert (await ask("apply_change", change_id=proposal["change_id"]))["result"] == "applied"
        if power_cut:
            assert "store closed" not in first.log
            folder = tmp_path / "after the power cut"
            folder.mkdir()
            for suffix in ("", "-wal", "-shm"):
                shutil.copy(first.db + suffix, folder)

    second = System(folder, monkeypatch, mode=in_file)
    async with deciding(second) as ask:
        found = await batteries(ask)
        assert {name: b["mode"] for name, b in found.items()} == {
            "house": chosen, "trailer": in_file}
        # at 61 %, above the band, only storage mode stops charging
        assert {name: b["decision"]["wanted_on"] for name, b in found.items()} == {
            "house": chosen == "travel", "trailer": in_file == "travel"}
        [mode] = [o for o in (await ask("get_options"))["house"] if o["key"] == "mode"]
        assert (mode["value"], mode["source"]) == (chosen, "override")
        switched = {"storage": [False], "travel": []}
        assert (second.house.writes, second.trailer.writes) == (
            switched[chosen], switched[in_file])


async def test_the_database_comes_back_while_the_service_runs(tmp_path, monkeypatch):
    real, away = cli.open_store, [True]

    def open_store(*args, **kwargs):
        if away[0]:
            raise sqlite3.OperationalError("unable to open database file")
        return real(*args, **kwargs)

    for module in (cli, keeper):
        monkeypatch.setattr(module, "open_store", open_store)
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)
    monkeypatch.setattr(keeper, "ROUND_S", 0.05)
    async with running(tmp_path, monkeypatch) as system, client_of(system) as ask:
        status = await ask("get_status")
        assert [a["key"] for a in status["alerts"]] == ["database_unavailable"]
        assert system.rows("SELECT * FROM battery") == []
        away[0] = False
        async with asyncio.timeout(LIMIT_S):
            while (await ask("get_status"))["alerts"]:
                await asyncio.sleep(0.02)
        assert (await ask("get_history", device="house", hours=1))["points"]
        assert {n for n, in system.rows("SELECT DISTINCT device FROM battery")} == {
            "house", "trailer"}
    assert system.house.writes == system.trailer.writes == [False, True]
    assert system.log[-1] == "store closed"
