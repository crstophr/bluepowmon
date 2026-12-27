import asyncio
import json
import logging
import math
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from mcp import Client
from uvicorn.server import ServerState

from bluepowmon import mcp_server
from bluepowmon.config import ServerConfig
from bluepowmon.control_api import ApiError
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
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
    """serve() on a loopback port; yields its /mcp URL, the stop event and the task."""
    port = free_port()
    stop = asyncio.Event()
    cfg = ServerConfig(host="127.0.0.1", port=port, **options)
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


@pytest.mark.parametrize("header", ["Host", "Origin"])
async def test_guard_refusal_names_the_setting(header):
    value = "http://evil.com" if header == "Origin" else "evil.com"
    response = await ask(headers=[(header, value)])
    assert "server.allowed_hosts" in response.text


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


LIMIT = mcp_server.MAX_BODY


async def post(content, headers=(), token=""):
    """POST through Guard; the response and the body that the app behind it got."""
    seen = []

    async def app(scope, receive, send):
        body, more = b"", True
        while more:
            message = await receive()
            body, more = body + message["body"], message["more_body"]
        seen.append(body)
        await inner(scope, receive, send)

    transport = httpx.ASGITransport(app=Guard(app, token, ()))
    async with httpx.AsyncClient(transport=transport, base_url="http://pi.local") as client:
        return await client.post("/mcp", content=content, headers=dict(headers)), seen


async def in_chunks(data, size=1000):
    for i in range(0, len(data), size):
        yield data[i:i + size]


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("size", [0, 1, LIMIT, LIMIT + 1, 5 * LIMIT])
async def test_body_size_limit(chunked, size):
    data = bytes(i % 251 for i in range(size))
    response, seen = await post(in_chunks(data) if chunked else data)
    assert ("content-length" in response.request.headers) != chunked
    if size > LIMIT:
        assert response.status_code == 413 and seen == []
    else:
        assert response.status_code == 200 and seen == [data]


async def test_declared_length_is_refused_before_anything_is_read():
    async def receive():
        raise AssertionError("read")

    sent = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "headers": [(b"host", b"localhost"), (b"content-length", b"65537")]}
    await Guard(inner, "", ())(scope, receive, send)
    assert sent[0]["status"] == 413


async def test_token_is_checked_before_the_size():
    response, seen = await post(b"x" * (LIMIT + 1), token=TOKEN)
    assert response.status_code == 401 and seen == []


async def test_client_that_leaves_within_its_body_is_dropped():
    messages = [{"type": "http.request", "body": b"{", "more_body": True},
                {"type": "http.disconnect"}]

    async def receive():
        return messages.pop(0)

    async def unwanted(*_args):
        raise AssertionError("called")

    scope = {"type": "http", "headers": [(b"host", b"localhost")]}
    await Guard(unwanted, "", ())(scope, receive, unwanted)


async def test_endless_chunked_body_is_refused_while_it_grows():
    api = StubApi()
    async with running(api) as (url, _, _):
        reader, writer = await asyncio.open_connection("127.0.0.1", httpx.URL(url).port)
        writer.write(b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n"
                     b"Content-Type: application/json\r\n\r\n")
        for _ in range(LIMIT // 1024 + 1):  # and the end never comes
            writer.write(b"400\r\n" + b" " * 1024 + b"\r\n")
        assert b"413" in await asyncio.wait_for(reader.readline(), 5)
        writer.close()
    assert api.calls == []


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
    api = StubApi()
    api.options = lambda: {"a": math.nan, "b": [1.5, math.inf, {"c": -math.inf}], "d": (True, 2)}
    async with Client(mcp_server.build_server(api)) as client:
        result = await client.call_tool("get_options", {})
    assert "NaN" not in result.content[0].text and "Infinity" not in result.content[0].text
    assert answer(result) == {"a": None, "b": [1.5, None, {"c": None}], "d": [True, 2]}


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

    cfg = ServerConfig(host="127.0.0.1", port=port)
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
        cfg = ServerConfig(host="127.0.0.1", port=port)
        task = asyncio.create_task(serve(cfg, StubApi(), stop))
        await asyncio.sleep(0.2)
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, 2)


@pytest.mark.parametrize("module", ["mcp.server.mcpserver", "uvicorn",
                                    "uvicorn.protocols.http.h11_impl"])
async def test_import_failure_is_logged_and_mcp_stays_off(monkeypatch, caplog, module):
    monkeypatch.setitem(sys.modules, module, None)
    await asyncio.wait_for(serve(ServerConfig(host="127.0.0.1"), StubApi(), asyncio.Event()), 5)
    assert [r.levelno for r in caplog.records if r.name == mcp_server.__name__] == [logging.ERROR]


class Panic(BaseException):
    """What a crash in a compiled (Rust) module raises."""


async def test_missing_module_found_late_turns_mcp_off(monkeypatch):
    def broken(_api):
        raise ModuleNotFoundError("h11")

    monkeypatch.setattr(mcp_server, "build_server", broken)
    cfg = ServerConfig(host="127.0.0.1", port=free_port())
    await asyncio.wait_for(serve(cfg, StubApi(), asyncio.Event()), 5)


@pytest.mark.parametrize("error", [Panic(), SystemExit(3), KeyboardInterrupt(),
                                   asyncio.CancelledError()])
async def test_crash_during_import_turns_mcp_off(monkeypatch, caplog, error):
    def broken():
        raise error

    monkeypatch.setattr(mcp_server, "_import_libraries", broken)
    await asyncio.wait_for(serve(ServerConfig(host="127.0.0.1"), StubApi(), asyncio.Event()), 5)
    assert "MCP is off" in caplog.text


@pytest.mark.parametrize("error", [KeyboardInterrupt, asyncio.CancelledError])
async def test_interrupts_of_the_main_thread_are_not_swallowed(monkeypatch, error):
    def interrupted(_api):
        raise error

    monkeypatch.setattr(mcp_server, "build_server", interrupted)
    with pytest.raises(error):  # not in a task, which would end the test's loop
        await serve(ServerConfig(host="127.0.0.1", port=free_port()), StubApi(), asyncio.Event())


@pytest.mark.parametrize("slow", ["_import_libraries", "_listen"])
@pytest.mark.parametrize("cancel", [False, True])
def test_slow_import_or_lookup_does_not_hold_up_the_stop(monkeypatch, slow, cancel):
    release = threading.Event()
    entered = threading.Event()

    def hang(*_args):
        entered.set()
        release.wait(20)

    monkeypatch.setattr(mcp_server, slow, hang)

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(
            serve(ServerConfig(host="127.0.0.1", port=free_port()), StubApi(), stop))
        async with asyncio.timeout(10):
            while not entered.is_set():
                await asyncio.sleep(0.01)
        if cancel:
            task.cancel()
        else:
            stop.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        return time.monotonic()

    try:
        ended = asyncio.run(main())  # would wait for a worker of asyncio.to_thread
        assert time.monotonic() - ended < 1
    finally:
        release.set()


@pytest.mark.parametrize("error", [RuntimeError("broken"), SystemExit(3), Panic()])
async def test_failure_of_the_server_does_not_escape(monkeypatch, caplog, error):
    stop = asyncio.Event()

    def broken(_api):
        raise error

    async def sleep(_delay):
        stop.set()

    monkeypatch.setattr(mcp_server, "build_server", broken)
    cfg = ServerConfig(host="127.0.0.1", port=free_port())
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
        serve(ServerConfig(host="127.0.0.1", port=port), StubApi(), stop, sleep=sleep), 5)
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
        serve(ServerConfig(host="127.0.0.1", port=port), StubApi(), asyncio.Event()))
    await accepting(port)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    socket.create_server(("127.0.0.1", port)).close()


async def closed_by_server(reader, limit):
    try:
        return await asyncio.wait_for(reader.read(), limit)
    except ConnectionError:
        return b""


PARTIAL = b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 10\r\n"


@pytest.mark.parametrize("sent", [b"", PARTIAL, PARTIAL + b"\r\n{"])
async def test_connection_without_a_complete_request_is_closed(monkeypatch, sent):
    monkeypatch.setattr(mcp_server, "REQUEST_S", 0.3)
    async with running(StubApi()) as (url, _, _):
        reader, writer = await asyncio.open_connection("127.0.0.1", httpx.URL(url).port)
        writer.write(sent)
        await closed_by_server(reader, 3)
        writer.close()


async def test_second_request_must_be_completed_too(monkeypatch):
    # uvicorn's own keep-alive limit ends with the first byte
    monkeypatch.setattr(mcp_server, "REQUEST_S", 0.5)
    async with running(StubApi()) as (url, _, _):
        reader, writer = await asyncio.open_connection("127.0.0.1", httpx.URL(url).port)
        writer.write(b"GET /mcp HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert b"405" in await asyncio.wait_for(reader.readline(), 3)
        writer.write(b"P")
        await closed_by_server(reader, 3)
        writer.close()


async def test_long_call_is_not_cut_off(monkeypatch):
    monkeypatch.setattr(mcp_server, "REQUEST_S", 0.3)
    api = StubApi()
    api.block = asyncio.Event()
    async with running(api) as (url, _, _), Client(url) as client:
        call = asyncio.create_task(client.call_tool("apply_change", {"change_id": "x"}))
        await asyncio.wait_for(api.started.wait(), 5)
        await asyncio.sleep(0.8)
        api.block.set()
        assert answer(await call)["result"] == "confirmed"


async def test_silent_connections_do_not_keep_others_out(monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_CONNECTIONS", 5)
    api = StubApi()
    async with running(api) as (url, _, _):
        port = httpx.URL(url).port
        silent = [await asyncio.open_connection("127.0.0.1", port) for _ in range(30)]
        async with Client(url) as client:
            assert answer(await client.call_tool("get_status", {}))["soc"] == 61
        await asyncio.sleep(0.2)
        still_open = 0
        for reader, writer in silent:
            try:
                await asyncio.wait_for(reader.read(), 0.05)
            except TimeoutError:
                still_open += 1
            except ConnectionError:
                pass
            writer.close()
        assert still_open <= 5


class FakeTransport:
    def __init__(self):
        self.closed = False

    def get_extra_info(self, _name, default=None):
        return default

    def is_closing(self):
        return self.closed

    def abort(self):
        self.closed = True


async def test_oldest_goes_first_when_the_clock_stands_still(monkeypatch):
    # the loop clock of Windows moves in steps of about 15 ms, so connections
    # accepted together have the same time
    monkeypatch.setattr(mcp_server, "MAX_CONNECTIONS", 5)
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    connection_class = mcp_server._connection_class()
    config = uvicorn.Config(inner, log_config=None, ws="none")
    state = ServerState()
    transports = [FakeTransport() for _ in range(30)]
    connections = [connection_class(config, state, {}, loop) for _ in transports]
    for i, (connection, transport) in enumerate(zip(connections, transports, strict=True)):
        connection.connection_made(transport)
        assert [t.closed for t in transports[:i + 1]] == [j <= i - 5 for j in range(i + 1)]
    for connection in connections:
        connection.connection_lost(ConnectionAbortedError())  # ends its timer


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_client_dropped_between_requests_connects_again(monkeypatch, mode):
    monkeypatch.setattr(mcp_server, "MAX_CONNECTIONS", 3)
    api = StubApi()
    async with running(api) as (url, _, _), Client(url, mode=mode) as client:
        port = httpx.URL(url).port
        for _ in range(3):
            assert answer(await client.call_tool("get_status", {}))["soc"] == 61
            silent = [await asyncio.open_connection("127.0.0.1", port) for _ in range(6)]
            # the first three of these are dropped after the client, which is older
            assert await closed_by_server(silent[2][0], 5) == b""
            for _, writer in silent:
                writer.close()
    assert len(api.calls) == 3


async def test_running_call_is_kept_when_connections_pile_up(monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_CONNECTIONS", 3)
    api = StubApi()
    api.block = asyncio.Event()
    async with running(api) as (url, _, _), Client(url) as client:
        call = asyncio.create_task(client.call_tool("apply_change", {"change_id": "x"}))
        await asyncio.wait_for(api.started.wait(), 5)
        port = httpx.URL(url).port
        silent = [await asyncio.open_connection("127.0.0.1", port) for _ in range(10)]
        await asyncio.sleep(0.2)
        api.block.set()
        assert answer(await call)["result"] == "confirmed"
        for _, writer in silent:
            writer.close()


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
