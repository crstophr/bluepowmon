"""An in-memory NetworkManager, for tests and for ``bluepowmon demo``."""
from __future__ import annotations

import uuid as uuids
from dataclasses import replace

from .nm import HOTSPOT_ID, Link, NmError, Profile, Seen

_ADDRESS = "192.168.1.50/24"
_HOTSPOT_ADDRESS = "10.42.0.1/24"


def _hidden(password: str) -> str:
    return "***" if password else ""


class FakeNm:
    """Behaves like ``nm.NetworkManager``; a network has a password if ``passwords`` names it."""

    def __init__(self) -> None:
        self.visible: dict[str, int] = {}  # ssid -> signal
        self.passwords: dict[str, str] = {}  # ssid -> the right password
        self.clients = 0  # devices on the hotspot, when it is up
        self.calls: list[tuple] = []
        self.fail: set[str] = set()  # method names that raise NmError
        self.held = False
        self.scans_while_hotspot = True
        self.blocked = False
        self.missing = False
        self.country_code = "US"
        self.host = "camperpi"
        self.hotspot_name = ""
        self.hotspot_password = ""
        self.active = ""  # uuid of the joined network, HOTSPOT_ID, or ""
        self.connecting = ""  # uuid of a network NetworkManager is busy joining by itself
        self.saved: dict[str, Profile] = {}
        self.stored: dict[str, str] = {}  # uuid -> the password of the profile

    def save(self, ssid: str, password: str = "", autoconnect: bool = True,
             system: bool = False) -> str:
        """A profile that is there already; not recorded in ``calls``."""
        uuid = str(uuids.uuid4())
        self.saved[uuid] = Profile(uuid, ssid, autoconnect, bool(password), system)
        self.stored[uuid] = password
        return uuid

    def _record(self, method: str, *args: object) -> None:
        self.calls.append((method, *args))
        if method in self.fail:
            raise NmError(f"{method} failed")

    def _profile(self, uuid: str) -> Profile:
        if uuid not in self.saved:
            raise NmError("no such profile")
        return self.saved[uuid]

    def _usable(self) -> None:
        if self.missing or self.blocked:
            raise NmError("Wi-Fi is not usable")

    async def link(self) -> Link:
        self._record("link")
        if self.missing or self.blocked:
            return Link("missing" if self.missing else "blocked", "", "", (), None)
        if self.active == HOTSPOT_ID:
            return Link("hotspot", HOTSPOT_ID, self.hotspot_name, (_HOTSPOT_ADDRESS,), None)
        if self.connecting:
            return Link("connecting", self.connecting, self._profile(self.connecting).ssid, (),
                        None)
        profile = self.saved.get(self.active)
        if profile is None or profile.ssid not in self.visible:
            self.active = ""  # the connection is lost
            return Link("disconnected", "", "", (), None)
        return Link("connected", profile.uuid, profile.ssid, (_ADDRESS,),
                    self.visible[profile.ssid])

    async def profiles(self) -> list[Profile]:
        self._record("profiles")
        return list(self.saved.values())

    async def scan(self) -> list[Seen]:
        self._record("scan")
        self._usable()
        if self.active == HOTSPOT_ID and not self.scans_while_hotspot:
            raise NmError("scanning is not possible while the hotspot is up")
        return [Seen(ssid, signal, ssid in self.passwords)
                for ssid, signal in sorted(self.visible.items(), key=lambda item: -item[1])]

    async def add(self, ssid: str, password: str, autoconnect: bool) -> str:
        self._record("add", ssid, _hidden(password), autoconnect)
        return self.save(ssid, password, autoconnect)

    async def set_password(self, uuid: str, password: str) -> None:
        self._record("set_password", uuid, _hidden(password))
        self.saved[uuid] = replace(self._profile(uuid), secured=bool(password))
        self.stored[uuid] = password

    async def set_autoconnect(self, uuid: str, on: bool) -> None:
        self._record("set_autoconnect", uuid, on)
        self.saved[uuid] = replace(self._profile(uuid), autoconnect=on)

    async def remove(self, uuid: str) -> None:
        self._record("remove", uuid)
        self._profile(uuid)
        del self.saved[uuid], self.stored[uuid]
        if self.active == uuid:
            self.active = ""

    async def activate(self, uuid: str, timeout_s: float) -> bool:
        self._record("activate", uuid, timeout_s)
        self._usable()
        ssid = self._profile(uuid).ssid
        joined = ssid in self.visible and self.stored[uuid] == self.passwords.get(ssid, "")
        self.active = uuid if joined else ""  # the radio is taken either way
        return joined

    async def hotspot_up(self, name: str) -> None:
        self._record("hotspot_up", name)
        self._usable()
        self.hotspot_name, self.active = name, HOTSPOT_ID

    async def hotspot_down(self) -> None:
        self._record("hotspot_down")
        if self.active == HOTSPOT_ID:
            self.active = ""

    async def hotspot_secured(self) -> bool:
        self._record("hotspot_secured")
        return bool(self.hotspot_password)

    async def set_hotspot_password(self, password: str) -> None:
        self._record("set_hotspot_password", _hidden(password))
        self.hotspot_password = password

    async def hotspot_clients(self) -> int:
        self._record("hotspot_clients")
        return self.clients if self.active == HOTSPOT_ID else 0

    async def hold_autoconnect(self, hold: bool) -> None:
        self._record("hold_autoconnect", hold)
        self.held = hold

    async def country(self) -> str:
        self._record("country")
        return self.country_code

    async def hostname(self) -> str:
        self._record("hostname")
        return self.host
