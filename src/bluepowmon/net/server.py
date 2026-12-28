"""The Wi-Fi service: its socket, and the ticks of the fallback."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
import stat
import struct
import time
from contextlib import suppress
from pathlib import Path

from .client import SOCKET
from .config import Overrides, load_wifi_config
from .fallback import TICK_S, Fallback
from .handler import Handler
from .nm import NetworkManager, Nmcli, NmError

log = logging.getLogger(__name__)

MAX_LINE = 65536
STATE_DIR = Path("/var/lib/bluepowmon-net")
GROUP = "bluepowmon"
EXIT_NO_NETWORKMANAGER = 78  # sysexits EX_CONFIG: restarting would not help
_READ_S = 10.0  # for a request to arrive


async def run(config_path: str, state_dir: Path, socket_path: str = SOCKET,
              nm: NetworkManager | None = None, stop: asyncio.Event | None = None) -> int:
    if nm is None and shutil.which("nmcli") is None:
        log.error("NetworkManager is needed: there is no nmcli on this system")
        return EXIT_NO_NETWORKMANAGER
    if stop is None:
        stop = asyncio.Event()
        for number in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError, RuntimeError):
                asyncio.get_running_loop().add_signal_handler(number, stop.set)
    cfg, problem = load_wifi_config(config_path)
    if problem:
        log.warning("Wi-Fi config, running on the defaults with changes off: %s", problem)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    nm = nm or Nmcli(cfg.interface)
    overrides = Overrides(state_dir / "options.json")

    def config():
        return overrides.apply(cfg)

    fallback = Fallback(nm, config, time.monotonic, state_dir / "state.json")
    handler = Handler(nm, fallback, config, overrides, problem, time.monotonic)
    connections: set[asyncio.Task] = set()

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        connections.add(task)
        try:
            await _serve(handler, reader, writer)
        finally:
            connections.discard(task)

    await handler.start()  # first: it repairs what a crash left behind
    with suppress(NmError):
        if not await nm.hotspot_secured():
            log.warning("The hotspot is open: anyone nearby can join it and use the page. "
                        "Set a password with: "
                        "sudo /opt/bluepowmon/.venv/bin/bluepowmon net hotspot-password")
    listener = await _listen(socket_path, connected)
    try:
        _notify("READY=1")
        while not stop.is_set():
            await handler.tick()
            _notify("WATCHDOG=1")
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), TICK_S)
    finally:
        listener.close()  # not wait_closed(), which waits for idle clients too
        try:
            await handler.stop()
        finally:
            for task in connections:
                task.cancel()
            with suppress(OSError):
                os.unlink(socket_path)
    return 0


async def _listen(path: str, connected) -> asyncio.AbstractServer:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with suppress(FileNotFoundError):
        if stat.S_ISSOCK(os.stat(path).st_mode):
            os.unlink(path)  # left by a service that was killed
    listener = await asyncio.start_unix_server(connected, path, limit=MAX_LINE)
    _share(path)
    return listener


def _share(path: str) -> None:
    """Lets root and the group of the main service connect, and nobody else.

    Its directory too: systemd makes it for root alone, which shuts the group out.
    """
    import grp  # not on Windows

    os.chmod(path, 0o660)
    try:
        gid = grp.getgrnam(GROUP).gr_gid
        os.chown(path, -1, gid)
        os.chown(Path(path).parent, -1, gid)
    except KeyError:
        log.warning("there is no group %s: only root can use %s", GROUP, path)
    except PermissionError:
        log.warning("cannot give %s to the group %s", path, GROUP)


def _from_root(writer: asyncio.StreamWriter) -> bool:
    option = getattr(socket, "SO_PEERCRED", None)  # Linux
    if option is None:
        return False
    peer = writer.get_extra_info("socket")
    _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, option,
                                                    struct.calcsize("3i")))
    return uid == 0


async def _serve(handler: Handler, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter) -> None:
    """One request, one answer."""
    try:
        too_long = False
        try:
            async with asyncio.timeout(_READ_S):
                request = json.loads(await reader.readuntil(b"\n"))
        except asyncio.LimitOverrunError:
            too_long, answer = True, _rubbish("the request is too long")
        except Exception:  # cut off, too slow, or not JSON
            answer = _rubbish("not a line of JSON")
        else:
            answer = await handler.handle(request, _from_root(writer))
        writer.write(json.dumps(answer).encode() + b"\n")
        await writer.drain()
        if too_long:  # closing on unread data would reset the connection
            writer.write_eof()
            async with asyncio.timeout(_READ_S):
                while await reader.read(MAX_LINE):
                    pass
    except (OSError, TimeoutError):
        pass  # the client has gone
    finally:
        writer.close()


def _rubbish(error: str) -> dict:
    return {"ok": False, "code": "invalid", "error": error}


def _notify(message: str) -> None:
    """Tell systemd, if it started us and waits to be told."""
    address = os.environ.get("NOTIFY_SOCKET", "")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]  # abstract namespace
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.send(message.encode())
    except OSError as error:
        log.debug("sd_notify failed: %r", error)
