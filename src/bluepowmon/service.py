"""The service: runs a monitor per device, and what they share.

Every battery and charger has a DeviceMonitor (monitor.py) with a loop of its own.
Beside them run a delivery loop (alerts out, old readings pruned, dead-man ping)
and a heartbeat for systemd. All timers use the injected monotonic clock; the wall
clock only stamps readings and events. The Store is used from the event-loop
thread only.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import socket
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from typing import cast

import httpx

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config
from bluepowmon.delivery import Delivery
from bluepowmon.drivers import BatteryDriver, ChargerDriver, Driver
from bluepowmon.monitor import (
    DRIVER_TIMEOUT_S,
    POLL_CALLS,
    BatteryMonitor,
    ChargerMonitor,
    DeviceMonitor,
    Runtime,
    Stages,
    wait_first,
)
from bluepowmon.notify import (
    HTTP_TIMEOUT_S,
    Dispatcher,
    LogNotifier,
    Notifier,
    NtfyNotifier,
    deadman_ping,
)
from bluepowmon.radio import Radio
from bluepowmon.store import Store

log = logging.getLogger(__name__)

PRUNE_EVERY_S = 3600
INTERNAL_ERROR_AFTER = 3  # consecutive failures of one poll stage raise internal_error
INTERNAL_ERROR_KEY = "internal_error"
# systemd is told every HEARTBEAT_S that all is well. While starting and stopping,
# which take longer the more devices there are, each heartbeat also asks for
# EXTEND_S more, so the limits in deploy/bluepowmon.service fit any number of
# devices (tests/test_deploy.py).
HEARTBEAT_S = 30
EXTEND_S = 180
STALL_MARGIN_S = 60
DELIVERY_END_S = 60  # at shutdown, for the delivery round in progress and for the last one


def _send_unix(addr: str, data: bytes) -> None:
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        raise OSError("AF_UNIX not supported here")
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.sendto(data, addr)


def sd_notify(
    message: str,
    env: Mapping[str, str] | None = None,
    send: Callable[[str, bytes], None] = _send_unix,
) -> bool:
    """Send a systemd notification if $NOTIFY_SOCKET is set; else do nothing."""
    addr = (os.environ if env is None else env).get("NOTIFY_SOCKET", "")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]  # abstract namespace
    try:
        send(addr, message.encode())
    except OSError as exc:
        log.debug("sd_notify failed: %r", exc)
        return False
    return True


def build_dispatcher(
    cfg: Config, store: Store, http: httpx.AsyncClient,
    wall: Callable[[], float] = time.time,
    mono: Callable[[], float] = time.monotonic,
) -> Dispatcher:
    notifiers: list[Notifier] = [LogNotifier()]
    if cfg.notify.ntfy_url:
        notifiers.append(NtfyNotifier(cfg.notify.ntfy_url, cfg.notify.ntfy_token, client=http))
    return Dispatcher(store, notifiers, wall=wall, mono=mono)


class Service:
    def __init__(
        self,
        cfg: Config,
        drivers: Mapping[str, Driver],
        store: Store,
        dispatcher: Dispatcher,
        mono: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        http: httpx.AsyncClient | None = None,
        driver_timeout_s: float = DRIVER_TIMEOUT_S,
    ) -> None:
        """drivers: one per enabled device, by device name."""
        self._cfg = cfg
        self._store = store
        self._mono = mono
        self._wall = wall
        self._sleep = sleep
        self._http = http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        self.delivery = Delivery(dispatcher, mono)
        self._rt = Runtime(
            store=store, post=self.delivery.post, radio=Radio(cfg.poll.max_parallel),
            poll=cfg.poll, urgent_repeat_s=cfg.notify.urgent_repeat_s, mono=mono, wall=wall,
            sleep=sleep, driver_timeout_s=driver_timeout_s)
        # every enabled device by name, batteries first
        self.devices: dict[str, DeviceMonitor] = {}
        batteries, chargers = cfg.enabled("battery"), cfg.enabled("charger")
        for d in batteries:
            self.devices[d.name] = BatteryMonitor(
                d, cast(BatteryDriver, drivers[d.name]), self._rt, len(batteries) > 1)
        for d in chargers:
            self.devices[d.name] = ChargerMonitor(
                d, cast(ChargerDriver, drivers[d.name]), self._rt, len(chargers) > 1,
                battery=cast("BatteryMonitor | None", self.devices.get(d.battery)))
        self.stages = Stages()
        self._tasks: dict[str, asyncio.Task] = {}  # the loop of each device
        self._delivering: asyncio.Task | None = None
        self._dispatcher = dispatcher
        self._delivered_at = mono()  # when the last delivery round ended
        self._pruned_at: float | None = None
        self._deadman_at: float | None = None
        self._internal_sent_at: float | None = None  # internal_error active since/last repeat
        self._stalled: frozenset[str] = frozenset()  # as last logged

    @property
    def batteries(self) -> list[BatteryMonitor]:
        return [m for m in self.devices.values() if isinstance(m, BatteryMonitor)]

    @property
    def chargers(self) -> list[ChargerMonitor]:
        return [m for m in self.devices.values() if isinstance(m, ChargerMonitor)]

    async def poll_once(self) -> None:
        """Every device once, one after the other, then one delivery round
        (run() does all of this in parallel)."""
        for monitor in [*self.chargers, *self.batteries]:
            await monitor.poll()
        await self.deliver()

    # --- delivery and housekeeping ---------------------------------------------

    async def deliver(self) -> None:
        """One round of everything that is not about a single device."""
        mono, wall = self._mono(), self._wall()
        with self.stages.stage("prune"):
            if self._pruned_at is None or mono - self._pruned_at >= PRUNE_EVERY_S:
                self._pruned_at = mono
                self._store.prune(wall, keep_days=self._cfg.keep_days)
        self.delivery.start_round()
        with self.stages.stage("enqueue"):
            await self.delivery.push()
        internal = self._internal_error_event(mono, wall)
        if internal is not None:
            self.delivery.post([internal])
            try:
                await self.delivery.push()  # sent directly if it cannot be queued
            except Exception:
                log.warning("internal_error could not be queued")
        with self.stages.stage("flush"):
            await self.delivery.flush(mono)
        with self.stages.stage("dead-man"):
            await self._deadman(mono)

    def _failing(self) -> tuple[str, BaseException] | None:
        """A stage that has failed INTERNAL_ERROR_AFTER times in a row."""
        owners = [*((f"{m.name} " if len(self.devices) > 1 else "", m.stages)
                    for m in self.devices.values()), ("", self.stages)]
        for owner, stages in owners:
            for name, count in stages.failures.items():
                if count >= INTERNAL_ERROR_AFTER:
                    return owner + name, stages.errors[name]
        return None

    def _internal_error_event(self, mono: float, wall: float) -> AlertEvent | None:
        """internal_error, built here rather than in the alert engine: raised when
        a stage has failed INTERNAL_ERROR_AFTER polls in a row, repeated while
        any stage still has, cleared when none has."""
        failing = self._failing()
        if failing is None:
            if self._internal_sent_at is None:
                return None
            self._internal_sent_at = None
            return AlertEvent(wall=wall, key=INTERNAL_ERROR_KEY, tier=Tier.URGENT,
                              kind="cleared", message="Cleared: internal error")
        if self._internal_sent_at is None:
            kind = "raised"
        elif mono - self._internal_sent_at >= self._cfg.notify.urgent_repeat_s:
            kind = "repeat"
        else:
            return None
        self._internal_sent_at = mono
        name, error = failing
        return AlertEvent(wall=wall, key=INTERNAL_ERROR_KEY, tier=Tier.URGENT, kind=kind,
                          message=f"Internal error in {name}: {error!r}")

    async def _deadman(self, mono: float) -> None:
        cfg = self._cfg.notify
        if not cfg.deadman_url or self._any_stalled():
            return  # stalled: silence is the alarm
        if self._deadman_at is not None and mono - self._deadman_at < cfg.deadman_interval_s:
            return
        self._deadman_at = mono
        url = cfg.deadman_url
        if cfg.deadman_fail_suffix and self.delivery.lost(mono, cfg.deadman_fail_after_s):
            url += cfg.deadman_fail_suffix
        await deadman_ping(url, self._http)

    # --- loops -------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        """Poll every device until stop is set. Polls and deliveries in progress go
        on; shutdown() waits for them."""
        now = self._delivered_at = self._mono()
        for name, monitor in self.devices.items():
            monitor.progress_at = now
            self._tasks[name] = asyncio.create_task(monitor.loop(stop), name=f"poll {name}")
        self._delivering = asyncio.create_task(self._delivery_loop(stop))
        beat = asyncio.create_task(self._heartbeat(stop))
        try:
            await stop.wait()
        finally:
            stop.set()  # also when cancelled: the loops end after their round
            await asyncio.gather(beat, return_exceptions=True)

    async def _delivery_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.delivery.wake.clear()
            await self.deliver()
            self._delivered_at = self._mono()
            await wait_first(self._sleep(self._cfg.poll.interval_s), stop, self.delivery.wake)

    async def _heartbeat(self, stop: asyncio.Event) -> None:
        ready = False
        while not stop.is_set():
            if not ready and all(m.polled for m in self.devices.values()):
                ready = True
                sd_notify("READY=1")
            if not self._any_stalled():
                sd_notify("WATCHDOG=1")
                if not ready:
                    sd_notify(f"EXTEND_TIMEOUT_USEC={EXTEND_S * 1_000_000}")
            await wait_first(self._sleep(HEARTBEAT_S), stop)

    def stall_after_s(self) -> float:
        """Longest time between two finished polls of a device when everything
        that can hang does: the interval, the wait for a turn on the radio behind
        all other devices, and its own poll."""
        monitors = self.devices.values()
        turns = math.ceil(len(self.devices) / self._cfg.poll.max_parallel)
        shared = max(Counter(m.device.config.address.upper() for m in monitors).values(),
                     default=1)
        poll_s = POLL_CALLS * self._rt.driver_timeout_s
        return self._cfg.poll.interval_s + turns * shared * poll_s + STALL_MARGIN_S

    def _any_stalled(self) -> bool:
        """A device loop or the delivery loop that has ended or got stuck, which
        only a fault in this program can cause. The watchdog then restarts the service."""
        mono, limit = self._mono(), self.stall_after_s()
        stalled = frozenset(
            name for name, m in self.devices.items()
            if mono - m.progress_at > limit or (name in self._tasks and self._tasks[name].done()))
        delivered = max(self._delivered_at, self._dispatcher.active_at)
        if self._delivering is not None and (
                self._delivering.done() or mono - delivered > limit):
            stalled |= {"alert delivery"}
        if stalled and stalled != self._stalled:
            log.error("not running: %s", ", ".join(sorted(stalled)))
        self._stalled = stalled
        return bool(stalled)

    # --- shutdown ------------------------------------------------------------------

    async def shutdown(self) -> None:
        """Charge on for every battery that is warm (honours allow_writes), then
        end the chargers, deliver what is queued and close everything."""
        beat = asyncio.create_task(self._stopping_heartbeat())
        try:
            # all batteries at once, each after its own poll in progress
            await self._each("shutdown", [(b.name, b.shutdown()) for b in self.batteries])
            # the batteries are safe first; only then wait for the chargers
            await self._end(set(self._tasks.values()), 2 * self._rt.driver_timeout_s)
            if self._delivering is not None:
                await self._end({self._delivering}, DELIVERY_END_S)
            await self._each("close", [(m.name, m.close()) for m in self.devices.values()])
            with self.stages.stage("flush"):
                await asyncio.wait_for(
                    self.delivery.flush(self._mono()), DELIVERY_END_S)  # the rest is kept
            with self.stages.stage("close http"):
                await asyncio.wait_for(self._http.aclose(), HTTP_TIMEOUT_S)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

    @staticmethod
    async def _each(what: str, work: list[tuple[str, Awaitable[None]]]) -> None:
        """Run for all devices in parallel; one failing does not stop the others."""
        results = await asyncio.gather(*(w for _, w in work), return_exceptions=True)
        for (name, _), result in zip(work, results, strict=True):
            if isinstance(result, Exception):
                log.error("%s of %s failed: %r", what, name, result)

    @staticmethod
    async def _end(tasks: set[asyncio.Task], timeout: float) -> None:
        """Let loops finish their round in progress, then cancel them. For a charger
        that is time for a reading and a settings read: breaking off a connection may
        make its module hang."""
        if not tasks:
            return
        _, running = await asyncio.wait(tasks, timeout=timeout)
        for task in running:
            task.cancel()
        if running:
            await asyncio.wait(running, timeout=1.0)

    async def _stopping_heartbeat(self) -> None:
        """Keep systemd from killing the service before the last battery is safe.
        Every step of shutdown() is bounded, so this ends."""
        while True:
            sd_notify("WATCHDOG=1")
            sd_notify(f"EXTEND_TIMEOUT_USEC={EXTEND_S * 1_000_000}")
            await asyncio.sleep(HEARTBEAT_S)
