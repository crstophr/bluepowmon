"""The rules of the Wi-Fi fallback, on a fake NetworkManager and a fake clock."""
import json
import logging
import subprocess
import sys
from dataclasses import replace

import pytest

from bluepowmon.net.config import WifiConfig
from bluepowmon.net.fake import FakeNm
from bluepowmon.net.fallback import (
    AUTOCONNECT_RETRY_S,
    BACKOFF_MAX_S,
    DROPPED,
    HOTSPOT_RETRY_S,
    JOIN_TIMEOUT_S,
    NOT_JOINED,
    NOT_KEPT,
    TICK_S,
    Busy,
    Fallback,
)
from bluepowmon.net.nm import HOTSPOT_ID, NmError

PASSWORD = "hunter2secret"


class Rig:
    """A Fallback with its clock; ``run`` lets time pass, one tick every TICK_S."""

    def __init__(self, tmp_path, now=1000.0, **options):
        self.path = tmp_path / "state.json"
        self.now = now
        self.nm = FakeNm()
        self.config = WifiConfig(**options)
        self.restart()

    def restart(self):
        """A new process: nothing is left but the state file."""
        self.fb = Fallback(self.nm, lambda: self.config, lambda: self.now, self.path)

    async def run(self, seconds):
        end = self.now + seconds
        while self.now + TICK_S <= end:
            self.now += TICK_S
            await self.fb.tick()

    async def hotspot(self):
        """Searching until the hotspot is up."""
        await self.run(100)
        assert self.phase == "hotspot"

    async def join(self, uuid, trial=False):
        self.fb.request_join(uuid, trial)
        await self.run(TICK_S)

    def takes(self, method, seconds):
        """Lets a call to NetworkManager take time."""
        call = getattr(self.nm, method)

        async def slow(*args):
            self.now += seconds
            return await call(*args)

        setattr(self.nm, method, slow)

    def during(self, method, look):
        """Calls look() while a call to NetworkManager is under way."""
        call = getattr(self.nm, method)

        async def watched(*args):
            look()
            return await call(*args)

        setattr(self.nm, method, watched)

    def count(self, method, *args):
        return sum(call[:1 + len(args)] == (method, *args) for call in self.nm.calls)

    @property
    def phase(self):
        return self.fb.state()["phase"]

    @property
    def last_join(self):
        return self.fb.state()["last_join"]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# searching, and the hotspot

async def test_hotspot_comes_up_after_90_s_without_wifi(rig):
    await rig.run(85)
    assert rig.phase == "searching" and not rig.nm.held
    await rig.run(10)
    assert rig.phase == "hotspot" and rig.nm.held
    assert ("hotspot_up", "camperpi") in rig.nm.calls
    held = rig.nm.calls.index(("hold_autoconnect", True))
    assert held < rig.nm.calls.index(("hotspot_up", "camperpi"))


async def test_the_hotspot_has_the_configured_name(tmp_path):
    rig = Rig(tmp_path, hotspot_name="Camper")
    await rig.hotspot()
    state = rig.fb.state()
    assert state["ssid"] == "Camper" and state["hotspot_clients"] == 0


async def test_a_long_hostname_is_cut_to_a_network_name(rig):
    rig.nm.host = "é" * 20
    await rig.hotspot()
    assert rig.nm.hotspot_name == "é" * 16


async def test_boot_with_a_saved_network_in_range_joins_it_and_no_hotspot(rig):
    home = rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    await rig.fb.start()
    await rig.run(300)
    state = rig.fb.state()
    assert (state["phase"], state["ssid"], state["uuid"]) == ("joined", "Home", home)
    assert state["addresses"] == ["192.168.1.50/24"] and state["signal"] == 60
    assert state["last_join"] == {"ssid": "Home", "ok": True, "reason": ""}
    assert rig.count("hotspot_up") == 0 and rig.count("activate", home, JOIN_TIMEOUT_S) == 1
    assert not rig.nm.held


async def test_the_strongest_network_is_joined(rig):
    rig.nm.save("Weak")
    strong = rig.nm.save("Strong")
    rig.nm.visible = {"Weak": 20, "Strong": 80, "Stranger": 99}
    await rig.run(TICK_S)
    assert rig.fb.state()["uuid"] == strong


async def test_a_lost_connection_brings_the_hotspot_after_90_s(rig):
    rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    await rig.run(600)
    rig.nm.visible = {}
    await rig.run(85)
    assert rig.phase == "searching"
    await rig.run(10)
    assert rig.phase == "hotspot"


async def test_connecting_is_not_interrupted_but_the_time_counts(rig):
    home = rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    rig.nm.connecting = home
    await rig.run(200)
    assert rig.phase == "searching"
    assert {call[0] for call in rig.nm.calls} == {"link"}
    rig.nm.connecting, rig.nm.visible = "", {}
    await rig.run(TICK_S)
    assert rig.phase == "hotspot"


async def test_a_scan_that_fails_does_not_keep_the_hotspot_away(rig):
    rig.nm.fail = {"scan"}
    await rig.hotspot()


async def test_a_hotspot_that_fails_is_tried_again(rig):
    rig.nm.fail = {"hotspot_up"}
    await rig.run(200)
    assert rig.phase == "searching" and "hotspot_up failed" in rig.fb.state()["problem"]
    rig.nm.fail = set()
    await rig.run(HOTSPOT_RETRY_S)
    assert rig.phase == "hotspot" and rig.fb.state()["problem"] == ""


async def test_a_hold_that_fails_is_tried_again_on_the_hotspot(rig):
    rig.nm.fail = {"hold_autoconnect"}
    await rig.hotspot()
    assert not rig.nm.held
    rig.nm.fail = set()
    await rig.run(TICK_S)
    assert rig.nm.held


async def test_a_network_that_drops_at_once_does_not_keep_the_hotspot_away(rig):
    rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    await rig.run(TICK_S)
    rig.nm.active = ""
    await rig.run(95)
    assert rig.phase == "hotspot"


# back to a saved network

async def test_returns_to_a_saved_network_when_nobody_is_on_the_hotspot(rig):
    home = rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.visible = {"Home": 60}
    await rig.run(rig.config.check_every_s)
    assert rig.phase == "joined" and rig.fb.state()["uuid"] == home
    await rig.run(TICK_S)
    assert not rig.nm.held


async def test_stays_on_the_hotspot_while_a_phone_is_connected(rig):
    rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.clients, rig.nm.visible = 1, {"Home": 60}
    await rig.run(29 * 60)
    state = rig.fb.state()
    assert state["phase"] == "hotspot" and state["hotspot_clients"] == 1
    assert state["in_range"] == ["Home"]
    rig.nm.clients = 0
    await rig.run(120)
    assert rig.phase == "joined"


async def test_leaves_anyway_after_30_minutes_in_range(rig):
    home = rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.clients, rig.nm.visible = 1, {"Home": 60}
    scans = rig.count("scan")
    while rig.count("scan") == scans:
        await rig.run(TICK_S)
    await rig.run(29 * 60)
    assert rig.count("activate") == 0
    await rig.run(2 * 60)
    assert rig.phase == "joined" and rig.fb.state()["uuid"] == home


async def test_one_check_without_the_network_starts_the_30_minutes_again(rig):
    rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.clients, rig.nm.visible = 1, {"Home": 60}
    await rig.run(20 * 60)
    rig.nm.visible = {}
    await rig.run(120)
    rig.nm.visible = {"Home": 60}
    await rig.run(28 * 60)
    assert rig.phase == "hotspot"
    await rig.run(5 * 60)
    assert rig.phase == "joined"


async def test_switch_with_clients_0_means_never(tmp_path):
    rig = Rig(tmp_path, switch_with_clients_min=0)
    rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.clients, rig.nm.visible = 1, {"Home": 60}
    await rig.run(5 * 3600)
    assert rig.phase == "hotspot" and rig.count("activate") == 0


async def test_an_unknown_number_of_phones_counts_as_somebody(rig):
    rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.fail, rig.nm.visible = {"hotspot_clients"}, {"Home": 60}
    await rig.run(600)
    assert rig.phase == "hotspot" and rig.fb.state()["hotspot_clients"] is None
    assert rig.count("activate") == 0


async def test_networks_with_autoconnect_off_are_never_joined_by_themselves(rig):
    rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Camp": 60}
    await rig.run(3600)
    assert rig.phase == "hotspot" and rig.count("activate") == 0
    assert rig.fb.state()["in_range"] == ["Camp"]


async def test_a_blocked_profile_is_joined_by_explicit_activation(rig):
    # NetworkManager gave up on it: the link just stays disconnected
    home = rig.nm.save("Home", PASSWORD)
    rig.nm.visible, rig.nm.passwords = {"Home": 60}, {"Home": PASSWORD}
    await rig.run(TICK_S)
    assert rig.count("activate", home) == 1 and rig.phase == "joined"


async def test_scan_refused_while_hotspot_drops_it_only_with_no_clients(rig):
    rig.nm.save("Home")
    rig.nm.scans_while_hotspot = False
    await rig.hotspot()
    rig.nm.clients = 1
    await rig.run(600)
    assert rig.phase == "hotspot" and rig.count("hotspot_down") == 0
    rig.nm.clients = 0
    await rig.run(120)
    assert rig.phase == "hotspot" and rig.count("hotspot_down") == 1
    assert rig.fb.state()["problem"] == ""
    rig.nm.visible = {"Home": 60}
    await rig.run(120)
    assert rig.phase == "joined"


# joins that fail

async def test_a_failed_join_puts_the_hotspot_back_and_backs_off(rig):
    home = rig.nm.save("Home", "wrong-one")
    rig.nm.passwords = {"Home": PASSWORD}
    await rig.hotspot()
    rig.nm.visible = {"Home": 60}
    tried = []
    rig.during("activate", lambda: tried.append(rig.now))
    await rig.run(120)
    assert len(tried) == 1 and rig.phase == "hotspot" and rig.nm.held
    assert rig.last_join == {"ssid": "Home", "ok": False, "reason": NOT_JOINED}
    await rig.run(8 * 3600)
    waits = [b - a for a, b in zip(tried, tried[1:], strict=False)]
    check = rig.config.check_every_s
    for wait, backoff in zip(waits, [300, 600, 1200, 2400, 3600, 3600, 3600], strict=False):
        assert backoff <= wait <= backoff + check
    assert len(waits) >= 7 and BACKOFF_MAX_S == 3600
    assert rig.count("activate", home) == len(tried)


async def test_the_back_off_counts_from_the_end_of_the_join(tmp_path):
    rig = Rig(tmp_path, check_every_s=30)
    rig.nm.save("Home", "wrong-one")
    rig.nm.visible, rig.nm.passwords = {"Home": 60}, {"Home": PASSWORD}
    tried = []
    rig.takes("activate", 90)
    rig.during("activate", lambda: tried.append(rig.now))
    await rig.run(600)
    assert tried[1] - tried[0] >= 390


async def test_the_hotspot_stays_up_a_whole_interval_between_failing_networks(rig):
    for name in ("One", "Two", "Three"):
        rig.nm.save(name, "wrong-one")
        rig.nm.passwords[name] = PASSWORD
    await rig.hotspot()
    rig.nm.visible = {"One": 60, "Two": 50, "Three": 40}
    began, ended = [], []
    rig.takes("activate", 90)
    rig.during("activate", lambda: began.append(rig.now))
    rig.during("hotspot_up", lambda: ended.append(rig.now))
    await rig.run(900)
    assert len(began) >= 3
    for end, begin in zip(ended, began[1:], strict=False):
        assert begin - end >= rig.config.check_every_s


async def test_a_join_that_hangs_is_a_failed_join(rig):
    home = rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.visible, rig.nm.fail = {"Home": 60}, {"activate"}
    await rig.run(240)
    assert rig.count("activate", home) == 1 and rig.phase == "hotspot"
    assert rig.last_join["reason"] == NOT_JOINED
    rig.fb.request_join(home, False)  # nothing is under way


async def test_changing_the_password_clears_the_back_off(rig):
    home = rig.nm.save("Home", "wrong-one")
    rig.nm.visible, rig.nm.passwords = {"Home": 60}, {"Home": PASSWORD}
    await rig.run(TICK_S)
    assert rig.count("activate") == 1
    await rig.nm.set_password(home, PASSWORD)
    rig.fb.forget(home)
    await rig.run(120)
    assert rig.phase == "joined"


async def test_a_join_that_succeeds_clears_the_back_off(rig):
    home = rig.nm.save("Home", "wrong-one")
    rig.nm.visible, rig.nm.passwords = {"Home": 60}, {"Home": PASSWORD}
    await rig.run(TICK_S)
    rig.nm.stored[home] = PASSWORD
    await rig.join(home)
    await rig.run(300)
    assert rig.phase == "joined"
    rig.nm.active, rig.nm.stored[home] = "", "wrong-one"
    await rig.run(TICK_S)
    assert rig.count("activate") == 3
    await rig.run(420)  # 300 s again, not 600
    assert rig.count("activate") == 4


# joins asked for

async def test_trial_kept(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    seen = []
    rig.during("activate", lambda: seen.append(rig.fb.state()))
    rig.fb.request_join(camp, True)
    assert rig.phase == "hotspot"
    await rig.run(TICK_S)
    assert (seen[0]["phase"], seen[0]["ssid"], seen[0]["uuid"]) == ("joining", "Camp", camp)
    state = rig.fb.state()
    assert state["phase"] == "trial" and state["trial_left_s"] == 300
    await rig.run(100)
    assert rig.fb.state()["trial_left_s"] == 200 and not rig.fb.kept(camp)
    assert rig.fb.keep() is True
    assert rig.phase == "joined" and rig.fb.kept(camp)
    await rig.run(600)
    assert rig.phase == "joined" and rig.nm.saved[camp].autoconnect
    assert rig.fb.state()["trial_left_s"] is None and rig.fb.keep() is False


async def test_the_answer_gets_3_s_before_the_join(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.hotspot()
    rig.fb.request_join(camp, True)
    rig.now += 2
    await rig.fb.tick()
    assert rig.count("activate") == 0
    rig.now += 1
    await rig.fb.tick()
    assert rig.count("activate") == 1


async def test_trial_not_kept_goes_back_and_turns_autoconnect_off(rig):
    camp = rig.nm.save("Camp")  # as after a change of its password
    rig.nm.visible = {"Camp": 60}
    rig.config = replace(rig.config, mode="hotspot")
    await rig.run(TICK_S)
    rig.config = replace(rig.config, mode="auto")
    rig.fb.request_join(camp, True)
    await rig.run(100)
    assert rig.phase == "trial"
    await rig.run(3 + 300 + 5 - 100)
    assert rig.phase == "hotspot" and rig.nm.held
    assert rig.last_join == {"ssid": "Camp", "ok": False, "reason": NOT_KEPT}
    assert not rig.nm.saved[camp].autoconnect and not rig.fb.kept(camp)
    await rig.run(3600)
    assert rig.phase == "hotspot" and rig.count("activate") == 1


async def test_trial_not_kept_goes_back_to_the_previous_network(rig):
    home, camp = rig.nm.save("Home"), rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Home": 60, "Camp": 80}
    await rig.run(TICK_S)
    await rig.join(camp, trial=True)
    assert rig.phase == "trial"
    await rig.run(310)
    assert rig.phase == "joined" and rig.fb.state()["uuid"] == home
    assert rig.last_join["reason"] == NOT_KEPT and rig.count("hotspot_up") == 0
    assert not rig.nm.held


async def test_trial_not_kept_with_nowhere_to_go_back_to_brings_the_hotspot(rig):
    home, camp = rig.nm.save("Home"), rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Home": 60, "Camp": 80}
    await rig.run(TICK_S)
    await rig.join(camp, trial=True)
    del rig.nm.visible["Home"]
    await rig.run(310)
    assert rig.phase == "hotspot" and rig.last_join["reason"] == NOT_KEPT
    assert rig.count("activate", home) == 2


async def test_a_new_password_for_the_current_network_not_kept_brings_the_hotspot(rig):
    home = rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    await rig.run(TICK_S)
    await rig.join(home, trial=True)
    await rig.run(310)
    assert rig.phase == "hotspot" and not rig.nm.saved[home].autoconnect


async def test_going_back_after_a_trial_is_tried_until_it_works(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.nm.fail = {"hotspot_up", "set_autoconnect"}
    await rig.run(400)
    assert rig.nm.active == camp
    rig.nm.fail = set()
    await rig.run(HOTSPOT_RETRY_S)
    assert rig.phase == "hotspot" and rig.last_join["reason"] == NOT_KEPT


async def test_autoconnect_after_keep_is_tried_until_it_works(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.nm.fail = {"set_autoconnect"}
    rig.fb.keep()
    await rig.run(60)
    assert not rig.nm.saved[camp].autoconnect
    rig.nm.fail = set()
    await rig.run(AUTOCONNECT_RETRY_S)
    assert rig.nm.saved[camp].autoconnect and rig.fb.state()["problem"] == ""


async def test_autoconnect_that_keeps_failing_is_tried_once_a_minute(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.nm.fail = {"set_autoconnect"}
    rig.fb.keep()
    for _ in range(5 * AUTOCONNECT_RETRY_S // TICK_S):
        await rig.run(TICK_S)
        assert "set_autoconnect failed" in rig.fb.state()["problem"]  # also in between
    assert rig.count("set_autoconnect") == 5 and AUTOCONNECT_RETRY_S == 60
    await rig.fb.stop()  # the last chance
    assert rig.count("set_autoconnect") == 6


async def test_a_new_wish_for_autoconnect_does_not_wait_for_the_old_one(rig):
    camp = rig.nm.save("Camp")
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.nm.fail = {"set_autoconnect", "hotspot_up"}
    await rig.run(302)  # not kept, but the way back fails, so the trial is still there
    assert rig.count("set_autoconnect", camp, False) == 1 and rig.phase == "trial"
    rig.nm.fail = set()
    assert rig.fb.keep()
    await rig.run(TICK_S)
    assert rig.count("set_autoconnect", camp, True) == 1


async def test_a_power_cut_right_after_keep_still_turns_autoconnect_on(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.fb.keep()
    rig.restart()
    await rig.fb.start()
    await rig.run(TICK_S)
    assert rig.fb.kept(camp) and rig.nm.saved[camp].autoconnect
    assert json.loads(rig.path.read_text())["autoconnect"] == {}


async def test_a_state_file_of_before_the_queue_is_read(rig):
    rig.path.write_text(json.dumps({"kept": ["a"], "last_join": None, "held": False}))
    await rig.fb.start()
    assert rig.fb.kept("a")


async def test_stop_right_after_keep_still_turns_autoconnect_on(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.fb.keep()
    await rig.fb.stop()
    assert rig.nm.saved[camp].autoconnect


async def test_a_trial_network_that_is_removed_leaves_no_work(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    await rig.nm.remove(camp)
    rig.fb.forget(camp)
    await rig.run(400)
    assert rig.phase == "hotspot" and rig.fb.state()["problem"] == ""
    assert rig.count("set_autoconnect") == 1


async def test_a_trial_ends_when_the_pi_is_on_another_network(rig):
    camp, home = rig.nm.save("Camp"), rig.nm.save("Home")
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.nm.visible = {"Home": 60}
    rig.nm.active = home  # NetworkManager's own doing
    await rig.run(TICK_S)
    assert rig.phase == "joined" and rig.fb.keep() is False
    assert not rig.nm.saved[camp].autoconnect and not rig.fb.kept(home)


async def test_a_join_of_another_network_during_a_trial_goes_back_to_the_trial(rig):
    camp, other = rig.nm.save("Camp", autoconnect=False), rig.nm.save("Other")
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    await rig.join(other, trial=True)
    assert rig.phase == "trial" and rig.fb.state()["uuid"] == camp
    assert rig.last_join["reason"] == NOT_JOINED
    await rig.run(300)
    assert rig.phase == "hotspot"


async def test_a_second_trial_goes_back_to_where_the_first_one_started(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    other = rig.nm.save("Other", autoconnect=False)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60, "Other": 60}
    await rig.join(camp, trial=True)
    await rig.join(other, trial=True)
    assert rig.phase == "trial" and rig.last_join["ok"]
    await rig.run(310)
    assert rig.phase == "hotspot" and rig.count("activate", camp) == 1


async def test_join_of_a_kept_network_has_no_trial_and_keeps_autoconnect(rig):
    home = rig.nm.save("Home")
    await rig.hotspot()
    rig.nm.clients, rig.nm.visible = 1, {"Home": 60}
    await rig.join(home)
    assert rig.phase == "joined"
    await rig.run(3600)
    assert rig.phase == "joined" and rig.nm.saved[home].autoconnect
    assert rig.count("set_autoconnect") == 0


async def test_failed_requested_join_returns_to_the_previous_network(rig):
    home, camp = rig.nm.save("Home"), rig.nm.save("Camp", "wrong-one", autoconnect=False)
    rig.nm.visible, rig.nm.passwords = {"Home": 60, "Camp": 80}, {"Camp": PASSWORD}
    await rig.run(TICK_S)
    await rig.join(camp, trial=True)
    state = rig.fb.state()
    assert state["phase"] == "joined" and state["uuid"] == home
    assert state["last_join"] == {"ssid": "Camp", "ok": False, "reason": NOT_JOINED}
    await rig.run(TICK_S)
    assert not rig.nm.held and rig.count("hotspot_up") == 0


async def test_when_the_previous_network_is_gone_too_the_hotspot_comes(rig):
    home, camp = rig.nm.save("Home"), rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Home": 60}
    await rig.run(TICK_S)
    rig.takes("activate", 90)
    rig.during("activate", lambda: rig.nm.stored.update({home: "changed-at-the-router"}))
    await rig.join(camp)
    assert rig.phase == "searching"
    await rig.run(TICK_S)
    assert rig.phase == "hotspot"
    assert rig.last_join["ssid"] == "Camp"  # still the join that was asked for


async def test_join_of_a_network_that_does_not_exist_fails_with_a_reason(rig):
    await rig.hotspot()
    await rig.join("no-such-uuid")
    assert rig.phase == "hotspot" and rig.count("activate") == 0
    assert rig.last_join["ok"] is False and "no longer saved" in rig.last_join["reason"]
    rig.fb.request_join("no-such-uuid", False)  # nothing is under way


async def test_second_request_during_a_join_is_busy(rig):
    camp, other = rig.nm.save("Camp"), rig.nm.save("Other")
    rig.fb.request_join(camp, True)
    with pytest.raises(Busy):
        rig.fb.request_join(other, True)
    with pytest.raises(Busy):
        rig.fb.request_hotspot_restart()
    refused = []

    def ask():
        with pytest.raises(Busy):
            rig.fb.request_join(other, True)
        refused.append(True)

    rig.during("profiles", ask)
    rig.during("activate", ask)
    await rig.run(TICK_S)
    assert len(refused) >= 2
    rig.fb.request_hotspot_restart()


async def test_hotspot_restart_takes_it_down_and_up_again(rig):
    await rig.hotspot()
    rig.config = replace(rig.config, hotspot_name="Camper")
    rig.fb.request_hotspot_restart()
    before = len(rig.nm.calls)
    await rig.run(TICK_S)
    moves = [c for c in rig.nm.calls[before:] if c[0].startswith("hotspot_") and c[0][8:] in
             ("down", "up")]
    assert moves == [("hotspot_down",), ("hotspot_up", "Camper")]
    assert rig.phase == "hotspot"


async def test_hotspot_restart_does_nothing_when_it_is_not_up(rig):
    rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    await rig.run(TICK_S)
    rig.fb.request_hotspot_restart()
    await rig.run(TICK_S)
    assert rig.phase == "joined" and rig.count("hotspot_up") == 0


# modes

async def test_mode_hotspot_never_joins(tmp_path):
    rig = Rig(tmp_path, mode="hotspot")
    home = rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    await rig.run(TICK_S)
    assert rig.phase == "hotspot" and rig.nm.held
    await rig.run(3600)
    await rig.join(home)
    assert rig.phase == "hotspot" and rig.count("activate") == 0
    assert rig.last_join["ok"] is False and rig.last_join["reason"]
    assert rig.count("hotspot_up") == 1


async def test_mode_off_takes_the_hotspot_down_and_releases_the_hold(rig):
    home = rig.nm.save("Home")
    await rig.hotspot()
    rig.config = replace(rig.config, mode="off")
    await rig.run(TICK_S)
    assert rig.phase == "off" and rig.nm.active == "" and not rig.nm.held
    rig.nm.visible = {"Home": 60}
    before = len(rig.nm.calls)
    await rig.run(3600)
    assert {call[0] for call in rig.nm.calls[before:]} == {"link"}
    await rig.join(home)
    assert rig.count("activate") == 0 and rig.last_join["ok"] is False
    rig.fb.request_join(home, False)  # nothing is under way


async def test_mode_off_with_one_failing_call_does_the_other(rig):
    await rig.hotspot()
    rig.config, rig.nm.fail = replace(rig.config, mode="off"), {"hold_autoconnect"}
    await rig.run(TICK_S)
    assert rig.phase == "off" and rig.nm.active == "" and rig.nm.held
    rig.nm.fail = set()
    await rig.run(TICK_S)
    assert not rig.nm.held


# what can go wrong

async def test_blocked_radio_is_reported(rig):
    home = rig.nm.save("Home")
    rig.nm.blocked = True
    await rig.run(600)
    assert rig.phase == "blocked" and rig.count("hotspot_up") == 0
    await rig.join(home)
    assert rig.last_join["ok"] is False
    rig.fb.request_join(home, False)  # nothing is under way


async def test_missing_device_is_reported(rig):
    rig.nm.missing = True
    await rig.run(600)
    assert rig.phase == "no_wifi" and rig.count("hotspot_up") == 0


async def test_tick_survives_network_manager_errors(rig):
    rig.nm.save("Home")
    rig.nm.fail = {"link", "scan", "hotspot_up"}
    await rig.run(600)
    assert rig.phase == "no_answer" and "link failed" in rig.fb.state()["problem"]
    rig.nm.fail, rig.nm.visible = set(), {"Home": 60}
    await rig.run(TICK_S)
    assert rig.phase == "joined" and rig.fb.state()["problem"] == ""


@pytest.mark.parametrize("error", [NmError("stuck"), RuntimeError("a bug")])
@pytest.mark.parametrize("method", [
    "link", "profiles", "scan", "activate", "set_autoconnect", "hotspot_up", "hotspot_down",
    "hotspot_clients", "hold_autoconnect", "hostname"])
async def test_no_failing_call_leaves_it_stuck(rig, monkeypatch, method, error):
    async def broken(*args):
        raise error

    rig.nm.save("Home")
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    for start in (0, 200):  # broken from before the join, and from the middle of the trial
        rig.fb.request_join(camp, True)
        await rig.run(start)
        with monkeypatch.context() as patch:
            patch.setattr(rig.nm, method, broken)
            await rig.run(400)
        await rig.run(400)
        assert rig.phase == "hotspot" and rig.nm.held
    rig.nm.visible = {"Home": 60}
    await rig.run(4000)
    assert rig.phase == "joined" and not rig.nm.held


async def test_a_lasting_error_is_logged_once(rig, caplog):
    caplog.set_level(logging.INFO)
    rig.nm.fail = {"link"}
    await rig.run(600)
    assert sum("link failed" in record.getMessage() for record in caplog.records) == 1


# the state file, and the clock

async def test_start_releases_a_hold_left_by_a_crash(rig):
    rig.path.write_text(json.dumps({"kept": [], "last_join": None, "held": True}))
    rig.nm.held = True
    await rig.fb.start()
    assert not rig.nm.held and json.loads(rig.path.read_text())["held"] is False


async def test_a_hold_is_recorded_before_it_is_applied(rig):
    recorded = []
    rig.during("hold_autoconnect",
               lambda: recorded.append(json.loads(rig.path.read_text())["held"]))
    await rig.hotspot()
    assert recorded == [True]


async def test_start_survives_a_network_manager_that_does_not_answer(rig):
    await rig.hotspot()
    rig.restart()
    rig.nm.fail = {"hold_autoconnect", "link"}
    await rig.fb.start()
    rig.nm.fail, rig.nm.active = set(), ""
    await rig.run(TICK_S)
    assert not rig.nm.held


async def test_a_restart_takes_over_the_running_hotspot(rig):
    await rig.hotspot()
    await rig.fb.stop()
    assert rig.nm.active == HOTSPOT_ID and not rig.nm.held
    rig.restart()
    await rig.fb.start()
    await rig.run(TICK_S)
    assert rig.phase == "hotspot" and rig.nm.held and rig.count("hotspot_up") == 1


async def test_kept_and_last_join_survive_a_restart(rig):
    camp = rig.nm.save("Camp", PASSWORD, autoconnect=False)
    rig.nm.visible, rig.nm.passwords = {"Camp": 60}, {"Camp": PASSWORD}
    await rig.join(camp, trial=True)
    rig.fb.keep()
    rig.restart()
    await rig.fb.start()
    assert rig.fb.kept(camp) and rig.last_join["ssid"] == "Camp"
    rig.fb.forget(camp)
    rig.restart()
    await rig.fb.start()
    assert not rig.fb.kept(camp)


@pytest.mark.parametrize("damage", [
    b"\x00\xff{", b"", b"[]", b"7", b'{"kept": 5, "last_join": "x", "held": "yes"}',
    b'{"kept": [["a"], 1], "last_join": {"ssid": 1}}', b"[" * 100_000,
    b'{"kept": [], "last_join": null, "held": false, "trial": {"uuid": "a", "origin": 1}}',
    b'{"kept": ["a"], "last_join": null, "held": false, "autoconnect": {"a": 1}}',
    b'{"kept": ["a"], "last_join": null, "held": false, "autoconnect": ["a"]}'])
async def test_state_file_has_no_timers_and_survives_damage(rig, damage):
    rig.path.write_bytes(damage)
    await rig.fb.start()
    assert rig.last_join is None
    camp = rig.nm.save("Camp", PASSWORD, autoconnect=False)
    rig.nm.visible, rig.nm.passwords = {"Camp": 60}, {"Camp": PASSWORD}
    await rig.join(camp, trial=True)
    rig.fb.keep()
    await rig.run(TICK_S)
    assert json.loads(rig.path.read_text()) == {
        "kept": [camp], "last_join": {"ssid": "Camp", "ok": True, "reason": ""}, "held": False,
        "trial": None, "autoconnect": {}}
    assert [path.name for path in rig.path.parent.iterdir()] == ["state.json"]


async def test_a_state_file_that_cannot_be_written_stops_nothing(tmp_path):
    rig = Rig(tmp_path / "missing")
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.fb.start()
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    assert rig.phase == "trial" and rig.fb.keep()


async def test_no_password_in_the_state_the_file_or_the_log(rig, caplog):
    caplog.set_level(logging.DEBUG)
    camp = rig.nm.save("Camp", PASSWORD, autoconnect=False)
    await rig.nm.set_hotspot_password(PASSWORD)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}  # an open network now: the password is wrong
    await rig.join(camp, trial=True)
    assert rig.last_join["ok"] is False
    assert PASSWORD not in json.dumps(rig.fb.state()) + rig.path.read_text() + caplog.text


@pytest.mark.parametrize("now", [0.0, 1e9])
async def test_a_clock_that_starts_at_any_value_changes_nothing(tmp_path, now):
    rig = Rig(tmp_path, now=now)
    home = rig.nm.save("Home", "wrong-one")
    rig.nm.passwords = {"Home": PASSWORD}
    await rig.fb.start()
    await rig.run(85)
    assert rig.phase == "searching" and rig.count("scan") == 1
    await rig.run(10)
    assert rig.phase == "hotspot"
    rig.nm.visible = {"Home": 60}
    await rig.run(300)
    assert rig.count("activate", home) == 1
    await rig.run(200)
    assert rig.count("activate", home) == 2


def test_it_needs_nothing_of_the_main_service():
    code = ("import sys, bluepowmon.net.fallback, bluepowmon.net.fake\n"
            "print([m for m in ('bleak', 'mcp', 'uvicorn', 'bluepowmon.store', "
            "'bluepowmon.service', 'bluepowmon.web') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


# trials that go wrong

@pytest.mark.parametrize("from_network", [False, True])
async def test_an_expired_trial_does_not_block_recovery(rig, from_network):
    """The hotspot cannot start, and the way back is gone."""
    camp, old = rig.nm.save("Camp", autoconnect=False), rig.nm.save("Old")
    home = rig.nm.save("Home")
    rig.nm.visible = {"Camp": 60, "Old": 50} if from_network else {"Camp": 60}
    await rig.run(100)
    await rig.join(camp, trial=True)
    assert rig.phase == "trial"
    rig.nm.fail, rig.nm.visible = {"hotspot_up"}, {"Camp": 60}
    tries = rig.count("activate", old)
    await rig.run(400)
    rig.nm.visible = {}
    await rig.run(3600)
    assert rig.count("activate", old) - tries <= 1
    assert rig.phase == "searching" and not rig.nm.held
    assert rig.last_join["reason"] == NOT_KEPT and rig.fb.keep() is False
    rig.nm.visible = {"Home": 60}
    await rig.run(120)
    assert rig.phase == "joined" and rig.fb.state()["uuid"] == home


async def test_the_way_back_respects_the_back_off_of_the_old_network(rig):
    camp, old = rig.nm.save("Camp", autoconnect=False), rig.nm.save("Old")
    rig.nm.visible = {"Camp": 60, "Old": 50}
    await rig.run(TICK_S)
    await rig.join(camp, trial=True)
    activate, tried = rig.nm.activate, []

    async def refused_at_once(uuid, timeout_s):  # and the Pi stays where it is
        if uuid == old:
            tried.append(rig.now)
            raise NmError("refused")
        return await activate(uuid, timeout_s)

    rig.nm.activate, rig.nm.fail = refused_at_once, {"hotspot_up"}
    await rig.run(300 + 7200)
    assert rig.nm.active == camp and rig.phase == "trial"
    waits = [b - a for a, b in zip(tried, tried[1:], strict=False)]
    assert waits[:3] == [300, 600, 1200]


def late_error(rig, uuids):
    """These joins work, but the call that looks at the result fails."""
    activate = rig.nm.activate

    async def late(uuid, timeout_s):
        if uuid not in uuids:
            raise NmError("refused at once")
        await activate(uuid, timeout_s)
        raise NmError("link failed")

    rig.nm.activate = late


async def test_a_join_that_worked_with_a_late_error_gets_its_trial_from_a_network(rig):
    home, camp = rig.nm.save("Home"), rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Home": 60, "Camp": 60}
    await rig.run(TICK_S)
    activate = rig.nm.activate
    late_error(rig, {camp})
    await rig.join(camp, trial=True)
    assert rig.nm.active == camp
    rig.nm.activate = activate
    await rig.run(TICK_S)
    assert rig.phase == "trial" and rig.last_join["ok"]
    await rig.run(310)
    assert rig.fb.state()["uuid"] == home and rig.last_join["reason"] == NOT_KEPT


async def test_a_join_that_worked_with_a_late_error_gets_its_trial_from_the_hotspot(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    late_error(rig, {camp})
    rig.nm.fail = {"hotspot_up"}
    await rig.join(camp, trial=True)
    rig.nm.fail = set()
    await rig.run(TICK_S)
    assert rig.phase == "trial"
    await rig.run(310)
    assert rig.phase == "hotspot" and rig.last_join["reason"] == NOT_KEPT


async def test_a_late_result_is_waited_for_while_nothing_is_settled(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Camp": 60}
    late_error(rig, {camp})
    await rig.join(camp, trial=True)
    rig.nm.fail = {"link"}
    await rig.run(30)
    rig.nm.fail, rig.nm.connecting = set(), camp
    await rig.run(30)
    rig.nm.connecting = ""
    await rig.run(TICK_S)
    assert rig.phase == "trial" and rig.fb.state()["uuid"] == camp


async def test_a_failed_request_does_not_make_a_later_join_a_trial(rig):
    home = rig.nm.save("Home")
    await rig.hotspot()
    await rig.join(home, trial=True)  # out of range
    assert rig.phase == "hotspot" and rig.last_join["reason"] == NOT_JOINED
    await rig.run(6 * 3600)
    rig.nm.visible = {"Home": 60}
    await rig.run(120)
    assert rig.phase == "joined"
    await rig.run(TICK_S)
    assert rig.phase == "joined" and rig.fb.state()["trial_left_s"] is None
    await rig.run(24 * 3600)
    assert rig.phase == "joined" and rig.fb.state()["uuid"] == home
    assert rig.nm.saved[home].autoconnect and rig.count("set_autoconnect") == 0


async def test_a_late_error_on_the_network_it_was_on_makes_no_trial(rig):
    home = rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    await rig.run(TICK_S)
    late_error(rig, {home})
    await rig.join(home, trial=True)
    await rig.run(600)
    assert rig.phase == "joined" and rig.nm.saved[home].autoconnect


# networks that drop, and hotspots that do not start

@pytest.mark.parametrize("check_every_s", [30, 120])
async def test_a_network_that_keeps_dropping_does_not_keep_the_hotspot_away(
        tmp_path, check_every_s):
    rig = Rig(tmp_path, check_every_s=check_every_s)
    home = rig.nm.save("Home")
    rig.nm.visible = {"Home": 60}
    joined = []
    rig.during("activate", lambda: joined.append(rig.now))
    hotspot = 0
    for _ in range(4 * 3600 // TICK_S):
        if rig.nm.active == home and rig.now + TICK_S - joined[-1] >= 20:
            rig.nm.active = ""
        await rig.run(TICK_S)
        if rig.now <= 1000 + 3600:
            hotspot += TICK_S * (rig.phase == "hotspot")
    assert hotspot > 0.9 * 3600
    waits = [b - a for a, b in zip(joined, joined[1:], strict=False)]
    assert len(waits) >= 5
    for wait, backoff in zip(waits, [300, 600, 1200, 2400, 3600], strict=False):
        assert backoff <= wait <= backoff + 20 + check_every_s
    assert rig.last_join == {"ssid": "Home", "ok": False, "reason": DROPPED}


async def test_a_trial_network_that_drops_says_so(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    await rig.hotspot()
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.nm.visible = {}
    await rig.run(2 * TICK_S)
    assert rig.phase == "hotspot" and rig.fb.keep() is False
    assert rig.last_join["reason"] == DROPPED


async def test_leaving_a_new_connection_on_purpose_is_no_drop(rig):
    home, camp = rig.nm.save("Home"), rig.nm.save("Camp")
    rig.nm.visible = {"Home": 60}
    await rig.run(TICK_S)
    rig.nm.visible = {"Home": 60, "Camp": 60}
    await rig.join(camp)
    assert rig.last_join == {"ssid": "Camp", "ok": True, "reason": ""}
    rig.config = replace(rig.config, mode="hotspot")
    await rig.run(TICK_S)
    rig.config = replace(rig.config, mode="auto")
    del rig.nm.visible["Camp"]
    await rig.run(120)
    assert rig.fb.state()["uuid"] == home and rig.last_join["ok"]


@pytest.mark.parametrize("mode", ["auto", "hotspot"])
async def test_a_hotspot_that_cannot_start_is_tried_once_a_minute(tmp_path, mode):
    rig = Rig(tmp_path, mode=mode)
    rig.nm.save("Home")
    rig.nm.fail = {"hotspot_up"}
    await rig.run(100)
    tries, scans = rig.count("hotspot_up"), rig.count("scan")
    await rig.run(3600)
    assert HOTSPOT_RETRY_S == 60 and rig.count("hotspot_up") - tries == 60
    assert "hotspot_up failed" in rig.fb.state()["problem"]
    if mode == "auto":
        assert rig.count("scan") - scans == 30
        rig.nm.visible = {"Home": 60}
        await rig.run(120)
        assert rig.phase == "joined"


@pytest.mark.parametrize("why", ["restart", "scan"])
async def test_a_hotspot_that_came_up_with_an_error_can_be_taken_down_and_up(rig, why):
    hotspot_up = rig.nm.hotspot_up

    async def late(name):
        await hotspot_up(name)
        raise NmError("nmcli did not answer in time")

    rig.nm.hotspot_up = late
    await rig.run(90)
    assert rig.nm.active == HOTSPOT_ID
    rig.nm.hotspot_up = hotspot_up
    if why == "restart":
        rig.fb.request_hotspot_restart()
        await rig.run(TICK_S)
    else:
        rig.nm.scans_while_hotspot = False
        await rig.run(40)  # the check is 120 s after the first one
    assert rig.count("hotspot_down") == 1 and rig.count("hotspot_up") == 2
    assert rig.phase == "hotspot" and rig.nm.active == HOTSPOT_ID


# a restart of the service during a trial

@pytest.mark.parametrize("no_answer_at_first", [False, True])
async def test_a_trial_goes_on_after_a_restart_with_its_whole_time(rig, no_answer_at_first):
    home = rig.nm.save("Home")
    camp = rig.nm.save("Camp", PASSWORD, autoconnect=False)
    rig.nm.visible, rig.nm.passwords = {"Home": 60, "Camp": 60}, {"Camp": PASSWORD}
    await rig.run(TICK_S)
    await rig.join(camp, trial=True)
    await rig.run(200)
    assert json.loads(rig.path.read_text())["trial"] == {"uuid": camp, "origin": home}
    assert PASSWORD not in rig.path.read_text()
    await rig.fb.stop()
    rig.now = 5.0  # the clock can start again too
    rig.restart()
    if no_answer_at_first:
        rig.nm.fail = {"link"}
    await rig.fb.start()
    if no_answer_at_first:
        await rig.run(30)
        rig.nm.fail = set()
        await rig.run(TICK_S)
    state = rig.fb.state()
    assert (state["phase"], state["ssid"], state["trial_left_s"]) == ("trial", "Camp", 300)
    await rig.run(290)
    assert rig.phase == "trial"
    await rig.run(20)
    assert rig.fb.state()["uuid"] == home
    assert rig.last_join == {"ssid": "Camp", "ok": False, "reason": NOT_KEPT}
    assert json.loads(rig.path.read_text())["trial"] is None


async def test_a_trial_can_be_kept_after_a_restart(rig):
    camp = rig.nm.save("Camp", autoconnect=False)
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.restart()
    await rig.fb.start()
    assert rig.fb.keep() is True
    await rig.run(600)
    assert rig.phase == "joined" and rig.nm.saved[camp].autoconnect and rig.fb.kept(camp)


async def test_a_trial_ends_when_a_restart_finds_the_pi_elsewhere(rig):
    camp = rig.nm.save("Camp")
    rig.nm.visible = {"Camp": 60}
    await rig.join(camp, trial=True)
    rig.nm.active = ""
    rig.restart()
    await rig.fb.start()
    assert rig.last_join == {"ssid": "Camp", "ok": False, "reason": NOT_KEPT}
    assert rig.fb.keep() is False and not rig.nm.saved[camp].autoconnect
    assert json.loads(rig.path.read_text())["trial"] is None
    await rig.run(100)
    assert rig.phase == "hotspot"


async def test_in_use_is_the_network_on_trial_or_being_joined(rig):
    camp, other = rig.nm.save("Camp", autoconnect=False), rig.nm.save("Other", autoconnect=False)
    rig.nm.visible["Camp"] = 60
    assert not rig.fb.in_use(camp)
    rig.fb.request_join(camp, trial=True)
    assert rig.fb.in_use(camp) and not rig.fb.in_use(other)  # waiting
    during = []
    rig.during("activate", lambda: during.append((rig.fb.in_use(camp), rig.fb.in_use(other))))
    await rig.run(TICK_S)
    assert during == [(True, False)]
    assert rig.phase == "trial" and rig.fb.in_use(camp)
    rig.fb.keep()
    assert not rig.fb.in_use(camp)


async def test_in_use_covers_a_join_it_makes_by_itself(rig):
    home = rig.nm.save("Home")
    rig.nm.visible["Home"] = 60
    during = []
    rig.during("activate", lambda: during.append(rig.fb.in_use(home)))
    await rig.run(TICK_S)
    assert during == [True] and not rig.fb.in_use(home)
