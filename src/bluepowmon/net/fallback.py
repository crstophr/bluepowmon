"""The rules that keep the Pi reachable over Wi-Fi, one ``tick()`` at a time.

With a saved network in range the Pi is on it, without one it runs its own hotspot,
and it returns by itself. The reasons are in
docs/superpowers/specs/2026-12-27-wifi-fallback-design.md.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from .config import WifiConfig, as_ssid, write_json
from .nm import HOTSPOT_ID, Link, NetworkManager, Profile, Seen

log = logging.getLogger(__name__)

TICK_S = 5
JOIN_TIMEOUT_S = 90
REQUEST_DELAY_S = 3  # so that the answer to the request gets out first
BACKOFF_S = 300
BACKOFF_MAX_S = 3600
HOTSPOT_RETRY_S = 60
AUTOCONNECT_RETRY_S = 60

NOT_JOINED = "could not join: password refused or signal too weak"
NOT_KEPT = "joined, but nobody confirmed"
DROPPED = "joined, but the network dropped soon after"
_NOT_SAVED = "could not join: the network is no longer saved"
_NO_ANSWER = "could not join: NetworkManager did not answer"
_BLOCKED = "could not join: Wi-Fi is blocked"
_NO_WIFI = "could not join: there is no Wi-Fi device"
_MODE_HOTSPOT = "could not join: the mode is hotspot only"
_MODE_OFF = "could not join: the mode is off"

_NOWHERE = Link("disconnected", "", "", (), None)


class Busy(Exception):
    """Another join or hotspot restart is under way."""


@dataclass(frozen=True)
class _Request:
    uuid: str  # "" = restart the hotspot
    trial: bool
    due: float


@dataclass(frozen=True)
class _Trial:
    uuid: str
    ssid: str
    origin: str  # where to go back to: a uuid, HOTSPOT_ID, or "" = nowhere
    until: float


@dataclass
class _Connection:
    """The connection there is now. A drop before it is proven is a failed join."""
    uuid: str
    ssid: str
    since: float
    proven: bool = False  # it has held for hotspot_after_s


class Fallback:
    """``tick`` must not run twice at a time; the other methods may be called during one."""

    def __init__(self, nm: NetworkManager, config: Callable[[], WifiConfig],
                 clock: Callable[[], float], state_path: Path) -> None:
        self._nm = nm
        self._config = config
        self._clock = clock  # monotonic: the Pi has no clock battery
        self._path = state_path

        # in the state file
        self._kept: set[str] = set()
        self._last_join: dict | None = None
        self._held = False  # NetworkManager's autoconnect is held, or may be
        self._trial: _Trial | None = None  # without its time and ssid
        self._autoconnect: dict[str, bool] = {}  # changes still to be made
        self._written: dict | None = None

        # what the last tick found
        self._phase = "searching"
        self._link = _NOWHERE
        self._clients: int | None = 0  # None = could not be counted
        self._in_range: list[str] = []
        self._problem = ""
        self._faults: list[str] = []  # of the tick under way
        self._logged = ""

        self._connected_at = clock()  # last proven connection, or the start
        self._connection: _Connection | None = None
        self._checked_at: float | None = None  # None = check at the next chance
        self._candidate_since: dict[str, float] = {}  # uuid -> first of the checks in a row
        self._backoff: dict[str, tuple[float, float]] = {}  # uuid -> how long, until when
        # uuid -> when a change in _autoconnect last failed, and how
        self._autoconnect_failed: dict[str, tuple[float, Exception]] = {}
        self._hold_works = False  # the hold was applied, not only recorded
        self._request: _Request | None = None
        self._moving = False  # a join, a way back or a hotspot restart is under way
        self._resuming = False  # the trial is from the state file, still to be looked at
        # uuid and origin of a trial request that just failed, but may have worked after all
        self._unconfirmed: tuple[str, str] | None = None
        self._hotspot_failed: tuple[float, Exception] | None = None  # the last try, and when

    # for the service

    async def start(self) -> None:
        self._read()
        self._connected_at = self._clock()
        await self._release()  # left over from a crash
        if self._resuming:
            try:
                self._link = await self._nm.link()
                await self._resume_trial()
            except Exception as error:  # the first tick that gets an answer does it
                self._fault(error)

    async def tick(self) -> None:
        self._faults = []
        try:
            await self._step(self._config())
        except Exception as error:
            self._phase, self._link = "no_answer", _NOWHERE
            self._fault(error)
        self._problem = "; ".join(dict.fromkeys(self._faults))
        if self._problem and self._problem != self._logged:
            log.warning("Wi-Fi: %s", self._problem)
        if self._problem or self._phase == "joined":
            self._logged = self._problem

    async def stop(self) -> None:
        self._autoconnect_failed = {}  # the last chance
        await self._apply_autoconnect()
        await self._release()

    # for the page

    def state(self) -> dict:
        trial = self._trial
        return {
            "phase": self._phase,
            "ssid": self._link.ssid,
            "uuid": self._link.uuid,
            "addresses": list(self._link.addresses),
            "signal": self._link.signal,
            "hotspot_clients": self._clients,
            "in_range": list(self._in_range),
            "trial_left_s": max(0, round(trial.until - self._clock())) if trial else None,
            "last_join": dict(self._last_join) if self._last_join else None,
            "problem": self._problem,
        }

    def request_join(self, uuid: str, trial: bool) -> None:
        self._ask(uuid, trial)

    def request_hotspot_restart(self) -> None:
        self._ask("", False)

    def check_free(self) -> None:
        """Busy if a join or hotspot restart could not be requested now."""
        if self._request or self._moving:
            raise Busy("another join or hotspot restart is under way")

    def _ask(self, uuid: str, trial: bool) -> None:
        self.check_free()
        self._request = _Request(uuid, trial, self._clock() + REQUEST_DELAY_S)

    def keep(self) -> bool:
        trial, self._trial = self._trial, None
        if trial is None:
            return False
        self._kept.add(trial.uuid)
        self._want_autoconnect(trial.uuid, True)
        if self._phase == "trial":
            self._phase = "joined"
        self._record_join(trial.ssid)
        return True

    def forget(self, uuid: str) -> None:
        self._backoff.pop(uuid, None)
        if self._unconfirmed and self._unconfirmed[0] == uuid:
            self._unconfirmed = None
        self._kept.discard(uuid)
        self._save()

    def kept(self, uuid: str) -> bool:
        return uuid in self._kept

    def connected_to(self) -> str:
        """The uuid of the network the Pi is on; "" on the hotspot and while joining."""
        return self._link.uuid if self._link.state == "connected" else ""

    def in_use(self, uuid: str) -> bool:
        """True for the network on trial, being joined or about to be."""
        return any(item and item.uuid == uuid for item in (self._request, self._trial)) \
            or (self._moving and self._link.uuid == uuid)

    # the rules

    async def _step(self, cfg: WifiConfig) -> None:
        await self._apply_autoconnect()
        if cfg.mode == "off":
            await self._off()
            return

        self._link = link = await self._nm.link()
        if self._unconfirmed and (link.state not in ("connected", "connecting")
                                  or link.uuid != self._unconfirmed[0]):
            self._unconfirmed = None  # it did fail; a later join is another matter
        if link.state == "hotspot":
            self._hotspot_failed = None  # it came up after all
        if link.state in ("missing", "blocked"):
            missing = link.state == "missing"
            self._phase, self._clients = "no_wifi" if missing else "blocked", 0
            self._connection = None
            self._refuse_request(_NO_WIFI if missing else _BLOCKED)
            return
        self._watch_connection(cfg)
        if self._resuming:
            await self._resume_trial()
        if link.state == "connected" and self._unconfirmed and cfg.mode == "auto":
            # the join worked after all, whatever NetworkManager said
            if self._trial and self._trial.uuid != link.uuid:
                await self._not_kept(self._trial)
            self._record_join(link.ssid)
            self._start_trial(link.uuid, link.ssid, self._unconfirmed[1])
        self._phase = {"connected": "joined", "hotspot": "hotspot"}.get(link.state, "searching")
        if link.state == "connected" and self._trial and self._trial.uuid == link.uuid:
            self._phase = "trial"
        self._clients = await self._count_clients() if link.state == "hotspot" else 0

        if self._request and self._clock() >= self._request.due:
            if cfg.mode == "hotspot" and self._request.uuid:
                self._refuse_request(_MODE_HOTSPOT)
            else:
                await self._do_request()
                return

        if cfg.mode == "hotspot":
            if self._trial:
                await self._not_kept(self._trial)
            await self._keep_hold()
            if link.state != "hotspot":
                await self._hotspot_up()
            return

        if self._trial and await self._check_trial(self._trial):
            return
        if link.state == "connected":
            await self._release()
            self._candidate_since = {}
        elif link.state == "hotspot":
            await self._keep_hold()
            await self._leave_hotspot(cfg)
        elif link.state == "disconnected":
            await self._search(cfg)
        # else NetworkManager is busy joining

    async def _off(self) -> None:
        self._phase, self._clients = "off", 0
        self._trial, self._checked_at, self._connection = None, None, None
        self._unconfirmed = None
        self._resuming = False
        self._save()
        self._refuse_request(_MODE_OFF)
        await self._release()
        self._link = _NOWHERE
        try:
            self._link = await self._nm.link()  # only to know; the page shows it
        except Exception as error:
            self._fault(error)
        if self._link.state == "hotspot" and await self._try(self._nm.hotspot_down()):
            self._link = _NOWHERE

    def _watch_connection(self, cfg: WifiConfig) -> None:
        """Without this, a network that joins and drops all the time keeps the hotspot away."""
        link, before, now = self._link, self._connection, self._clock()
        if before and (link.state, link.uuid) != ("connected", before.uuid):
            self._connection = None
            if not before.proven and link.state != "hotspot":
                self._back_off(before.uuid)
                self._record_join(before.ssid, DROPPED)
        if link.state != "connected":
            return
        if self._connection is None:
            self._connection = _Connection(link.uuid, link.ssid, now)
        if now - self._connection.since >= cfg.hotspot_after_s:
            self._connection.proven = True
        if self._connection.proven:
            self._connected_at = now
            self._backoff.pop(link.uuid, None)

    async def _search(self, cfg: WifiConfig) -> None:
        candidates = await self._check(cfg)
        if candidates:
            await self._join_by_itself(candidates[0], "")
        elif self._clock() - self._connected_at < cfg.hotspot_after_s \
                or not await self._hotspot_up():
            await self._release()  # meanwhile NetworkManager may find something too

    async def _leave_hotspot(self, cfg: WifiConfig) -> None:
        candidates = await self._check(cfg)
        if not candidates:
            return
        self._clients = await self._count_clients()
        if self._clients != 0:
            wait = cfg.switch_with_clients_min * 60
            candidates = [profile for profile in candidates if wait
                          and self._checked_at - self._candidate_since[profile.uuid] >= wait]
        if candidates:
            await self._join_by_itself(candidates[0], HOTSPOT_ID)

    async def _check(self, cfg: WifiConfig) -> list[Profile]:
        """When it is time: scan, and return what may be joined, the strongest first."""
        now = self._clock()
        if self._checked_at is not None and now - self._checked_at < cfg.check_every_s:
            return []
        self._checked_at = now
        before, self._candidate_since = self._candidate_since, {}
        seen = await self._scan()
        if seen is None:
            return []
        profiles = await self._profiles_or_none()
        if profiles is None:
            return []
        signals = {network.ssid: network.signal for network in seen}
        saved = sorted((profile for profile in profiles if profile.ssid in signals),
                       key=lambda profile: -signals[profile.ssid])
        self._in_range = list(dict.fromkeys(profile.ssid for profile in saved))
        candidates = [
            profile for profile in saved
            if self._autoconnect.get(profile.uuid, profile.autoconnect)
            and not self._backing_off(profile.uuid)]
        self._candidate_since = {profile.uuid: before.get(profile.uuid, now)
                                 for profile in candidates}
        return candidates

    async def _scan(self) -> list[Seen] | None:
        try:
            return await self._nm.scan()
        except Exception as error:
            if self._link.state != "hotspot" or await self._count_clients() != 0:
                self._fault(error)
                return None
        # some adapters cannot scan while they are a hotspot
        await self._try(self._nm.hotspot_down())
        try:
            return await self._nm.scan()
        except Exception as error:
            self._fault(error)
            return None
        finally:
            await self._hotspot_up()

    async def _do_request(self) -> None:
        with self._move():
            request, self._request = self._request, None
            if request.uuid:
                await self._requested_join(request)
            elif self._link.state == "hotspot":
                await self._try(self._nm.hotspot_down())
                await self._hotspot_up()

    async def _requested_join(self, request: _Request) -> None:
        self._unconfirmed = None
        profiles = await self._profiles_or_none()
        if profiles is None:
            self._record_join("", _NO_ANSWER)
            return
        profile = next((p for p in profiles if p.uuid == request.uuid), None)
        if profile is None:
            self._record_join("", _NOT_SAVED)
            return
        here = {"hotspot": HOTSPOT_ID, "connected": self._link.uuid}.get(self._link.state, "")
        # a network that nobody confirmed is no place to go back to after another trial
        origin = self._trial.origin if self._trial else here
        if not await self._join(profile, here):
            if request.trial and here != profile.uuid:
                self._unconfirmed = (profile.uuid, origin)
            return
        if request.trial:
            self._start_trial(profile.uuid, profile.ssid, origin)
        else:
            self._trial, self._phase = None, "joined"
            self._save()

    def _start_trial(self, uuid: str, ssid: str, origin: str) -> None:
        self._trial = _Trial(uuid, ssid, origin, self._clock() + self._config().keep_within_s)
        self._phase = "trial"
        self._unconfirmed = None
        self._save()

    async def _resume_trial(self) -> None:
        """After a restart of the service: the whole time again, if the Pi is still there."""
        trial, link = self._trial, self._link
        if trial is None:  # kept in the meantime
            self._resuming = False
        elif link.state in ("missing", "blocked") or (
                link.state == "connecting" and link.uuid == trial.uuid):
            pass  # not known yet
        elif link.state == "connected" and link.uuid == trial.uuid:
            self._resuming = False
            self._start_trial(trial.uuid, link.ssid, trial.origin)
        else:
            self._resuming = False
            profiles = await self._profiles_or_none() or []
            ssid = next((p.ssid for p in profiles if p.uuid == trial.uuid), "")
            await self._not_kept(replace(trial, ssid=ssid))

    async def _join_by_itself(self, profile: Profile, here: str) -> None:
        if not await self._join(profile, here):
            # the next check a whole interval from now, or the hotspot would hardly be up
            self._checked_at = self._clock()

    async def _join(self, profile: Profile, here: str) -> bool:
        """Join a network; if that fails, go back to ``here``."""
        with self._move():
            await self._hold()
            if here == HOTSPOT_ID:
                await self._try(self._nm.hotspot_down())
            if await self._activate(profile.uuid, profile.ssid):
                if self._trial and self._trial.uuid != profile.uuid:
                    await self._not_kept(self._trial)
                self._record_join(profile.ssid)
                return True
            self._record_join(profile.ssid, NOT_JOINED)
            if here == HOTSPOT_ID:
                await self._hotspot_up()
            elif here and here != profile.uuid:
                await self._activate(here)
            return False

    async def _activate(self, uuid: str, ssid: str = "") -> bool:
        self._phase, self._clients = "joining", 0
        self._link, self._connection = Link("connecting", uuid, ssid, (), None), None
        try:
            joined = await self._nm.activate(uuid, JOIN_TIMEOUT_S)
        except Exception as error:
            self._fault(error)
            joined = False
        if not joined:
            self._back_off(uuid)
            self._phase, self._link = "searching", _NOWHERE
            return False
        self._connection = _Connection(uuid, ssid, self._clock())
        self._phase = "trial" if self._trial and self._trial.uuid == uuid else "joined"
        self._link = Link("connected", uuid, ssid, (), None)
        try:
            self._link = await self._nm.link()  # for the address and the signal
        except Exception as error:
            self._fault(error)
        return True

    def _back_off(self, uuid: str) -> None:
        last, _ = self._backoff.get(uuid, (0, 0))
        wait = min(2 * last, BACKOFF_MAX_S) or BACKOFF_S
        self._backoff[uuid] = (wait, self._clock() + wait)

    def _backing_off(self, uuid: str) -> bool:
        return uuid in self._backoff and self._clock() < self._backoff[uuid][1]

    async def _check_trial(self, trial: _Trial) -> bool:
        """True = the time is up, and this tick was for going back."""
        if self._link.state in ("connected", "hotspot") and self._link.uuid != trial.uuid:
            await self._not_kept(trial)  # it left by itself, and is somewhere good
            return False
        if self._link.state == "connecting" or self._clock() < trial.until:
            return False
        if self._link.state != "connected":
            await self._not_kept(trial)  # nothing to leave: carry on as without a connection
            return False
        by_network = trial.origin not in ("", HOTSPOT_ID, trial.uuid) \
            and not self._backing_off(trial.origin)
        if not by_network and self._hotspot_must_wait():
            return True
        with self._move():
            await self._not_kept(trial)
            await self._hold()
            back = by_network and await self._activate(trial.origin)
            if not back and not await self._hotspot_up():
                self._trial = trial  # the next tick sees if the Pi is still on that network
                self._save()
        return True

    async def _not_kept(self, trial: _Trial) -> None:
        self._trial = None
        self._want_autoconnect(trial.uuid, False)
        dropped = {"ssid": trial.ssid, "ok": False, "reason": DROPPED}
        if self._link.uuid == trial.uuid or self._last_join != dropped:  # else that says more
            self._record_join(trial.ssid, NOT_KEPT)
        self._save()
        await self._apply_autoconnect()

    # steps that do not raise

    async def _hotspot_up(self) -> bool:
        if self._hotspot_must_wait():
            return False
        await self._hold()
        try:
            await self._raise_hotspot()
        except Exception as error:
            self._fault(error)
            self._hotspot_failed = (self._clock(), error)
            return False
        self._hotspot_failed = self._connection = None
        self._phase, self._clients = "hotspot", 0
        return True

    def _hotspot_must_wait(self) -> bool:
        """Some adapters cannot be a hotspot at all: not at every tick again."""
        if self._hotspot_failed is None:
            return False
        failed_at, error = self._hotspot_failed
        if self._clock() - failed_at >= HOTSPOT_RETRY_S:
            return False
        self._fault(error)  # still the problem there is
        return True

    async def _raise_hotspot(self) -> None:
        name = self._config().hotspot_name or as_ssid(await self._nm.hostname())
        await self._nm.hotspot_up(name)
        self._link = Link("hotspot", HOTSPOT_ID, name, (), None)

    async def _count_clients(self) -> int | None:
        try:
            return await self._nm.hotspot_clients()
        except Exception as error:
            self._fault(error)
            return None

    def _want_autoconnect(self, uuid: str, on: bool) -> None:
        """Done by the next tick, or by the first one after a power cut."""
        self._autoconnect[uuid] = on
        self._autoconnect_failed.pop(uuid, None)

    async def _apply_autoconnect(self) -> None:
        for uuid, on in list(self._autoconnect.items()):
            if uuid in self._autoconnect_failed:
                failed_at, error = self._autoconnect_failed[uuid]
                if self._clock() - failed_at < AUTOCONNECT_RETRY_S:
                    self._fault(error)  # still the problem there is
                    continue
            failed = None
            try:
                await self._nm.set_autoconnect(uuid, on)
            except Exception as error:
                self._fault(error)
                if not await self._gone(uuid):
                    failed = error
            if self._autoconnect.get(uuid) != on:  # keep() came in between
                continue
            if failed:
                self._autoconnect_failed[uuid] = (self._clock(), failed)
            else:
                del self._autoconnect[uuid]
                self._autoconnect_failed.pop(uuid, None)
                self._save()

    async def _gone(self, uuid: str) -> bool:
        profiles = await self._profiles_or_none()
        return profiles is not None and uuid not in {profile.uuid for profile in profiles}

    async def _profiles_or_none(self) -> list[Profile] | None:
        try:
            return await self._nm.profiles()
        except Exception as error:
            self._fault(error)
            return None

    async def _hold(self) -> None:
        self._held = True
        self._save()  # first, so that start() repairs a crash in between
        self._hold_works = await self._try(self._nm.hold_autoconnect(True))

    async def _keep_hold(self) -> None:
        if not self._hold_works:
            await self._hold()

    async def _release(self) -> None:
        if self._held and await self._try(self._nm.hold_autoconnect(False)):
            self._held = self._hold_works = False
            self._save()

    async def _try(self, call: Awaitable[None]) -> bool:
        try:
            await call
        except Exception as error:
            self._fault(error)
            return False
        return True

    def _fault(self, error: Exception) -> None:
        self._faults.append(str(error) or type(error).__name__)

    @contextmanager
    def _move(self) -> Iterator[None]:
        before, self._moving = self._moving, True
        try:
            yield
        finally:
            self._moving = before

    # the result of a join, and the state file

    def _refuse_request(self, reason: str) -> None:
        """End a request that is due but cannot be done now."""
        request = self._request
        if request and self._clock() >= request.due:
            self._request = None
            if request.uuid:
                self._record_join("", reason)

    def _record_join(self, ssid: str, reason: str = "") -> None:
        """reason "" = joined."""
        self._last_join = {"ssid": ssid, "ok": not reason, "reason": reason}
        log.info("Wi-Fi network %r: %s", ssid, reason or "joined")
        self._save()

    def _read(self) -> None:
        try:
            values = json.loads(self._path.read_bytes())
            kept, last_join, held = values["kept"], values["last_join"], values["held"]
            trial, autoconnect = values.get("trial"), values.get("autoconnect", {})
            if not (isinstance(kept, list) and all(isinstance(uuid, str) for uuid in kept)
                    and isinstance(held, bool)
                    and _is(last_join, {"ssid": str, "ok": bool, "reason": str})
                    and _is(trial, {"uuid": str, "origin": str})
                    and isinstance(autoconnect, dict)
                    and all(isinstance(on, bool) for on in autoconnect.values())):
                raise ValueError("not what this service writes")
        except FileNotFoundError:
            return
        except Exception as error:  # a damaged file must not stop the service
            log.warning("saved Wi-Fi state ignored: %s: %r", self._path, error)
            return
        self._kept, self._last_join, self._held = set(kept), last_join, held
        self._autoconnect = autoconnect
        if trial:
            self._start_trial(trial["uuid"], "", trial["origin"])
            self._resuming = True

    def _save(self) -> None:
        values = {"kept": sorted(self._kept), "last_join": self._last_join, "held": self._held,
                  "trial": self._trial and {"uuid": self._trial.uuid,
                                            "origin": self._trial.origin},
                  "autoconnect": dict(self._autoconnect)}
        if values == self._written:
            return
        try:
            write_json(self._path, values)
        except OSError as error:
            self._fault(error)
        else:
            self._written = values


def _is(value: object, fields: dict[str, type]) -> bool:
    """None, or an object with exactly these fields."""
    return value is None or (
        isinstance(value, dict)
        and {key: type(item) for key, item in value.items()} == fields)
