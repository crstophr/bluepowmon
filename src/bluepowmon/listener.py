"""The HTTP listener inside the service: who may connect, and which app answers.

MCP and the web page share one port. ``uvicorn`` is imported inside the functions
that need it: it loads slowly on a Pi, the other commands do not need it, and a
broken install must only cost the network interface, not the monitoring.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import itertools
import logging
import re
import socket
import threading
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any, TypeVar
from urllib.parse import unquote, urlsplit

from bluepowmon.config import ServerConfig

log = logging.getLogger(__name__)

T = TypeVar("T")

MAX_CONNECTIONS = 20
MAX_BODY = 64 * 1024  # bytes in a request; the apps need a few hundred
REQUEST_S = 10  # for a client to send a complete request
SHUTDOWN_S = 5  # for requests still running at the stop; then they are cancelled

# --- who may connect ----------------------------------------------------------

# endings that no public DNS name can have, except .ts.net, which Tailscale controls
_LOCAL_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal", ".ts.net")
_NAME = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_HOST = re.compile(r"(\[[^\[\]]*\]|[^:\[\]]*)(:[0-9]*)?")


def _bare_host(host: str) -> str:
    """Lower case, without port, brackets and final dot; "" if malformed."""
    match = _HOST.fullmatch(host.strip().lower())
    return match[1].strip("[]").removesuffix(".") if match else ""


def host_allowed(host: str, extra: Collection[str]) -> bool:
    """Whether a Host value is one a web page from the internet cannot have.

    Such a page can point its own domain name at this machine (DNS rebinding),
    but it cannot make the browser send an address or a local name instead.
    """
    name = _bare_host(host)
    if not name:
        return False
    if name in {_bare_host(entry) for entry in extra}:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        pass
    else:
        return True
    return bool(_NAME.fullmatch(name)) and ("." not in name or name.endswith(_LOCAL_SUFFIXES))


def _origin_allowed(origin: str, extra: Collection[str]) -> bool:
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    # "null", sent by sandboxed pages, has no host and so is refused
    return parts.scheme in ("http", "https") and host_allowed(parts.netloc, extra)


_PROTECTED = ("api", "mcp")  # first part of the paths that need the token


def _needs_token(path: str) -> bool:
    """Whether ``path``, or anything a router could take it for, is a protected one.

    The page's own files load without the token, because a browser cannot send one
    with its first request. Odd spellings count as what they resemble: doubled
    slashes, dots, capitals, backslashes and repeated percent-encoding.
    """
    if path.split("/")[1:2] in ([name] for name in _PROTECTED):
        return True
    for _ in range(3):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    else:
        return True  # no honest client encodes that often
    parts: list[str] = []
    for part in path.replace("\\", "/").casefold().split("/"):
        if part == "..":
            del parts[-1:]
        elif part not in ("", "."):
            parts.append(part)
    return parts[:1] in ([name] for name in _PROTECTED)


_TOO_LONG = 413, f"Request too long, at most {MAX_BODY} bytes\n"


async def _refuse(send: Any, status: int, text: str) -> None:
    headers = [(b"content-type", b"text/plain; charset=utf-8"),
               (b"content-length", str(len(text)).encode())]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": text.encode()})


class Guard:
    """ASGI wrapper that answers unwanted requests itself: 403 host, 401 token, 413 size.

    Host, Origin and size are checked for every path, the token for /mcp and /api.
    """

    def __init__(self, app: Any, token: str, allowed_hosts: Collection[str]) -> None:
        self._app = app
        self._token = token.encode()
        self._allowed_hosts = allowed_hosts

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            return  # uvicorn is set up without websockets
        refusal = self._refusal(scope)
        if refusal is not None:
            await _refuse(send, *refusal)
            return
        # Read here in full, so that a body without a declared length is limited too,
        # and nothing parses one that is too long.
        body, more = bytearray(), True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client has gone
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_BODY:
                await _refuse(send, *_TOO_LONG)
                return
        unread = [{"type": "http.request", "body": bytes(body), "more_body": False}]

        async def replay() -> Any:
            return unread.pop() if unread else await receive()

        await self._app(scope, replay, send)

    def _refusal(self, scope: Any) -> tuple[int, str] | None:
        def values(name: bytes) -> list[bytes]:
            return [value for key, value in scope["headers"] if key.lower() == name]

        hosts, origins = values(b"host"), values(b"origin")
        if len(hosts) != 1 or not host_allowed(hosts[0].decode("latin-1"), self._allowed_hosts):
            return 403, "Host not allowed; the owner can add it to server.allowed_hosts\n"
        if len(origins) > 1 or not all(
                _origin_allowed(o.decode("latin-1"), self._allowed_hosts) for o in origins):
            return 403, "Origin not allowed; the owner can add it to server.allowed_hosts\n"
        if self._token and _needs_token(scope["path"]):
            sent = values(b"authorization")
            scheme, _, token = sent[0].partition(b" ") if len(sent) == 1 else (b"", b"", b"")
            if scheme.lower() != b"bearer" or not hmac.compare_digest(token, self._token):
                return 401, "A valid bearer token is required\n"
        if any(size.isdigit() and int(size) > MAX_BODY for size in values(b"content-length")):
            return _TOO_LONG
        return None


# --- which app answers --------------------------------------------------------


class _Lifespan:
    """The lifespan of one app, in a task of its own.

    An app that raises before it has answered does not support lifespans, as ASGI
    has it, and is served all the same.
    """

    def __init__(self, app: Any, scope: Any) -> None:
        self.failure = ""  # what the app reported
        self._inbox: asyncio.Queue[Any] = asyncio.Queue()
        self._answered = asyncio.Event()
        self._task = asyncio.create_task(self._run(app, scope))

    async def tell(self, event: str) -> None:
        """Announce "startup" or "shutdown" and wait until the app has dealt with it."""
        if self._task.done():
            return
        self._answered.clear()
        self._inbox.put_nowait({"type": f"lifespan.{event}"})
        await self._answered.wait()

    async def end(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self, app: Any, scope: Any) -> None:
        try:
            await app(scope, self._inbox.get, self._send)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self.failure:
                log.warning("Network interface: an app is served without its lifespan: %r", exc)
        except BaseException as exc:  # must not reach the loop, which would end the process
            self.failure = self.failure or f"crashed: {exc!r}"
        finally:
            self._answered.set()

    async def _send(self, message: Any) -> None:
        kind = message["type"]
        if kind in ("lifespan.startup.failed", "lifespan.shutdown.failed"):
            self.failure = message.get("message") or "no reason given"
        elif kind not in ("lifespan.startup.complete", "lifespan.shutdown.complete"):
            raise RuntimeError(f"{kind} does not belong to a lifespan")
        self._answered.set()


class Apps:
    """ASGI app that hands each request to the app with the longest matching path prefix.

    The apps see the whole path. This is not Starlette's Mount, which cuts the prefix
    off (the MCP app expects it) and does not run the lifespans of what it holds.
    """

    def __init__(self, apps: Mapping[str, Any]) -> None:
        self._apps = sorted(((prefix.rstrip("/"), app) for prefix, app in apps.items()),
                            key=lambda item: len(item[0]), reverse=True)
        self._failed: set[str] = set()  # prefixes of apps that could not start

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        path = scope["path"]
        for prefix, app in self._apps:
            if (path == prefix and prefix) or path.startswith(prefix + "/"):
                if prefix in self._failed:
                    await _refuse(send, 503, "Not available; see the service log\n")
                else:
                    await app(scope, receive, send)
                return
        await _refuse(send, 404, "Not found\n")

    async def _lifespan(self, scope: Any, receive: Any, send: Any) -> None:
        """Start and stop every app. One that cannot start does not take the others along."""
        await receive()
        spans = {prefix: _Lifespan(app, dict(scope)) for prefix, app in self._apps}
        try:
            await asyncio.gather(*(span.tell("startup") for span in spans.values()))
            self._failed = {prefix for prefix, span in spans.items() if span.failure}
            for prefix in self._failed:
                log.error("Network interface: %s is off, it could not start: %s",
                          prefix or "/", spans[prefix].failure)
            if len(self._failed) == len(spans):
                await send({"type": "lifespan.startup.failed", "message": "no app could start"})
                return
            await send({"type": "lifespan.startup.complete"})
            await receive()
            running = {p: span for p, span in spans.items() if p not in self._failed}
            await asyncio.gather(*(span.tell("shutdown") for span in running.values()))
            for prefix, span in running.items():
                if span.failure:
                    log.error("Network interface: %s did not stop well: %s",
                              prefix or "/", span.failure)
            await send({"type": "lifespan.shutdown.complete"})
        finally:
            await asyncio.gather(*(span.end() for span in spans.values()))


# --- the server ---------------------------------------------------------------


async def serve(
    server: ServerConfig, apps: Mapping[str, Any], stop: asyncio.Event,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, retry_s: float = 60.0,
) -> None:
    """Serve ``apps``, path prefix -> ASGI app, until ``stop`` is set.

    After a failure the apps are started again, so each must allow a second lifespan.
    Raises only what is meant for the caller: cancellation and KeyboardInterrupt.
    """
    try:
        await unless_stopped(_import_libraries, stop)  # can take a Pi many seconds
        while not stop.is_set():
            try:
                await _serve_once(server, apps, stop)
            except (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit, ImportError):
                raise
            except OSError as exc:
                log.error("Network interface: cannot listen on %s port %d, trying again in "
                          "%.0f s: %s", server.host, server.port, retry_s, exc)
            except BaseException:  # uvicorn may exit, and a crash in Rust code is no Exception
                log.exception("Network interface: the server failed, trying again in %.0f s",
                              retry_s)
            if not stop.is_set():
                await _wait(sleep(retry_s), stop)
    except Exception as exc:
        log.error("The network interface is off: its libraries cannot be loaded: %r", exc)


def _import_libraries() -> None:
    import uvicorn.lifespan.on  # noqa: F401
    import uvicorn.protocols.http.h11_impl  # noqa: F401


async def _wait(awaitable: Awaitable[Any], stop: asyncio.Event) -> None:
    """Await ``awaitable``, but cancel it and return early if stop is set."""
    tasks = [asyncio.ensure_future(awaitable), asyncio.ensure_future(stop.wait())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def unless_stopped(call: Callable[[], T], stop: asyncio.Event) -> T | None:
    """The result of a slow ``call``, or None as soon as stop is set.

    It runs in a daemon thread, because the process waits for the workers of
    asyncio.to_thread before it ends. What the call raises arrives as an
    Exception, so it cannot pass for a cancellation or interrupt of this task.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[T] = loop.create_future()

    def finish(result: Any, error: BaseException | None) -> None:
        if done.done():
            return  # stopped meanwhile; a socket closes when its last reference goes
        if error is None:
            done.set_result(result)
        elif isinstance(error, Exception):
            done.set_exception(error)
        else:
            done.set_exception(RuntimeError(f"crashed: {error!r}"))

    def run() -> None:
        result, error = None, None
        try:
            result = call()
        except BaseException as exc:
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop has ended
            loop.call_soon_threadsafe(finish, result, error)

    threading.Thread(target=run, name="network-start", daemon=True).start()
    await _wait(done, stop)
    return None if done.cancelled() else done.result()


def _listen(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    return socket.create_server((host, port), family=family)


def _connection_class() -> type[asyncio.Protocol]:
    """uvicorn's HTTP connection with a time limit for sending a request.

    uvicorn itself waits for ever for a first request, or for the rest of one, so
    silent clients could use up the file descriptors that monitoring needs.
    """
    from uvicorn.protocols.http.h11_impl import H11Protocol

    turns = itertools.count()

    class Connection(H11Protocol):
        _limit: asyncio.TimerHandle | None = None  # set while a request is awaited
        _turn = 0  # order in which connections began to wait; the clock is too coarse for it

        def connection_made(self, transport: Any) -> None:
            super().connection_made(transport)
            self._await_request()
            # When full, whoever has waited longest goes; running requests stay.
            # This one is waiting too, so there is always one.
            open_now = [c for c in self.connections if not c.transport.is_closing()]
            if len(open_now) > MAX_CONNECTIONS:
                waiting = [c for c in open_now if c._limit is not None]
                min(waiting, key=lambda c: c._turn)._drop()

        def connection_lost(self, exc: Exception | None) -> None:
            self._request_is_complete()
            super().connection_lost(exc)

        def handle_events(self) -> None:
            super().handle_events()
            cycle = self.cycle
            if cycle is not None and not cycle.more_body and not cycle.response_complete:
                self._request_is_complete()

        def on_response_complete(self) -> None:
            self._await_request()  # first, as the next request may be here already
            super().on_response_complete()

        def _await_request(self) -> None:
            self._request_is_complete()
            self._turn = next(turns)
            self._limit = self.loop.call_later(REQUEST_S, self._drop)

        def _request_is_complete(self) -> None:
            if self._limit is not None:
                self._limit.cancel()
                self._limit = None

        def _drop(self) -> None:
            self._request_is_complete()
            self.transport.abort()

    return Connection


async def _serve_once(cfg: ServerConfig, apps: Mapping[str, Any], stop: asyncio.Event) -> None:
    import uvicorn

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):  # type: ignore[no-untyped-def]
            yield  # SIGTERM and SIGINT belong to the service

    allowed = [host for host in cfg.allowed_hosts.split(",") if host.strip()]
    # The connection class limits connections, not limit_concurrency, which would
    # answer everyone with 503 as soon as that many are open. The backlog is also
    # how many asyncio accepts at once.
    server = Server(uvicorn.Config(
        Guard(Apps(apps), cfg.token, allowed), http=_connection_class(), lifespan="on", ws="none",
        log_config=None, access_log=False, timeout_graceful_shutdown=SHUTDOWN_S,
        backlog=MAX_CONNECTIONS))

    async def stop_server() -> None:
        await stop.wait()
        server.should_exit = True

    # Bound here, because uvicorn ends the process when the port is taken. In a
    # thread, because looking up a host name can block.
    sock = await unless_stopped(lambda: _listen(cfg.host, cfg.port), stop)
    if sock is None:
        return
    stopper = asyncio.create_task(stop_server())
    try:
        log.info("Network interface: listening on %s port %d", cfg.host, cfg.port)
        await server.serve(sockets=[sock])
    finally:
        stopper.cancel()
        # uvicorn leaves these open when it is cancelled or fails
        for listener in getattr(server, "servers", ()):
            listener.close()
        sock.close()
