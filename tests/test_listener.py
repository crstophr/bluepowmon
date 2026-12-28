import asyncio
import logging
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
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from test_mcp_server import TOKEN, StubApi, accepting, answer, free_port, running
from uvicorn.server import ServerState

from bluepowmon import cli, listener, mcp_server
from bluepowmon.config import ServerConfig
from bluepowmon.listener import Guard, host_allowed, serve


def mcp():
    return {"/mcp": mcp_server.build_app(StubApi())}


# --- who may connect ----------------------------------------------------------


@pytest.mark.parametrize("host", [
    "192.168.1.20", "192.168.1.20:8765", "[::1]:8765", "[::1]", "localhost", "LOCALHOST:8765",
    "camperpi", "pi.local", "pi.local.", "pi.lan:8765", "pi.home.arpa", "pi.internal",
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


@pytest.mark.parametrize(("site", "status"), [
    (b"cross-site", 403), (b"Cross-Site", 403), (b"same-site", 200), (b"same-origin", 200),
    (b"none", 200)])
@pytest.mark.parametrize("path", ["/api/devices/a/settings", "/api/wifi/keep", "/mcp"])
async def test_a_request_from_a_page_of_another_site_is_refused(path, site, status):
    """A GET has no Origin, but could make the service talk to a device."""
    sent = [(b"sec-fetch-site", site)]
    assert await ask_path(path, token="", headers=sent) == status
    assert await ask_path("/", token="", headers=sent) == 200  # a link to the page works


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


async def ask_path(path, token=TOKEN, headers=(), host=b"pi.local"):
    """Status of a request with exactly this decoded path, as uvicorn passes it on."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": path, "headers": [(b"host", host), *headers]}
    await Guard(inner, token, ())(scope, receive, send)
    return sent[0]["status"]


OPEN = ["/", "/index.html", "/js/app.js", "/js/api/x.js", "/mcpfoo", "/apiary", "/api.js", "/x..y",
        "/js/100%.js"]
PROTECTED = ["/mcp", "/mcp/", "/mcp/x", "/api", "/api/", "/api/status", "/api/wifi",
             "/api/wifi/networks"]
DISGUISED = ["//api/status", "/API/status", "/Mcp", "/api%2Fstatus", "/%61pi/status",
             "/%2561pi/status", "/x/../api/status", "/../api/status", "/./api/status",
             "/x/%2e%2e/api/status", "\\api\\status", "/api\\status", "/api/../index.html",
             "/%252525252561pi"]


@pytest.mark.parametrize("path", OPEN)
async def test_page_files_need_no_token(path):
    assert await ask_path(path) == 200


@pytest.mark.parametrize("path", PROTECTED + DISGUISED)
async def test_api_and_mcp_need_the_token(path):
    assert await ask_path(path) == 401
    assert await ask_path(path, headers=[(b"authorization", b"Bearer wrong")]) == 401
    assert await ask_path(path, headers=[(b"authorization", f"Bearer {TOKEN}".encode())]) == 200
    assert await ask_path(path, token="") == 200


@pytest.mark.parametrize("token", ["", TOKEN])
@pytest.mark.parametrize("path", OPEN + PROTECTED)
async def test_host_and_origin_are_checked_for_every_path(path, token):
    good = (b"authorization", f"Bearer {TOKEN}".encode())
    assert await ask_path(path, token, [good]) == 200
    assert await ask_path(path, token, [good], host=b"evil.com") == 403
    assert await ask_path(path, token, [good, (b"origin", b"http://evil.com")]) == 403


def test_a_very_long_encoded_path_is_judged_quickly():
    start = time.monotonic()
    assert listener._needs_token("/%" + "25" * 30_000)
    assert time.monotonic() - start < 1


LIMIT = listener.MAX_BODY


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


# --- several apps ----------------------------------------------------------------


def named(name, log=None):
    """An app that answers with its name and the path it saw."""
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            for event in ("startup", "shutdown"):
                assert (await receive())["type"] == f"lifespan.{event}"
                if log is not None:
                    log.append(f"{name} {event}")
                await send({"type": f"lifespan.{event}.complete"})
            return
        await PlainTextResponse(f"{name} {scope['path']}")(scope, receive, send)
    return app


async def get(client, path):
    response = await client.get(path)
    return response.text if response.status_code == 200 else response.status_code


@asynccontextmanager
async def serving(apps, retry_s=60.0, **options):
    """serve() on a loopback port; yields a client for it."""
    port, stop = free_port(), asyncio.Event()
    cfg = ServerConfig(host="127.0.0.1", port=port, **options)
    task = asyncio.create_task(serve(cfg, apps, stop, retry_s=retry_s))
    try:
        await accepting(port)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            yield client
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


@pytest.mark.parametrize("order", [1, -1])
async def test_the_longest_prefix_answers_and_sees_the_whole_path(order):
    apps = {"/": named("web"), "/mcp": named("mcp"), "/mcp/deep": named("deep")}
    async with serving(dict(list(apps.items())[::order])) as client:
        for path, name in [("/", "web"), ("/mcpfoo", "web"), ("/api/status", "web"),
                           ("/mcp", "mcp"), ("/mcp/", "mcp"), ("/mcp/x", "mcp"),
                           ("/mcp/deepest", "mcp"), ("/mcp/deep/x", "deep")]:
            assert await get(client, path) == f"{name} {path}"


async def test_mcp_alone_leaves_other_paths_empty():
    async with serving(mcp()) as client:
        assert [await get(client, p) for p in ("/", "/mcpfoo", "/api/status")] == [404] * 3
        assert await get(client, "/mcp") == 405


async def test_the_web_page_alone():
    async with serving({"/": named("web")}) as client:
        assert await get(client, "/mcp") == "web /mcp"


async def test_mcp_works_beside_a_web_page():
    async with serving({**mcp(), "/": named("web")}, token=TOKEN) as client:
        assert await get(client, "/js/app.js") == "web /js/app.js"
        assert await get(client, "/api/status") == await get(client, "/mcp") == 401
        headers = {"Authorization": f"Bearer {TOKEN}"}
        assert (await client.get("/api/status", headers=headers)).status_code == 200
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        accept = {"Accept": "application/json, text/event-stream"}
        listed = await client.post("/mcp", headers=headers | accept, json=body)
        assert len(listed.json()["result"]["tools"]) == 9


@pytest.mark.parametrize("target", [
    "/api/status", "//api/status", "/API/status", "/api%2Fstatus", "/%61pi/status",
    "/api%252Fstatus", "/x/../api/status", "/x/%2e%2e/api/status", "/./api/status",
    "/api/status/", "/api/status?x=1", "http://localhost/api/status", "*",
])
async def test_no_spelling_reaches_the_api_without_the_token(target):
    async def secret(_request):
        return PlainTextResponse("secret")

    async def static(_request):
        return PlainTextResponse("static")

    web = Starlette(routes=[Route("/api/status", secret), Route("/{path:path}", static)])
    async with serving({"/": web}, token=TOKEN) as client:
        reader, writer = await asyncio.open_connection("127.0.0.1", client.base_url.port)
        writer.write(f"GET {target} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
                     .encode())
        response = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    assert response.startswith((b"HTTP/1.1 401", b"HTTP/1.1 404")) and b"secret" not in response


async def test_every_app_is_started_and_stopped():
    log = []
    async with serving({"/a": named("a", log), "/b": named("b", log)}):
        assert sorted(log) == ["a startup", "b startup"]
    assert sorted(log[2:]) == ["a shutdown", "b shutdown"]


async def test_nothing_is_left_running_after_the_stop():
    """What is left would be cancelled at the end of the process, with a traceback."""
    before, stop, port = asyncio.all_tasks(), asyncio.Event(), free_port()
    task = asyncio.create_task(serve(ServerConfig(host="127.0.0.1", port=port),
                                     {"/": named("web"), "/mcp": named("mcp")}, stop))
    await accepting(port)
    stop.set()
    async with asyncio.timeout(10):
        await task
    assert asyncio.all_tasks() - before - {task} == set()


async def test_an_app_without_a_lifespan_does_not_break_the_others():
    async def raises(scope, receive, send):
        assert scope["type"] == "http"
        await named("raises")(scope, receive, send)

    async def returns(scope, receive, send):
        if scope["type"] == "http":
            await named("returns")(scope, receive, send)

    async def answers_anything(scope, receive, send):
        await PlainTextResponse("anything")(scope, receive, send)

    log = []
    apps = {"/a": raises, "/b": returns, "/c": answers_anything, "/d": named("d", log)}
    async with serving(apps) as client:
        assert [await get(client, p) for p in apps] == [
            "raises /a", "returns /b", "anything", "d /d"]
    assert log == ["d startup", "d shutdown"]


class Panic(BaseException):
    """What a crash in a compiled (Rust) module raises."""


@pytest.mark.parametrize("error", [None, Panic(), SystemExit(3)])
async def test_an_app_that_cannot_start_does_not_stop_the_others(caplog, error):
    async def broken(scope, receive, send):
        assert scope["type"] == "lifespan"
        if error is not None:
            raise error
        await receive()
        await send({"type": "lifespan.startup.failed", "message": "no such file"})

    async with serving({"/": broken, **mcp()}) as client:
        assert await get(client, "/") == 503
        assert await get(client, "/mcp") == 405
    assert "/ is off, it could not start" in caplog.text


async def test_an_app_that_fails_while_stopping_does_not_escape(caplog):
    async def app(scope, receive, send):
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.failed", "message": "stuck file"})
        raise RuntimeError("stuck file")

    async with serving({"/": app}):
        pass
    assert "stuck file" in caplog.text


async def waits_for_a_request(scope, receive, send):
    """An app that takes a lifespan for a request, and never answers it."""
    while (await receive())["type"] != "http.request":
        pass
    await PlainTextResponse("late")(scope, receive, send)


def test_the_time_limits_fit_into_the_stop_of_the_service():
    # a stop just after the start waits for the start-up limit, a later one for the requests
    slowest = max(listener.START_S + listener.CANCEL_S, listener.SHUTDOWN_S)
    assert slowest + listener.STOP_S + listener.CANCEL_S + 0.5 <= cli.NETWORK_END_S


async def test_an_app_that_hangs_at_the_start_does_not_hold_up_the_others(monkeypatch, caplog):
    monkeypatch.setattr(listener, "START_S", 0.2)
    async with serving({"/": waits_for_a_request, **mcp()}) as client:
        assert await get(client, "/mcp") == 405
        assert await get(client, "/") == 503
    assert "/ is off, it could not start: no answer within 0.2 s" in caplog.text


async def test_an_app_that_hangs_while_stopping_does_not_hold_up_the_stop(monkeypatch, caplog):
    monkeypatch.setattr(listener, "STOP_S", 0.2)
    log = []

    async def hangs(scope, receive, send):
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await asyncio.Event().wait()

    async with serving({"/": hangs, "/b": named("b", log)}):
        stopping = time.monotonic()
    assert time.monotonic() - stopping < 3
    assert log == ["b startup", "b shutdown"]
    assert "/ did not stop well: no answer within 0.2 s" in caplog.text


async def test_an_app_that_ignores_its_cancellation_does_not_hold_up_the_stop(monkeypatch):
    monkeypatch.setattr(listener, "START_S", 0.1)
    monkeypatch.setattr(listener, "CANCEL_S", 0.1)
    release = asyncio.Event()

    async def stubborn(scope, receive, send):
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass

    try:
        async with serving({"/": stubborn, "/b": named("b")}) as client:
            assert await get(client, "/b") == "b /b"
            stopping = time.monotonic()
        assert time.monotonic() - stopping < 3
    finally:
        release.set()


async def test_an_app_that_could_not_start_is_tried_again_beside_the_others(caplog):
    log, starts = [], []

    async def recovers(scope, receive, send):
        if scope["type"] == "lifespan":
            starts.append(1)
            if len(starts) < 3:
                await send({"type": "lifespan.startup.failed", "message": "not yet"})
                return
        await named("ok", log)(scope, receive, send)

    async with serving({"/": recovers, "/b": named("b")}, retry_s=0.1) as client:
        async with asyncio.timeout(10):
            while await get(client, "/") == 503:
                assert await get(client, "/b") == "b /b"
                await asyncio.sleep(0.02)
        assert await get(client, "/") == "ok /"
    assert len(starts) == 3 and log == ["ok startup", "ok shutdown"]
    assert caplog.text.count("not yet") == 2


@pytest.mark.parametrize("broken", ["build_server", "streamable_http_app"])
@pytest.mark.parametrize("alone", [False, True])
async def test_mcp_that_cannot_be_set_up_is_tried_again(monkeypatch, caplog, broken, alone):
    build_server, tries = mcp_server.build_server, []

    def failing(api):
        tries.append(1)
        if len(tries) > 2:
            return build_server(api)
        if broken == "build_server":
            raise RuntimeError("no set-up")
        return Unusable()

    class Unusable:
        def streamable_http_app(self, **_options):
            raise RuntimeError("no set-up")

    monkeypatch.setattr(mcp_server, "build_server", failing)
    apps = mcp() if alone else {**mcp(), "/": named("web")}
    port, stop = free_port(), asyncio.Event()
    task = asyncio.create_task(
        serve(ServerConfig(host="127.0.0.1", port=port), apps, stop, retry_s=0.5))
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        if not alone:
            await accepting(port)
            assert await get(client, "/mcp") == 503
            assert await get(client, "/") == "web /"
        async with asyncio.timeout(10):
            while len(tries) < 3:
                await asyncio.sleep(0.02)
        await accepting(port)
        async with asyncio.timeout(5):
            while await get(client, "/mcp") == 503:
                await asyncio.sleep(0.02)
        assert await get(client, "/mcp") == 405
    stop.set()
    await asyncio.wait_for(task, 10)
    assert "/mcp is off, it could not start" in caplog.text and "no set-up" in caplog.text
    assert "without its lifespan" not in caplog.text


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
        task = asyncio.create_task(serve(cfg, mcp(), stop, sleep=sleep, retry_s=60.0))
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
        task = asyncio.create_task(serve(cfg, mcp(), stop))
        await asyncio.sleep(0.2)
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, 2)


@pytest.mark.parametrize("module", ["uvicorn", "uvicorn.protocols.http.h11_impl"])
async def test_import_failure_is_logged_and_the_listener_stays_off(monkeypatch, caplog, module):
    monkeypatch.setitem(sys.modules, module, None)
    await asyncio.wait_for(serve(ServerConfig(host="127.0.0.1"), mcp(), asyncio.Event()), 5)
    assert [r.levelno for r in caplog.records if r.name == listener.__name__] == [logging.ERROR]


async def test_missing_module_found_late_turns_the_listener_off(monkeypatch):
    def broken():
        raise ModuleNotFoundError("h11")

    monkeypatch.setattr(listener, "_connection_class", broken)
    cfg = ServerConfig(host="127.0.0.1", port=free_port())
    await asyncio.wait_for(serve(cfg, mcp(), asyncio.Event()), 5)


@pytest.mark.parametrize("error", [Panic(), SystemExit(3), KeyboardInterrupt(),
                                   asyncio.CancelledError()])
async def test_crash_during_import_turns_the_listener_off(monkeypatch, caplog, error):
    def broken():
        raise error

    monkeypatch.setattr(listener, "_import_libraries", broken)
    await asyncio.wait_for(serve(ServerConfig(host="127.0.0.1"), mcp(), asyncio.Event()), 5)
    assert "network interface is off" in caplog.text


@pytest.mark.parametrize("error", [KeyboardInterrupt, asyncio.CancelledError])
async def test_interrupts_of_the_main_thread_are_not_swallowed(monkeypatch, error):
    def interrupted():
        raise error

    monkeypatch.setattr(listener, "_connection_class", interrupted)
    with pytest.raises(error):  # not in a task, which would end the test's loop
        await serve(ServerConfig(host="127.0.0.1", port=free_port()), mcp(), asyncio.Event())


@pytest.mark.parametrize("slow", ["_import_libraries", "_listen"])
@pytest.mark.parametrize("cancel", [False, True])
def test_slow_import_or_lookup_does_not_hold_up_the_stop(monkeypatch, slow, cancel):
    release = threading.Event()
    entered = threading.Event()

    def hang(*_args):
        entered.set()
        release.wait(20)

    monkeypatch.setattr(listener, slow, hang)

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(
            serve(ServerConfig(host="127.0.0.1", port=free_port()), mcp(), stop))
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

    def broken():
        raise error

    async def sleep(_delay):
        stop.set()

    monkeypatch.setattr(listener, "_connection_class", broken)
    cfg = ServerConfig(host="127.0.0.1", port=free_port())
    await asyncio.wait_for(serve(cfg, mcp(), stop, sleep=sleep), 5)
    assert "the server failed, trying again" in caplog.text


async def test_failing_lifespan_does_not_escape():
    # uvicorn answers this with sys.exit
    stop = asyncio.Event()
    waits = []

    async def sleep(delay):
        waits.append(delay)
        stop.set()

    async def broken(scope, receive, send):
        await receive()
        await send({"type": "lifespan.startup.failed", "message": "broken"})
        raise RuntimeError("lifespan")

    port = free_port()
    await asyncio.wait_for(
        serve(ServerConfig(host="127.0.0.1", port=port), {"/mcp": broken}, stop, sleep=sleep), 5)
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
        serve(ServerConfig(host="127.0.0.1", port=port), mcp(), asyncio.Event()))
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
    monkeypatch.setattr(listener, "REQUEST_S", 0.3)
    async with running(StubApi()) as (url, _, _):
        reader, writer = await asyncio.open_connection("127.0.0.1", httpx.URL(url).port)
        writer.write(sent)
        await closed_by_server(reader, 3)
        writer.close()


async def test_second_request_must_be_completed_too(monkeypatch):
    # uvicorn's own keep-alive limit ends with the first byte
    monkeypatch.setattr(listener, "REQUEST_S", 0.5)
    async with running(StubApi()) as (url, _, _):
        reader, writer = await asyncio.open_connection("127.0.0.1", httpx.URL(url).port)
        writer.write(b"GET /mcp HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert b"405" in await asyncio.wait_for(reader.readline(), 3)
        writer.write(b"P")
        await closed_by_server(reader, 3)
        writer.close()


async def test_long_call_is_not_cut_off(monkeypatch):
    monkeypatch.setattr(listener, "REQUEST_S", 0.3)
    api = StubApi()
    api.block = asyncio.Event()
    async with running(api) as (url, _, _), Client(url) as client:
        call = asyncio.create_task(client.call_tool("apply_change", {"change_id": "x"}))
        await asyncio.wait_for(api.started.wait(), 5)
        await asyncio.sleep(0.8)
        api.block.set()
        assert answer(await call)["result"] == "confirmed"


async def test_silent_connections_do_not_keep_others_out(monkeypatch):
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 5)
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
    """The client takes nothing until the test calls take()."""
    def __init__(self):
        self.closed = self.aborted = False
        self.unsent = 0
        self.protocol = None  # told when the buffer is full, if set

    def write(self, data):
        self.unsent += len(data)
        if self.protocol is not None and self.unsent > 64 * 1024:
            self.protocol.pause_writing()

    def take(self, size=None):
        self.unsent -= self.unsent if size is None else min(size, self.unsent)
        if self.protocol is not None and self.unsent <= 16 * 1024:
            self.protocol.resume_writing()

    def pause_reading(self):
        pass

    def resume_reading(self):
        pass

    def get_write_buffer_size(self):
        return self.unsent

    def close(self):  # what is unsent still goes out
        self.closed = True

    def get_extra_info(self, _name, default=None):
        return default

    def is_closing(self):
        return self.closed

    def abort(self):
        self.closed = self.aborted = True
        self.unsent = 0


class FakeLoop:
    """Just the timers of an event loop, with a clock that the test moves."""
    def __init__(self):
        self.now = 0.0
        self.timers = []
        self.create_task = asyncio.get_running_loop().create_task

    def time(self):
        return self.now

    def call_later(self, delay, call):
        timer = asyncio.TimerHandle(self.now + delay, call, (), asyncio.get_running_loop())
        self.timers.append(timer)
        return timer

    def advance(self, seconds):
        self.now += seconds
        due = [t for t in self.timers if t.when() <= self.now]
        self.timers = [t for t in self.timers if t not in due]
        for timer in due:
            if not timer.cancelled():
                timer._run()


@pytest.fixture
async def connect():
    """Makes connections of one server, over fake transports and one FakeLoop."""
    connection_class, state, loop = listener._connection_class(), ServerState(), FakeLoop()
    config = uvicorn.Config(inner, log_config=None, ws="none")

    def make(unsent=None):
        """With ``unsent``: an answer is complete, and that many bytes of it are left."""
        connection, transport = connection_class(config, state, {}, loop), FakeTransport()
        connection.connection_made(transport)
        if unsent is not None:
            connection.transport.write(bytes(unsent))
            connection.on_response_complete()
        return transport

    async def ask(app, requests=1):
        """With requests that are complete, sent in one go, for ``app`` to answer."""
        own = uvicorn.Config(app, log_config=None, ws="none")
        connection, transport = connection_class(own, state, {}, loop), FakeTransport()
        transport.protocol = connection
        connection.connection_made(transport)
        connection.data_received(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n" * requests)
        await settle()
        running.append((connection, transport))
        return transport

    running = []
    make.loop, make.ask = loop, ask
    yield make
    for connection, transport in running:
        connection.connection_lost(None if transport.closed else ConnectionResetError())
    await settle()


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_an_answer_that_is_still_going_out_is_not_cut_off(connect):
    slow = connect(unsent=1000)
    for _ in range(119):
        connect.loop.advance(1)
        slow.unsent -= 1
        assert not slow.aborted
    connect.loop.advance(1)  # not for ever, however
    assert slow.aborted


async def test_an_answer_that_nobody_takes_is_cut_off(connect):
    stuck = connect(unsent=1000)
    for _ in range(39):
        connect.loop.advance(1)
        assert not stuck.aborted
    connect.loop.advance(1)
    assert stuck.aborted


async def test_an_answer_that_goes_out_in_large_steps_is_not_cut_off(connect):
    # Linux tells that a socket has room only when a third of its buffer is free
    slow = connect(unsent=600_000)
    for _ in range(3):
        for _ in range(35):
            connect.loop.advance(1)
        assert not slow.aborted
        slow.take(190_000)
    slow.take()
    assert not slow.aborted


def answers(*parts, then=None):
    """An app that sends these parts of an answer, then awaits then() before the end."""
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for part in parts:
            await send({"type": "http.response.body", "body": part, "more_body": True})
        if then is not None:
            await then()
        await send({"type": "http.response.body", "body": b""})

    return app


async def fails():
    raise RuntimeError("halfway")


BIG = bytes(100_000)
HOLDS_A_SLOT = [
    pytest.param(answers(BIG), 2, id="two requests at once"),
    pytest.param(answers(BIG, BIG), 1, id="one answer in parts"),
    pytest.param(answers(b"x", then=asyncio.Event().wait), 1, id="a little of a stream"),
    pytest.param(answers(BIG[:50_000], then=fails), 1, id="the app fails halfway"),
]


@pytest.mark.parametrize(("app", "requests"), HOLDS_A_SLOT)
async def test_an_answer_in_progress_that_nobody_takes_is_cut_off(connect, app, requests):
    stuck = await connect.ask(app, requests)
    assert stuck.unsent
    for _ in range(39):
        connect.loop.advance(1)
        await settle()
        assert not stuck.aborted
    connect.loop.advance(1)
    assert stuck.aborted


@pytest.mark.parametrize(("app", "requests"), HOLDS_A_SLOT)
async def test_clients_that_take_no_answer_do_not_keep_others_out(connect, app, requests):
    holding = [await connect.ask(app, requests) for _ in range(listener.MAX_CONNECTIONS)]
    newcomer = connect()
    assert [t.aborted for t in (*holding, newcomer)] == [True] + [False] * len(holding)


async def test_an_answer_in_progress_that_moves_has_its_time_too(connect):
    slow = await connect.ask(answers(*[BIG] * 50))
    for second in range(120):
        assert not slow.aborted, second
        slow.take(3_000)  # what the app adds meanwhile does not hide that
        await settle()
        connect.loop.advance(1)
    assert slow.aborted


async def test_more_requests_do_not_prolong_the_time_of_a_client_that_takes_nothing(connect):
    connection_class, state = listener._connection_class(), ServerState()
    config = uvicorn.Config(inner, log_config=None, ws="none")
    connection, stuck = connection_class(config, state, {}, connect.loop), FakeTransport()
    connection.connection_made(stuck)
    for _ in range(20):
        connection.data_received(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await settle()
        connect.loop.advance(2)
    assert stuck.aborted


async def test_a_long_stream_without_anything_unsent_is_left_alone(connect, monkeypatch):
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 3)
    more = asyncio.Queue()

    async def stream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            await send({"type": "http.response.body", "body": await more.get(),
                        "more_body": True})

    listening = await connect.ask(stream)
    listening.take()
    for _ in range(100):
        more.put_nowait(b"x")
        await settle()
        assert listening.unsent
        listening.take()
        connect.loop.advance(17)
    for _ in range(5):
        connect()
    assert not listening.closed
    connect.loop.advance(1000)
    assert not [t for t in connect.loop.timers if not t.cancelled()]  # nothing wakes the Pi


async def test_a_client_that_takes_nothing_goes_before_one_that_is_slow(connect, monkeypatch):
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 3)
    slow, stuck, also = [await connect.ask(answers(BIG, BIG)) for _ in range(3)]
    slow.take(10)
    also.take(10)
    connect.loop.advance(10)
    connect()
    assert [t.aborted for t in (slow, stuck, also)] == [False, True, False]


async def test_a_look_at_the_answer_does_not_shorten_the_time_for_the_next_request(connect):
    hold = asyncio.Event()
    client = await connect.ask(answers(b"x", then=hold.wait))
    connect.loop.advance(9)
    hold.set()
    await settle()
    client.take()
    connect.loop.advance(1)
    assert not client.aborted


async def test_nothing_left_to_send_leaves_the_usual_time(connect):
    silent, answered = connect(), connect(unsent=0)
    connect.loop.advance(9)
    assert not silent.aborted and not answered.aborted
    connect.loop.advance(1)
    assert silent.aborted and answered.aborted


async def test_when_full_an_answer_going_out_is_the_last_to_go(connect, monkeypatch):
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 3)
    sending = [connect(unsent=1000), connect(unsent=1000)]
    waiting = connect()
    newer = connect()
    assert waiting.aborted and not newer.aborted and not any(t.aborted for t in sending)
    newer.unsent = 1000
    newest = connect()  # all others are sending: the oldest goes at once, never this one
    assert [t.aborted for t in (*sending, newer, newest)] == [True, False, False, False]


async def test_a_closing_connection_counts_until_its_answer_is_out(connect, monkeypatch):
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 3)
    closing = [connect(unsent=1000) for _ in range(3)]
    connect.loop.advance(6)  # uvicorn's keep-alive limit
    assert all(t.closed and not t.aborted for t in closing)
    connect()
    assert [t.aborted for t in closing] == [True, False, False]


@pytest.mark.skipif(sys.platform != "linux", reason="the buffers of a socket differ elsewhere")
async def test_a_slow_reader_gets_the_whole_answer(monkeypatch):
    monkeypatch.setattr(listener, "REQUEST_S", 0.5)
    real = listener._listen

    def small_buffer(host, port):  # so that the answer is not all in the kernel's
        sock = real(host, port)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
        return sock

    monkeypatch.setattr(listener, "_listen", small_buffer)
    content = bytes(2_000_000)

    async def big(_request):
        return Response(content)

    async with serving({"/": Starlette(routes=[Route("/", big)])}) as client:
        loop = asyncio.get_running_loop()
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
            sock.setblocking(False)
            await loop.sock_connect(sock, ("127.0.0.1", client.base_url.port))
            await loop.sock_sendall(
                sock, b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            got = bytearray()
            async with asyncio.timeout(30):
                while data := await loop.sock_recv(sock, 16 * 1024):
                    got += data
                    await asyncio.sleep(0.02)
    assert got.partition(b"\r\n\r\n")[2] == content


async def test_real_clients_that_take_nothing_do_not_keep_others_out(monkeypatch):
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 3)

    async def big(_request):
        return Response(bytes(8_000_000))

    async def small(_request):
        return PlainTextResponse("here")

    async with serving({"/": Starlette(routes=[Route("/", big), Route("/small", small)])}) as c:
        loop = asyncio.get_running_loop()
        stuck = [socket.socket() for _ in range(6)]
        try:
            for sock in stuck:
                sock.setblocking(False)
                await loop.sock_connect(sock, ("127.0.0.1", c.base_url.port))
                await loop.sock_sendall(sock, b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n" * 2)
            await asyncio.sleep(0.3)
            async with asyncio.timeout(3):
                assert (await c.get("/small")).text == "here"
        finally:
            for sock in stuck:
                sock.close()


async def test_oldest_goes_first_when_the_clock_stands_still(monkeypatch):
    # the loop clock of Windows moves in steps of about 15 ms, so connections
    # accepted together have the same time
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 5)
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    connection_class = listener._connection_class()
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
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 3)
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
    monkeypatch.setattr(listener, "MAX_CONNECTIONS", 3)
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


def test_importing_the_module_does_not_load_the_server():
    code = ("import sys, bluepowmon.listener, bluepowmon.cli; "
            "sys.exit(any(m in sys.modules for m in ('mcp', 'uvicorn', 'starlette')))")
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
