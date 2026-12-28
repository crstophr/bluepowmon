"""The web app over a real ControlApi with fake drivers: the JSON routes, the files of
the page, and the two beside MCP on one port."""
import ast
import asyncio
import hashlib
import json
import logging
import shutil
import subprocess
import zipfile
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from starlette.requests import Request
from test_control_api import SECRETS, SERVER_TOKEN, VOLTS, Rig, SlowQuery, in_thread
from test_mcp_server import accepting, free_port

from bluepowmon import cli, demo, web
from bluepowmon.config import ServerConfig
from bluepowmon.listener import Guard, serve
from bluepowmon.net.client import WifiClient, WifiTimeout, WifiUnavailable
from bluepowmon.net.nm import Nmcli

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


# --- Wi-Fi ---------------------------------------------------------------------------

UUID = "0b5b0000-0000-4000-8000-000000000001"
STATE = {
    "ok": True,
    "state": {"phase": "joined", "ssid": "Home", "uuid": UUID, "addresses": ["192.168.50.7/24"]},
    "networks": [{"uuid": UUID, "ssid": "Home"}], "hotspot": {"name": "camperpi", "secured": False},
}


class StubWifi:
    """Records what is asked; answers STATE to "state" and ``answers[op]`` or ok to the rest."""

    def __init__(self, **answers):
        self.answers = {"state": STATE, **answers}
        self.asked = []

    async def request(self, op, **fields):
        self.asked.append((op, fields))
        answer = self.answers.get(op, {"ok": True})
        if isinstance(answer, Exception):
            raise answer
        return answer


class SlowWifi:
    def __init__(self):
        self.began = asyncio.Event()

    async def request(self, op, **fields):
        self.began.set()
        await asyncio.Event().wait()


def gone():
    return StubWifi(**{op: WifiUnavailable("no answer on x") for op in ("state", *DONE)})


def post(client, url, body, status=200):
    return api(client, "POST", url, status, json=body)


async def notes(client):
    events = await api(client, "GET", "/api/events?device=")
    assert all((e["key"], e["tier"], e["kind"], e["device"]) == ("wifi_changed", "info", "note", "")
               for e in events)
    return [e["message"] for e in events]


@pytest.fixture
def wifi():
    return StubWifi(add={"ok": True, "uuid": "new", "joining": False},
                    scan={"ok": True, "seen": []})


@pytest.fixture
async def wclient(rig, wifi):
    async with client_for(web.build_app(rig.api, wifi)) as c:
        yield c


async def test_wifi_state_passes_through_and_says_available(wclient, wifi):
    expected = {key: value for key, value in STATE.items() if key != "ok"}
    assert await api(wclient, "GET", "/api/wifi") == {**expected, "available": True}
    assert wifi.asked == [("state", {})]


async def test_no_wifi_service_is_not_an_error(rig):
    async with client_for(web.build_app(rig.api, gone())) as client:
        assert await api(client, "GET", "/api/wifi") == {"available": False}


async def test_a_wifi_service_that_is_slow_is_not_absent(rig):
    slow = StubWifi(state=WifiTimeout("no answer in time on x"))
    async with client_for(web.build_app(rig.api, slow)) as client:
        assert await api(client, "GET", "/api/wifi") == {"available": True, "slow": True}


NET = f"/api/wifi/networks/{UUID}"
DONE = {  # op -> url, body, what is asked, the note
    "scan": ("/api/wifi/scan", {}, {}, None),
    "add": ("/api/wifi/networks", {"ssid": "Camp", "password": "hunter2secret", "join": True},
            {"ssid": "Camp", "password": "hunter2secret", "join": True},
            'Wi-Fi: network "Camp" added, to be joined now'),
    "change": (NET, {"password": "hunter2secret", "autoconnect": False, "uuid": "x", "op": "y"},
               {"uuid": UUID, "password": "hunter2secret", "autoconnect": False},
               'Wi-Fi: network "Home" password changed, set not to join by itself'),
    "remove": (f"{NET}/remove", {}, {"uuid": UUID}, 'Wi-Fi: network "Home" removed'),
    "join": (f"{NET}/join", {}, {"uuid": UUID}, 'Wi-Fi: network "Home" asked to be joined'),
    "keep": ("/api/wifi/keep", {"via_wifi": True}, {"via_wifi": False},
             'Wi-Fi: network "Home" kept'),
    "hotspot": ("/api/wifi/hotspot", {"name": "Van", "password": "hunter2secret"},
                {"name": "Van", "password": "hunter2secret"},
                'Wi-Fi: hotspot name set to "Van", password changed'),
    "set_option": ("/api/wifi/options", {"key": "check_every_s", "value": 60},
                   {"key": "check_every_s", "value": 60},
                   "Wi-Fi: option check_every_s set to 60"),
}


@pytest.mark.parametrize("op", DONE)
async def test_a_wifi_post_asks_and_leaves_a_note(wclient, wifi, op):
    url, body, fields, note = DONE[op]
    answer = await post(wclient, url, body)
    assert wifi.asked[-1] == (op, fields)
    assert answer == {k: v for k, v in wifi.answers.get(op, {"ok": True}).items() if k != "ok"}
    assert await notes(wclient) == ([note] if note else [])


@pytest.mark.parametrize("op, body, note", [
    ("change", {"autoconnect": True}, 'Wi-Fi: network "Home" set to join by itself'),
    ("hotspot", {"password": ""}, "Wi-Fi: hotspot password removed"),
    ("hotspot", {"password": "hunter2secret"}, "Wi-Fi: hotspot password changed"),
    ("set_option", {"key": "mode", "value": "hotspot"}, "Wi-Fi: option mode set to hotspot"),
])
async def test_what_a_wifi_note_says(wclient, op, body, note):
    await post(wclient, DONE[op][0], body)
    assert await notes(wclient) == [note]


async def test_a_network_that_is_not_known_has_no_name_in_the_note(wclient):
    await post(wclient, "/api/wifi/networks/nope/remove", {})
    assert await notes(wclient) == ["Wi-Fi: a network removed"]


@pytest.mark.parametrize("code, status", [
    ("invalid", 400), ("refused", 403), ("busy", 409), ("failed", 502), ("new", 502),
])
@pytest.mark.parametrize("op", DONE)
async def test_codes(wclient, wifi, op, code, status):
    wifi.answers[op] = {"ok": False, "code": code, "error": "why not"}
    url, body = DONE[op][:2]
    assert await post(wclient, url, body, status) == {"error": "why not"}
    assert await notes(wclient) == []


async def test_a_state_that_fails_has_its_code(wclient, wifi):
    wifi.answers["state"] = {"ok": False, "code": "failed", "error": "why not"}
    assert await api(wclient, "GET", "/api/wifi", 502) == {"error": "why not"}


@pytest.mark.parametrize("op", DONE)
async def test_post_without_service_is_503(rig, op):
    async with client_for(web.build_app(rig.api, gone())) as client:
        found = await post(client, *DONE[op][:2], 503)
        assert found == {"error": "the Wi-Fi service is not running or did not answer"}
        assert await notes(client) == []


@pytest.mark.parametrize("op", [op for op in DONE if op != "scan"])
async def test_a_change_that_times_out_may_have_been_made(wclient, wifi, op):
    wifi.answers[op] = WifiTimeout("no answer in time on x")
    found = await post(wclient, *DONE[op][:2], 504)
    assert found == {"error": "the Wi-Fi service did not answer in time; "
                              "the change may still have been made"}


async def test_a_scan_that_times_out_does_not_say_that_the_service_is_absent(wclient, wifi):
    wifi.answers["scan"] = WifiTimeout("no answer in time on x")
    found = await post(wclient, "/api/wifi/scan", {}, 504)
    assert found == {"error": "the Wi-Fi service did not answer in time"}


@pytest.mark.parametrize("state", [
    WifiTimeout("no answer in time on x"), WifiUnavailable("no answer on x"),
    {"ok": False, "code": "failed", "error": "why not"}])
@pytest.mark.parametrize("op, done", [
    ("change", "password changed, set not to join by itself"), ("remove", "removed"),
    ("join", "asked to be joined")])
async def test_a_change_is_made_also_when_its_network_cannot_be_named(
        wclient, wifi, state, op, done):
    wifi.answers["state"] = state
    url, body, fields, _ = DONE[op]
    await post(wclient, url, body)
    assert wifi.asked[-1] == (op, fields)
    assert await notes(wclient) == [f"Wi-Fi: a network {done}"]


async def asked_to_keep(rig, addresses, arrived_on, host):
    """The via_wifi that a Keep from ``host`` to the Pi's address ``arrived_on`` gives."""
    wifi = StubWifi(state={**STATE, "state": {**STATE["state"], "addresses": addresses}})
    transport = httpx.ASGITransport(app=web.build_app(rig.api, wifi), client=(host, 50000))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{arrived_on}") as client:
        await post(client, "/api/wifi/keep", {})
    [(_, _), (op, fields)] = wifi.asked
    assert op == "keep" and set(fields) == {"via_wifi"}
    return fields["via_wifi"]


@pytest.mark.parametrize("addresses, arrived_on, host, via_wifi", [
    (["192.168.50.7/24"], "192.168.50.7", "192.168.50.20", True),
    (["192.168.50.7/24"], "192.168.50.7", "10.0.0.5", False),
    (["192.168.50.7/24"], "192.168.50.7", "192.168.51.7", False),
    (["192.168.50.7/16"], "192.168.50.7", "192.168.51.7", True),
    (["10.20.4.9/22"], "10.20.4.9", "10.20.7.200", True),
    (["10.20.4.9/22"], "10.20.4.9", "10.20.8.1", False),
    (["192.168.50.7/28"], "192.168.50.7", "192.168.50.20", False),
    # the cable is in the same network, and the request came over it
    (["192.168.50.7/24"], "192.168.50.8", "192.168.50.20", False),
    (["10.42.0.1/24", "192.168.50.7/24"], "192.168.50.7", "192.168.50.20", True),
    (["10.42.0.1/24", "192.168.50.7/24"], "10.42.0.1", "192.168.50.20", False),
    (["nonsense", "", "192.168.50.7/24"], "192.168.50.7", "192.168.50.20", True),
    (["fd00::7/64"], "[fd00::7]", "fd00::20", False),
    (["fd00::7/64"], "192.168.50.7", "192.168.50.20", False),
    (["192.168.50.7/24"], "192.168.50.7", "::1", False),
    (["192.168.50.7/24"], "192.168.50.7", "testclient", False),
    (["192.168.50.7/24"], "pi.local", "192.168.50.20", False),
    (["nonsense", ""], "192.168.50.7", "192.168.50.20", False),
    ([], "192.168.50.7", "192.168.50.20", False),
])
async def test_keep_counts_only_over_the_wifi_of_the_pi(
        rig, addresses, arrived_on, host, via_wifi):
    assert await asked_to_keep(rig, addresses, arrived_on, host) is via_wifi


async def test_keep_understands_the_addresses_that_networkmanager_gives(rig):
    recorded = (ROOT / "tests" / "nmcli" / "device_show.txt").read_text("utf-8")

    async def run(*args):
        line = " ".join(args)
        out = {"CONNECTION device": "wlan0:wifi:connected:HomeNet\n", "radio": "enabled:enabled\n",
               "device show wlan0": recorded}
        return 0, next((text for end, text in out.items() if line.endswith(end)), ""), ""

    addresses = list((await Nmcli(run=run).link()).addresses)
    assert len(addresses) == 2
    assert await asked_to_keep(rig, addresses, "192.0.2.31", "192.0.2.90") is True
    assert await asked_to_keep(rig, addresses, "192.0.2.31", "198.51.100.90") is False


@pytest.mark.parametrize("scope", [
    {}, {"server": None, "client": None}, {"server": ("/run/x.sock", None)},
    {"server": ("192.168.50.7", 80)}, {"client": ("192.168.50.20", 1)}])
def test_keep_without_both_addresses_does_not_count(scope):
    request = Request({"type": "http", **scope})
    assert web._over_wifi(request, ["192.168.50.7/24"]) is False


async def test_a_change_leaves_a_note_without_the_password(wclient, caplog):
    caplog.set_level(logging.DEBUG)
    await post(wclient, "/api/wifi/networks",
               {"ssid": "Camp", "password": "hunter2secret", "join": False})
    events = await api(wclient, "GET", "/api/events?device=")
    assert any("Camp" in e["message"] for e in events)
    assert "hunter2secret" not in json.dumps(events) + caplog.text


async def test_a_note_that_cannot_be_written_does_not_hide_the_change(wclient, rig, monkeypatch):
    def fail(_event):
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.svc, "post", fail)
    assert await post(wclient, f"{NET}/remove", {}) == {}


@pytest.mark.parametrize("url, body", [
    *[(url, body) for url in ("/api/wifi/networks", NET, "/api/wifi/hotspot", "/api/wifi/options")
      for body in (b"", b"{", b"\xff", b"[1]", b"null", b'"hunter2secret"', b"[" * 60000)],
    ("/api/wifi/networks", b'{"ssid": "Camp", "password": "hunter2secret"}'),
    ("/api/wifi/networks", b'{"ssid": 1, "password": "", "join": false}'),
    ("/api/wifi/networks", b'{"ssid": "Camp", "password": ["hunter2secret"], "join": false}'),
    ("/api/wifi/networks", b'{"ssid": "Camp", "password": "hunter2secret", "join": 1}'),
    (NET, b'{"password": 12345678}'),
    (NET, b'{"autoconnect": "yes"}'),
    ("/api/wifi/hotspot", b'{"name": null}'),
    ("/api/wifi/hotspot", b'{"password": {}}'),
    ("/api/wifi/options", b'{"key": "mode"}'),
    ("/api/wifi/options", b'{"value": 1}'),
    ("/api/wifi/options", b'{"key": 1, "value": 1}'),
    ("/api/wifi/options", b'{"key": "mode", "value": []}'),
])
async def test_a_bad_wifi_body_is_400_and_is_not_passed_on(wclient, wifi, caplog, url, body):
    caplog.set_level(logging.DEBUG)
    found = await api(wclient, "POST", url, 400, content=body, headers=JSON)
    assert found["error"] and "hunter2secret" not in found["error"] + caplog.text
    assert wifi.asked == []


@pytest.mark.parametrize("op", DONE)
async def test_a_wifi_post_needs_json_as_its_type(wclient, wifi, op):
    await api(wclient, "POST", DONE[op][0], 415, content=b"{}",
              headers={"Content-Type": "text/plain"})
    assert wifi.asked == []


async def test_wifi_routes_need_the_token_when_one_is_set(rig, wifi):
    app = Guard(web.build_app(rig.api, wifi), SERVER_TOKEN, [])
    async with client_for(app) as client:
        for method, url in [("GET", "/api/wifi"),
                            *[("POST", url) for url, *_ in DONE.values()]]:
            assert (await client.request(method, url, json={})).status_code == 401
        assert wifi.asked == []
        auth = {"Authorization": f"Bearer {SERVER_TOKEN}"}
        assert (await client.get("/api/wifi", headers=auth)).status_code == 200


async def test_a_slow_wifi_service_does_not_delay_status(rig):
    wifi = SlowWifi()
    async with client_for(web.build_app(rig.api, wifi)) as client:
        waiting = asyncio.create_task(client.get("/api/wifi"))
        async with asyncio.timeout(5):
            await wifi.began.wait()
            await api(client, "GET", "/api/status")
        assert not waiting.done()
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def test_the_default_wifi_is_the_client_of_the_service(rig, monkeypatch):
    async def request(_self, op, **fields):
        return STATE

    monkeypatch.setattr(WifiClient, "request", request)
    async with client_for(web.build_app(rig.api)) as client:
        assert (await api(client, "GET", "/api/wifi"))["available"]


async def test_demo_has_a_wifi_part(rig, tmp_path):
    now = [1000.0]
    wifi = demo.DemoWifi(tmp_path, clock=lambda: now[0])
    stop = asyncio.Event()
    ticking = asyncio.create_task(wifi.run(stop))
    async with client_for(web.build_app(rig.api, wifi)) as client:
        async with asyncio.timeout(5):
            while (found := await api(client, "GET", "/api/wifi"))["state"]["phase"] != "joined":
                await asyncio.sleep(0.01)
        assert found["available"] and found["allow_changes"]
        assert found["hotspot"] == {"name": "camperpi", "secured": False}
        joined, away = found["networks"]
        assert joined["current"] and joined["in_range"] and not away["in_range"]
        assert found["state"]["addresses"][0].endswith("/24")
        seen = (await post(client, "/api/wifi/scan", {}))["seen"]
        assert len(seen) >= 3 and any(n["secured"] for n in seen)
        assert not all(n["secured"] for n in seen)

        # a neighbour is added with its password, joined and kept
        added = await post(client, "/api/wifi/networks", {
            "ssid": "Camp Office", "password": "campfire123", "join": True})
        for _ in range(2):  # the request is due after a few seconds
            now[0] += 5
            await wifi.tick()
        assert (await api(client, "GET", "/api/wifi"))["state"]["phase"] == "trial"
        await post(client, "/api/wifi/keep", {})
        found = await api(client, "GET", "/api/wifi")
        assert found["state"]["phase"] == "joined"
        assert found["state"]["uuid"] == added["uuid"]
        await post(client, "/api/wifi/options", {"key": "check_every_s", "value": 60})
        assert (await api(client, "GET", "/api/wifi"))["options"]["check_every_s"]["value"] == 60
    stop.set()
    await asyncio.wait_for(ticking, 5)


# --- the limits on Wi-Fi requests -----------------------------------------------------

WIFI_BUSY = {"error": "busy with other Wi-Fi requests; try again in a moment"}
LIMITED = ("add", "change", "remove", "hotspot", "set_option")


class HeldWifi(StubWifi):
    """Answers the ops in ``held`` only when ``release`` is set."""

    def __init__(self, *held, **answers):
        super().__init__(**answers)
        self.held, self.release, self.cancelled = held, asyncio.Event(), 0

    async def request(self, op, **fields):
        answer = await super().request(op, **fields)
        if op in self.held:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return answer


async def waiting_for(wifi, op, count):
    async with asyncio.timeout(5):
        while [asked for asked, _ in wifi.asked].count(op) < count:
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("held", ["scan", "join", "set_option"])
async def test_only_so_many_wifi_requests_wait_but_keep_is_never_refused(rig, held):
    wifi = HeldWifi(held)
    async with client_for(web.build_app(rig.api, wifi)) as client:
        asks = [asyncio.create_task(post(client, *DONE[held][:2]))
                for _ in range(web.MAX_WIFI_REQUESTS)]
        await waiting_for(wifi, held, len(asks))
        for op in DONE:
            if op != "keep":
                assert await post(client, *DONE[op][:2], 409) == WIFI_BUSY
        assert (await api(client, "GET", "/api/wifi"))["available"]
        await post(client, *DONE["keep"][:2])
        wifi.release.set()
        await asyncio.gather(*asks)
        await post(client, *DONE["scan"][:2])  # there is room again


async def test_a_wifi_request_that_fails_makes_room(wclient, wifi):
    wifi.answers["scan"] = WifiUnavailable("no answer on x")
    for _ in range(web.MAX_WIFI_REQUESTS + 1):
        await post(wclient, "/api/wifi/scan", {}, 503)


async def test_a_wifi_body_that_comes_slowly_takes_no_place(rig, wifi):
    async def slow():
        await asyncio.Event().wait()
        yield b"{}"

    async with client_for(web.build_app(rig.api, wifi)) as client:
        asks = [asyncio.create_task(client.post("/api/wifi/options", content=slow(), headers=JSON))
                for _ in range(web.MAX_WIFI_REQUESTS)]
        await asyncio.sleep(0.05)
        await post(client, "/api/wifi/scan", {})
        for ask in asks:
            ask.cancel()
        await asyncio.gather(*asks, return_exceptions=True)


async def test_a_wifi_scan_ends_when_its_client_goes_away(rig):
    wifi = HeldWifi("scan")
    app, gone = web.build_app(rig.api, wifi), asyncio.Event()
    scope = {"type": "http", "method": "POST", "path": "/api/wifi/scan", "query_string": b"",
             "headers": [(b"content-type", b"application/json")], "http_version": "1.1",
             "scheme": "http", "server": ("pi.local", 80), "client": ("192.0.2.9", 5),
             "root_path": ""}

    async def scan():
        messages = [{"type": "http.request", "body": b"{}", "more_body": False}]

        async def receive():
            if messages:
                return messages.pop()
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(_message):
            pass

        await app(scope, receive, send)

    scans = [asyncio.create_task(scan()) for _ in range(web.MAX_WIFI_REQUESTS)]
    await waiting_for(wifi, "scan", len(scans))
    gone.set()
    await asyncio.wait_for(asyncio.gather(*scans), 5)
    assert wifi.cancelled == len(scans)
    wifi.release.set()
    async with client_for(app) as client:
        await post(client, "/api/wifi/scan", {})


async def test_wifi_changes_have_a_budget_of_their_own(rig, wifi):
    now = [1000.0]
    app = web.build_app(rig.api, wifi, mono=lambda: now[0])
    async with client_for(app) as client:
        for i in range(web.MAX_CHANGES):
            await post(client, *DONE[LIMITED[i % len(LIMITED)]][:2])
            now[0] += 1
        asked, noted = len(wifi.asked), len(await notes(client))
        assert noted == web.MAX_CHANGES
        for op in LIMITED:
            assert await post(client, *DONE[op][:2], 400) == {
                "error": "at most 10 Wi-Fi changes can be made in 10 minutes; nothing was "
                         "changed, try again in 590 s"}
        assert not [op for op, _ in wifi.asked[asked:] if op != "state"]
        assert len(await notes(client)) == noted
        for op in ("scan", "join", "keep"):
            await post(client, *DONE[op][:2])
        # the changes of batteries and options have theirs
        proposal = await post(client, "/api/changes", CHANGE)
        await post(client, f"/api/changes/{proposal['change_id']}/apply", {})
        now[0] += 590
        await post(client, *DONE["set_option"][:2])
        await post(client, *DONE["set_option"][:2], 400)


@pytest.mark.parametrize("answer, status, counts", [
    ({"ok": False, "code": "invalid", "error": "x"}, 400, False),
    ({"ok": False, "code": "refused", "error": "x"}, 403, False),
    ({"ok": False, "code": "busy", "error": "x"}, 409, False),
    (WifiUnavailable("no answer on x"), 503, False),
    ({"ok": True, "unchanged": True}, 200, False),
    ({"ok": False, "code": "failed", "error": "x"}, 502, True),  # may be done in part
    (WifiTimeout("no answer in time on x"), 504, True),
])
async def test_what_counts_as_a_wifi_change(wclient, wifi, answer, status, counts):
    url, body = DONE["set_option"][:2]
    wifi.answers["set_option"] = answer
    for _ in range(web.MAX_CHANGES):
        await post(wclient, url, body, status)
    wifi.answers["set_option"] = {"ok": True}
    await post(wclient, url, body, 400 if counts else 200)


async def test_wifi_changes_in_progress_count(rig, monkeypatch):
    monkeypatch.setattr(web, "MAX_CHANGES", 1)
    wifi = HeldWifi("remove")
    async with client_for(web.build_app(rig.api, wifi)) as client:
        ask = asyncio.create_task(post(client, *DONE["remove"][:2]))
        await waiting_for(wifi, "remove", 1)
        await post(client, *DONE["set_option"][:2], 400)
        wifi.release.set()
        await ask


@pytest.mark.parametrize("op", ["set_option", "hotspot"])
async def test_a_wifi_change_that_changes_nothing_leaves_no_note(wclient, wifi, op):
    wifi.answers[op] = {"ok": True, "unchanged": True}
    await post(wclient, *DONE[op][:2])
    assert await notes(wclient) == []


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
    assert ours == {"bluepowmon.control_api", "bluepowmon.net.client"}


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
