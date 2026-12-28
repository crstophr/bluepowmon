"""NetworkManager behind one interface.

``Nmcli`` reads and activates with ``nmcli`` in terse mode. The calls that carry
a password go over D-Bus instead, so that a password is never a process argument,
where other users of the Pi could see it.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import uuid as uuids
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any, Protocol

from .config import as_ssid

HOTSPOT_ID = "bluepowmon-hotspot"

_WIFI = "802-11-wireless"
_SECURITY = "802-11-wireless-security"
_SYSTEM_DIRS = ("/run/NetworkManager/", "/etc/netplan/")
_IW = "/usr/sbin/iw"  # not in a normal user's PATH
_NM_BUS = "org.freedesktop.NetworkManager"
_NM_PATH = "/org/freedesktop/NetworkManager"
_ACTIVATION_FAILED = (3, 4)  # nmcli exit status: waited too long, activation failed


class NmError(Exception):
    """NetworkManager did not do what was asked. The message never holds a password."""


@dataclass(frozen=True)
class Profile:
    uuid: str
    ssid: str
    autoconnect: bool
    secured: bool
    system: bool  # made from netplan, so made again at each boot


@dataclass(frozen=True)
class Seen:
    ssid: str
    signal: int
    secured: bool


@dataclass(frozen=True)
class Link:
    state: str  # "connected" | "connecting" | "disconnected" | "hotspot" | "blocked" | "missing"
    uuid: str
    ssid: str
    addresses: tuple[str, ...]  # "192.168.1.50/24", IPv4 first, no link-local ones
    signal: int | None


class NetworkManager(Protocol):
    async def link(self) -> Link: ...

    async def profiles(self) -> list[Profile]:
        """Wi-Fi client profiles, not the hotspot."""

    async def scan(self) -> list[Seen]: ...

    async def add(self, ssid: str, password: str, autoconnect: bool) -> str:
        """The uuid of the new profile; password "" = open network."""

    async def set_password(self, uuid: str, password: str) -> None: ...

    async def set_autoconnect(self, uuid: str, on: bool) -> None: ...

    async def remove(self, uuid: str) -> None: ...

    async def activate(self, uuid: str, timeout_s: float) -> bool:
        """True = connected with an address."""

    async def hotspot_up(self, name: str) -> None:
        """Makes the profile if missing."""

    async def hotspot_down(self) -> None: ...

    async def hotspot_secured(self) -> bool: ...

    async def set_hotspot_password(self, password: str) -> None:
        """"" = open."""

    async def hotspot_clients(self) -> int: ...

    async def hold_autoconnect(self, hold: bool) -> None:
        """Stops NetworkManager picking a Wi-Fi profile by itself; Wi-Fi device only."""

    async def country(self) -> str:
        """The Wi-Fi country, "" = not set."""

    async def hostname(self) -> str: ...


def _lines(text: str) -> list[str]:
    # not splitlines(): a network name may hold characters that it also splits at
    return [line.removesuffix("\r") for line in text.split("\n") if line.strip("\r")]


def split_terse(line: str) -> list[str]:
    """The fields of one ``nmcli -t`` table row, with the escaping undone."""
    fields = [""]
    chars = iter(line)
    for char in chars:
        if char == ":":
            fields.append("")
        else:
            fields[-1] += next(chars, "") if char == "\\" else char
    return fields


def parse_wifi_list(text: str) -> list[Seen]:
    """``IN-USE,SSID,SIGNAL,SECURITY`` rows: one per name, the strongest first."""
    best: dict[str, Seen] = {}
    for line in _lines(text):
        fields = split_terse(line)
        if len(fields) != 4 or not fields[1] or not fields[2].isdigit():
            continue  # a hidden network has no name
        _, ssid, signal, security = fields
        if ssid not in best or int(signal) > best[ssid].signal:
            best[ssid] = Seen(ssid, int(signal), bool(security))
    return sorted(best.values(), key=lambda seen: -seen.signal)


def parse_connections(text: str) -> list[tuple[str, str, str, bool, str]]:
    """``UUID,TYPE,NAME,AUTOCONNECT,FILENAME`` rows."""
    rows = (split_terse(line) for line in _lines(text))
    return [(row[0], row[1], row[2], row[3] == "yes", row[4]) for row in rows if len(row) == 5]


def _properties(text: str) -> dict[str, str]:
    """``name:value`` lines of one object, asked for with escaping off."""
    pairs = (line.partition(":") for line in _lines(text))
    return {name: value for name, _, value in pairs}


async def _run(*args: str) -> tuple[int, str, str]:
    """Exit status, stdout and stderr; the process is killed if the caller gives up."""
    # English, and UTF-8: with plain C, nmcli prints "?" for each other character of a name
    env = {**os.environ, "LC_ALL": "C.UTF-8", "LANGUAGE": ""}
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env)
    try:
        out, err = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


class Nmcli:
    """``NetworkManager`` on a real system."""

    def __init__(self, interface: str = "", timeout_s: float = 30.0,
                 run: Callable[..., Awaitable[tuple[int, str, str]]] | None = None) -> None:
        self._interface = interface  # "" = the first Wi-Fi device
        self._timeout_s = timeout_s
        self._runner = run or _run

    async def link(self) -> Link:
        device = await self._device()
        if device is None:
            return Link("missing", "", "", (), None)
        interface, state, connection = device
        radio = split_terse((await self._nmcli("-f", "WIFI-HW,WIFI", "radio")).strip())
        if "disabled" in radio or state in ("unavailable", "unmanaged"):
            return Link("blocked", "", "", (), None)
        hotspot = connection == HOTSPOT_ID
        if not hotspot and not state.startswith(("connected", "connecting")):
            return Link("disconnected", "", "", (), None)
        shown = _lines(await self._nmcli(
            "-e", "no", "-f", "GENERAL.CON-UUID,IP4.ADDRESS,IP6.ADDRESS",
            "device", "show", interface))
        uuid, addresses = "", []
        for line in shown:
            name, _, value = line.partition(":")
            if name == "GENERAL.CON-UUID":
                uuid = value
            elif name.startswith(("IP4.ADDRESS", "IP6.ADDRESS")):
                if value and not value.lower().startswith("fe80:"):
                    addresses.append(value)
        ssid = (await self._show(uuid)).get(f"{_WIFI}.ssid", "") if uuid else ""
        kind = "hotspot" if hotspot else state.split()[0]
        signal = await self._signal(interface) if kind == "connected" else None
        return Link(kind, uuid, ssid, tuple(addresses), signal)

    async def profiles(self) -> list[Profile]:
        found = []
        for uuid, kind, name, autoconnect, filename in await self._connections():
            if kind != _WIFI or name == HOTSPOT_ID:
                continue
            shown = await self._show(uuid)
            if shown.get(f"{_WIFI}.mode", "") not in ("", "infrastructure"):
                continue  # someone else's hotspot or mesh
            found.append(Profile(uuid, shown.get(f"{_WIFI}.ssid", ""), autoconnect,
                                 bool(shown.get(f"{_SECURITY}.key-mgmt")),
                                 filename.startswith(_SYSTEM_DIRS)))
        return found

    async def scan(self) -> list[Seen]:
        interface = await self._ifname()
        before = await self._last_scan(interface)
        out = await self._nmcli("-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                                "ifname", interface, "--rescan", "yes")
        # when the scan is refused or never ends, nmcli prints the old list and exits 0
        if before is not None:
            after = await self._last_scan(interface)
            if after is not None and after <= before:
                raise NmError("the scan did not run")
        return parse_wifi_list(out)

    async def add(self, ssid: str, password: str, autoconnect: bool) -> str:
        # the id of our hotspot would hide the network from profiles()
        name = f"{ssid} network" if ssid == HOTSPOT_ID else ssid
        security = None
        if password:
            security = {"key-mgmt": ("s", await self._key_mgmt(ssid)), "psk": ("s", password)}
        return await self._add(
            name, autoconnect, {"ssid": ("ay", ssid.encode()), "mode": ("s", "infrastructure")},
            {"ipv4": "auto", "ipv6": "auto"}, security)

    async def set_password(self, uuid: str, password: str) -> None:
        await self._set_psk(uuid, password, {})

    async def set_autoconnect(self, uuid: str, on: bool) -> None:
        await self._nmcli("connection", "modify", "uuid", uuid,
                          "connection.autoconnect", "yes" if on else "no")

    async def remove(self, uuid: str) -> None:
        await self._nmcli("connection", "delete", "uuid", uuid)

    async def activate(self, uuid: str, timeout_s: float) -> bool:
        interface = await self._ifname()
        try:
            code, _, err = await self._exec(
                "nmcli", "-t", "--wait", str(int(timeout_s)), "connection", "up", "uuid", uuid,
                "ifname", interface, timeout_s=timeout_s + self._timeout_s)
        except NmError:
            await self._give_up(uuid)
            raise
        if code in _ACTIVATION_FAILED:
            await self._give_up(uuid)
            return False
        if code:
            raise _failed("nmcli", code, err)
        link = await self.link()
        return link.state == "connected" and link.uuid == uuid and bool(link.addresses)

    async def hotspot_up(self, name: str) -> None:
        interface = await self._ifname()
        uuid = await self._hotspot_uuid()
        if uuid:
            await self._nmcli("connection", "modify", "uuid", uuid, f"{_WIFI}.ssid", name)
        else:
            await self._nmcli(
                "connection", "add", "type", "wifi", "ifname", "*", "con-name", HOTSPOT_ID,
                "autoconnect", "no", "ssid", name, f"{_WIFI}.mode", "ap", f"{_WIFI}.band", "bg",
                "ipv4.method", "shared", "ipv6.method", "disabled")
            uuid = await self._hotspot_uuid()
            if not uuid:
                raise NmError("the hotspot profile was not made")
        await self._nmcli("connection", "up", "uuid", uuid, "ifname", interface)

    async def hotspot_down(self) -> None:
        link = await self.link()
        if link.state == "hotspot":
            await self._nmcli("connection", "down", "uuid", link.uuid)

    async def hotspot_secured(self) -> bool:
        uuid = await self._hotspot_uuid()
        return bool(uuid and (await self._show(uuid)).get(f"{_SECURITY}.key-mgmt"))

    async def set_hotspot_password(self, password: str) -> None:
        wpa2 = {"proto": ("as", ["rsn"])}  # without it WPA1 is offered too
        uuid = await self._hotspot_uuid()
        if uuid:
            await self._set_psk(uuid, password, wpa2)
        elif password:  # no profile yet, and an open one needs none
            await self._add(
                HOTSPOT_ID, False,
                {"ssid": ("ay", as_ssid(await self.hostname()).encode()), "mode": ("s", "ap"),
                 "band": ("s", "bg")},
                {"ipv4": "shared", "ipv6": "disabled"}, {**wpa2, "psk": ("s", password)})

    async def hotspot_clients(self) -> int:
        interface = await self._ifname()
        iw = shutil.which("iw") or _IW
        out = await self._out(iw, "dev", interface, "station", "dump")
        return sum(line.startswith("Station ") for line in _lines(out))

    async def hold_autoconnect(self, hold: bool) -> None:
        await self._nmcli("device", "set", await self._ifname(),
                          "autoconnect", "no" if hold else "yes")

    async def country(self) -> str:
        for line in _lines(await self._out(shutil.which("iw") or _IW, "reg", "get")):
            if line.startswith("country "):
                code = line[len("country "):].partition(":")[0]
                return "" if code == "00" else code
        return ""

    async def hostname(self) -> str:
        return socket.gethostname().partition(".")[0]

    # nmcli and iw

    async def _exec(self, *args: str, timeout_s: float | None = None) -> tuple[int, str, str]:
        program = os.path.basename(args[0])
        try:
            return await asyncio.wait_for(self._runner(*args), timeout_s or self._timeout_s)
        except TimeoutError:
            raise NmError(f"{program} did not answer in time") from None
        except OSError as error:
            raise NmError(f"{program} cannot be run: {error}") from None

    async def _out(self, *args: str) -> str:
        code, out, err = await self._exec(*args)
        if code:
            raise _failed(os.path.basename(args[0]), code, err)
        return out

    async def _nmcli(self, *args: str) -> str:
        return await self._out("nmcli", "-t", *args)

    async def _give_up(self, uuid: str) -> None:
        """Stops an activation that NetworkManager may still be busy with."""
        with suppress(NmError):
            await self._nmcli("connection", "down", "uuid", uuid)

    async def _key_mgmt(self, ssid: str) -> str:
        """"sae" for a network seen to offer WPA3 and nothing older, else "wpa-psk"."""
        offered: set[str] = set()
        with suppress(NmError):  # not knowing is no reason to refuse the network
            out = await self._nmcli("-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi",
                                    "list", "ifname", await self._ifname(), "--rescan", "no")
            for fields in map(split_terse, _lines(out)):
                if len(fields) == 4 and fields[1] == ssid:
                    offered.update(fields[3].split())
        return "sae" if "WPA3" in offered and not offered & {"WPA1", "WPA2"} else "wpa-psk"

    async def _device(self) -> tuple[str, str, str] | None:
        """Name, state and active connection of the Wi-Fi device, a managed one if any."""
        unmanaged = None
        for line in _lines(await self._nmcli("-f", "DEVICE,TYPE,STATE,CONNECTION", "device")):
            fields = split_terse(line)
            if len(fields) != 4:
                continue
            name, kind, state, connection = fields
            if kind == "wifi" and self._interface in ("", name):
                if state != "unmanaged":
                    return name, state, connection
                unmanaged = unmanaged or (name, state, connection)
        return unmanaged

    async def _ifname(self) -> str:
        device = await self._device()
        if device is None:
            raise NmError("no Wi-Fi device")
        return device[0]

    async def _connections(self) -> list[tuple[str, str, str, bool, str]]:
        return parse_connections(await self._nmcli(
            "-f", "UUID,TYPE,NAME,AUTOCONNECT,FILENAME", "connection", "show"))

    async def _show(self, uuid: str) -> dict[str, str]:
        fields = f"{_WIFI}.ssid,{_WIFI}.mode,{_SECURITY}.key-mgmt"
        return _properties(await self._nmcli(
            "-e", "no", "-f", fields, "connection", "show", "uuid", uuid))

    async def _hotspot_uuid(self) -> str:
        return next((uuid for uuid, kind, name, _, _ in await self._connections()
                     if kind == _WIFI and name == HOTSPOT_ID), "")

    async def _signal(self, interface: str) -> int | None:
        out = await self._nmcli("-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                                "ifname", interface, "--rescan", "no")
        for line in _lines(out):
            fields = split_terse(line)
            if len(fields) == 4 and fields[0] == "*" and fields[2].isdigit():
                return int(fields[2])
        return None

    # D-Bus, for what carries a password, and for what nmcli does not tell

    async def _last_scan(self, interface: str) -> int | None:
        """When the last scan ended, in ms since the boot, -1 = never; None = not known."""
        try:
            path, = await self._call(_NM_PATH, _NM_BUS, "GetDeviceByIpIface", "s", [interface])
            found, = await self._call(path, "org.freedesktop.DBus.Properties", "Get", "ss",
                                      [f"{_NM_BUS}.Device.Wireless", "LastScan"])
        except Exception:  # then the list has to be believed
            return None
        return found.value if isinstance(found.value, int) else None

    async def _add(self, name: str, autoconnect: bool, wifi: dict, ip: dict[str, str],
                   security: dict | None) -> str:
        uuid = str(uuids.uuid4())
        settings = {
            "connection": {"id": ("s", name), "uuid": ("s", uuid), "type": ("s", _WIFI),
                           "autoconnect": ("b", autoconnect)},
            _WIFI: wifi,
            **{section: {"method": ("s", method)} for section, method in ip.items()},
        }
        if security is not None:
            settings[_SECURITY] = {"key-mgmt": ("s", "wpa-psk"), **security}  # or what it names
        with _dbus_errors("AddConnection"):
            await self._call(f"{_NM_PATH}/Settings", f"{_NM_BUS}.Settings", "AddConnection",
                             "a{sa{sv}}", [_variants(settings)])
        return uuid

    async def _set_psk(self, uuid: str, password: str, extra: dict) -> None:
        """Changes the security of a profile and leaves the rest of it as it is."""
        saved = f"{_NM_BUS}.Settings.Connection"
        with _dbus_errors("Update"):
            path, = await self._call(f"{_NM_PATH}/Settings", f"{_NM_BUS}.Settings",
                                     "GetConnectionByUuid", "s", [uuid])
            settings, = await self._call(path, saved, "GetSettings")  # holds no secrets
            old = settings.pop(_SECURITY, {})
            kept = old["key-mgmt"].value if "key-mgmt" in old else None
            if kept not in (None, "wpa-psk", "sae"):  # 802.1X, WEP: a password is not enough
                raise NmError("this kind of network cannot be changed here")
            settings.get(_WIFI, {}).pop("security", None)  # older name of the link to it
            if password:
                new = {**old, **_variants({_SECURITY: {**extra, "psk": ("s", password)}})
                       [_SECURITY]}
                if kept != "sae":  # WPA3 stays WPA3
                    new.update(_variants({_SECURITY: {"key-mgmt": ("s", "wpa-psk")}})[_SECURITY])
                new.pop("psk-flags", None)  # the password is stored with the profile
                settings[_SECURITY] = new
            await self._call(path, saved, "Update", "a{sa{sv}}", [settings])

    async def _call(self, path: str, interface: str, member: str, signature: str = "",
                    body: Sequence[Any] = ()) -> list[Any]:
        """One method call to NetworkManager on the system bus."""
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus

        async def call() -> Any:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
            try:
                return await bus.call(Message(
                    destination=_NM_BUS, path=path, interface=interface, member=member,
                    signature=signature, body=list(body)))
            finally:
                bus.disconnect()

        reply = await asyncio.wait_for(call(), self._timeout_s)
        if reply.message_type == MessageType.ERROR:
            # the name only: the text could quote what was sent
            raise NmError(f"NetworkManager refused {member}: {reply.error_name}")
        return reply.body


def _failed(program: str, code: int, err: str) -> NmError:
    reason = next(iter(_lines(err)), f"exit status {code}")
    return NmError(f"{program} failed: {reason}")


@contextmanager
def _dbus_errors(what: str) -> Iterator[None]:
    """Any failure as NmError, without the original text, which could quote a password."""
    try:
        yield
    except NmError:
        raise
    except Exception as error:
        raise NmError(f"D-Bus {what} failed: {type(error).__name__}") from None


def _variants(settings: dict) -> dict:
    """``{section: {key: (signature, value)}}`` as NetworkManager's ``a{sa{sv}}``."""
    from dbus_fast import Variant

    return {section: {key: Variant(*pair) for key, pair in keys.items()}
            for section, keys in settings.items()}
