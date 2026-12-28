"""The requests of the Wi-Fi service, on a fake NetworkManager and a fake clock."""
import asyncio
import json
import logging
from dataclasses import replace

import pytest

from bluepowmon.net import handler as handler_module
from bluepowmon.net.config import Overrides, WifiConfig
from bluepowmon.net.fake import FakeNm
from bluepowmon.net.fallback import TICK_S, Fallback
from bluepowmon.net.handler import STATE_KEPT_S, Handler
from bluepowmon.net.nm import NmError

PASSWORD = "hunter2secret"
SWITCHED_OFF = "changes are switched off: wifi.allow_changes in the config file"


class Rig:
    def __init__(self, tmp_path, problem="", **options):
        self.now = 1000.0
        self.nm = FakeNm()
        self.overrides = Overrides(tmp_path / "options.json")
        base = WifiConfig(**options)
        self.config = lambda: self.overrides.apply(base)
        self.fb = Fallback(self.nm, self.config, lambda: self.now, tmp_path / "state.json")
        self.h = Handler(self.nm, self.fb, self.config, self.overrides, problem,
                         lambda: self.now)

    async def run(self, seconds):
        end = self.now + seconds
        while self.now + TICK_S <= end:
            self.now += TICK_S
            await self.h.tick()

    async def ask(self, op, local_root=False, **fields):
        return await self.h.handle({"op": op, **fields}, local_root)

    async def ok(self, op, local_root=False, **fields):
        answer = await self.ask(op, local_root, **fields)
        assert answer["ok"], answer
        return answer

    async def network(self, uuid):
        return next(n for n in (await self.ok("state"))["networks"] if n["uuid"] == uuid)

    @property
    def phase(self):
        return self.fb.state()["phase"]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def refused(answer, code):
    assert answer["ok"] is False and answer["code"] == code, answer
    assert answer["error"]


async def test_state_has_no_password_anywhere(rig, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    await rig.ok("add", ssid="Camp", password=PASSWORD, join=False)
    await rig.ok("hotspot", password=PASSWORD)
    assert rig.nm.hotspot_password == PASSWORD
    assert PASSWORD not in json.dumps(await rig.ok("state"))
    assert PASSWORD not in caplog.text
    assert PASSWORD not in "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    assert "Camp" in caplog.text and "add" in caplog.text


@pytest.mark.parametrize("request_", [
    {"op": "add", "ssid": "x" * 33, "password": PASSWORD, "join": False},
    {"op": "add", "ssid": "Camp", "password": PASSWORD},
    {"op": "add", "ssid": "Camp", "password": PASSWORD + "\ud800", "join": False},
    {"op": "change", "uuid": "nope", "password": PASSWORD},
    {"op": "hotspot", "name": 3, "password": PASSWORD},
    {"op": "set_option", "key": PASSWORD + "x" * 60, "value": 1},
])
async def test_a_refusal_quotes_no_password(rig, caplog, request_):
    caplog.set_level(logging.DEBUG)
    answer = await rig.h.handle(request_, False)
    assert answer["ok"] is False
    if request_["op"] != "set_option":  # an option's name is no password
        assert PASSWORD not in json.dumps(answer) + caplog.text


async def test_an_unexpected_error_is_an_answer_without_its_text(rig, caplog):
    async def broken(*_args):
        raise RuntimeError(PASSWORD)

    rig.nm.add = broken
    answer = await rig.ask("add", ssid="Camp", password=PASSWORD, join=False)
    refused(answer, "failed")
    assert PASSWORD not in json.dumps(answer) + caplog.text


async def test_networkmanager_errors_are_failed(rig):
    rig.nm.fail.add("scan")
    assert await rig.ask("scan") == {"ok": False, "code": "failed", "error": "scan failed"}


async def test_changes_refused_when_switched_off_but_reads_work(tmp_path):
    rig = Rig(tmp_path, allow_changes=False)
    uuid = rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible["Camp"] = 50
    for op, fields in [
            ("add", {"ssid": "New", "password": "", "join": False}),
            ("change", {"uuid": uuid, "autoconnect": True}), ("remove", {"uuid": uuid}),
            ("join", {"uuid": uuid}), ("keep", {"via_wifi": True}),
            ("hotspot", {"password": PASSWORD}),
            ("set_option", {"key": "mode", "value": "off"})]:
        assert await rig.ask(op, **fields) == {
            "ok": False, "code": "refused", "error": SWITCHED_OFF}, op
    assert list(rig.nm.saved) == [uuid] and not rig.nm.hotspot_password
    assert (await rig.ok("state"))["allow_changes"] is False
    assert (await rig.ok("scan"))["seen"]


async def test_root_on_the_pi_passes_the_switch(tmp_path):
    rig = Rig(tmp_path, allow_changes=False)
    await rig.ok("hotspot", local_root=True, password=PASSWORD)
    assert rig.nm.hotspot_password == PASSWORD


# state and scan


async def test_state_lists_the_networks_the_hotspot_and_the_options(rig):
    home = rig.nm.save("Home", PASSWORD, system=True)
    away = rig.nm.save("Away", autoconnect=False)
    rig.nm.visible["Home"], rig.nm.passwords["Home"] = 70, PASSWORD
    await rig.h.tick()
    await rig.run(10)
    answer = await rig.ok("state")
    assert answer["state"] == rig.fb.state() and answer["state"]["phase"] == "joined"
    assert answer["networks"] == [
        {"uuid": home, "ssid": "Home", "autoconnect": True, "secured": True, "system": True,
         "kept": False, "in_range": True, "signal": 70, "current": True},
        {"uuid": away, "ssid": "Away", "autoconnect": False, "secured": False, "system": False,
         "kept": False, "in_range": False, "signal": None, "current": False}]
    assert answer["hotspot"] == {"name": "camperpi", "secured": False}
    assert answer["country"] == "US" and answer["hostname"] == "camperpi"
    assert answer["allow_changes"] is True and answer["problem"] == ""
    options = answer["options"]
    assert options["mode"] == {
        "value": "auto", "choices": ["auto", "hotspot", "off"], "file_only": False}
    assert options["hotspot_after_s"] == {"value": 90, "lo": 30, "hi": 3600, "file_only": False}
    assert options["interface"] == {"value": "", "file_only": True}
    assert options["allow_changes"] == {"value": True, "file_only": True}
    assert set(options) == set(vars(WifiConfig()))


async def test_the_signals_of_the_networks_are_from_the_last_scan(rig):
    home = rig.nm.save("Home")
    rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible.update(Camp=40, Home=70)
    await rig.run(10)  # joins Home, after a scan
    rig.nm.visible["Camp"] = 45  # nobody has looked since
    camp = next(n for n in (await rig.ok("state"))["networks"] if n["ssid"] == "Camp")
    assert camp["in_range"] and camp["signal"] == 40
    assert (await rig.network(home))["signal"] == 70


async def test_scan_tells_which_networks_are_saved(rig):
    rig.nm.save("Home")
    rig.nm.visible.update(Home=70, Camp=40)
    rig.nm.passwords["Camp"] = PASSWORD
    assert (await rig.ok("scan"))["seen"] == [
        {"ssid": "Home", "signal": 70, "secured": False, "saved": True},
        {"ssid": "Camp", "signal": 40, "secured": True, "saved": False}]


async def test_state_answers_when_networkmanager_stops_answering(rig):
    rig.nm.save("Home")
    first = await rig.ok("state")
    rig.nm.fail.update({"profiles", "hotspot_secured", "country", "hostname"})
    assert await rig.ok("state") == first


async def test_config_problem_is_in_state(tmp_path):
    rig = Rig(tmp_path, problem="wifi.mode: nonsense")
    assert (await rig.ok("state"))["problem"] == "wifi.mode: nonsense"


READS = ("profiles", "hotspot_secured", "country", "hostname")


def rounds(rig):
    """How often each thing that state needs was asked of NetworkManager."""
    return [sum(call[0] == read for call in rig.nm.calls) for read in READS]


async def test_many_state_requests_at_once_ask_networkmanager_once(rig):
    rig.nm.save("Home")
    started, release = held(rig, "profiles")
    waiting = [asyncio.create_task(rig.ok("state")) for _ in range(10)]
    await started.wait()
    await asyncio.sleep(0.02)
    release.set()
    answers = await asyncio.gather(*waiting)
    assert rounds(rig) == [1, 1, 1, 1]
    assert all(answer == answers[0] for answer in answers) and answers[0]["networks"]


async def test_what_state_needs_is_asked_again_after_2_s_or_a_change(rig):
    uuid = rig.nm.save("Home")
    await rig.ok("state")
    rig.now += STATE_KEPT_S - 0.1
    await rig.ok("state")
    assert rounds(rig) == [1, 1, 1, 1]
    rig.now += 0.1
    await rig.ok("state")
    assert rounds(rig) == [2, 2, 2, 2] and STATE_KEPT_S == 2
    await rig.ok("change", uuid=uuid, autoconnect=False)
    assert (await rig.network(uuid))["autoconnect"] is False


async def test_a_change_while_state_is_read_is_seen_by_the_next_one(rig):
    started, release = held(rig, "country")  # asked for after the networks
    reading = asyncio.create_task(rig.ok("state"))
    await started.wait()
    await rig.ok("add", ssid="Camp", password="", join=False)
    release.set()
    await reading
    assert [n["ssid"] for n in (await rig.ok("state"))["networks"]] == ["Camp"]


async def test_with_the_mode_off_the_network_it_is_on_is_current(tmp_path):
    rig = Rig(tmp_path, mode="off")
    home, away = rig.nm.save("Home"), rig.nm.save("Away")
    rig.nm.visible["Home"], rig.nm.active = 60, home
    await rig.run(TICK_S)
    assert rig.phase == "off"
    assert (await rig.network(home))["current"] and not (await rig.network(away))["current"]
    rig.nm.connecting = home  # not there yet
    await rig.run(TICK_S)
    assert not (await rig.network(home))["current"]


# add, join, keep


async def test_add_and_join_starts_a_trial(rig):
    rig.nm.visible["Camp"] = 60
    rig.nm.passwords["Camp"] = PASSWORD
    answer = await rig.ok("add", ssid="Camp", password=PASSWORD, join=True)
    assert answer["joining"] is True
    assert rig.nm.saved[answer["uuid"]].autoconnect is False
    await rig.run(TICK_S)
    assert rig.phase == "trial"


async def test_add_without_join_has_autoconnect_on(rig):
    answer = await rig.ok("add", ssid="Camp", password="", join=False)
    assert answer["joining"] is False and rig.nm.saved[answer["uuid"]].autoconnect is True
    assert not rig.nm.saved[answer["uuid"]].secured


@pytest.mark.parametrize("scanned_by", ["the page", "the fallback"])
async def test_a_network_in_range_is_saved_without_joining_by_itself(rig, scanned_by):
    rig.nm.visible["Camp"] = 60
    if scanned_by == "the page":
        await rig.ok("scan")
    else:
        await rig.run(TICK_S)
    answer = await rig.ok("add", ssid="Camp", password="", join=False)
    assert answer["in_range"] is True and answer["joining"] is False
    assert rig.nm.saved[answer["uuid"]].autoconnect is False
    await rig.ok("join", uuid=answer["uuid"])
    await rig.run(TICK_S)
    assert rig.phase == "trial"


async def test_a_network_out_of_range_is_saved_to_join_by_itself(rig):
    rig.nm.visible["Camp"] = 60
    await rig.ok("scan")
    del rig.nm.visible["Camp"]
    rig.nm.visible["Other"] = 50
    await rig.ok("scan")
    answer = await rig.ok("add", ssid="Camp", password="", join=False)
    assert "in_range" not in answer and rig.nm.saved[answer["uuid"]].autoconnect is True


async def test_add_and_join_while_a_join_is_waiting_is_busy_and_adds_nothing(rig):
    first = rig.nm.save("Home", autoconnect=False)
    await rig.ok("join", uuid=first)
    refused(await rig.ask("add", ssid="Camp", password="", join=True), "busy")
    assert list(rig.nm.saved) == [first]
    assert "add" not in [call[0] for call in rig.nm.calls]  # not even for a moment


@pytest.mark.parametrize("autoconnect, kept, trial", [
    (True, False, False), (False, False, True), (False, True, False)])
async def test_only_a_new_network_without_autoconnect_is_tried(rig, autoconnect, kept, trial):
    uuid = rig.nm.save("Camp", autoconnect=autoconnect)
    rig.nm.visible["Camp"] = 60
    rig.fb.kept = lambda _uuid: kept
    await rig.ok("join", uuid=uuid)
    await rig.run(TICK_S)
    assert rig.phase == ("trial" if trial else "joined")


async def test_join_of_kept_network_is_no_trial(rig):
    rig.nm.visible["Camp"] = 60
    uuid = (await rig.ok("add", ssid="Camp", password="", join=True))["uuid"]
    await rig.run(TICK_S)
    await rig.ok("keep", via_wifi=True)
    assert (await rig.network(uuid))["kept"] is True
    await rig.ok("change", uuid=uuid, autoconnect=False)
    await rig.ok("join", uuid=uuid)
    await rig.run(TICK_S)
    assert rig.phase == "joined" and rig.fb.state()["trial_left_s"] is None


async def test_keep_needs_wifi(rig):
    rig.nm.visible["Camp"] = 60
    refused(await rig.ask("keep", via_wifi=True), "refused")  # no trial
    await rig.ok("add", ssid="Camp", password="", join=True)
    await rig.run(TICK_S)
    refused(await rig.ask("keep", via_wifi=False), "refused")
    assert rig.phase == "trial"
    await rig.ok("keep", via_wifi=True)
    assert rig.phase == "joined"


# change and remove


async def test_a_new_password_means_the_network_is_no_longer_kept(rig):
    rig.nm.visible["Camp"] = 60
    uuid = (await rig.ok("add", ssid="Camp", password="", join=True))["uuid"]
    await rig.run(TICK_S)
    await rig.ok("keep", via_wifi=True)
    await rig.ok("change", uuid=uuid, password=PASSWORD)
    assert rig.nm.stored[uuid] == PASSWORD and not rig.fb.kept(uuid)


async def test_change_of_autoconnect_alone_keeps_the_password(rig):
    uuid = rig.nm.save("Camp", PASSWORD)
    await rig.ok("change", uuid=uuid, autoconnect=False)
    assert rig.nm.saved[uuid].autoconnect is False and rig.nm.stored[uuid] == PASSWORD


async def test_remove(rig):
    uuid = rig.nm.save("Camp")
    await rig.ok("remove", uuid=uuid)
    assert not rig.nm.saved


async def test_remove_of_the_network_on_trial_is_refused(rig):
    rig.nm.visible["Camp"] = 60
    other = rig.nm.save("Other", autoconnect=False)
    uuid = (await rig.ok("add", ssid="Camp", password="", join=True))["uuid"]
    refused(await rig.ask("remove", uuid=uuid), "refused")  # about to be joined
    await rig.run(TICK_S)
    refused(await rig.ask("remove", uuid=uuid), "refused")  # on trial
    await rig.ok("remove", uuid=other)
    assert list(rig.nm.saved) == [uuid]


# the hotspot and the options


async def test_hotspot_change_restarts_a_hotspot_that_is_up(rig):
    await rig.run(100)
    assert rig.phase == "hotspot"
    await rig.ok("hotspot", name="Camper", password=PASSWORD)
    await rig.run(TICK_S)
    assert rig.nm.hotspot_name == "Camper" and rig.nm.hotspot_password == PASSWORD
    assert (await rig.ok("state"))["hotspot"] == {"name": "Camper", "secured": True}
    await rig.ok("hotspot", name="", password="")
    await rig.run(TICK_S)
    assert rig.nm.hotspot_name == "camperpi" and not rig.nm.hotspot_password


async def test_hotspot_change_during_a_join_is_busy(rig):
    await rig.run(100)
    await rig.ok("join", uuid=rig.nm.save("Camp"))
    refused(await rig.ask("hotspot", name="Camper", password=PASSWORD), "busy")
    assert not rig.nm.hotspot_password and rig.config().hotspot_name == ""


@pytest.mark.parametrize("password", ["x" * 7, "x" * 64])
async def test_password_of_7_or_64_characters_is_invalid(rig, password):
    uuid = rig.nm.save("Camp")
    refused(await rig.ask("add", ssid="New", password=password, join=False), "invalid")
    refused(await rig.ask("change", uuid=uuid, password=password), "invalid")
    refused(await rig.ask("hotspot", password=password), "invalid")
    assert list(rig.nm.saved) == [uuid] and not rig.nm.hotspot_password


@pytest.mark.parametrize("password", ["x" * 8, "x" * 63])
async def test_password_of_8_or_63_characters_will_do(rig, password):
    await rig.ok("add", ssid="é" * 16, password=password, join=False)


@pytest.mark.parametrize("ssid", ["", "x" * 33, "é" * 17, "\ud800"])
async def test_ssid_of_33_bytes_is_invalid(rig, ssid):
    refused(await rig.ask("add", ssid=ssid, password="", join=False), "invalid")
    assert not rig.nm.saved


@pytest.mark.parametrize("bad", [
    None, 3, [], {}, {"op": "nope"}, {"op": []}, {"op": "join"}, {"op": "join", "uuid": 5},
    {"op": "join", "uuid": "not saved"}, {"op": "keep"}, {"op": "keep", "via_wifi": 1},
    {"op": "add", "ssid": "a", "password": None, "join": False}, {"op": "hotspot"},
    {"op": "change", "uuid": "u"}, {"op": "set_option"}, {"op": "set_option", "key": "mode"},
    {"op": "set_option", "key": 1, "value": 1}])
async def test_bad_requests_are_invalid_not_errors(rig, bad):
    refused(await rig.h.handle(bad, False), "invalid")


async def test_two_profiles_with_one_name_are_told_apart_by_uuid(rig):
    first, second = rig.nm.save("Camp"), rig.nm.save("Camp", PASSWORD)
    assert [n["uuid"] for n in (await rig.ok("state"))["networks"]] == [first, second]
    await rig.ok("remove", uuid=second)
    assert list(rig.nm.saved) == [first]


async def test_set_option_is_checked_and_shown_in_state(rig):
    await rig.ok("set_option", key="check_every_s", value=60)
    assert (await rig.ok("state"))["options"]["check_every_s"]["value"] == 60
    for key, value in [("check_every_s", 5), ("check_every_s", True), ("interface", "wlan1"),
                       ("allow_changes", False), ("nope", 1)]:
        answer = await rig.ask("set_option", key=key, value=value)
        refused(answer, "invalid")
        assert key in answer["error"]
    assert rig.config() == replace(WifiConfig(), check_every_s=60)


# ticks and requests


def held(rig, method):
    """Holds a call to NetworkManager until release is set; started is set when it is made."""
    started, release = asyncio.Event(), asyncio.Event()
    call = getattr(rig.nm, method)

    async def slow(*args):
        started.set()
        await release.wait()
        return await call(*args)

    setattr(rig.nm, method, slow)
    return started, release


async def test_during_a_join_changes_are_busy_at_once_and_state_answers(rig):
    other = rig.nm.save("Other", autoconnect=False)
    rig.nm.visible["Home"] = 60
    rig.nm.save("Home")
    before = await rig.ok("state")
    started, release = held(rig, "activate")
    tick = asyncio.create_task(rig.h.tick())
    await started.wait()
    rig.nm.fail.add("profiles")  # nothing is asked for that would have to wait
    async with asyncio.timeout(1):
        answer = await rig.ok("state")
        for op, fields in [("remove", {"uuid": other}), ("scan", {}),
                           ("set_option", {"key": "mode", "value": "off"})]:
            refused(await rig.ask(op, **fields), "busy")
    assert answer["state"]["phase"] == "joining"
    assert [n["uuid"] for n in answer["networks"]] == [n["uuid"] for n in before["networks"]]
    release.set()
    rig.nm.fail.clear()
    await tick
    assert other in rig.nm.saved and rig.config().mode == "auto"


async def test_a_change_waits_for_a_short_tick_but_not_for_ever(rig, monkeypatch):
    started, release = held(rig, "link")
    tick = asyncio.create_task(rig.h.tick())
    await started.wait()
    change = asyncio.create_task(rig.ask("set_option", key="mode", value="off"))
    await asyncio.sleep(0.02)
    assert not change.done()
    release.set()
    assert (await change)["ok"]
    await tick

    monkeypatch.setattr(handler_module, "WAIT_S", 0.02)
    started.clear()
    release.clear()
    tick = asyncio.create_task(rig.h.tick())
    await started.wait()
    refused(await rig.ask("set_option", key="mode", value="auto"), "busy")
    release.set()
    await tick


async def test_a_value_that_is_there_already_is_said_and_not_written(rig, tmp_path):
    path = tmp_path / "options.json"
    assert await rig.ask("set_option", key="check_every_s", value=60) == {"ok": True}
    path.unlink()
    assert await rig.ask("set_option", key="check_every_s", value=60) == {
        "ok": True, "unchanged": True}
    assert not path.exists()
    refused(await rig.ask("set_option", key="check_every_s", value=60.0), "invalid")


async def test_the_name_that_the_hotspot_has_already_does_not_restart_it(rig):
    assert await rig.ask("hotspot", name="Camper") == {"ok": True}
    await rig.run(100)
    assert rig.phase == "hotspot"
    rig.nm.calls.clear()
    assert await rig.ask("hotspot", name="Camper") == {"ok": True, "unchanged": True}
    await rig.run(TICK_S)
    assert not [call for call in rig.nm.calls if call[0] == "hotspot_down"]
    assert await rig.ask("hotspot", name="Camper", password=PASSWORD) == {"ok": True}
    assert rig.nm.hotspot_password == PASSWORD


async def test_keep_waits_for_no_scan(rig):
    """Others can keep the service scanning, and a keep that is refused cuts the owner off."""
    rig.nm.visible["Camp"] = 60
    await rig.ok("add", ssid="Camp", password="", join=True)
    await rig.run(2 * TICK_S)
    assert rig.phase == "trial"
    started, release = held(rig, "scan")
    scan = asyncio.create_task(rig.ask("scan"))
    await started.wait()
    async with asyncio.timeout(1):
        await rig.ok("keep", via_wifi=True)
    release.set()
    await scan
    await rig.run(400)
    assert rig.phase == "joined"


async def test_a_tick_waits_for_the_request_under_way(rig):
    started, release = held(rig, "scan")
    scan = asyncio.create_task(rig.ask("scan"))
    await started.wait()
    tick = asyncio.create_task(rig.h.tick())
    await asyncio.sleep(0.02)
    assert not tick.done() and ("link",) not in rig.nm.calls
    release.set()
    await asyncio.gather(scan, tick)


async def test_stop_waits_for_the_tick_under_way(rig):
    rig.nm.visible["Home"] = 60
    rig.nm.save("Home")
    started, release = held(rig, "activate")
    tick = asyncio.create_task(rig.h.tick())
    await started.wait()
    stop = asyncio.create_task(rig.h.stop())
    await asyncio.sleep(0.02)
    assert not stop.done() and rig.nm.held
    release.set()
    await asyncio.gather(tick, stop)
    assert not rig.nm.held


async def test_nm_errors_from_a_change_keep_their_message(rig):
    uuid = rig.nm.save("Camp")

    async def no(*_args):
        raise NmError("this kind of network cannot be changed here")

    rig.nm.set_password = no
    assert await rig.ask("change", uuid=uuid, password=PASSWORD) == {
        "ok": False, "code": "failed", "error": "this kind of network cannot be changed here"}


@pytest.mark.parametrize("name", ["Caf\u00e9\u00a0Net", "\U0001F469\u200d\U0001F33E Farm"])
async def test_a_name_with_odd_but_real_characters_will_do(rig, name):
    await rig.ok("add", ssid=name, password="", join=False)
    await rig.ok("hotspot", name=name)
    assert [p.ssid for p in rig.nm.saved.values()] == [name]
    assert rig.config().hotspot_name == name


@pytest.mark.parametrize("name", ["a\x00b", "a\nb", "\t", "\x7f", "\x85"])
async def test_a_name_with_control_characters_is_invalid(rig, name):
    refused(await rig.ask("add", ssid=name, password="", join=False), "invalid")
    refused(await rig.ask("hotspot", name=name), "invalid")
    refused(await rig.ask("set_option", key="hotspot_name", value=name), "invalid")
    assert not rig.nm.saved and rig.config().hotspot_name == ""


async def test_a_network_being_joined_is_not_shown_as_connected(rig):
    uuid = rig.nm.save("Home")
    rig.nm.visible["Home"] = 60
    started, release = held(rig, "activate")
    tick = asyncio.create_task(rig.h.tick())
    await started.wait()
    network = await rig.network(uuid)
    assert rig.phase == "joining" and not network["current"] and network["signal"] == 60
    release.set()
    await tick
    assert (await rig.network(uuid))["current"]
