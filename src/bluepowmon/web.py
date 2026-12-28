"""The web page: the control API as JSON under /api, and the files of web_static.

Host, Origin, token and request size are the listener's Guard's work, and nothing
here reaches a device or the database but through ControlApi. What is asked about
Wi-Fi is passed on to the Wi-Fi service.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import ipaddress
import json
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import suppress
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import PurePosixPath
from typing import Any, Protocol

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from bluepowmon.control_api import CHANGES_S, MAX_CHANGES, MAX_ROWS, ApiError, ControlApi
from bluepowmon.net.client import WifiClient, WifiTimeout, WifiUnavailable

log = logging.getLogger(__name__)

MIN_POINTS = 10  # for a chart; fewer is a mistake
MAX_WIFI_REQUESTS = 3  # in progress, all clients together; each holds a connection
# frame-ancestors, and X-Frame-Options for old browsers: another site could show the page
# invisibly and guide clicks onto its buttons
_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "frame-ancestors 'none'")
# Not from mimetypes, which on Windows believes the registry
_TYPES = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml", ".json": "application/json", ".png": "image/png",
    ".ico": "image/x-icon",
}


# of an answer of the Wi-Fi service that is not ok; 502 for any other code
_WIFI_STATUS = {"invalid": 400, "refused": 403, "busy": 409, "failed": 502}
_NO_WIFI_SERVICE = "the Wi-Fi service is not running or did not answer"
_WIFI_SLOW = "the Wi-Fi service did not answer in time"
_WIFI_LATE = f"{_WIFI_SLOW}; the change may still have been made"
_WIFI_UNDONE = (400, 403, 409, 503)  # a change that is answered so has not been begun


class Wifi(Protocol):
    """What the Wi-Fi routes need: ``net.client.WifiClient``, or the demonstration's."""

    async def request(self, op: str, **fields: object) -> dict: ...


def _is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


class _Answers:
    """ASGI middleware: the headers of every answer, and 500 for any fault. Large answers
    of the API are compressed; the files are not, as their ETag is that of the content."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._api = GZipMiddleware(app, minimum_size=2048, compresslevel=4)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        app, cache = ((self._api, "no-store") if _is_api(scope["path"])
                      else (self._app, "no-cache"))
        started = False

        async def with_headers(message: Any) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = cache
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Content-Security-Policy"] = _CSP
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        try:
            await app(scope, receive, with_headers)
        except ClientDisconnect:
            log.debug("web: the client of %s %r has gone", scope["method"], scope["path"])
        except Exception:
            log.exception("web: %s %r failed", scope["method"], scope["path"])
            if started:
                raise
            failed = JSONResponse({"error": "internal error; see the service log"}, 500)
            await failed(scope, receive, with_headers)


def _api_error(_request: Request, exc: ApiError) -> Response:
    return JSONResponse({"error": str(exc)}, 400)


def _http_error(request: Request, exc: HTTPException) -> Response:
    if _is_api(request.scope["path"]):
        return JSONResponse({"error": exc.detail}, exc.status_code, exc.headers)
    return PlainTextResponse(f"{exc.detail}\n", exc.status_code, exc.headers)


# --- what a request says ------------------------------------------------------

def _number(request: Request, name: str, default: float,
            kind: Callable[[str], float] = float) -> Any:
    """A number from the query; ControlApi checks its range."""
    text = request.query_params.get(name)
    if text is None:
        return default
    try:
        return kind(text)
    except ValueError:
        whole = "a whole number" if kind is int else "a number"
        raise HTTPException(400, f"{name}: must be {whole}") from None


def _flag(request: Request, name: str) -> bool:
    text = request.query_params.get(name, "0")
    if text not in ("0", "1"):
        raise HTTPException(400, f"{name}: must be 0 or 1")
    return text == "1"


async def _change(request: Request) -> tuple[str, str, Any]:
    """target, key and value of a proposal; null is a value, so it must be there."""
    try:
        body = json.loads(await request.body())
        target, key, value = body["target"], body["key"], body["value"]
    except (ValueError, TypeError, KeyError, RecursionError):
        target = key = value = None
    if not (isinstance(target, str) and isinstance(key, str)
            and isinstance(value, str | int | float | None)):
        raise HTTPException(400, 'the body must be {"target": text, "key": text, '
                                 '"value": text, number, true, false or null}')
    return target, key, value


async def _fields(request: Request, required: dict[str, tuple[type, ...]],
                  optional: dict[str, tuple[type, ...]] | None = None) -> dict[str, Any]:
    """The named fields of the JSON object in the body; anything else in it is left out.

    No error quotes the body, which can hold a password.
    """
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "the body must be a JSON object")
    found = {}
    for name, kinds in (required | (optional or {})).items():
        if name not in body:
            if name in required:
                raise HTTPException(400, f"{name}: missing")
        elif type(body[name]) not in kinds:  # exact: a bool is not a number
            raise HTTPException(400, f"{name}: wrong type")
        else:
            found[name] = body[name]
    return found


def _over_wifi(request: Request, addresses: list[str]) -> bool:
    """Whether the request came over Wi-Fi: to one of the Pi's IPv4 ``addresses`` there,
    each with its prefix length, and from the network of that address. The Pi can have a
    cable in the same network, so the network alone does not tell."""
    try:
        arrived_on = ipaddress.IPv4Address(request.scope["server"][0])
        caller = ipaddress.IPv4Address(request.scope["client"][0])
    except (KeyError, TypeError, ValueError):  # not there, or not an IPv4 address
        return False
    for text in addresses:
        try:
            wifi = ipaddress.IPv4Interface(text)
        except ValueError:
            continue
        if wifi.ip == arrived_on and caller in wifi.network:
            return True
    return False


async def _while_connected(request: Request, work: Coroutine[Any, Any, Any]) -> Any:
    """The result of ``work``, which is cancelled when the client goes away. Only for
    what reads: nothing else watches for that."""
    async def left() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    tasks = working, leaving = asyncio.create_task(work), asyncio.create_task(left())
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if not working.done():
            leaving.result()  # raises if it failed
            raise ClientDisconnect
        return working.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# --- Wi-Fi --------------------------------------------------------------------

async def _ask_wifi(wifi: Wifi, op: str, **fields: object) -> dict:
    """The answer of the Wi-Fi service without ``ok``; its refusal as an HTTPException.

    WifiUnavailable if it does not answer.
    """
    answer = await wifi.request(op, **fields)
    if answer.get("ok") is not True:
        raise HTTPException(_WIFI_STATUS.get(answer.get("code"), 502),
                            str(answer.get("error", "the Wi-Fi service gave no reason")))
    return {key: value for key, value in answer.items() if key != "ok"}


class _WifiLimits:
    """Keeps a client from taking all connections with requests that wait, and from
    wearing out the card with changes."""

    def __init__(self, mono: Callable[[], float]) -> None:
        self._mono = mono
        self._asked = 0  # requests in progress
        self._changing = 0  # changes in progress
        self._changed: deque[float] = deque()  # when the last changes were made

    def few(self, call: Callable[[Request], Awaitable[dict]]) -> Callable[[Request], Any]:
        """``call``, refused while MAX_WIFI_REQUESTS others are in progress."""
        async def limited(request: Request) -> dict:
            await request.body()  # first: one that comes slowly must not take a place
            if self._asked >= MAX_WIFI_REQUESTS:
                raise HTTPException(409, "busy with other Wi-Fi requests; try again in a moment")
            self._asked += 1
            try:
                return await call(request)
            finally:
                self._asked -= 1

        return limited

    async def change(self, ask: Callable[..., Awaitable[dict]], op: str, **fields: object) -> dict:
        """``ask``, refused after MAX_CHANGES changes. As with the changes of ControlApi,
        those in progress count, and those that were refused do not."""
        now = self._mono()
        while self._changed and now - self._changed[0] >= CHANGES_S:
            self._changed.popleft()
        if len(self._changed) + self._changing >= MAX_CHANGES:
            wait = CHANGES_S - (now - self._changed[0]) if self._changed else CHANGES_S
            raise ApiError(
                f"at most {MAX_CHANGES} Wi-Fi changes can be made in {CHANGES_S // 60} minutes; "
                f"nothing was changed, try again in {math.ceil(wait)} s")
        self._changing += 1
        counts = True
        try:
            answer = await ask(op, **fields)
            counts = not answer.get("unchanged")
            return answer
        except HTTPException as exc:
            counts = exc.status_code not in _WIFI_UNDONE
            raise
        finally:
            self._changing -= 1
            if counts:
                self._changed.append(self._mono())


def _wifi_routes(api: ControlApi, wifi: Wifi, route: Callable[..., Route],
                 mono: Callable[[], float]) -> list[Route]:
    limits = _WifiLimits(mono)

    async def ask(op: str, **fields: object) -> dict:
        """For a POST: no answer is a fault."""
        try:
            return await _ask_wifi(wifi, op, **fields)
        except WifiTimeout:
            late = op not in ("state", "scan")  # these two change nothing
            raise HTTPException(504, _WIFI_LATE if late else _WIFI_SLOW) from None
        except WifiUnavailable:
            raise HTTPException(503, _NO_WIFI_SERVICE) from None

    def note(text: str) -> None:
        api.note("wifi_changed", f"Wi-Fi: {text}")

    async def name_of(uuid: str) -> str:
        """For a note, and asked before the change, which can take the network away."""
        with suppress(HTTPException):  # no reason not to make the change
            for network in (await ask("state")).get("networks", []):
                if network.get("uuid") == uuid:
                    return f'network "{network.get("ssid")}"'
        return "a network"

    async def state(_request: Request) -> dict:
        try:
            return {**await _ask_wifi(wifi, "state"), "available": True}
        except WifiTimeout:  # it is there; the page keeps what it last showed
            return {"available": True, "slow": True}
        except WifiUnavailable:
            return {"available": False}

    async def scan(request: Request) -> dict:
        return await _while_connected(request, ask("scan"))

    async def add(request: Request) -> dict:
        fields = await _fields(request, {"ssid": (str,), "password": (str,), "join": (bool,)})
        answer = await limits.change(ask, "add", **fields)
        joining = ", to be joined now" if fields["join"] else ""
        note(f'network "{fields["ssid"]}" added{joining}')
        return answer

    async def change(request: Request) -> dict:
        fields = await _fields(request, {}, {"password": (str,), "autoconnect": (bool,)})
        uuid = request.path_params["uuid"]
        name = await name_of(uuid)
        answer = await limits.change(ask, "change", uuid=uuid, **fields)
        done = []
        if "password" in fields:
            done.append("password changed" if fields["password"] else "password removed")
        if "autoconnect" in fields:
            done.append(f"set {'' if fields['autoconnect'] else 'not '}to join by itself")
        note(f"{name} {', '.join(done)}")
        return answer

    async def remove(request: Request) -> dict:
        uuid = request.path_params["uuid"]
        name = await name_of(uuid)
        answer = await limits.change(ask, "remove", uuid=uuid)
        note(f"{name} removed")
        return answer

    async def join(request: Request) -> dict:
        uuid = request.path_params["uuid"]
        name = await name_of(uuid)
        answer = await ask("join", uuid=uuid)
        note(f"{name} asked to be joined")
        return answer

    async def keep(request: Request) -> dict:
        # whether the page was reached over Wi-Fi is for this side to say, not the browser
        found = (await ask("state")).get("state", {})
        answer = await ask("keep", via_wifi=_over_wifi(request, found.get("addresses", [])))
        note(f'network "{found["ssid"]}" kept' if found.get("ssid") else "a network kept")
        return answer

    async def hotspot(request: Request) -> dict:
        fields = await _fields(request, {}, {"name": (str,), "password": (str,)})
        answer = await limits.change(ask, "hotspot", **fields)
        if answer.get("unchanged"):
            return answer
        done = []
        if "name" in fields:
            done.append(f'name set to "{fields["name"]}"')
        if "password" in fields:
            done.append("password changed" if fields["password"] else "password removed")
        note(f"hotspot {', '.join(done)}")
        return answer

    async def set_option(request: Request) -> dict:
        fields = await _fields(request, {"key": (str,),
                                         "value": (str, int, float, bool, type(None))})
        answer = await limits.change(ask, "set_option", **fields)
        if not answer.get("unchanged"):
            note(f"option {fields['key']} set to {fields['value']}")
        return answer

    return [
        route("/api/wifi", state),
        route("/api/wifi/scan", limits.few(scan), "POST"),
        route("/api/wifi/networks", limits.few(add), "POST"),
        route("/api/wifi/networks/{uuid}", limits.few(change), "POST"),
        route("/api/wifi/networks/{uuid}/remove", limits.few(remove), "POST"),
        route("/api/wifi/networks/{uuid}/join", limits.few(join), "POST"),
        # without any limit: a refusal can cut the owner off
        route("/api/wifi/keep", keep, "POST"),
        route("/api/wifi/hotspot", limits.few(hotspot), "POST"),
        route("/api/wifi/options", limits.few(set_option), "POST"),
    ]


# --- the routes ---------------------------------------------------------------

def _routes(api: ControlApi, wifi: Wifi, mono: Callable[[], float]) -> list[Route]:
    def route(path: str, call: Callable[[Request], Any], method: str = "GET") -> Route:
        async def endpoint(request: Request) -> Response:
            # also keeps other sites' forms out: they cannot send this type
            content_type = request.headers.get("content-type", "").partition(";")[0]
            if method == "POST" and content_type.strip().lower() != "application/json":
                raise HTTPException(415, "Content-Type must be application/json")
            found = call(request)
            return JSONResponse(await found if inspect.isawaitable(found) else found)

        return Route(path, endpoint, methods=[method])

    def history(request: Request) -> Any:
        fields = [f for f in request.query_params.get("fields", "").split(",") if f]
        points = _number(request, "points", 300, int)
        if not MIN_POINTS <= points <= MAX_ROWS:
            raise HTTPException(400, f"points: must be from {MIN_POINTS} to {MAX_ROWS}")
        return _while_connected(request, api.history(
            request.path_params["name"], fields or None, _number(request, "hours", 24.0),
            _number(request, "end_hours_ago", 0.0), points))

    def events(request: Request) -> Any:
        # device= without a name asks for the events of the service itself
        return api.events(_number(request, "hours", 168.0), _number(request, "limit", 200, int),
                          request.query_params.get("device"))

    async def propose(request: Request) -> Any:
        return await api.propose(*await _change(request))

    return [
        route("/api/catalogue", lambda _: api.catalogue()),
        route("/api/status", lambda _: api.status()),
        route("/api/devices/{name}/refresh",
              lambda r: _while_connected(r, api.refresh(r.path_params["name"])), "POST"),
        route("/api/devices/{name}/history", history),
        route("/api/devices/{name}/settings",
              lambda r: api.device_settings(r.path_params["name"], _flag(r, "live"))),
        route("/api/options", lambda _: api.options()),
        route("/api/events", events),
        route("/api/changes", lambda r: api.changes(_number(r, "limit", 50, int))),
        route("/api/changes", propose, "POST"),
        # ControlApi shields the write, so a browser that goes away does not cancel it
        route("/api/changes/{id}/apply", lambda r: api.apply(r.path_params["id"]), "POST"),
        *_wifi_routes(api, wifi, route, mono),
    ]


# --- the files of the page ----------------------------------------------------

def _walk(folder: Traversable, path: str = "") -> Iterator[tuple[str, Traversable]]:
    for entry in folder.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            yield from _walk(entry, f"{path}/{entry.name}")
        else:
            yield f"{path}/{entry.name}", entry


class _Files:
    """ASGI app for everything that is no route: the files of web_static.

    They are read once, and a request is looked up by its whole path, so no path
    can reach anything else.
    """

    def __init__(self) -> None:
        self._files: dict[str, tuple[bytes, str, str]] = {}  # content, type, ETag
        for path, entry in _walk(resources.files("bluepowmon") / "web_static"):
            content = entry.read_bytes()
            self._files[path] = (
                content, _TYPES.get(PurePosixPath(path).suffix, "application/octet-stream"),
                f'"{hashlib.sha256(content).hexdigest()}"')
        if "/index.html" not in self._files:
            raise FileNotFoundError("web_static/index.html is missing from the installation")
        self._files["/"] = self._files["/index.html"]

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        request = Request(scope)
        found = None if _is_api(scope["path"]) else self._files.get(scope["path"])
        if found is None:
            raise HTTPException(404, "Not found")
        if request.method not in ("GET", "HEAD"):
            raise HTTPException(405, headers={"Allow": "GET, HEAD"})
        content, content_type, etag = found
        headers = {"ETag": etag}
        known = [tag.strip().removeprefix("W/")
                 for tag in request.headers.get("if-none-match", "").split(",")]
        if etag in known or known == ["*"]:
            response = Response(status_code=304, headers=headers)
        else:
            response = Response(content, headers=headers | {"Content-Type": content_type})
        await response(scope, receive, send)


def build_app(api: ControlApi, wifi: Wifi | None = None,
              mono: Callable[[], float] = time.monotonic) -> Starlette:
    """``wifi`` None: the Wi-Fi service on its usual socket."""
    app = Starlette(
        routes=_routes(api, wifi or WifiClient(), mono), middleware=[Middleware(_Answers)],
        exception_handlers={ApiError: _api_error, HTTPException: _http_error})
    app.router.redirect_slashes = False
    app.router.default = _Files()
    return app
