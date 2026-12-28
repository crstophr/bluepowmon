"""What can be asked of the Wi-Fi service: a request dict in, an answer dict out.

Ticks and changes, but for keep, never run at the same time. No answer and no log line
holds a password.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict

from .config import (
    FILE_ONLY,
    MODES,
    RANGES,
    SSID_MAX_BYTES,
    Overrides,
    WifiConfig,
    as_ssid,
    check_option,
    has_control,
)
from .fallback import Busy, Fallback
from .nm import NetworkManager, NmError, Profile, Seen

log = logging.getLogger(__name__)

WAIT_S = 5.0  # for a tick to end; the client gives up after 10 s
STATE_KEPT_S = 2.0  # what state asks of NetworkManager; each round is many processes
_PASSWORD_LENGTH = range(8, 64)
_READS = ("state", "scan")
_SWITCHED_OFF = "changes are switched off: wifi.allow_changes in the config file"
_BUSY = "the Wi-Fi service is busy; try again in a moment"


class _Refused(Exception):
    def __init__(self, code: str, error: str) -> None:
        super().__init__(error)
        self.code = code


def _invalid(error: str) -> _Refused:
    return _Refused("invalid", error)


def _field(request: dict, name: str, kind: type) -> object:
    value = request.get(name)
    if type(value) is not kind:
        raise _invalid(f"{name}: missing or not a {kind.__name__}")
    return value


def _password(request: dict) -> str:
    password = _field(request, "password", str)
    try:
        password.encode()  # here, because the error for it later would quote it
    except UnicodeError:
        raise _invalid("password: not UTF-8") from None
    if password and len(password) not in _PASSWORD_LENGTH:
        raise _invalid("password: must be 8 to 63 characters, or empty for an open network")
    return password


def _ssid(request: dict) -> str:
    ssid = _field(request, "ssid", str)
    try:
        length = len(ssid.encode())
    except UnicodeError:
        length = 0
    if not 1 <= length <= SSID_MAX_BYTES:
        raise _invalid(f"ssid: must be 1 to {SSID_MAX_BYTES} bytes of UTF-8")
    if has_control(ssid):
        raise _invalid("ssid: must not have control characters")
    return ssid


class Handler:
    """Answers requests, and runs the ticks of ``fallback`` between them."""

    def __init__(self, nm: NetworkManager, fallback: Fallback, config: Callable[[], WifiConfig],
                 overrides: Overrides, problem: str, clock: Callable[[], float]) -> None:
        self._nm = nm
        self._fallback = fallback
        self._config = config
        self._overrides = overrides
        self._problem = problem  # of the config file
        self._clock = clock  # monotonic
        self._lock = asyncio.Lock()
        self._signals: dict[str, int] = {}  # of the last scan, by ssid
        self._known: dict = {}  # what NetworkManager last said, for state
        self._known_at = 0.0
        self._outdated = True  # ask again, however new it is
        self._reading = asyncio.Lock()
        self._record_scans()

    def _record_scans(self) -> None:
        """Fallback keeps no signal strengths, so they are noted as its scans go by."""
        scan = self._nm.scan

        async def recorded() -> list[Seen]:
            seen = await scan()
            self._signals = {network.ssid: network.signal for network in seen}
            return seen

        self._nm.scan = recorded

    # for the run loop

    async def start(self) -> None:
        async with self._lock:
            await self._fallback.start()

    async def tick(self) -> None:
        async with self._lock:
            await self._fallback.tick()

    async def stop(self) -> None:
        """Waits for the tick or change under way."""
        async with self._lock:
            await self._fallback.stop()

    # for the socket

    async def handle(self, request: object, local_root: bool) -> dict:
        try:
            return {"ok": True, **await self._answer(request, local_root)}
        except _Refused as error:
            code, text = error.code, str(error)
        except Busy as error:
            code, text = "busy", str(error)
        except (NmError, OSError) as error:  # neither ever quotes a password
            code, text = "failed", str(error)
        except Exception as error:  # the text of this one might
            code, text = "failed", f"internal error ({type(error).__name__})"
            log.error("request failed: %s", text)
        return {"ok": False, "code": code, "error": text}

    async def _answer(self, request: object, local_root: bool) -> dict:
        if not isinstance(request, dict):
            raise _invalid("a request is an object")
        op = _field(request, "op", str)
        if op == "state":
            return await self._state()  # not held up by a tick
        action = {
            "scan": self._scan, "add": self._add, "change": self._change,
            "remove": self._remove, "join": self._join, "keep": self._keep,
            "hotspot": self._hotspot, "set_option": self._set_option,
        }.get(op)
        if action is None:
            raise _invalid("unknown op")
        if op not in _READS and not (local_root or self._config().allow_changes):
            raise _Refused("refused", _SWITCHED_OFF)
        try:
            if op == "keep":  # may come during a tick, and others could hold it up with scans
                self._not_joining()
                return await action(request)
            return await self._alone(lambda: action(request))
        finally:
            if op not in _READS:
                self._outdated = True

    def _not_joining(self) -> None:
        if self._fallback.state()["phase"] == "joining":
            raise Busy(_BUSY)

    async def _alone(self, action: Callable[[], Awaitable[dict]]) -> dict:
        """Runs action with no tick beside it; Busy rather than wait for a join."""
        self._not_joining()
        try:
            async with asyncio.timeout(WAIT_S):
                await self._lock.acquire()
        except TimeoutError:
            raise Busy(_BUSY) from None
        try:
            return await action()
        finally:
            self._lock.release()

    # the reads

    async def _refresh(self) -> None:
        """Brings what state needs of NetworkManager up to date, for all who ask at once."""
        async with self._reading:
            if not self._outdated and self._clock() - self._known_at < STATE_KEPT_S:
                return
            self._outdated = False  # a change from here on makes it true again
            for key, read in (("profiles", self._nm.profiles),
                              ("secured", self._nm.hotspot_secured),
                              ("country", self._nm.country), ("hostname", self._nm.hostname)):
                if key in self._known and self._lock.locked():
                    self._outdated = True  # not during a tick
                    continue
                with suppress(NmError):  # the last answer will do
                    self._known[key] = await read()
            self._known_at = self._clock()

    async def _state(self) -> dict:
        await self._refresh()
        state = self._fallback.state()
        cfg = self._config()
        hostname = self._known.get("hostname", "")
        return {
            "state": state,
            "networks": [self._network(p, state) for p in self._known.get("profiles", [])],
            "hotspot": {"name": cfg.hotspot_name or as_ssid(hostname),
                        "secured": self._known.get("secured", False)},
            "options": _options(cfg),
            "allow_changes": cfg.allow_changes,
            "country": self._known.get("country", ""),
            "hostname": hostname,
            "problem": self._problem,
        }

    def _network(self, profile: Profile, state: dict) -> dict:
        current = profile.uuid == self._fallback.connected_to()
        in_range = current or profile.ssid in state["in_range"]
        signal = state["signal"] if current else None
        if signal is None and in_range:
            signal = self._signals.get(profile.ssid)
        return {**asdict(profile), "kept": self._fallback.kept(profile.uuid),
                "in_range": in_range, "signal": signal, "current": current}

    async def _scan(self, _request: dict) -> dict:
        seen = await self._nm.scan()
        saved = {profile.ssid for profile in await self._nm.profiles()}
        return {"seen": [{**asdict(network), "saved": network.ssid in saved} for network in seen]}

    # the changes

    async def _profile(self, request: dict) -> Profile:
        uuid = _field(request, "uuid", str)
        found = next((p for p in await self._nm.profiles() if p.uuid == uuid), None)
        if found is None:
            raise _invalid("uuid: no saved network has it")
        return found

    async def _add(self, request: dict) -> dict:
        ssid, password = _ssid(request), _password(request)
        join = _field(request, "join", bool)
        log.info("request add %r", ssid)
        if join:
            self._fallback.check_free()  # before anything is written
        # one that is in range would be joined at once, without a trial
        in_range = ssid in self._signals
        uuid = await self._nm.add(ssid, password, not join and not in_range)
        if join:
            self._fallback.request_join(uuid, trial=True)
        elif in_range:
            return {"uuid": uuid, "joining": False, "in_range": True}
        return {"uuid": uuid, "joining": join}

    async def _change(self, request: dict) -> dict:
        password = _password(request) if "password" in request else None
        autoconnect = _field(request, "autoconnect", bool) if "autoconnect" in request else None
        if password is None and autoconnect is None:
            raise _invalid("nothing to change: give password or autoconnect")
        profile = await self._profile(request)
        log.info("request change %r", profile.ssid)
        if password is not None:
            await self._nm.set_password(profile.uuid, password)
            self._fallback.forget(profile.uuid)
        if autoconnect is not None:
            await self._nm.set_autoconnect(profile.uuid, autoconnect)
        return {}

    async def _remove(self, request: dict) -> dict:
        profile = await self._profile(request)
        log.info("request remove %r", profile.ssid)
        if self._fallback.in_use(profile.uuid):
            raise _Refused("refused", "this network is being joined or is on trial")
        await self._nm.remove(profile.uuid)
        self._fallback.forget(profile.uuid)
        return {}

    async def _join(self, request: dict) -> dict:
        profile = await self._profile(request)
        log.info("request join %r", profile.ssid)
        # a network that joins by itself is never tried: not confirming would end that
        trial = not self._fallback.kept(profile.uuid) and not profile.autoconnect
        self._fallback.request_join(profile.uuid, trial=trial)
        return {}

    async def _keep(self, request: dict) -> dict:
        via_wifi = _field(request, "via_wifi", bool)
        log.info("request keep")
        if not via_wifi:
            raise _Refused("refused", "open the page over Wi-Fi to keep this network")
        if not self._fallback.keep():
            raise _Refused("refused", "no network is waiting to be kept")
        return {}

    async def _hotspot(self, request: dict) -> dict:
        password = _password(request) if "password" in request else None
        name = _field(request, "name", str) if "name" in request else None
        if password is None and name is None:
            raise _invalid("nothing to change: give name or password")
        if name is not None:
            try:
                check_option("hotspot_name", name)
            except ValueError as error:
                raise _invalid(str(error)) from None
        log.info("request hotspot %r", name if name is not None else "")
        if password is None and self._overrides.holds("hotspot_name", name):
            return {"unchanged": True}
        # first, so that Busy leaves all as it was; no tick runs it before this ends
        if self._fallback.state()["phase"] == "hotspot":
            self._fallback.request_hotspot_restart()
        if name is not None:
            self._overrides.set("hotspot_name", name)
        if password is not None:
            await self._nm.set_hotspot_password(password)
        return {}

    async def _set_option(self, request: dict) -> dict:
        key = _field(request, "key", str)
        if "value" not in request:
            raise _invalid("value: missing")
        try:
            if self._overrides.holds(key, request["value"]):
                return {"unchanged": True}
            self._overrides.set(key, request["value"])
        except ValueError as error:
            raise _invalid(str(error)) from None
        log.info("request set_option %s", key)
        return {}


def _options(cfg: WifiConfig) -> dict:
    options = {}
    for key, value in asdict(cfg).items():
        option = {"value": value, "file_only": key in FILE_ONLY}
        if key in RANGES:
            option["lo"], option["hi"] = RANGES[key]
        elif key == "mode":
            option["choices"] = list(MODES)
        options[key] = option
    return options
