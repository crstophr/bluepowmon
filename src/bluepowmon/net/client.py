"""Asking the Wi-Fi service over its socket.

The main service uses this module, and nothing else of ``bluepowmon.net``, so it
imports the standard library only.
"""
from __future__ import annotations

import asyncio
import json

SOCKET = "/run/bluepowmon-net/control.sock"
SCAN_TIMEOUT_S = 30.0
_MAX_ANSWER = 1 << 22  # a list of many networks is longer than a request may be


class WifiUnavailable(Exception):
    """No Wi-Fi service answers. The message never holds what was sent."""


class WifiTimeout(WifiUnavailable):
    """The answer did not come in time; what was asked for may still be done."""


class WifiClient:
    def __init__(self, socket_path: str = SOCKET, timeout_s: float = 10.0) -> None:
        self._path = socket_path
        self._timeout_s = timeout_s

    async def request(self, op: str, **fields: object) -> dict:
        line = json.dumps({"op": op, **fields}).encode() + b"\n"
        connect = getattr(asyncio, "open_unix_connection", None)  # not on Windows
        try:
            async with asyncio.timeout(SCAN_TIMEOUT_S if op == "scan" else self._timeout_s):
                if connect is None:
                    raise OSError("this system has no Unix sockets")
                reader, writer = await connect(self._path, limit=_MAX_ANSWER)
                try:
                    writer.write(line)
                    await writer.drain()
                    answer = json.loads(await reader.readline())
                finally:
                    writer.close()
        except TimeoutError as error:  # before OSError, which it is one of
            raise WifiTimeout(f"no answer in time on {self._path}") from error
        except (OSError, ValueError) as error:
            raise WifiUnavailable(f"no answer on {self._path}: {type(error).__name__}") from error
        if not isinstance(answer, dict):
            raise WifiUnavailable(f"no answer on {self._path}: not an object")
        return answer
