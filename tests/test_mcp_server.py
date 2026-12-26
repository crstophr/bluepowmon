import asyncio
import json
import logging
import signal
import socket
import subprocess
import sys
import threading
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp import Client

from bluepowmon import mcp_server
from bluepowmon.config import McpConfig
from bluepowmon.control_api import ApiError
from bluepowmon.mcp_server import Guard, host_allowed, serve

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
    """serve() on a loopback port; yields its /mcp URL, the stop event and the task."""
    port = free_port()
    stop = asyncio.Event()
    cfg = McpConfig(host="127.0.0.1", port=port, **options)
    task = asyncio.create_task(serve(cfg, api, stop))
    try:
        await accepting(port)
        yield f"http://127.0.0.1:{port}/mcp", stop, task
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


def answer(result):
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


# --- who may connect ----------------------------------------------------------


@pytest.mark.parametrize("host", [
    "192.168.1.20", "192.168.1.20:8765", "[::1]:8765", "[::1]", "localhost", "LOCALHOST:8765",
    "camperpower", "pi.local", "pi.local.", "pi.lan:8765", "pi.home.arpa", "pi.internal",
    "x.ts.net", "power.example.com", "power.example.com:8765",
])
def test_host_allowed(host):
    assert host_allowed(host, ["Power.example.com"])


@pytest.mark.parametrize("host", [
    "evil.com", "evil.com:8765", "evil.local.com", "", ":8765", "1.2.3.4.evil.com", ".local",
    "evilts.net", "evil.com/.local", "evil.com@pi.local", "sub.power.example.com", "[::1",
    "[::1]evil.com", "pi.local:port",
])
def test_host_refused(host):
    assert not host_allowed(host, ["power.example.com"])


async def inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"inner"})


async def ask(token="", headers=(), allowed=()):
    transport = httpx.ASGITransport(app=Guard(inner, token, allowed))
    async with httpx.AsyncClient(transport=transport, base_url="http://pi.local:8765") as client:
        return await client.post("/mcp", headers=list(headers))


@pytest.mark.parametrize(("headers", "status"), [
    ([], 200),
    ([("Host", "evil.com")], 403),
    ([("Host", "")], 403),
    ([("Host", "pi.local"), ("Host", "evil.com")], 403),
    ([("Origin", "http://192.168.1.20:3000")], 200),
    ([("Origin", "https://evil.com")], 403),
    ([("Origin", "null")], 403),
    ([("Origin", "")], 403),
    ([("Origin", "pi.local")], 403),
    ([("Origin", "http://[bad")], 403),
    ([("Origin", "http://pi.local"), ("Origin", "http://evil.com")], 403),
])
async def test_guard_host_and_origin(headers, status):
    assert (await ask(headers=headers)).status_code == status


async def test_guard_listed_host():
    headers = [("Host", "power.example.com"), ("Origin", "https://power.example.com")]
    assert (await ask(headers=headers, allowed=["power.example.com"])).status_code == 200


@pytest.mark.parametrize(("headers", "status"), [
    ([], 401),
    ([("Authorization", "Bearer wrong")], 401),
    ([("Authorization", f"Basic {TOKEN}")], 401),
    ([("Authorization", TOKEN)], 401),
    ([("Authorization", "Bearer ")], 401),
    ([("Authorization", "Bearer \xff")], 401),
    ([("Authorization", f"Bearer {TOKEN}"), ("Authorization", "Bearer x")], 401),
    ([("Authorization", f"Bearer {TOKEN}")], 200),
    ([("Authorization", f"bearer {TOKEN}")], 200),
    ([("Authorization", f"Bearer {TOKEN}"), ("Host", "evil.com")], 403),
])
async def test_guard_token(headers, status):
    response = await ask(TOKEN, [(k.encode(), v.encode("latin-1")) for k, v in headers])
    assert response.status_code == status
    assert (status == 401) == ("www-authenticate" in response.headers)
    assert TOKEN not in response.text


async def test_refusals_over_the_wire_are_plain_http():
    api = StubApi()
    async with running(api, token=TOKEN) as (url, _, _), httpx.AsyncClient() as client:
        refused = await client.post(url, headers={"Host": "evil.com"}, json={})
        assert refused.status_code == 403
        assert refused.headers["content-type"].startswith("text/plain")
        missing = await client.post(url, json={})
        assert missing.status_code == 401
        assert missing.headers["content-type"].startswith("text/plain")
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"Authorization": f"Bearer {TOKEN}",
                   "Accept": "application/json, text/event-stream"}
        listed = await client.post(url, headers=headers, json=body)
        assert len(listed.json()["result"]["tools"]) == 9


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


# --- the server inside the service --------------------------------------------


async def test_signal_handlers_are_left_alone():
    before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
    async with running(StubApi()) as (url, _, _), Client(url) as client:
        await client.call_tool("get_status", {})
        assert [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)] == before


async def test_port_in_use_is_retried(caplog):
    port = free_port()
    stop = asyncio.Event()
    waits = []
    again = asyncio.Event()

    async def sleep(delay):
        waits.append(delay)
        await again.wait()

    cfg = McpConfig(host="127.0.0.1", port=port)
    with socket.create_server(("127.0.0.1", port)):
        task = asyncio.create_task(serve(cfg, StubApi(), stop, sleep=sleep, retry_s=60.0))
        async with asyncio.timeout(10):
            while not waits:
                await asyncio.sleep(0.01)
    assert waits == [60.0] and not task.done()
    assert f"port {port}" in caplog.text
    again.set()
    await accepting(port)
    async with Client(f"http://127.0.0.1:{port}/mcp") as client:
        assert answer(await client.call_tool("get_status", {}))["soc"] == 61
    stop.set()
    await asyncio.wait_for(task, 10)


async def test_stop_ends_the_wait_for_the_port():
    port = free_port()
    stop = asyncio.Event()
    with socket.create_server(("127.0.0.1", port)):
        task = asyncio.create_task(serve(McpConfig(host="127.0.0.1", port=port), StubApi(), stop))
        await asyncio.sleep(0.2)
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, 2)


@pytest.mark.parametrize("module", ["mcp.server.mcpserver", "uvicorn"])
async def test_import_failure_is_logged_and_mcp_stays_off(monkeypatch, caplog, module):
    monkeypatch.setitem(sys.modules, module, None)
    await asyncio.wait_for(serve(McpConfig(host="127.0.0.1"), StubApi(), asyncio.Event()), 5)
    assert [r.levelno for r in caplog.records if r.name == mcp_server.__name__] == [logging.ERROR]


@pytest.mark.parametrize("error", [RuntimeError("broken"), SystemExit(3)])
async def test_failure_of_the_server_does_not_escape(monkeypatch, caplog, error):
    stop = asyncio.Event()

    def broken(_api):
        raise error

    async def sleep(_delay):
        stop.set()

    monkeypatch.setattr(mcp_server, "build_server", broken)
    cfg = McpConfig(host="127.0.0.1", port=free_port())
    await asyncio.wait_for(serve(cfg, StubApi(), stop, sleep=sleep), 5)
    assert "MCP" in caplog.text


async def test_failing_lifespan_does_not_escape(monkeypatch):
    # uvicorn answers this with sys.exit
    stop = asyncio.Event()
    waits = []

    async def sleep(delay):
        waits.append(delay)
        stop.set()

    class Broken:
        def streamable_http_app(self, **_options):
            async def app(scope, receive, send):
                raise RuntimeError("lifespan")
            return app

    monkeypatch.setattr(mcp_server, "build_server", lambda _api: Broken())
    port = free_port()
    await asyncio.wait_for(
        serve(McpConfig(host="127.0.0.1", port=port), StubApi(), stop, sleep=sleep), 5)
    assert waits == [60.0]
    socket.create_server(("127.0.0.1", port)).close()  # the port was given back


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_stops_with_an_idle_client(mode):
    async with running(StubApi()) as (url, stop, task), Client(url, mode=mode) as client:
        await client.call_tool("get_status", {})
        stop.set()
        await asyncio.wait_for(task, 10)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_stops_while_a_tool_is_running(mode):
    api = StubApi()
    api.block = asyncio.Event()
    async with running(api) as (url, stop, task):
        async def call():
            async with Client(url, mode=mode) as client:
                await client.call_tool("apply_change", {"change_id": "x"})

        caller = asyncio.create_task(call())
        await asyncio.wait_for(api.started.wait(), 5)
        stop.set()
        await asyncio.wait_for(task, 10)
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)


async def test_cancelling_serve_frees_the_port():
    port = free_port()
    task = asyncio.create_task(
        serve(McpConfig(host="127.0.0.1", port=port), StubApi(), asyncio.Event()))
    await accepting(port)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    socket.create_server(("127.0.0.1", port)).close()


async def test_allowed_hosts_from_the_config():
    async with running(StubApi(), allowed_hosts=" a.example.com, b.example.com ,") as (url, _, _):
        async with httpx.AsyncClient() as client:
            codes = [(await client.get(url, headers={"Host": h})).status_code
                     for h in ("b.example.com", "c.example.com", "")]
    assert codes == [405, 403, 403]


def test_importing_the_module_does_not_load_the_sdk():
    code = ("import sys, bluepowmon.mcp_server; "
            "sys.exit(any(m in sys.modules for m in ('mcp', 'uvicorn', 'starlette')))")
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
