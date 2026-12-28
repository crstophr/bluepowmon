import configparser
from pathlib import Path

from bluepowmon.service import EXTEND_S, HEARTBEAT_S

ROOT = Path(__file__).resolve().parent.parent
UNIT = ROOT / "deploy" / "bluepowmon.service"
NET_UNIT = ROOT / "deploy" / "bluepowmon-net.service"


def service_section(path=UNIT):
    p = configparser.ConfigParser(strict=False, interpolation=None)
    p.optionxform = str  # keep systemd's key case
    p.read(path, encoding="utf-8")
    return p["Service"]


# How long starting and stopping take depends on the number of devices, so the
# service asks for more time with every heartbeat. systemd honours that only if
# the first request comes before the unit's own limit, and then expects the next
# one within EXTEND_S. A heartbeat can be late while the disk is slow.

def test_first_heartbeats_come_well_before_the_limits():
    for key in ("TimeoutStartSec", "TimeoutStopSec", "WatchdogSec"):
        assert int(service_section()[key]) >= 5 * HEARTBEAT_S, key


def test_extension_outlasts_several_heartbeats():
    assert EXTEND_S >= 5 * HEARTBEAT_S


def test_unit_can_send_notifications():
    assert service_section()["Type"] == "notify"


def test_unit_does_not_restart_on_config_error():
    assert service_section()["RestartPreventExitStatus"] == "78"


def test_unit_is_sandboxed():
    sec = service_section()
    assert sec["NoNewPrivileges"] == "yes"
    assert sec["ProtectSystem"] == "strict"
    assert sec["ProtectHome"] == "yes"
    assert sec["PrivateTmp"] == "yes"


def test_bluetooth_group_for_bluez_dbus():
    assert "bluetooth" in service_section()["SupplementaryGroups"].split()


def test_gitignore_excludes_fallback_python():
    # bench-setup installs a fallback interpreter in /opt/bluepowmon/python
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/python/" in lines


def test_a_restart_of_bluetooth_does_not_stop_the_service():
    # recovery_command does that; these would take the service down with it
    text = UNIT.read_text(encoding="utf-8")
    for key in ("Requires", "BindsTo", "PartOf", "Requisite"):
        assert f"{key}=" not in text


def test_the_polkit_rule_allows_only_what_the_docs_say():
    rule = (ROOT / "deploy" / "50-bluepowmon.rules").read_text(encoding="utf-8")
    assert 'subject.user != "bluepowmon"' in rule
    assert 'action.lookup("unit") == "bluetooth.service"' in rule
    assert 'action.lookup("verb") == "restart"' in rule
    docs = (ROOT / "docs" / "bench-setup.md").read_text(encoding="utf-8")
    assert rule.split() == docs.split("```js")[1].split("```")[0].split()


def test_unit_limits_memory():
    sec = service_section()
    assert sec["MemoryMax"] == "250M"
    assert sec["MemorySwapMax"] == "0"  # MemoryMax does not count swap
    assert sec["OOMScoreAdjust"] == "-500"


def test_net_unit_is_sandboxed():
    sec = service_section(NET_UNIT)
    assert sec["NoNewPrivileges"] == "yes"
    assert sec["ProtectSystem"] == "strict"
    assert sec["ProtectHome"] == "yes"
    assert sec["PrivateTmp"] == "yes"


def test_net_unit_does_not_restart_on_exit_78():
    assert service_section(NET_UNIT)["RestartPreventExitStatus"] == "78"


def test_net_unit_releases_autoconnect_when_stopped():
    assert "nmcli device set wlan0 autoconnect yes" in service_section(NET_UNIT)["ExecStopPost"]


def test_net_unit_runs_as_root_and_main_unit_does_not():
    assert "User" not in service_section(NET_UNIT)
    assert service_section()["User"] == "bluepowmon"


def test_main_unit_is_unchanged_by_wifi():
    assert "bluepowmon-net" not in UNIT.read_text(encoding="utf-8")


def test_net_unit_watchdog_outlasts_a_join():
    # the watchdog is pinged between steps, and one step can take over 90 s
    assert int(service_section(NET_UNIT)["WatchdogSec"]) >= 180


def test_net_unit_stop_waits_for_a_join_to_end():
    assert int(service_section(NET_UNIT)["TimeoutStopSec"]) >= 200


def test_net_unit_stop_does_not_kill_a_join_under_way():
    # the service gets the signal alone, so its nmcli goes on to the end
    assert service_section(NET_UNIT)["KillMode"] == "mixed"


def test_net_unit_memory_is_limited():
    sec = service_section(NET_UNIT)
    assert sec["MemoryMax"] == "100M"
    assert sec["MemorySwapMax"] == "0"  # MemoryMax does not count swap
