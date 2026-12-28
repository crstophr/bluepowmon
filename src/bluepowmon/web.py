"""The web page: the control API as JSON under /api, and the files of web_static.

Host, Origin, token and request size are the listener's Guard's work, and nothing
here reaches a device or the database but through ControlApi.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from collections.abc import Callable, Coroutine, Iterator
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import PurePosixPath
from typing import Any

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from bluepowmon.control_api import MAX_ROWS, ApiError, ControlApi

log = logging.getLogger(__name__)

MIN_POINTS = 10  # for a chart; fewer is a mistake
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


# --- the routes ---------------------------------------------------------------

def _routes(api: ControlApi) -> list[Route]:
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


def build_app(api: ControlApi) -> Starlette:
    app = Starlette(
        routes=_routes(api), middleware=[Middleware(_Answers)],
        exception_handlers={ApiError: _api_error, HTTPException: _http_error})
    app.router.redirect_slashes = False
    app.router.default = _Files()
    return app
