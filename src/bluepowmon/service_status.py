"""What is wrong with the service itself, for the status that the page and MCP show.

It is worked out here, so that neither of them needs rules of its own. Each message is a
whole sentence to be shown as it is. docs/mcp.md describes the fields.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar

from bluepowmon.alerts import Tier
from bluepowmon.recovery import duration
from bluepowmon.service import DATABASE_KEY

if TYPE_CHECKING:
    from bluepowmon.service import Service

log = logging.getLogger(__name__)

ALERTS_WAIT_S = 600  # an alert that has waited longer is a fault
DROPPED_S = 86400  # for so long, one that the server refused for good is a fault
CLOCK_S = 600  # after a start or a jump it takes 5 minutes to trust the clock (clock.py)
REPAIRED_S = 7 * 86400  # for so long, a database that was replaced is a fault

T = TypeVar("T")

# What a part is about, for the owner, by the first word of its name. One that is not here
# is called by its name
_LABELS = {
    "alerts_as_faults": "alerts", "backup": "backups", "bluetooth": "Bluetooth",
    "bluetooth_summary": "Bluetooth", "delivery": "sending of alerts",
    "alerts_waiting": "sending of alerts", "alerts_dropped": "sending of alerts",
    "dead_man": "dead-man pings", "dead_man_fault": "dead-man pings",
    "database_note": "database", "database_replacing": "database",
    "database_repaired": "database", "clock_trusted": "clock",
    "internal_error": "errors in the service", "summaries_failing": "hourly summaries",
    "options_unread": "saved options"}


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class Parts:
    """Makes the parts of one status, each on its own: the status must be there above all
    when something is wrong."""

    def __init__(self, known: set[str]) -> None:
        """known: the parts that failed last time, so that each is logged only once.
        A name must not be used twice in a status, or one part would clear the other."""
        self._known = known
        self.failed: list[str] = []

    def get(self, name: str, make: Callable[[], T], otherwise: T) -> T:
        try:
            found = make()
        except Exception:
            if name not in self._known:
                log.warning("status: the part %r could not be made", name, exc_info=True)
            self._known.add(name)
            self.failed.append(name)
            return otherwise
        self._known.discard(name)
        return found


def _fault(key: str, tier: Tier, message: str, since: str | None) -> dict[str, Any]:
    return {"key": key, "tier": tier.value, "message": message, "since": since}


def _last_try(reason: str | None) -> str:
    return f". The last try failed: {reason}" if reason else ""


def service_status(
    service: Service, parts: Parts, alerts: list[dict[str, str]],
    backup: dict[str, Any] | None, bluetooth: dict[str, Any] | None,
    internal_error: Callable[[str, BaseException], str],
) -> dict[str, Any]:
    """alerts, backup, bluetooth: as the status has them, so that this cannot disagree.
    internal_error: what may be said about the error of a stage. Asks no device, and reads
    nothing from the disk."""

    def ago(age_s: float) -> str | None:
        """By the monotonic clock, so also right after the wall clock was set."""
        return iso(service.now() - age_s)

    def delivery() -> dict[str, Any]:
        ages, failure = service.delivery.waiting(service.clock_trusted), service.last_failure
        return {"waiting": len(ages),
                "oldest_age_s": round(max(ages), 1) if ages else None,
                "last_failure": failure and {"time": iso(failure[0]), "reason": failure[1]}}

    def dead_man() -> dict[str, Any]:
        found = service.dead_man()
        return {"configured": found["configured"], "working": found["working"],
                "last_ok": None if found["ok_age_s"] is None else ago(found["ok_age_s"])}

    def database() -> dict[str, Any]:
        made, last = backup or {}, None
        if made.get("last_failed") is not None:  # only there if it is the last one
            last = {"time": made["last_failed"], "good": False, "detail": made["error"]}
        elif made.get("last_good") is not None:
            last = {"time": made["last_good"], "good": True, "detail": None}
        restored = made.get("restored")
        return {"in_memory": service.in_memory, "last_backup": last,
                "repaired": restored and restored["at"]}

    def adapter() -> dict[str, Any] | None:
        return bluetooth and {
            "silent_s": bluetooth["silent_s"],
            "last_step": bluetooth["last"] and bluetooth["last"]["step"]}

    def failing_stage() -> dict[str, Any] | None:
        failing = service.failing()
        if failing is None:
            return None
        return _fault("internal_error", Tier.URGENT,
                      internal_error(failing.stage, failing.error), ago(failing.age_s))

    def alerts_waiting() -> dict[str, Any] | None:
        ages = service.delivery.waiting(service.clock_trusted)
        if not ages or max(ages) <= ALERTS_WAIT_S:
            return None
        many, time = len(ages) > 1, duration(max(ages))
        return _fault(
            "alerts_waiting", Tier.WARNING,
            (f"{len(ages)} alerts are waiting to be sent, the oldest for {time}" if many else
             f"1 alert is waiting to be sent, for {time} now")
            + _last_try(service.failure_within(max(ages))), ago(max(ages)))

    def alerts_dropped() -> dict[str, Any] | None:
        dropped = service.last_drop()
        if dropped is None or dropped[0] > DROPPED_S:
            return None
        return _fault(
            "alerts_dropped", Tier.WARNING,
            f"The server for alerts refused one for good ({dropped[1]}), so it was not "
            "delivered. Check the ntfy settings in the config file", ago(dropped[0]))

    def pings() -> dict[str, Any] | None:
        found = service.dead_man()
        if not found["overdue"]:
            return None
        return _fault(
            "dead_man", Tier.WARNING,
            f"No dead-man ping has got through for {duration(found['silent_s'])}, so the "
            f"service that waits for them may report this one as down"
            f"{_last_try(found['failure'])}", ago(found["silent_s"]))

    def clock() -> dict[str, Any] | None:
        untrusted = service.clock_untrusted_s
        if untrusted is None or untrusted <= CLOCK_S:
            return None
        return _fault("clock", Tier.WARNING,  # since when: that clock would have to say
                      "The clock of the Pi is not set; times and calibration are affected", None)

    def summaries() -> dict[str, Any] | None:
        failing = service.summaries_failing
        if not failing:
            return None
        return _fault(  # why is in the status of the device
            "summaries_failing", Tier.WARNING,
            f"The hourly summaries of {', '.join(failing)} cannot be made. Until that works, "
            f"{'their' if len(failing) > 1 else 'its'} old readings are not being removed",
            iso(min(f["since"] for f in failing.values())))

    def replacing() -> dict[str, Any] | None:
        away = service.database_away_s
        if away is None or any(a["key"] == DATABASE_KEY for a in alerts):
            return None
        options = (". The mode and the other options are those of the config file, except those "
                   "changed since") if service.saved_options_due else ""
        return _fault(
            "database_replacing", Tier.URGENT,
            f"History is not being saved: the database cannot be used ({service.database_error}"
            f"). What is recorded meanwhile is only in memory, so a power cut would lose it"
            f"{options}", ago(away))

    def repaired() -> dict[str, Any] | None:
        restored = (backup or {}).get("restored")
        if not restored:
            return None
        at, source = datetime.fromisoformat(restored["at"]).timestamp(), restored["backup"]
        if abs(service.now() - at) >= REPAIRED_S:  # abs: the clock may have been wrong then
            return None
        options = (". The saved mode and options were those of a backup"
                   if restored["saved_options"] else "")
        if source is not None:
            text = (f"The database was replaced by the backup of {source[:10]} {source[11:16]} "
                    "UTC, so readings since then may be missing")
        elif restored["from_backup"] is False:
            was = "file was missing" if restored["kept"] is None else "was damaged"
            text = (f"The database {was} and there was no good backup, so the history "
                    "starts again and earlier readings are missing")
        else:  # None: not known
            by = " by a backup of unknown date" if restored["from_backup"] else ""
            text = f"The database was replaced{by}, so readings may be missing"
        return _fault("database_repaired", Tier.WARNING, text + options, restored["at"])

    def options_unread() -> dict[str, Any] | None:
        unread = service.options_unread_s
        if unread is None:
            lost = service.options_lost
            return None if lost is None else _fault(
                "options_unread", Tier.WARNING, lost, ago(service.options_lost_s))
        waiting = service.waiting_options()
        names = "; ".join(f"{target}: {', '.join(k for t, k in waiting if t == target)}"
                          for target in dict.fromkeys(t for t, _ in waiting))
        text = (
            "The saved options could not be read at the start, and some of them are still not in "
            f"force: {names}. Set each of them, also if the present value is right, or restart "
            "the service, which puts the saved ones in force") if waiting else (
            "The saved options could not be read, so the mode and other options in force may "
            "not be the saved ones. Set the mode, also if it is right, or restart the service, "
            "which reads them again")
        return _fault("options_unread", Tier.WARNING, text, ago(unread))

    out: dict[str, Any] = {
        "delivery": parts.get("delivery", delivery, None),
        "dead_man": parts.get("dead_man", dead_man, None),
        "database": parts.get("database", database, None),
        "bluetooth": parts.get("bluetooth_summary", adapter, None),
        "clock_trusted": parts.get("clock_trusted", lambda: service.clock_trusted, None)}
    faults = parts.get("alerts_as_faults", lambda: [
        {k: a[k] for k in ("key", "tier", "message", "since")} for a in alerts], [])
    makers: dict[str, Callable[[], dict[str, Any] | None]] = {
        "internal_error": failing_stage, "alerts_waiting": alerts_waiting,
        "alerts_dropped": alerts_dropped, "dead_man_fault": pings, "clock": clock,
        "summaries_failing": summaries, "database_replacing": replacing,
        "database_repaired": repaired, "options_unread": options_unread}
    for name, make in makers.items():
        fault = parts.get(name, make, None)
        if fault is not None:
            faults.append(fault)
    if parts.failed:
        names = ", ".join(dict.fromkeys(_LABELS.get(n.split()[0], n) for n in parts.failed))
        faults.append(_fault(
            "status_incomplete", Tier.WARNING,
            f"The status is incomplete, because a part of it could not be made: {names}; see "
            "the service log", None))
    # most urgent first, then the oldest; those of unknown age last
    faults.sort(key=lambda f: (f["tier"] != Tier.URGENT.value, f["since"] is None,
                               f["since"] or ""))
    return {"faults": faults, **out}
