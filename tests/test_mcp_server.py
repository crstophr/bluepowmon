import asyncio
import importlib.metadata
import json
import math
import socket
import subprocess
import sys
import threading
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp import Client
from test_control_api import Rig

from bluepowmon import mcp_server
from bluepowmon.alerts import Tier
from bluepowmon.config import ServerConfig
from bluepowmon.control_api import ApiError
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.listener import serve

TOKEN = "test-token-0123456789"
READ_ONLY = {"get_status", "refresh", "get_history", "get_events", "get_device_settings",
             "get_options", "get_changes"}


class StubApi:
    """Answers with its own arguments; ``error`` is raised instead if set."""

    def __init__(self):
        self.calls = []
        self.threads = set()
        self.error = None
        self.block = None  # an Event that apply waits for
        self.started = asyncio.Event()

    def _answer(self, name, *args):
        self.calls.append((name, *args))
        self.threads.add(threading.get_ident())
        if self.error is not None:
            raise self.error
        return {"tool": name}

    def status(self):
        return {**self._answer("status"), "soc": 61, "note": "15 °C", "fault": None}

    async def refresh(self, device):
        return self._answer("refresh", device)

    def history_fields(self):
        return {"battery": FakeBattery.fields, "charger": FakeCharger.fields}

    async def history(self, device, fields, hours, end_hours_ago, max_points):
        return self._answer("history", device, fields, hours, end_hours_ago, max_points)

    def events(self, hours, limit):
        self._answer("events", hours, limit)
        return [{"key": "soc_low"}, {"key": "soc_urgent"}]

    async def device_settings(self, device, live):
        return self._answer("device_settings", device, live)

    def options(self):
        return self._answer("options")

    async def propose(self, target, key, value):
        return {**self._answer("propose", target, key, value), "change_id": "abc"}

    async def apply(self, change_id):
        self.started.set()
        if self.block is not None:
            await self.block.wait()
        return {**self._answer("apply", change_id), "result": "confirmed"}

    def changes(self, limit):
        self._answer("changes", limit)
        return []


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


async def accepting(port, limit=10.0):
    async with asyncio.timeout(limit):
        while True:
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.02)
            else:
                writer.close()
                return


@asynccontextmanager
async def running(api, **options):
    """MCP served on a loopback port; yields its URL, the stop event and the task."""
    port = free_port()
    stop = asyncio.Event()
    cfg = ServerConfig(host="127.0.0.1", port=port, **options)
    task = asyncio.create_task(serve(cfg, {"/mcp": mcp_server.build_app(api)}, stop))
    try:
        await accepting(port)
        yield f"http://127.0.0.1:{port}/mcp", stop, task
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


def answer(result):
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


# --- tools --------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_tools_and_annotations(mode):
    async with running(StubApi()) as (url, _, _), Client(url, mode=mode) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == READ_ONLY | {"propose_change", "apply_change"}
    assert {n for n, t in tools.items() if t.annotations.read_only_hint} == READ_ONLY
    assert {n for n, t in tools.items() if t.annotations.destructive_hint} == {"apply_change"}
    # names are free text here; the API knows which devices there are
    device = tools["refresh"].input_schema["properties"]["device"]
    assert device["type"] == "string" and "enum" not in device
    change = tools["propose_change"].input_schema
    assert {s["type"] for s in change["properties"]["value"]["anyOf"]} == {
        "number", "integer", "string", "boolean", "null"}
    assert set(change["required"]) == {"target", "key", "value"}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_propose_then_apply(mode):
    api = StubApi()
    async with running(api) as (url, _, _), Client(url, mode=mode) as client:
        status = answer(await client.call_tool("get_status", {}))
        assert status == {"tool": "status", "soc": 61, "note": "15 °C", "fault": None}
        proposal = answer(await client.call_tool(
            "propose_change", {"target": "house-1", "key": "boost_voltage", "value": 14.2}))
        done = answer(await client.call_tool("apply_change",
                                             {"change_id": proposal["change_id"]}))
    assert done["result"] == "confirmed"
    assert api.calls == [("status",), ("propose", "house-1", "boost_voltage", 14.2),
                         ("apply", "abc")]


async def test_arguments_reach_the_api():
    api = StubApi()
    async with running(api) as (url, _, _), Client(url) as client:
        await client.call_tool("refresh", {"device": "house-1"})
        await client.call_tool("get_history", {"device": "house-1"})
        await client.call_tool("get_history", {
            "device": "house-1", "fields": ["soc"], "hours": 48, "end_hours_ago": 24,
            "max_points": 10})
        events = await client.call_tool("get_events", {"hours": 5, "limit": 7})
        await client.call_tool("get_device_settings", {"device": "dcdc_2"})
        await client.call_tool("get_device_settings", {"device": "dcdc_2", "live": True})
        await client.call_tool("get_options", {})
        changes = await client.call_tool("get_changes", {"limit": 3})
    assert api.calls == [
        ("refresh", "house-1"),
        ("history", "house-1", None, 24, 0, 200),
        ("history", "house-1", ["soc"], 48, 24, 10),
        ("events", 5, 7),
        ("device_settings", "dcdc_2", False),
        ("device_settings", "dcdc_2", True),
        ("options",),
        ("changes", 3),
    ]
    # one readable block, also for an empty list
    assert answer(events) == {"events": [{"key": "soc_low"}, {"key": "soc_urgent"}]}
    assert answer(changes) == {"changes": []}
    # the database may be used from the event-loop thread only
    assert api.threads == {threading.get_ident()}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_change_value_keeps_its_type(mode):
    values = [14.0, 14, 0, 1, True, False, "14.0", "14", "false", "null", "on", None]
    api = StubApi()
    async with running(api) as (url, _, _), Client(url, mode=mode) as client:
        for value in values:
            answer(await client.call_tool(
                "propose_change", {"target": "service", "key": "k", "value": value}))
        # leaving the value out must not count as null, which removes an override
        missing = await client.call_tool("propose_change", {"target": "service", "key": "k"})
        assert missing.is_error
    got = [call[3] for call in api.calls]
    assert [(type(v), v) for v in got] == [(type(v), v) for v in values]


async def test_api_error_text_reaches_the_client():
    api = StubApi()
    api.error = ApiError("no device named 'x'; use house-1")
    async with running(api) as (url, _, _), Client(url) as client:
        for name, arguments in [("refresh", {"device": "x"}), ("get_status", {})]:
            result = await client.call_tool(name, arguments)
            assert result.is_error
            assert "no device named 'x'; use house-1" in result.content[0].text


@pytest.mark.parametrize("error", [
    RuntimeError("secret detail"), ValueError("secret detail"), OSError("secret detail"),
    ExceptionGroup("secret detail", [ValueError("secret detail")]),
])
async def test_other_errors_are_logged_not_sent(error, caplog):
    api = StubApi()
    api.error = error
    async with running(api) as (url, _, _), Client(url) as client:
        for name, arguments in [("get_status", {}), ("apply_change", {"change_id": "x"})]:
            result = await client.call_tool(name, arguments)
            assert result.is_error
            assert "internal error; see the service log" in result.content[0].text
            assert "secret" not in result.model_dump_json()
    assert "secret detail" in caplog.text


async def test_unprintable_result_is_an_internal_error():
    api = StubApi()
    api.options = lambda: {"secret": object()}
    async with running(api) as (url, _, _), Client(url) as client:
        result = await client.call_tool("get_options", {})
    assert result.is_error
    assert "internal error" in result.content[0].text and "object" not in result.content[0].text


async def test_rejected_arguments_do_not_echo_the_value():
    async with running(StubApi()) as (url, _, _), Client(url) as client:
        result = await client.call_tool("get_events", {"hours": "secret"})
    assert result.is_error and "secret" not in result.content[0].text


async def descriptions():
    async with Client(mcp_server.build_server(StubApi())) as client:
        return {t.name: t.description for t in (await client.list_tools()).tools}


async def test_texts_name_the_target_of_an_option():
    texts = await descriptions()
    for name in ("get_options", "propose_change"):
        assert "poll_interval_s" in texts[name] and "urgent_repeat_s" in texts[name]
        assert "mode" in texts[name] and "alert thresholds" in texts[name]
    # an option of a device is an option too, and null works on it as well
    assert "service option" not in texts["propose_change"]


async def test_texts_explain_every_result():
    text = (await descriptions())["apply_change"]
    for result in ("confirmed", "not_changed", "unverified", "refused", "applied"):
        assert result in text


@pytest.mark.parametrize("tool, phrases", [
    ("get_changes", ['"started" means the outcome is not known', "still running",
                     "power was cut", "detail", "read back", "what else changed"]),
    ("get_device_settings", ["whose meaning is not known are left out"]),
    ("get_options", ['"override", "config file" or "default"']),
    ("apply_change", ["third value, given as actual", "also_changed lists other settings"]),
    ("refresh", ["error if the device sent no new reading"]),
])
async def test_texts_match_the_control_api(tool, phrases):
    text = (await descriptions())[tool]
    for phrase in phrases:
        assert phrase in text


async def test_history_text_gives_the_unit_of_every_field():
    text = (await descriptions())["get_history"]
    units = {"voltage": "V", "current": "A", "soc": "%", "cell_spread": "V", "remaining_ah": "Ah",
             "cell_temp_c": "C", "pv_current": "A", "controller_temp_c": "C"}
    for field in (*FakeBattery.fields, *FakeCharger.fields):
        assert f"{field.key} ({field.unit})" in text if field.unit else field.key in text
    for field, unit in units.items():
        assert f"{field} ({unit}" in text


async def test_results_never_hold_nan():
    """ControlApi gives none; JSON has no such number, so one would be a fault."""
    api = StubApi()
    api.options = lambda: {"a": math.nan}
    async with Client(mcp_server.build_server(api)) as client:
        result = await client.call_tool("get_options", {})
    assert result.is_error and "internal error" in result.content[0].text


async def test_history_text_says_what_the_numbers_mean():
    text = (await descriptions())["get_history"]
    for phrase in ("positive = charging, negative = discharging", "avg is the last value",
                   "charging_state (0 = Not charging, 2 = MPPT", "0 = off and 1 = on",
                   "fault_bits (sum of 2 = starter battery low voltage, 4 = "):
        assert phrase in text, phrase
    assert "0 = off, 1 = on" not in text  # once for all of them


@pytest.mark.parametrize("arguments", [
    '{"device": "x", "hours": NaN}', '{"device": "x", "end_hours_ago": -Infinity}',
    '{"device": "x", "hours": "nan"}', '{"device": "x", "hours": 1e999}',
    '{"target": "x", "key": "k", "value": NaN}', '{"target": "x", "key": "k", "value": Infinity}',
])
async def test_nan_arguments_are_refused(arguments):
    api = StubApi()
    name = "propose_change" if "target" in arguments else "get_history"
    body = ('{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": '
            f'{{"name": "{name}", "arguments": {arguments}}}}}')
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    async with running(api) as (url, _, _), httpx.AsyncClient() as client:
        result = (await client.post(url, headers=headers, content=body)).json()["result"]
    assert result["isError"] and "finite" in result["content"][0]["text"]
    assert api.calls == []


async def test_the_status_has_the_faults_of_the_service(tmp_path):
    rig = Rig(tmp_path)
    rig.svc.alerts.set("k", Tier.WARNING, "t", "Something is wrong")
    async with running(rig.api) as (url, _, _), Client(url) as client:
        tools = {t.name: t.description for t in (await client.list_tools()).tools}
        assert "service.faults" in tools["get_status"] and "user" in tools["get_status"]
        assert "service.faults" in client.instructions
        assert "one problem, not two" in tools["get_status"]
        assert "database beside the devices is null unless" in tools["get_status"]
        service = answer(await client.call_tool("get_status", {}))["service"]
    assert [(f["key"], f["message"]) for f in service["faults"]] == [("k", "Something is wrong")]
    assert service["delivery"]["waiting"] == 1
    rig.store.close()


# --- the app ------------------------------------------------------------------


def test_the_server_says_its_version():
    assert mcp_server.build_server(StubApi()).version == importlib.metadata.version("bluepowmon")


async def test_the_app_can_be_started_again():
    # the listener does so after a failure, and the SDK's own app allows one start only
    app = mcp_server.build_app(StubApi())
    for _ in range(2):
        port, stop = free_port(), asyncio.Event()
        task = asyncio.create_task(
            serve(ServerConfig(host="127.0.0.1", port=port), {"/mcp": app}, stop))
        await accepting(port)
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            assert answer(await client.call_tool("get_status", {}))["soc"] == 61
        stop.set()
        await asyncio.wait_for(task, 10)


def test_importing_the_module_does_not_load_the_sdk():
    code = ("import sys, bluepowmon.mcp_server; "
            "sys.exit(any(m in sys.modules for m in ('mcp', 'uvicorn', 'starlette')))")
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
