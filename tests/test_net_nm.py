"""NetworkManager behind one interface: parsing recorded output, the nmcli calls, the fake."""
import asyncio
import copy
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

from bluepowmon.net.fake import FakeNm
from bluepowmon.net.nm import (
    HOTSPOT_ID,
    Link,
    Nmcli,
    NmError,
    Seen,
    _run,
    parse_connections,
    parse_wifi_list,
    split_terse,
)

REC = Path(__file__).parent / "nmcli"
HOME = "00000000-0000-4000-8000-000000000001"
HOT = "11111111-2222-3333-4444-555555555555"


def rec(name):
    return (REC / name).read_text("utf-8")


class Pi:
    """Answers nmcli and iw with the recorded output; tests change the answers."""

    def __init__(self):
        self.seen = []
        self.device = rec("device.txt")
        self.radio = rec("radio.txt")
        self.device_show = rec("device_show.txt")
        self.connections = rec("connections.txt")
        self.shows = {HOME: rec("connection_show.txt")}
        self.up = (0, "", "")

    async def __call__(self, *args, **_):
        self.seen.append(args)
        line = " ".join(args)
        if "station dump" in line:
            return 0, rec("stations.txt"), ""
        if "reg get" in line:
            return 0, rec("regdom.txt"), ""
        if "connection up" in line:
            return self.up
        if "connection show uuid" in line:
            return 0, self.shows[args[-1]], ""
        if "connection show" in line:
            return 0, self.connections, ""
        if "device wifi list" in line:
            return 0, rec("wifi_list.txt"), ""
        if "device show" in line:
            return 0, self.device_show, ""
        if line.endswith("radio"):
            return 0, self.radio, ""
        if line.endswith("CONNECTION device"):
            return 0, self.device, ""
        return 0, "", ""

    def commands(self, word):
        return [a for a in self.seen if word in a]

    def with_hotspot(self, active=True):
        self.connections += f"{HOT}:802-11-wireless:{HOTSPOT_ID}:no:/etc/x.nmconnection\n"
        self.shows[HOT] = (f"connection.id:{HOTSPOT_ID}\n802-11-wireless.ssid:camperpi\n"
                           "802-11-wireless.mode:ap\n")
        if active:
            self.device = f"wlan0:wifi:connected:{HOTSPOT_ID}\n"
            self.device_show = (f"GENERAL.CONNECTION:{HOTSPOT_ID}\nGENERAL.CON-UUID:{HOT}\n"
                                "IP4.ADDRESS[1]:10.42.0.1/24\n")


@pytest.fixture
def no_dbus(monkeypatch):
    """A test run on a Linux machine must not add profiles to its NetworkManager."""
    monkeypatch.setitem(sys.modules, "dbus_fast", None)


def test_split_terse_undoes_escaping():
    assert split_terse(r"a\:b:c\\d:") == ["a:b", "c\\d", ""]


def test_odd_names_survive():
    seen = {s.ssid for s in parse_wifi_list(rec("wifi_list_odd.txt"))}
    assert {"a:b", "back\\slash", " lead space", 'quote"s', "caf\u00e9 \U0001F3D5"} <= seen
    assert "x" * 32 in seen
    assert "" not in seen                                   # hidden networks are left out


def test_same_name_twice_keeps_the_strongest():
    seen = parse_wifi_list(rec("wifi_list_odd.txt"))
    assert [s.signal for s in seen if s.ssid == "Twice"] == [58]


def test_open_and_secured_networks_and_windows_line_ends():
    text = rec("wifi_list_odd.txt").replace("\r\n", "\n").replace("\n", "\r\n")
    seen = {s.ssid: s for s in parse_wifi_list(text)}
    assert seen["Open-Cafe"] == Seen("Open-Cafe", 55, False)
    assert seen["HomeNet"] == Seen("HomeNet", 100, True)


def test_recorded_connections_parse():
    rows = parse_connections(rec("connections.txt").replace("\n", "\r\n"))
    assert rows[0] == (HOME, "802-11-wireless", "HomeNet", True,
                       "/etc/NetworkManager/system-connections/HomeNet.nmconnection")
    assert len(rows) == 4 and rows[1][3] is False


async def test_link_on_a_network():
    link = await Nmcli(run=Pi()).link()
    assert link == Link("connected", HOME, "HomeNet",
                        ("192.0.2.31/24", "fd00:1111:2222:3333:aaaa:bbbb:cccc:dddd/64"),
                        100)


@pytest.mark.parametrize("device, radio, state", [
    ("lo:loopback:connected (externally):lo\n", "enabled:enabled", "missing"),
    ("wlan0:wifi:unavailable:\n", "enabled:enabled", "blocked"),
    ("wlan0:wifi:unmanaged:\n", "enabled:enabled", "blocked"),
    ("wlan0:wifi:disconnected:\n", "enabled:disabled", "blocked"),
    ("wlan0:wifi:disconnected:\n", "disabled:enabled", "blocked"),
    ("wlan0:wifi:disconnected:\n", "missing:enabled", "disconnected"),
    ("p2p-dev-wlan0:wifi-p2p:disconnected:\nwlan0:wifi:disconnected:\n", "enabled:enabled",
     "disconnected"),
])
async def test_link_without_a_connection(device, radio, state):
    pi = Pi()
    pi.device, pi.radio = device, radio
    assert await Nmcli(run=pi).link() == Link(state, "", "", (), None)


async def test_link_while_connecting():
    pi = Pi()
    pi.device = "wlan0:wifi:connecting (getting IP configuration):HomeNet\n"
    pi.device_show = f"GENERAL.CONNECTION:HomeNet\nGENERAL.CON-UUID:{HOME}\n"
    assert await Nmcli(run=pi).link() == Link("connecting", HOME, "HomeNet", (), None)


async def test_link_on_the_hotspot():
    pi = Pi()
    pi.with_hotspot()
    link = await Nmcli(run=pi).link()
    assert link == Link("hotspot", HOT, "camperpi", ("10.42.0.1/24",), None)


async def test_a_named_interface_is_used():
    pi = Pi()
    pi.device = "wlan0:wifi:connected:HomeNet\nwlan1:wifi:disconnected:\n"
    nm = Nmcli(interface="wlan1", run=pi)
    assert (await nm.link()).state == "disconnected"
    await nm.hold_autoconnect(True)
    await nm.hold_autoconnect(False)
    assert [a[-3:] for a in pi.commands("set")] == [("wlan1", "autoconnect", "no"),
                                                    ("wlan1", "autoconnect", "yes")]


async def test_profiles_are_the_client_wifi_ones():
    pi = Pi()
    pi.with_hotspot(active=False)
    camp = "99999999-2222-3333-4444-555555555555"
    pi.connections += f"{camp}:802-11-wireless:netplan-wlan0-a\\:b:no:/run/NetworkManager/x\n"
    pi.shows[camp] = "802-11-wireless.ssid:a:b\\c\n802-11-wireless.mode:infrastructure\n"
    port, other = await Nmcli(run=pi).profiles()
    assert (port.uuid, port.ssid, port.autoconnect, port.secured, port.system) == (
        HOME, "HomeNet", True, True, False)
    assert (other.ssid, other.autoconnect, other.secured, other.system) == (
        "a:b\\c", False, False, True)


async def test_scan_asks_for_a_new_scan(no_dbus):
    pi = Pi()
    seen = await Nmcli(run=pi).scan()
    assert Seen("HomeNet", 100, True) in seen
    assert pi.commands("--rescan")[0][-1] == "yes"


class ScanBus:
    """Takes the place of the D-Bus call: the times of the last scan, one for each time asked."""

    def __init__(self, nm, monkeypatch, *times):
        self.asked, self.times = [], list(times)
        monkeypatch.setattr(nm, "_call", self.call)

    async def call(self, path, interface, member, signature="", body=()):
        self.asked.append((path, interface, member, signature, list(body)))
        if member == "GetDeviceByIpIface":
            return ["/devices/3"]
        found = self.times.pop(0)
        if isinstance(found, Exception):
            raise found
        return [SimpleNamespace(value=found)]


@pytest.mark.parametrize("before, after", [(1000, 5000), (-1, 5000)])
async def test_a_scan_that_ran_gives_its_list(monkeypatch, before, after):
    nm = Nmcli(run=Pi())
    bus = ScanBus(nm, monkeypatch, before, after)
    assert Seen("HomeNet", 100, True) in await nm.scan()
    assert bus.asked[:2] == [
        ("/org/freedesktop/NetworkManager", "org.freedesktop.NetworkManager",
         "GetDeviceByIpIface", "s", ["wlan0"]),
        ("/devices/3", "org.freedesktop.DBus.Properties", "Get", "ss",
         ["org.freedesktop.NetworkManager.Device.Wireless", "LastScan"])]
    assert bus.times == []


@pytest.mark.parametrize("last", [1000, -1])
async def test_a_scan_that_did_not_run_is_an_error(monkeypatch, last):
    # nmcli prints the old list then, and exits 0
    nm = Nmcli(run=Pi())
    ScanBus(nm, monkeypatch, last, last)
    with pytest.raises(NmError, match="^the scan did not run$"):
        await nm.scan()


@pytest.mark.parametrize("times", [
    (NmError("refused"), 1000), (1000, NmError("refused")), (TimeoutError(), 1000),
    (1000, OSError("no bus")), ("odd", "odd")])
async def test_a_scan_whose_time_cannot_be_read_gives_the_list(monkeypatch, times):
    nm = Nmcli(run=Pi())
    ScanBus(nm, monkeypatch, *times)
    assert Seen("HomeNet", 100, True) in await nm.scan()


async def test_changes_to_a_profile_are_by_uuid():
    pi = Pi()
    nm = Nmcli(run=pi)
    await nm.set_autoconnect(HOME, False)
    await nm.remove(HOME)
    assert pi.seen == [
        ("nmcli", "-t", "connection", "modify", "uuid", HOME, "connection.autoconnect", "no"),
        ("nmcli", "-t", "connection", "delete", "uuid", HOME),
    ]


async def test_activate_true_only_with_an_address():
    pi = Pi()
    nm = Nmcli(run=pi)
    assert await nm.activate(HOME, 90) is True
    assert pi.commands("up")[0][2:4] == ("--wait", "90")
    pi.device_show = f"GENERAL.CON-UUID:{HOME}\nIP6.ADDRESS[1]:fe80::1/64\n"
    assert await nm.activate(HOME, 90) is False


@pytest.mark.parametrize("code", [3, 4])
async def test_activate_that_fails_is_false(code):
    pi = Pi()
    pi.up = (code, "", "Error: Connection activation failed")
    assert await Nmcli(run=pi).activate(HOME, 90) is False
    assert pi.seen[-1] == ("nmcli", "-t", "connection", "down", "uuid", HOME)


@pytest.mark.parametrize("down", ["error", "hangs"])
async def test_activate_ignores_a_failing_down(down):
    pi = Pi()
    pi.up = (4, "", "Error: Connection activation failed")

    async def run(*args, **k):
        if "down" in args:
            if down == "hangs":
                await asyncio.sleep(3600)
            return 10, "", "Error: not an active connection"
        return await pi(*args)

    assert await Nmcli(timeout_s=0.05, run=run).activate(HOME, 90) is False


async def test_activate_that_hangs_brings_the_connection_down():
    pi = Pi()

    async def run(*args, **k):
        if "up" in args:
            await asyncio.sleep(3600)
        return await pi(*args)

    with pytest.raises(NmError, match="in time"):
        await Nmcli(timeout_s=0.05, run=run).activate(HOME, 0)
    assert pi.seen[-1] == ("nmcli", "-t", "connection", "down", "uuid", HOME)


async def test_activate_without_network_manager_is_an_error():
    pi = Pi()
    pi.up = (8, "", "Error: NetworkManager is not running.")
    with pytest.raises(NmError, match="not running"):
        await Nmcli(run=pi).activate(HOME, 90)


async def test_hotspot_up_makes_the_profile():
    pi = Pi()

    async def run(*args, **k):
        if "add" in args:
            pi.with_hotspot(active=False)
        return await pi(*args)

    await Nmcli(run=run).hotspot_up("camperpi")
    add = " ".join(pi.commands("add")[0])
    for part in (f"con-name {HOTSPOT_ID}", "autoconnect no", "ssid camperpi",
                 "802-11-wireless.mode ap", "802-11-wireless.band bg", "ipv4.method shared",
                 "ipv6.method disabled"):
        assert part in add
    assert pi.seen[-1][-5:] == ("up", "uuid", HOT, "ifname", "wlan0")


async def test_hotspot_up_renames_the_profile_it_has():
    pi = Pi()
    pi.with_hotspot(active=False)
    await Nmcli(run=pi).hotspot_up("van")
    assert not pi.commands("add")
    assert pi.commands("modify")[0][-2:] == ("802-11-wireless.ssid", "van")


async def test_hotspot_down_only_when_up():
    pi = Pi()
    pi.with_hotspot(active=False)
    await Nmcli(run=pi).hotspot_down()
    assert not pi.commands("down")
    pi.with_hotspot()
    await Nmcli(run=pi).hotspot_down()
    assert pi.commands("down")[0][-2:] == ("uuid", HOT)


async def test_hotspot_secured_reads_the_profile():
    pi = Pi()
    nm = Nmcli(run=pi)
    assert await nm.hotspot_secured() is False             # no profile yet
    pi.with_hotspot(active=False)
    assert await nm.hotspot_secured() is False
    pi.shows[HOT] += "802-11-wireless-security.key-mgmt:wpa-psk\n"
    assert await nm.hotspot_secured() is True


async def test_clients_country_and_hostname():
    pi = Pi()
    nm = Nmcli(run=pi)
    assert await nm.hotspot_clients() == 1
    assert await nm.country() == "US"
    assert await nm.hostname()


async def test_country_00_is_not_set():
    async def run(*args, **k):
        return 0, "global\r\ncountry 00: DFS-UNSET\r\n", ""

    assert await Nmcli(run=run).country() == ""


async def test_a_failing_nmcli_becomes_an_error():
    async def run(*args, **k):
        return 8, "", "Error: NetworkManager is not running.\n"

    with pytest.raises(NmError, match="not running"):
        await Nmcli(run=run).link()


async def test_a_missing_nmcli_becomes_an_error():
    async def run(*args, **k):
        raise FileNotFoundError("nmcli")

    with pytest.raises(NmError):
        await Nmcli(run=run).link()


async def test_a_hanging_nmcli_becomes_an_error():
    async def never(*a, **k):
        await asyncio.sleep(3600)

    with pytest.raises(NmError):
        await Nmcli(timeout_s=0.05, run=never).link()


async def test_the_real_runner_uses_a_locale_that_keeps_every_network_name(monkeypatch):
    monkeypatch.setenv("LANGUAGE", "de")  # would translate the output all the same
    code, out, err = await _run(sys.executable, "-c", (
        "import os, sys; print(os.environ['LC_ALL'], repr(os.environ.get('LANGUAGE', '')));"
        "sys.exit(3)"))
    assert (code, out.strip(), err) == (3, "C.UTF-8 ''", "")


async def test_the_real_runner_kills_what_it_started_when_cancelled():
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_run(sys.executable, "-c", "import time; time.sleep(30)"), 0.2)
    assert time.monotonic() - start < 10


async def test_password_is_never_an_argument(no_dbus):
    seen = []

    async def run(*args, **k):
        seen.append(args)
        return 0, "", ""

    nm = Nmcli(run=run)
    for call in (nm.add("x", "hunter2secret", True), nm.set_hotspot_password("hunter2secret"),
                 nm.set_password(HOME, "hunter2secret")):
        with pytest.raises(NmError) as error:              # D-Bus is absent in tests
            await call
        assert "hunter2secret" not in str(error.value)
    assert "hunter2secret" not in repr(seen)


class Bus:
    """Takes the place of the D-Bus call; holds one profile's settings."""

    def __init__(self, nm, monkeypatch, settings=None):
        self.calls = []
        self.settings = settings or {}
        monkeypatch.setattr(nm, "_call", self.call)

    async def call(self, path, interface, member, signature="", body=()):
        self.calls.append((member, signature, list(body)))
        settings = copy.deepcopy(self.settings)  # a fresh one each time, as from the bus
        replies = {"GetConnectionByUuid": ["/c/1"], "GetSettings": [settings]}
        return replies.get(member, [""])


def plain(settings):
    return {s: {k: v.value for k, v in keys.items()} for s, keys in settings.items()}


async def test_add_sends_the_password_over_dbus(monkeypatch):
    pytest.importorskip("dbus_fast")
    nm = Nmcli(run=Pi())
    bus = Bus(nm, monkeypatch)
    uuid = await nm.add("Camp", "hunter2secret", False)
    member, signature, (sent,) = bus.calls[0]
    assert (member, signature) == ("AddConnection", "a{sa{sv}}")
    sent = plain(sent)
    assert sent["connection"] == {"id": "Camp", "uuid": uuid, "type": "802-11-wireless",
                                  "autoconnect": False}
    assert sent["802-11-wireless"] == {"ssid": b"Camp", "mode": "infrastructure"}
    assert sent["802-11-wireless-security"] == {"key-mgmt": "wpa-psk", "psk": "hunter2secret"}
    await nm.add("Cafe", "", True)
    assert "802-11-wireless-security" not in bus.calls[-1][2][0]


async def test_set_password_keeps_the_rest_of_the_profile(monkeypatch):
    dbus = pytest.importorskip("dbus_fast")
    old = {"ipv4": {"method": dbus.Variant("s", "manual")},
           "802-11-wireless-security": {"key-mgmt": dbus.Variant("s", "sae")}}
    nm = Nmcli(run=Pi())
    bus = Bus(nm, monkeypatch, old)
    await nm.set_password(HOME, "hunter2secret")
    assert [c[0] for c in bus.calls] == ["GetConnectionByUuid", "GetSettings", "Update"]
    sent = plain(bus.calls[-1][2][0])
    assert sent["ipv4"] == {"method": "manual"}
    assert sent["802-11-wireless-security"] == {"key-mgmt": "sae", "psk": "hunter2secret"}
    await nm.set_password(HOME, "")
    assert "802-11-wireless-security" not in bus.calls[-1][2][0]


async def test_a_hotspot_password_before_the_first_hotspot_makes_the_profile(monkeypatch):
    pytest.importorskip("dbus_fast")
    nm = Nmcli(run=Pi())
    bus = Bus(nm, monkeypatch)
    await nm.set_hotspot_password("")
    assert bus.calls == []                                 # open already
    await nm.set_hotspot_password("hunter2secret")
    sent = plain(bus.calls[0][2][0])
    assert sent["connection"]["id"] == HOTSPOT_ID and sent["connection"]["autoconnect"] is False
    assert sent["802-11-wireless"]["mode"] == "ap" and sent["802-11-wireless"]["band"] == "bg"
    assert sent["ipv4"] == {"method": "shared"} and sent["ipv6"] == {"method": "disabled"}
    assert sent["802-11-wireless-security"] == {
        "key-mgmt": "wpa-psk", "proto": ["rsn"], "psk": "hunter2secret"}


async def test_a_long_hostname_is_cut_when_a_password_makes_the_profile(monkeypatch):
    nm = Nmcli(run=Pi())
    added = []

    async def add(name, autoconnect, wifi, ip, security):
        added.append(wifi["ssid"])

    async def hostname():
        return "x" + "\u00e9" * 20

    monkeypatch.setattr(nm, "_add", add)
    monkeypatch.setattr(nm, "hostname", hostname)
    await nm.set_hotspot_password("hunter2secret")
    assert added == [("ay", ("x" + "\u00e9" * 15).encode())]  # 31 bytes: the next has two


@pytest.mark.parametrize("security, key_mgmt", [
    ("WPA3", "sae"),
    ("WPA2 WPA3", "wpa-psk"),
    ("WPA1 WPA3", "wpa-psk"),
    ("WPA2", "wpa-psk"),
    (None, "wpa-psk"),                                     # not visible
])
async def test_add_picks_the_key_management_from_the_scan(monkeypatch, security, key_mgmt):
    pytest.importorskip("dbus_fast")
    pi = Pi()

    async def run(*args, **k):
        if "list" not in args:
            return await pi(*args)
        pi.seen.append(args)
        row = "" if security is None else f" :a\\:b:70:{security}\n"
        return 0, row + " :Other:90:WPA3\n", ""

    nm = Nmcli(run=run)
    bus = Bus(nm, monkeypatch)
    await nm.add("a:b", "hunter2secret", True)
    assert bus.calls[0][2][0]["802-11-wireless-security"]["key-mgmt"].value == key_mgmt
    assert [a[-2:] for a in pi.commands("list")] == [("--rescan", "no")]


async def test_add_goes_on_when_the_scan_fails(monkeypatch):
    pytest.importorskip("dbus_fast")

    async def run(*args, **k):
        return 8, "", "Error: scanning failed"

    nm = Nmcli(run=run)
    bus = Bus(nm, monkeypatch)
    await nm.add("Camp", "hunter2secret", True)
    assert bus.calls[0][2][0]["802-11-wireless-security"]["key-mgmt"].value == "wpa-psk"


@pytest.mark.parametrize("key_mgmt", ["wpa-eap", "none", "ieee8021x", "owe"])
async def test_set_password_refuses_other_kinds_of_network(monkeypatch, key_mgmt):
    dbus = pytest.importorskip("dbus_fast")
    old = {"802-11-wireless-security": {"key-mgmt": dbus.Variant("s", key_mgmt)}}
    nm = Nmcli(run=Pi())
    bus = Bus(nm, monkeypatch, old)
    for password in ("hunter2secret", ""):
        with pytest.raises(NmError, match="^this kind of network cannot be changed here$"):
            await nm.set_password(HOME, password)
    assert "Update" not in [c[0] for c in bus.calls]


@pytest.mark.parametrize("failure", ["raises", "error reply"])
async def test_a_dbus_failure_never_quotes_the_password(monkeypatch, failure):
    """The real ``_call`` runs, over a system bus that fails and quotes the password."""
    pytest.importorskip("dbus_fast")
    from dbus_fast import MessageType, Variant

    sent = []

    class Reply:
        def __init__(self, message_type, body=(), error_name=None):
            self.message_type, self.body, self.error_name = message_type, list(body), error_name

    class FailingBus:
        def __init__(self, **_):
            pass

        async def connect(self):
            return self

        async def call(self, message):
            if message.member == "GetConnectionByUuid":
                return Reply(MessageType.METHOD_RETURN, ["/c/1"])
            if message.member == "GetSettings":
                security = {"key-mgmt": Variant("s", "wpa-psk")}
                return Reply(MessageType.METHOD_RETURN, [{"802-11-wireless-security": security}])
            sent.append(message.member)
            if failure == "raises":
                raise Exception("hunter2secret")
            return Reply(MessageType.ERROR, ["hunter2secret"], "org.example.Error.Invalid")

        def disconnect(self):
            pass

    # the whole module: the real one cannot be imported on Windows
    monkeypatch.setitem(sys.modules, "dbus_fast.aio", SimpleNamespace(MessageBus=FailingBus))
    pi = Pi()
    nm = Nmcli(run=pi)
    for call in (nm.add("x", "hunter2secret", True), nm.set_hotspot_password("hunter2secret"),
                 nm.set_password(HOME, "hunter2secret")):
        with pytest.raises(NmError) as caught:
            await call
        assert "hunter2secret" not in str(caught.value)
        assert "hunter2secret" not in "".join(traceback.format_exception(caught.value))
    assert sent == ["AddConnection", "AddConnection", "Update"]
    assert "hunter2secret" not in repr(pi.seen)


async def test_fake_join_needs_the_right_password():
    nm = FakeNm()
    nm.visible, nm.passwords = {"Camp": 70}, {"Camp": "right-one"}
    uuid = await nm.add("Camp", "wrong-one", True)
    assert await nm.activate(uuid, 90) is False
    assert (await nm.link()).state == "disconnected"
    await nm.set_password(uuid, "right-one")
    assert await nm.activate(uuid, 90) is True
    link = await nm.link()
    assert (link.state, link.uuid, link.ssid, link.signal) == ("connected", uuid, "Camp", 70)
    assert link.addresses
    del nm.visible["Camp"]                                 # out of range
    assert (await nm.link()).state == "disconnected"
    assert await nm.activate(uuid, 90) is False


async def test_fake_hides_passwords_in_calls():
    nm = FakeNm()
    uuid = await nm.add("Camp", "hunter2secret", True)
    await nm.set_password(uuid, "hunter2secret")
    await nm.set_hotspot_password("hunter2secret")
    await nm.set_hotspot_password("")
    assert "hunter2secret" not in repr(nm.calls)
    assert nm.calls[0] == ("add", "Camp", "***", True)
    assert nm.calls[-1] == ("set_hotspot_password", "")


async def test_fake_hotspot():
    nm = FakeNm()
    nm.clients = 2
    assert await nm.hotspot_clients() == 0
    await nm.hotspot_up("camperpi")
    assert (await nm.link()).state == "hotspot" and await nm.hotspot_clients() == 2
    assert await nm.profiles() == []
    nm.scans_while_hotspot = False
    with pytest.raises(NmError):
        await nm.scan()
    await nm.hotspot_down()
    assert await nm.scan() == []


async def test_fake_states_and_failures():
    nm = FakeNm()
    nm.blocked = True
    assert (await nm.link()).state == "blocked"
    nm.missing = True
    assert (await nm.link()).state == "missing"
    nm.fail = {"link"}
    with pytest.raises(NmError):
        await nm.link()
    await nm.hold_autoconnect(True)
    assert nm.held and nm.calls[-1] == ("hold_autoconnect", True)
