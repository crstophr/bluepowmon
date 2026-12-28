"""The web app over a real ControlApi with fake drivers: the JSON routes, the files of
the page, and the two beside MCP on one port."""
import ast
import asyncio
import hashlib
import logging
import shutil
import subprocess
import zipfile
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from test_control_api import SECRETS, SERVER_TOKEN, VOLTS, Rig, SlowQuery, in_thread
from test_mcp_server import accepting, free_port

from bluepowmon import cli, web
from bluepowmon.config import ServerConfig
from bluepowmon.listener import serve

ROOT = Path(__file__).parent.parent
STATIC = ROOT / "src" / "bluepowmon" / "web_static"
CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "frame-ancestors 'none'")
INTERNAL = {"error": "internal error; see the service log"}
JSON = {"Content-Type": "application/json"}
CHANGE = dict(zip(("target", "key", "value"), VOLTS, strict=True))


@pytest.fixture
async def rig(tmp_path):
    r = Rig(tmp_path)
    await r.poll()
    yield r
    r.store.close()


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pi.local")


@pytest.fixture
async def client(rig):
    async with client_for(web.build_app(rig.api)) as c:
        yield c


def etag(content):
    return f'"{hashlib.sha256(content).hexdigest()}"'


def check_headers(response, cache):
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == CSP
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == cache


async def api(client, method, url, status=200, **options):
    """A request under /api; every answer there is JSON with the same headers."""
    response = await client.request(method, url, **options)
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/json"
    check_headers(response, "no-store")
    assert not [s for s in SECRETS if s.lower() in response.text.lower()]
    return response.json()


# --- the routes -------------------------------------------------------------------

async def test_catalogue_and_status(client, rig):
    assert await api(client, "GET", "/api/catalogue") == rig.api.catalogue()
    found = await api(client, "GET", "/api/status")
    assert list(found["devices"]) == ["house", "second", "dcdc"]
    assert found == rig.api.status()


async def test_refresh_polls_the_named_device(client, rig, monkeypatch):
    house = rig.svc.devices["house"]

    async def polled():  # the loops that would answer are not running
        await house.poll()
        return True

    monkeypatch.setattr(house, "request_poll", polled)
    rig.clock.advance(60)
    found = await api(client, "POST", "/api/devices/house/refresh", headers=JSON)
    assert found["devices"]["house"]["age_s"] == 0
    assert found["devices"]["second"]["age_s"] == 60
    assert rig.house.calls == ["read"] and rig.second.calls == []


@pytest.fixture
def asked(rig, monkeypatch):
    """What the routes ask of ControlApi: (method, arguments)."""
    got = []
    for name in ("history", "events", "changes", "device_settings"):
        real = getattr(rig.api, name)

        def noted(*args, _name=name, _real=real):
            got.append((_name, args))
            return _real(*args)

        monkeypatch.setattr(rig.api, name, noted)
    return got


@pytest.mark.parametrize("query, call", [
    ("/api/devices/house/history", ("history", ("house", None, 24.0, 0.0, 300))),
    ("/api/devices/house/history?fields=soc,voltage&hours=1.5&end_hours_ago=2&points=10",
     ("history", ("house", ["soc", "voltage"], 1.5, 2.0, 10))),
    ("/api/devices/dcdc/history?fields=&points=500",
     ("history", ("dcdc", None, 24.0, 0.0, 500))),
    ("/api/events", ("events", (168.0, 200, None))),
    ("/api/events?hours=2&limit=5&device=house", ("events", (2.0, 5, "house"))),
    ("/api/events?device=", ("events", (168.0, 200, ""))),
    ("/api/changes", ("changes", (50,))),
    ("/api/changes?limit=3", ("changes", (3,))),
    ("/api/devices/house/settings", ("device_settings", ("house", False))),
    ("/api/devices/house/settings?live=0", ("device_settings", ("house", False))),
    ("/api/devices/house/settings?live=1", ("device_settings", ("house", True))),
])
async def test_what_a_query_asks_for(client, asked, query, call):
    await api(client, "GET", query)
    assert asked == [call]


async def test_history_and_settings_and_options(client, rig):
    found = await api(client, "GET", "/api/devices/house/history?fields=soc&hours=1")
    assert found["device"] == "house" and found["points"][0]["soc"]["avg"] is not None
    settings = await api(client, "GET", "/api/devices/house/settings?live=1")
    assert settings["source"] == "read now" and settings["writable"]
    assert await api(client, "GET", "/api/options") == rig.api.options()


async def test_a_large_answer_is_compressed_for_who_can_read_it(client, monkeypatch, rig):
    answer = {"points": [{"value": i} for i in range(1000)]}

    async def history(*_args):
        return answer

    monkeypatch.setattr(rig.api, "history", history)
    url = "/api/devices/house/history"
    plain = await client.get(url, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.json() == answer
    small = await client.get(url, headers={"Accept-Encoding": "gzip"})  # httpx unpacks it
    assert small.headers["content-encoding"] == "gzip" and small.content == plain.content
    assert int(small.headers["content-length"]) < len(plain.content) / 2
    for response in (plain, small):
        check_headers(response, "no-store")
        assert response.headers["vary"] == "Accept-Encoding"


async def test_small_answers_and_files_are_not_compressed(client):
    headers = {"Accept-Encoding": "gzip"}
    for url in ("/api/changes", "/js/app.js"):
        response = await client.get(url, headers=headers)
        assert response.status_code == 200 and "content-encoding" not in response.headers
    assert len(response.content) > 2048 and response.headers["etag"] == etag(response.content)


async def test_propose_then_apply(client, rig):
    proposal = await api(client, "POST", "/api/changes", json=CHANGE)
    assert proposal["old"] == "14.6 V" and proposal["new"] == "14.4 V"
    assert not rig.house.setting_writes
    result = await api(client, "POST", f"/api/changes/{proposal['change_id']}/apply",
                       headers={"Content-Type": "Application/JSON; charset=utf-8"})
    assert result["result"] == "confirmed"
    assert rig.house.setting_writes == [("charge_voltage_limit", 14.4)]
    [change] = await api(client, "GET", "/api/changes")
    assert (change["key"], change["result"]) == ("charge_voltage_limit", "confirmed")
    [event] = await api(client, "GET", "/api/events?device=house")
    assert event["key"] == "setting_changed"


async def test_a_null_value_removes_an_override(client, rig):
    rig.svc.set_option("house", "low_soc", 40)
    proposal = await api(client, "POST", "/api/changes",
                         json={"target": "house", "key": "low_soc", "value": None})
    await api(client, "POST", f"/api/changes/{proposal['change_id']}/apply", headers=JSON)
    assert rig.svc.option_overrides().get("house", {}) == {}


async def test_apply_is_not_cancelled_with_its_request(client, rig):
    proposal = await rig.api.propose(*VOLTS)
    writing, gate = asyncio.Event(), asyncio.Event()

    def hook(what):
        if what == "write":
            writing.set()
            return gate.wait()

    rig.house.hook = hook
    request = asyncio.create_task(
        client.post(f"/api/changes/{proposal['change_id']}/apply", headers=JSON))
    await asyncio.wait_for(writing.wait(), 5)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    gate.set()
    async with asyncio.timeout(5):
        while [c[-1] for c in rig.log()] != ["confirmed"]:
            await asyncio.sleep(0.01)
    assert rig.house.setting_writes == [("charge_voltage_limit", 14.4)]


# --- refusals ---------------------------------------------------------------------

async def test_apply_with_an_unknown_id(client):
    found = await api(client, "POST", "/api/changes/nope/apply", 400, headers=JSON)
    assert found == {"error": "unknown or already used change_id; make a new proposal"}


@pytest.mark.parametrize("method, url", [
    ("POST", "/api/devices/shed/refresh"), ("GET", "/api/devices/shed/history"),
    ("GET", "/api/devices/shed/settings"), ("GET", "/api/events?device=shed"),
])
async def test_an_unknown_device_is_answered_with_the_names(client, method, url):
    found = await api(client, method, url, 400, headers=JSON)
    assert found["error"].endswith("the devices are house, second, dcdc")


@pytest.mark.parametrize("url", [
    "/api/devices/house/history?hours=", "/api/devices/house/history?hours=day",
    "/api/devices/house/history?end_hours_ago=x", "/api/devices/house/history?points=1.5",
    "/api/devices/house/history?points=9", "/api/devices/house/history?points=501",
    "/api/devices/house/history?hours=nan", "/api/devices/house/history?fields=nonsense",
    "/api/devices/house/settings?live=yes", "/api/events?hours=x", "/api/events?limit=ten",
    "/api/changes?limit=", "/api/changes?limit=" + "9" * 5000,
])
async def test_a_bad_query_is_400(client, asked, url):
    assert (await api(client, "GET", url, 400))["error"]


@pytest.mark.parametrize("body", [
    b"", b"{", b"\xff", b"[1]", b"null", b"[" * 60000, b'{"target": "house", "key": "low_soc"}',
    b'{"target": ["house"], "key": "low_soc", "value": 1}',
    b'{"target": "house", "key": 3, "value": 1}',
    b'{"target": "house", "key": "low_soc", "value": [1]}',
    b'{"target": "house", "key": "low_soc", "value": {}}',
])
async def test_a_bad_body_is_400(client, rig, body):
    assert (await api(client, "POST", "/api/changes", 400, content=body, headers=JSON))["error"]
    assert rig.log() == []


@pytest.mark.parametrize("url", ["/api/changes", "/api/changes/x/apply",
                                 "/api/devices/house/refresh"])
@pytest.mark.parametrize("kind", [None, "text/plain", "application/x-www-form-urlencoded",
                                  "application/jsonx"])
async def test_a_post_needs_json_as_its_type(client, rig, url, kind):
    headers = {} if kind is None else {"Content-Type": kind}
    found = await api(client, "POST", url, 415, content=b"{}", headers=headers)
    assert found == {"error": "Content-Type must be application/json"}
    assert rig.house.calls == []


@pytest.mark.parametrize("url", [
    "/api", "/api/", "/api/nothing", "/api/status/", "/api/devices/house",
    "/api/devices/a%2Fb/refresh",
])
async def test_an_unknown_api_path_is_404_json(client, url):
    assert await api(client, "GET", url, 404) == {"error": "Not found"}


async def test_the_wrong_method_is_405_json(client):
    assert await api(client, "GET", "/api/changes/x/apply", 405) == {"error": "Method Not Allowed"}
    await api(client, "DELETE", "/api/status", 405)


@pytest.mark.parametrize("method, url, name", [
    ("GET", "/api/status", "status"), ("GET", "/api/catalogue", "catalogue"),
    ("POST", "/api/changes/x/apply", "apply"),
])
async def test_a_fault_is_500_without_its_text(client, rig, monkeypatch, caplog, method, url,
                                               name):
    def fail(*_args):
        raise RuntimeError(f"boom {SERVER_TOKEN}")

    monkeypatch.setattr(rig.api, name, fail)
    assert await api(client, method, url, 500, headers=JSON) == INTERNAL
    assert "boom" in caplog.text


async def test_a_client_that_goes_away_while_sending_is_no_fault(rig, caplog):
    sent = []
    messages = [{"type": "http.request", "body": b'{"target"', "more_body": True},
                {"type": "http.disconnect"}]

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    await web.build_app(rig.api)(
        {"type": "http", "method": "POST", "path": "/api/changes", "query_string": b"",
         "headers": [(b"content-type", b"application/json")]}, receive, send)
    assert messages == [] and sent == []
    assert not [r for r in caplog.records if r.levelno > logging.DEBUG]


async def test_a_result_that_is_not_json_is_500(client, rig, monkeypatch):
    monkeypatch.setattr(rig.api, "status", lambda: {"x": float("nan")})
    assert await api(client, "GET", "/api/status", 500) == INTERNAL


# --- the files of the page ----------------------------------------------------------

@pytest.fixture
def files(tmp_path, monkeypatch):
    """A made-up web_static with one file of every kind, and something beside it."""
    root = tmp_path / "package"
    static = root / "web_static"
    (static / "js").mkdir(parents=True)
    for name in ("index.html", "app.css", "js/app.js", "i.svg", "m.json", "LICENSE.txt", "p.png",
                 "f.ico", ".hidden"):
        (static / name).write_bytes(name.encode())
    (root / "secret.txt").write_text("outside")
    monkeypatch.setattr(web.resources, "files", lambda _package: root)
    return static


@pytest.mark.parametrize("url, name, kind", [
    ("/", "index.html", "text/html; charset=utf-8"),
    ("/index.html", "index.html", "text/html; charset=utf-8"),
    ("/app.css?v=2", "app.css", "text/css; charset=utf-8"),
    ("/js/app.js", "js/app.js", "text/javascript; charset=utf-8"),
    ("/i.svg", "i.svg", "image/svg+xml"),
    ("/m.json", "m.json", "application/json"),
    ("/LICENSE.txt", "LICENSE.txt", "text/plain; charset=utf-8"),
    ("/p.png", "p.png", "image/png"),
    ("/f.ico", "f.ico", "image/x-icon"),
])
async def test_static_files(rig, files, url, name, kind):
    async with client_for(web.build_app(rig.api)) as client:
        response = await client.get(url)
        head = await client.head(url)
    assert response.status_code == head.status_code == 200
    assert response.content == name.encode()
    assert response.headers["content-type"] == kind
    assert response.headers["etag"] == head.headers["etag"] == etag(name.encode())
    check_headers(response, "no-cache")


@pytest.mark.parametrize("sent, status", [
    ("{tag}", 304), ("W/{tag}", 304), ('"old", {tag}', 304), ("*", 304),
    ('"old"', 200), ("{bare}", 200),
])
async def test_if_none_match(client, sent, status):
    tag = etag((STATIC / "index.html").read_bytes())
    sent = sent.replace("{tag}", tag).replace("{bare}", tag.strip('"'))
    response = await client.get("/", headers={"If-None-Match": sent})
    assert response.status_code == status
    assert bool(response.content) == (status == 200)
    assert response.headers["etag"] == tag
    check_headers(response, "no-cache")


async def test_a_changed_file_has_another_etag(rig, files):
    async with client_for(web.build_app(rig.api)) as client:
        old = (await client.get("/app.css")).headers["etag"]
        other = (await client.get("/js/app.js")).headers["etag"]
    (files / "app.css").write_bytes(b"changed")
    async with client_for(web.build_app(rig.api)) as client:  # as after an update
        response = await client.get("/app.css", headers={"If-None-Match": old})
        same = await client.get("/js/app.js", headers={"If-None-Match": other})
    assert (response.status_code, response.content) == (200, b"changed")
    assert response.headers["etag"] not in (old, other)
    assert same.status_code == 304


@pytest.mark.parametrize("path", [
    "/nothing", "/js", "/js/", "/.hidden", "/index.html/", "//index.html", "/../secret.txt",
    "/js/../../secret.txt", "/..\\secret.txt", "/js/../index.html", "/%2e%2e/secret.txt",
    "/C:/Windows/win.ini", "/a\x00b", "/" + "a" * 5000,
])
async def test_nothing_else_is_a_file(rig, files, path):
    """The path as the server hands it over, which is already decoded."""
    app, sent = web.build_app(rig.api), []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    await app({"type": "http", "method": "GET", "path": path, "query_string": b"",
               "headers": []}, receive, send)
    start, body = sent
    assert (start["status"], body["body"]) == (404, b"Not found\n")
    headers = dict(start["headers"])
    assert headers[b"content-type"] == b"text/plain; charset=utf-8"
    assert headers[b"content-security-policy"] == CSP.encode()


@pytest.mark.parametrize("url", [
    "/..%2fsecret.txt", "/%2e%2e%2fsecret.txt", "/js/%2e%2e/%2e%2e/secret.txt",
    "/%252e%252e/secret.txt",
])
async def test_encoded_dots_do_not_leave(rig, files, url):
    async with client_for(web.build_app(rig.api)) as client:
        response = await client.get(url)
    assert response.status_code == 404
    check_headers(response, "no-cache")


async def test_a_post_to_a_file_is_405(client):
    response = await client.post("/", headers=JSON)
    assert response.status_code == 405 and response.headers["allow"] == "GET, HEAD"
    check_headers(response, "no-cache")


async def test_the_page_holds_nothing_private(client):
    response = await client.get("/")
    assert "js/app.js" in response.text
    assert not [s for s in SECRETS if s.lower() in response.text.lower()]


def test_without_its_page_the_app_cannot_be_built(rig, files):
    (files / "index.html").unlink()
    with pytest.raises(FileNotFoundError):
        web.build_app(rig.api)


# --- the whole ----------------------------------------------------------------------

def test_web_reaches_the_service_through_the_control_api_only():
    tree = ast.parse(Path(web.__file__).read_text(encoding="utf-8"))
    ours = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = [f"{'.' * node.level}{node.module or ''}"]
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        else:
            continue
        ours |= {n for n in names if n.startswith((".", "bluepowmon"))}
    assert ours == {"bluepowmon.control_api"}


@pytest.fixture
async def port(rig):
    """The web app alone on a loopback port."""
    stop, port = asyncio.Event(), free_port()
    task = asyncio.create_task(serve(ServerConfig(host="127.0.0.1", port=port),
                                     {"/": web.build_app(rig.api)}, stop))
    await accepting(port)
    yield port
    stop.set()
    await asyncio.wait_for(task, 10)


async def test_a_history_query_ends_when_its_client_leaves(rig, port, monkeypatch, caplog):
    query = SlowQuery(monkeypatch)

    async def ask():
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /api/devices/house/history HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        await writer.drain()
        return writer

    async def asked(count):
        async with asyncio.timeout(5):
            while rig.api._history_asked != count:
                await asyncio.sleep(0.01)

    running = await ask()
    await in_thread(query.began)
    waiting = await ask()
    await asked(2)
    waiting.close()  # its query never begins
    await asked(1)
    running.close()
    await in_thread(query.ended)  # by being told to, not by its own limit
    await asked(0)
    assert not query.began.acquire(blocking=False)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_beside_mcp_on_one_port_with_the_real_loaders(rig, caplog):
    port, stop = free_port(), asyncio.Event()
    cfg = replace(rig.cfg, db_path=rig.path,
                  server=ServerConfig(host="127.0.0.1", port=port, token=SERVER_TOKEN))
    network = cli._start_network(cfg, rig.svc, rig.store, stop)
    try:
        async with asyncio.timeout(20):
            await accepting(port)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            assert (await client.get("/api/status")).status_code == 401
            page = await client.get("/")
            assert page.status_code == 200 and "js/app.js" in page.text
            auth = {"Authorization": f"Bearer {SERVER_TOKEN}"}
            status = await client.get("/api/status", headers=auth)
            assert list(status.json()["devices"]) == ["house", "second", "dcdc"]
            accept = {"Accept": "application/json, text/event-stream"}
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            listed = await client.post("/mcp", headers=auth | accept, json=body)
            assert listed.status_code == 200 and listed.json()["result"]["tools"]
    finally:
        stop.set()
        await asyncio.wait_for(network, 10)
    assert " is off" not in caplog.text


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build the wheel")
def test_the_wheel_holds_the_page(tmp_path):
    subprocess.run(["uv", "build", "--wheel", "--out-dir", str(tmp_path), str(ROOT)],
                   check=True, capture_output=True, timeout=300)
    [wheel] = tmp_path.glob("*.whl")
    wanted = {p.relative_to(ROOT / "src").as_posix() for p in STATIC.rglob("*") if p.is_file()}
    assert "bluepowmon/web_static/index.html" in wanted
    with zipfile.ZipFile(wheel) as z:
        assert wanted <= set(z.namelist())
