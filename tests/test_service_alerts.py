import pytest

from bluepowmon.alerts import Tier
from bluepowmon.service_alerts import ServiceAlerts

WALL0 = 1_800_000_000.0


class Rig:
    def __init__(self):
        self.t, self.repeat_s, self.events = 0.0, 3600, []
        self.alerts = ServiceAlerts(self.events.append, lambda: self.t,
                                    lambda: WALL0 + self.t, lambda: self.repeat_s)

    def set(self, message, tier=Tier.URGENT, key="k"):
        self.alerts.set(key, tier, "the title", message)

    @property
    def sent(self):
        return [(e.kind, e.message) for e in self.events]


@pytest.fixture
def rig():
    return Rig()


def test_raise(rig):
    rig.t = 5
    rig.set("broken")
    [e] = rig.events
    assert (e.wall, e.key, e.tier, e.kind, e.message, e.device) == (
        WALL0 + 5, "k", Tier.URGENT, "raised", "broken", "")
    assert rig.alerts.active() == [{
        "key": "k", "tier": "urgent", "title": "the title", "message": "broken",
        "since": "2027-01-15T08:00:05Z"}]


def test_the_same_key_is_raised_once_and_shows_the_last_text(rig):
    rig.set("broken")
    rig.t = 60
    rig.set("still broken")
    assert rig.sent == [("raised", "broken")]
    [alert] = rig.alerts.active()
    assert alert["message"] == "still broken" and alert["since"] == "2027-01-15T08:00:00Z"


def test_two_keys_do_not_mix(rig):
    rig.set("a")
    rig.set("b", key="other")
    rig.set(None)
    assert [a["key"] for a in rig.alerts.active()] == ["other"]


@pytest.mark.parametrize("tier", list(Tier))
def test_only_an_urgent_one_is_repeated(rig, tier):
    rig.set("one", tier)
    for rig.t, text in ((3599, "two"), (3600, "three"), (7199, "four"), (7200, "five")):
        rig.set(text, tier)
    repeats = [("repeat", "three"), ("repeat", "five")] if tier is Tier.URGENT else []
    assert rig.sent == [("raised", "one"), *repeats]


def test_a_changed_repeat_time_applies(rig):
    rig.set("one")
    rig.t, rig.repeat_s = 600, 600
    rig.set("two")
    assert rig.sent[1:] == [("repeat", "two")]


def test_clear(rig):
    rig.set("broken")
    rig.set(None)
    rig.set(None)
    assert rig.sent == [("raised", "broken"), ("cleared", "Cleared: the title")]
    assert rig.alerts.active() == []
    rig.set("again")
    assert rig.sent[-1] == ("raised", "again")


def test_clear_without_a_raise_gives_nothing(rig):
    rig.set(None)
    assert rig.events == []


def test_a_worse_tier_is_told_at_once(rig):
    rig.set("one", Tier.WARNING)
    rig.t = 60
    rig.set("two", Tier.URGENT)
    rig.t = 3659
    rig.set("three", Tier.URGENT)
    rig.set("four", Tier.WARNING)  # not when it gets better
    assert [(e.tier, e.kind, e.message) for e in rig.events] == [
        (Tier.WARNING, "raised", "one"), (Tier.URGENT, "raised", "two")]


def test_an_alert_can_have_a_repeat_time_of_its_own(rig):
    rig.repeat_s = 60
    for rig.t in range(0, 7200, 60):
        rig.alerts.set("k", Tier.URGENT, "the title", "m", repeat_s=3600)
    assert [e.kind for e in rig.events] == ["raised", "repeat"]


def test_a_level_that_goes_up_and_down_is_not_told_each_time(rig):
    for rig.t in range(0, 7200, 600):
        rig.set("away", Tier.WARNING)
        rig.set("bad", Tier.URGENT)
    assert [(e.tier, e.kind) for e in rig.events] == [
        (Tier.WARNING, "raised"), (Tier.URGENT, "raised"), (Tier.URGENT, "raised")]
