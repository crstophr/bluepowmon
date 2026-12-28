"""Restarts Bluetooth when no device gives a reading any more, step by step.

``Recovery`` says which step is due and when. ``Restarter`` looks once a minute, decides
whether the adapter can be to blame at all, and does the step while nothing else uses the
radio. Not tried on hardware yet.

What is taken as a sign that the adapter or BlueZ is stuck: scans fail or hear nothing at
all, a device is found but gives no reading, or a connection that BlueZ kept cannot be ended.
If the scans hear other devices and only our own are missing, those are out of range or
switched off, and a restart could not bring them back. One poll proves little: a device at
the edge of the range is found and then lost. So the signs must last, see ``_Run``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from bluepowmon.adapter import Adapter
from bluepowmon.alerts import FLAP_WINDOW_S, AlertEvent, Tier
from bluepowmon.clock import duration
from bluepowmon.config import BluetoothConfig
from bluepowmon.monitor import DeviceMonitor, Miss, Runtime

if TYPE_CHECKING:
    from bluepowmon.service import Service

log = logging.getLogger(__name__)

CHECK_S = 60
FIRST_S = 900  # without a reading from any device until the first step
STEP_S = 900  # at least this long between two steps
ROUND_PAUSES_S = (3600, 7200, 14400, 21600)  # after the last step of a round; then the last
REBOOT_UPTIME_S = 6 * 3600  # no reboot before; doubled by each one that did not help...
REBOOT_UPTIME_MAX_S = 24 * 3600  # ...up to this
RADIO_WAIT_S = 120.0  # for the device calls in progress to end
COMMAND_LIMIT_S = 60.0
KILL_WAIT_S = 5.0
OUTPUT_CHARS = 500  # of a command's output, in the log
# Longest time for which the radio is closed: the wait for it, ending the sessions
# (monitor.DRIVER_TIMEOUT_S), and a command or switching off and on, with a margin.
PAUSE_MAX_S = 300.0

# Polls of a device in a row that must point at the adapter. If there was one that did not
# since the last reading, they must also be spread over FIRST_S.
SIGNS = 3
ALERT_REPEAT_S = 24 * 3600
# Readings must last for this long until a problem is over. If Bluetooth sticks again before,
# it is the same one: the next step follows, without a new pair of messages.
LASTING_S = FLAP_WINDOW_S
# No reboot if a scan heard any device, ours or another, within this time: Bluetooth works
# then, though perhaps few devices are near.
HEARD_S = 2 * 3600

STATE_KEY = "recovery"
ALERT_KEY = "bluetooth_recovery"
NOTE_KEY = "bluetooth_restart"
TITLE = "Bluetooth not working"
AWAY_TITLE = "No device in reach"
BACK_TITLE = "Bluetooth was stuck"


class Step(Enum):
    POWER = "power"
    COMMAND = "command"
    REBOOT = "reboot"


def _pause(rounds: int) -> float:
    """After so many rounds."""
    return ROUND_PAUSES_S[min(rounds, len(ROUND_PAUSES_S)) - 1]


def _parsed(saved: str) -> dict[str, Any]:
    """A snapshot. Raises if it makes no sense."""
    state = json.loads(saved)
    if type(state) is int:
        state = {"reboots": state, "rounds": 0, "index": 0, "stepped": 0, "count": 0,
                 "urgent_at": None, "boot": None}
    numbers = [state[key] for key in ("reboots", "rounds", "index", "stepped", "count")]
    numbers += [n for n in (state["urgent_at"], state.setdefault("back", None))
                if n is not None]
    if (not all(type(n) is int and n >= 0 for n in numbers)
            or not isinstance(state["boot"], str | None)):
        raise ValueError("not the state of a recovery")
    return state


class Recovery:
    """The order and times of the steps. Has no clock: ``silent_s`` is the time since the
    last good reading of any device, or since the start if no earlier one is known."""

    def __init__(self, command: bool, reboot: bool, saved: str | None = None,
                 since_boot_s: float = 0.0, boot_id: str | None = None,
                 silent_from: float | None = None) -> None:
        """saved: the snapshot of an earlier run. This one, which begins since_boot_s after the
        boot with boot_id, goes on from there, unless the Pi has been restarted in between:
        then only the number of reboots counts. But what was
        heard before is not known any more: a reboot that was next is left out, and one later
        in the round comes no sooner than in a first round.
        silent_from: when the present silence began, if that was in an earlier run of this boot,
        in seconds since the boot."""
        if silent_from is None:
            silent_from = since_boot_s
        # each step with its time in the round
        self._steps = [(0, Step.POWER)]
        if command:
            self._steps.append((STEP_S, Step.COMMAND))
        if reboot:
            self._steps.append((2 * STEP_S, Step.REBOOT))
        self._boot_id = boot_id
        self._start_over()
        # not in a silence of less than this
        self._reboot_after = since_boot_s - silent_from + FIRST_S + 2 * STEP_S
        self.unread = False  # what was saved makes no sense
        self.reboots = 0  # see snapshot
        state = {}
        if saved is not None:
            try:
                state = _parsed(saved)
                self.reboots = state["reboots"]
            except (ValueError, TypeError, KeyError, RecursionError):
                self.reboots, self.unread = 10, True  # there may have been many
        back = state.get("back")
        if back is not None and state["boot"] == boot_id and back <= since_boot_s:
            self.restored, self.back_at = True, back
        # without an id the time since the boot has to do
        if state and (state["rounds"] or state["index"]) and state["boot"] == boot_id and (
                state["stepped"] <= since_boot_s):
            rounds, index, stepped = state["rounds"], state["index"], state["stepped"]
            self.restored, self.count = True, max(1, state["count"])
            self.urgent_at = state["urgent_at"]
            self._rounds, self._index, self._began = rounds, index, FIRST_S
            self._stepped, self._stepped_boot = stepped - silent_from, stepped
            if index and self._steps[index:index + 1] != [(STEP_S, Step.COMMAND)]:
                self._end_round()
            else:
                self._due = max(FIRST_S, self._stepped + (STEP_S if index else _pause(rounds)))

    def _start_over(self) -> None:
        self._index = self._rounds = 0
        self._began = self._stepped = 0.0
        self._stepped_boot = 0.0  # the same as _stepped, in seconds since the boot
        self._due: float = FIRST_S
        self._reboot_after: float = 0
        self.count = 0  # steps in this problem, also of earlier runs
        self.restored = False  # there were some in an earlier run
        # when the alert was last sent as urgent, in seconds since the boot; for the caller
        self.urgent_at: float | None = None
        # when readings came back after a step, in seconds since the boot, if there was no
        # silence of FIRST_S since
        self.back_at: float | None = None

    def due(self, silent_s: float) -> bool:
        return silent_s >= self._due

    def next(self, silent_s: float, since_boot_s: float,
             may_reboot: bool = True) -> Step | None:
        """The step to do now, if any; it then counts as done."""
        if not self.due(silent_s):
            return None
        _, step = self._steps[self._index]
        if self._index == 0:
            self._began = silent_s
        self._stepped, self._stepped_boot = silent_s, since_boot_s
        self._index += 1
        if self._index < len(self._steps):
            # a step can be late, and the next one needs time to show whether it helped
            offset, following = self._steps[self._index]
            self._due = max(self._began + offset, silent_s + STEP_S,
                            self._reboot_after if following is Step.REBOOT else 0)
        else:
            self._end_round()
        if step is Step.REBOOT:
            if not may_reboot or since_boot_s < min(REBOOT_UPTIME_S * 2**min(self.reboots, 10),
                                                    REBOOT_UPTIME_MAX_S):
                return None  # its turn comes again in the next round
            self.reboots += 1
        self.count += 1
        return step

    def _end_round(self) -> None:
        self._index = 0
        self._rounds += 1
        self._due = max(FIRST_S, self._stepped + _pause(self._rounds))

    def away(self) -> None:
        """The devices are out of range, so there is nothing to cure. A round that has begun
        ends; the next one keeps its distance, as this can come and go."""
        if self._index > 0:
            self._end_round()

    def readings_back(self, at: float) -> None:
        """There was a reading, at so many seconds since the boot, but they have not lasted
        yet. The next silence counts from it and goes on with the next step. The pause after
        the last one is the shortest again, as the steps help, if only for a while."""
        if self.back_at is None:
            self.back_at = at
            self._rounds = 1 if self._rounds and not self._index else 0
        self._stepped = self._stepped_boot - at
        self._began, self._reboot_after = FIRST_S, 0
        pause = STEP_S if self._index else _pause(1) if self._rounds else 0
        self._due = max(FIRST_S, self._stepped + pause)

    def relapse(self) -> None:
        """The readings did not last."""
        self.back_at = None

    def lasted(self) -> None:
        """The readings have: the problem is over."""
        self.reboots = 0
        self._start_over()

    @property
    def begun(self) -> bool:
        """There was a step in this problem, in this run or an earlier one."""
        return self._index > 0 or self._rounds > 0 or self.reboots > 0

    def snapshot(self) -> str:
        """The reboots since readings last lasted; if there were steps, or readings are back,
        also the rounds that have ended, the steps in the present one and in all, when the
        last was, in s since the boot, urgent_at, back_at, and the id of the boot."""
        if not self._rounds and not self._index and self.back_at is None:
            return str(self.reboots)
        return json.dumps({
            "reboots": self.reboots, "rounds": self._rounds, "index": self._index,
            "stepped": int(self._stepped_boot), "count": self.count,
            "urgent_at": None if self.urgent_at is None else int(self.urgent_at),
            "back": None if self.back_at is None else int(self.back_at),
            "boot": self._boot_id})


async def run_command(
    command: Sequence[str], sleep: Callable[[float], Awaitable[None]],
    start: Callable[..., Awaitable[Any]] = asyncio.create_subprocess_exec,
) -> tuple[int | None, str]:
    """Run it without a shell. Its exit status, None if it was ended because it took longer
    than COMMAND_LIMIT_S, and the end of its output. Raises if it cannot be started."""
    process = await start(*command, stdin=asyncio.subprocess.DEVNULL,
                          stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    tail = bytearray()

    async def follow() -> None:
        while chunk := await process.stdout.read(4096):
            tail.extend(chunk)
            del tail[:-4 * OUTPUT_CHARS]
        await process.wait()

    waits = [asyncio.ensure_future(follow()), asyncio.ensure_future(sleep(COMMAND_LIMIT_S))]
    status = None
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        status = process.returncode
    finally:  # also when cancelled: nothing is left running
        for w in waits:
            w.cancel()
        await asyncio.gather(*waits, return_exceptions=True)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(KILL_WAIT_S):
                    await process.wait()
    return status, tail.decode(errors="replace")[-OUTPUT_CHARS:].strip()


def _refused(output: str) -> bool:
    """What systemctl says if polkit does not allow it."""
    text = output.lower()
    return "authentication" in text or "access denied" in text or "not authorized" in text


@dataclass
class _Run:
    """Polls of a device in a row that point at the adapter."""

    reason: str  # of the last one
    first: float  # monotonic; when the first and the last one ended
    last: float
    whole: bool  # so did all since the last reading of any device
    count: int = 1

    @property
    def lasts(self) -> bool:
        return self.count >= SIGNS and (self.whole or self.last - self.first >= FIRST_S)


class Restarter:
    """Does the steps for the service."""

    def __init__(
        self, service: Service, rt: Runtime, cfg: BluetoothConfig, adapter: Adapter,
        saved: str | None,
        start_process: Callable[..., Awaitable[Any]] = asyncio.create_subprocess_exec,
    ) -> None:
        """saved: the state of an earlier run."""
        self._service = service
        self._rt = rt
        self._cfg = cfg
        self._adapter = adapter
        self._start_process = start_process
        self._started = rt.mono()  # counts from the boot
        self._recovery = Recovery(bool(cfg.recovery_command), bool(cfg.reboot_command), saved,
                                  self._started, rt.boot_id, self._silent_from())
        # an earlier run rebooted the Pi, and there have been no lasting readings since
        self._rebooted = self._recovery.reboots > 0 and not self._recovery.unread
        self.pausing = False  # the radio is closed, or about to be
        self._steps = 0  # done since the last reading
        self._saved = saved
        self._tried: Counter[str] = Counter()  # what they were
        self._stepped_at = self._started  # when the last one ended
        self._runs: dict[str, _Run] = {}  # by device
        self._innocent: set[str] = set()  # had a poll that did not point at the adapter...
        self._judged_from: float | None = None  # ...since this answer of any device
        # the last poll of each device said that it is out of range or off, and no signs that
        # last have come since
        self._away = False
        # monotonic; the last poll without a reading in whose scan any device was heard
        self._heard_at: float | None = None
        self._off = False  # Bluetooth may be off, and is to be switched on
        self._last: dict[str, Any] | None = None  # see status
        self._count = 0

    # --- what is the case ----------------------------------------------------------

    def _answered_at(self) -> float | None:
        return max((m.answered_at for m in self._service.devices.values()
                    if m.answered_at is not None), default=None)

    def _silent_from(self) -> float:
        """Until the first answer in this run: what is known from an earlier one."""
        at = self._answered_at()
        if at is not None:
            return at
        return max((m.silent_since for m in self._service.devices.values()),
                   default=self._started)

    def _silent_s(self) -> float:
        return self._rt.mono() - self._silent_from()

    def polled(self, monitor: DeviceMonitor) -> None:
        """For Runtime.polled: judge what this poll gave."""
        answered = self._answered_at()
        if answered != self._judged_from:  # one that reads means that the adapter works
            self._judged_from = answered
            self._runs.clear()
            self._innocent.clear()
            self._away = False
        if monitor.miss is None:
            return
        if monitor.miss in (Miss.AWAY, Miss.NO_READING):
            self._heard_at = self._rt.mono()
        self._judge(monitor)
        if not self._runs:
            self._away = True
        elif self._suspicion() is not None:
            self._away = False

    def _judge(self, monitor: DeviceMonitor) -> None:
        name, now = monitor.name, self._rt.mono()
        reason = monitor.miss.value
        if monitor.miss is Miss.AWAY:
            if not self._adapter.release_failed:
                self._runs.pop(name, None)
                self._innocent.add(name)
                return
            reason = "a connection left over cannot be ended"
        run = self._runs.get(name)
        if run is None:
            self._runs[name] = _Run(reason, now, now, name not in self._innocent)
        else:
            run.reason, run.last = reason, now
            run.count += 1

    def _suspicion(self) -> str | None:
        """Why the adapter is probably to blame for the silence; None if it is not, or that
        is not certain yet."""
        return next((r.reason for r in self._runs.values() if r.lasts), None)

    def _may_reboot(self) -> bool:
        """A device that gave a reading was heard, too."""
        times = [t for t in (self._heard_at, self._answered_at()) if t is not None]
        return not times or self._rt.mono() - max(times) >= HEARD_S

    def _heard_since(self) -> bool:
        """Whether any device was heard in this silence."""
        return (self._heard_at is not None
                and self._heard_at >= (self._answered_at() or self._started))

    def status(self) -> dict[str, Any]:
        """``state``: "ok", "silent" (no device gives a reading, and Bluetooth may be to
        blame: ``reason``, though it can take a while until that is certain enough to do
        something) or "away" (they do not, but other devices are heard). ``steps``:
        what can be tried. ``last``: the last step of this run, None if there was none; its
        ``readings_back`` is whether a reading has come since. ``count``: steps in this run."""
        silent, reason = self._silent_s(), None
        state = "ok"
        if silent >= FIRST_S:
            state = "away" if self._away else "silent"
            if not self._away:
                reason = self._suspicion() or next(
                    (r.reason for r in self._runs.values()), None)
        steps = [Step.POWER, *([Step.COMMAND] if self._cfg.recovery_command else []),
                 *([Step.REBOOT] if self._cfg.reboot_command else [])]
        return {
            "enabled": self._cfg.recover, "state": state, "silent_s": silent, "reason": reason,
            "steps": [s.value for s in steps], "count": self._count,
            "last": None if self._last is None else dict(self._last)}

    # --- once a minute -------------------------------------------------------------

    async def begin(self) -> None:
        """Before the first poll: an earlier run can have been killed after it switched
        Bluetooth off."""
        if self._cfg.recover:
            await self._switch_on()

    async def _switch_on(self) -> bool:
        """Whether it is on; if not, it is tried again at each check. Never raises."""
        try:
            self._off = not await self._adapter.switch_on()
        except Exception:
            log.warning("Bluetooth could not be switched on", exc_info=True)
            self._off = True
        return not self._off

    async def run(self) -> None:
        """Until cancelled. That is safe at any time: Bluetooth is then switched on again,
        and a command is ended."""
        while True:
            await self._rt.sleep(CHECK_S)
            try:
                await self.check()
            except Exception:
                log.exception("the check of Bluetooth failed")

    async def check(self) -> None:
        if not self._cfg.recover or self._service.stopping:
            return
        answered, silent = self._answered_at(), self._silent_s()
        if silent >= FIRST_S:
            if self._recovery.back_at is not None:
                self._recovery.relapse()
                self._save()
        elif answered is not None and answered >= self._stepped_at:
            self._came_back(answered)
        if self._off and await self._switch_on():
            for m in self._service.devices.values():
                m.ask_afresh()
        # while one gives readings, that others are away says nothing
        if self._away and self._recovery.back_at is None:
            self._recovery.away()
        if self._to_show():
            self._show()
        if self._recovery.due(self._silent_s()) and self._suspicion() is not None:
            await self._restart()

    def _to_show(self) -> bool:
        """Whether there is an alert: from the first step on. After steps of an earlier run it
        is there again as soon as this one knows that the silence goes on, and why."""
        return (self._steps > 0 or self._recovery.back_at is not None
                or self._service.alerts.is_active(ALERT_KEY)
                or (self._recovery.restored and self._silent_s() >= FIRST_S
                    and (self._away or self._suspicion() is not None)))

    def _came_back(self, answered: float) -> None:
        """There are readings. The problem is over when they have lasted for LASTING_S."""
        recovery = self._recovery
        if not recovery.begun and recovery.back_at is None:
            return
        if self._steps:
            assert self._last is not None
            self._last["readings_back"] = True
            self._note(f"Readings are back {duration(answered - self._stepped_at)} after "
                       "the last step")
            self._steps = 0
        told = (self._service.alerts.is_active(ALERT_KEY) or recovery.restored
                or self._rebooted)
        if told and (recovery.back_at is None
                     or self._rt.mono() - recovery.back_at < LASTING_S):
            recovery.readings_back(answered)
        else:  # it is over, or nobody has heard of it
            if told and not self._service.alerts.is_active(ALERT_KEY):
                self._show()  # by an earlier run
            self._service.alerts.set(ALERT_KEY, Tier.WARNING, TITLE, None)
            recovery.lasted()
            self._rebooted = False
            self._tried.clear()
        self._save()

    def _show(self) -> None:
        """Raise the alert, or bring it up to date."""
        tried = ", ".join(what if n == 1 else f"{what} ({n} times)"
                          for what, n in self._tried.items())
        silent, before = duration(self._silent_s()), self._recovery.restored
        if before:
            if self._answered_at() is None:
                silent = f"more than {silent}"
            tried += f"{', and ' if tried else ''}steps before the service was restarted"
        elif self._rebooted:
            tried += f"{', and ' if tried else ''}a restart of the Pi before"
        if self._recovery.back_at is not None:
            back = duration(self._rt.mono() - self._recovery.back_at)
            self._service.alerts.set(
                ALERT_KEY, Tier.WARNING, BACK_TITLE,
                f"Readings are back, for {back} so far. This is over when they have lasted for "
                f"{LASTING_S // 3600} hours. Tried: {tried}",
                told=True, urgent_at=self._recovery.urgent_at)
            return
        if self._away:
            self._service.alerts.set(
                ALERT_KEY, Tier.WARNING, AWAY_TITLE,
                f"No reading from any device for {silent}. They seem to be out of range or off: "
                f"other Bluetooth devices are heard. Tried before: {tried}",
                told=before, urgent_at=self._recovery.urgent_at)
            return
        # that run has told about it
        first = self._recovery.count == 1 and not self._rebooted
        self._service.alerts.set(
            ALERT_KEY, Tier.WARNING if first else Tier.URGENT, TITLE,
            f"No device has {'answered' if self._heard_since() else 'been heard'} for {silent}. "
            f"Tried: {tried}", repeat_s=ALERT_REPEAT_S, told=before and first,
            urgent_at=self._recovery.urgent_at)
        sent_at = self._service.alerts.urgent_at(ALERT_KEY)
        if sent_at != self._recovery.urgent_at:  # at most once in ALERT_REPEAT_S
            self._recovery.urgent_at = sent_at
            self._save()

    def _note(self, message: str) -> None:
        self._service.post(AlertEvent(self._rt.wall(), NOTE_KEY, Tier.INFO, "note", message))

    def _save(self, durable: bool = False) -> bool:
        """Whether the state of the recovery is in the database."""
        if self._service.database_error is not None or self._rt.store.in_memory:
            return False
        state = self._recovery.snapshot()
        if state == self._saved and not durable:
            return True  # called at each look while readings are back
        try:
            self._rt.store.set_state(STATE_KEY, state, durable=durable)
            self._saved = state
        except Exception:
            log.warning("the state of the restarts could not be saved", exc_info=True)
            return False
        return True

    # --- the steps -------------------------------------------------------------------

    async def _restart(self) -> None:
        """Do the step that is due, unless something has changed when the radio is free.
        No command is on its way to a device then: each is sent and checked within one turn
        on the radio, or is confirmed by a reading, and there was none for FIRST_S."""
        monitors = list(self._service.devices.values())
        began = self._rt.mono()
        done = False
        self.pausing = True
        try:
            async with self._rt.radio.paused(RADIO_WAIT_S) as free:
                if not free:
                    log.warning("Bluetooth is not restarted now: a device is still being "
                                "talked to")
                    return
                silent, reason = self._silent_s(), self._suspicion()
                if reason is None or self._service.stopping:
                    return
                # the clock counts from the boot
                step = self._recovery.next(silent, self._rt.mono(), self._may_reboot())
                if step is None:
                    return
                if step is not Step.REBOOT:  # which is saved in its own way
                    self._save()  # before it, as it may end this run
                await asyncio.gather(*(m.close() for m in monitors))
                await self._do(step, silent, reason)
                done = True
        finally:
            self.pausing = False
            now = self._rt.mono()
            for m in monitors:  # they could not go on meanwhile
                m.progress_at = min(now, m.progress_at + now - began)
        if done:
            for m in monitors:
                m.ask_afresh()

    async def _do(self, step: Step, silent_s: float, reason: str) -> None:
        why = f"No reading from any device for {duration(silent_s)} ({reason})"
        self._last = {"at": self._rt.wall(), "step": step.value, "reason": reason,
                      "error": None, "readings_back": False}
        self._count += 1
        self._steps += 1
        what, error = "", None
        if step is Step.POWER:
            log.warning("%s: switching Bluetooth off and on", why)
            what = "Bluetooth switched off and on"
            if not await self._adapter.cycle_power():
                what, error = "Bluetooth could not be switched off and on", "see the log"
                self._off = True  # perhaps
        elif step is Step.COMMAND:
            log.warning("%s: running recovery_command", why)
            error = await self._run(self._cfg.recovery_command)
            what = "command run" if error is None else "command failed"
        elif not self._save(durable=True):
            # else it could reboot again and again
            what = "restart of the Pi left out"
            error = "the number of restarts cannot be saved"
        else:
            log.warning("%s: running reboot_command", why)
            what = "restart of the Pi"
            # before it: there may be no time afterwards
            self._tried[what] += 1
            self._note(f"{why}: the Pi is restarted")
            self._show()
            error = await self._run(self._cfg.reboot_command)
            if error is None:
                self._stepped_at = self._rt.mono()
                return
            self._tried[what] -= 1
            self._tried = +self._tried
            what = "restart of the Pi failed"
        self._last["error"] = error
        self._stepped_at = self._rt.mono()
        self._tried[what] += 1
        self._note(f"{why}: {what}" + ("" if error is None else f": {error}"))
        self._show()

    async def _run(self, command: Sequence[str]) -> str | None:
        """What went wrong; the output, which can have anything in it, is only logged."""
        try:
            status, output = await run_command(command, self._rt.sleep, self._start_process)
        except Exception as exc:
            log.warning("command %s could not be started: %r", command[0], exc)
            return "it could not be started, see the log"
        log.log(logging.INFO if status == 0 else logging.WARNING, "command %s: %s; output: %s",
                command[0], "took too long and was ended" if status is None
                else f"exit status {status}", output or "none")
        if status == 0:
            return None
        if status is None:
            return f"it was ended after {COMMAND_LIMIT_S:.0f} s"
        if _refused(output):
            return "not allowed, probably the polkit rule is not installed (docs/bench-setup.md)"
        return f"exit status {status}, see the log"
