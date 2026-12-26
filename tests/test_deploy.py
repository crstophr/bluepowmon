import configparser
from pathlib import Path

from bluepowmon.config import POLL_INTERVAL_MAX_S
from bluepowmon.notify import HTTP_TIMEOUT_S
from bluepowmon.service import (
    DIRECT_SENDS_PER_POLL,
    DRIVER_TIMEOUT_S,
    SHUTDOWN_RETRY_S,
    SHUTDOWN_WRITE_ATTEMPTS,
)

ROOT = Path(__file__).resolve().parent.parent
UNIT = ROOT / "deploy" / "bluepowmon.service"


def service_section():
    p = configparser.ConfigParser(strict=False, interpolation=None)
    p.optionxform = str  # keep systemd's key case
    p.read(UNIT, encoding="utf-8")
    return p["Service"]


# Worst cases from the service constants. httpx's timeout bounds each phase of
# a request (connect, write, read) separately, so one failed request can take
# about three times HTTP_TIMEOUT_S. Not counted: a run of slow-but-successful
# ntfy sends (not bounded by a count).
HTTP_REQUEST_S = 3 * HTTP_TIMEOUT_S
# one battery poll (the charger has its own loop): cold limits, the daily
# settings read, battery read, one Charge MOS write (each up to
# DRIVER_TIMEOUT_S), then waiting for one charger alert delivery in progress
# (direct sends and a failed flush), then its own direct ntfy sends allowed
# while the database is broken, a failed ntfy flush and a dead-man ping
POLL_WORST_S = (4 * DRIVER_TIMEOUT_S + (DIRECT_SENDS_PER_POLL + 1) * HTTP_REQUEST_S
                + (DIRECT_SENDS_PER_POLL + 2) * HTTP_REQUEST_S)
# shutdown(): one fresh read, the "charge on" tries with sleeps between them,
# then up to DRIVER_TIMEOUT_S (+ 1 s) for the charger poll in progress to end,
# then a failed flush
SHUTDOWN_WORST_S = (
    DRIVER_TIMEOUT_S
    + SHUTDOWN_WRITE_ATTEMPTS * DRIVER_TIMEOUT_S
    + (SHUTDOWN_WRITE_ATTEMPTS - 1) * SHUTDOWN_RETRY_S
    + DRIVER_TIMEOUT_S + 1
    + HTTP_REQUEST_S
)


def test_stop_timeout_covers_poll_in_progress_and_shutdown():
    # SIGTERM only sets the stop event: the poll in progress finishes, then
    # shutdown() runs; systemd must not SIGKILL before the last "charge on" try
    assert int(service_section()["TimeoutStopSec"]) >= POLL_WORST_S + SHUTDOWN_WORST_S


def test_watchdog_outlasts_a_wait_then_a_worst_case_poll():
    # pings follow each poll: the longest allowed interval wait after a quick
    # poll, then a worst-case poll, must not reach WatchdogSec (a kill skips
    # "charge on")
    assert int(service_section()["WatchdogSec"]) > POLL_INTERVAL_MAX_S + POLL_WORST_S


def test_unit_does_not_restart_on_config_error():
    assert service_section()["RestartPreventExitStatus"] == "78"


def test_unit_is_sandboxed():
    sec = service_section()
    assert sec["NoNewPrivileges"] == "yes"
    assert sec["ProtectSystem"] == "strict"
    assert sec["ProtectHome"] == "yes"
    assert sec["PrivateTmp"] == "yes"


def test_start_timeout_covers_first_poll():
    # READY=1 is sent only after the first poll
    assert int(service_section()["TimeoutStartSec"]) >= POLL_WORST_S


def test_bluetooth_group_for_bluez_dbus():
    assert "bluetooth" in service_section()["SupplementaryGroups"].split()


def test_gitignore_excludes_fallback_python():
    # bench-setup installs a fallback interpreter in /opt/bluepowmon/python
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/python/" in lines


def test_poll_budget_values():
    # 4 x 45 s + 5 x 30 s; the unit comments quote these numbers
    assert POLL_WORST_S == 330
    assert SHUTDOWN_WORST_S == 266
