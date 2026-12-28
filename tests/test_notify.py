import json
import sqlite3
from dataclasses import replace

import httpx
import pytest

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.notify import (
    LATE_AFTER_S,
    ROUND_MAX,
    Dispatcher,
    LogNotifier,
    NtfyNotifier,
    PermanentRejection,
    _to_json,
    deadman_ping,
)
from bluepowmon.store import Store

URL = "https://ntfy.example/test-topic"
NOW = 1_800_000_000.0


def ev(tier=Tier.URGENT, kind="raised", key="soc_urgent", msg="SoC 10%", wall=NOW):
    return AlertEvent(wall=wall, key=key, tier=tier, kind=kind, message=msg)


def make_client(status=200, record=None, error=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if error:
            raise error
        if record is not None:
            record.append(request)
        return httpx.Response(status)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


async def test_ntfy_urgent_headers_and_body():
    reqs = []
    n = NtfyNotifier(URL, token="tok", client=make_client(record=reqs))
    assert await n.send(ev(Tier.URGENT)) is True
    r = reqs[0]
    assert r.method == "POST" and str(r.url) == URL
    assert r.content == b"SoC 10%"
    assert r.headers["Title"] == "bluepowmon: soc_urgent"
    assert r.headers["Priority"] == "5"
    assert r.headers["Tags"] == "rotating_light"
    assert r.headers["Authorization"] == "Bearer tok"


async def test_ntfy_warning_headers():
    reqs = []
    n = NtfyNotifier(URL, client=make_client(record=reqs))
    assert await n.send(ev(Tier.WARNING, key="battery_silent")) is True
    r = reqs[0]
    assert r.headers["Priority"] == "3"
    assert r.headers["Tags"] == "warning"
    assert "Authorization" not in r.headers


async def test_ntfy_info_not_posted():
    reqs = []
    n = NtfyNotifier(URL, client=make_client(record=reqs))
    assert await n.send(ev(Tier.INFO, kind="note")) is True
    assert reqs == []


async def test_ntfy_failures_return_false():
    assert await NtfyNotifier(URL, client=make_client(status=500)).send(ev()) is False
    err = httpx.ConnectError("down")
    assert await NtfyNotifier(URL, client=make_client(error=err)).send(ev()) is False


@pytest.mark.parametrize("code", [301, 302, 307])
async def test_a_redirect_is_not_a_delivery(store, code, caplog):
    """A captive portal answers like this. Not followed: the token would go along."""
    asked = []

    def handler(request):
        asked.append(str(request.url))
        return httpx.Response(code, headers={"Location": "https://portal.example/login"})

    n = NtfyNotifier(URL, token="tok",
                     client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await n.send(ev()) is False
    assert asked == [URL]
    assert f"HTTP {code}" in caplog.text
    d = Dispatcher(store, [n], wall=lambda: NOW)
    d.enqueue([ev()])
    assert await d.flush() == 0
    assert store.outbox_count() == 1


@pytest.mark.parametrize("error", [
    httpx.ConnectError(f"cannot reach {URL}"), httpx.InvalidURL(f"bad {URL}"),
    ValueError(f"odd {URL}"),
])
async def test_a_failure_is_logged_without_the_url(error, caplog):
    assert await NtfyNotifier(URL, client=make_client(error=error)).send(ev()) is False
    assert await deadman_ping(URL, make_client(error=error)) == type(error).__name__
    ours = [r.getMessage() for r in caplog.records if r.name == "bluepowmon.notify"]
    assert len(ours) == 2
    assert all(type(error).__name__ in m and "ntfy.example" not in m for m in ours)


async def test_dispatcher_failure_leaves_row(store):
    d = Dispatcher(store, [NtfyNotifier(URL, client=make_client(status=500))], wall=lambda: NOW)
    d.enqueue([ev()])
    assert await d.flush() == 0
    assert len(store.outbox_pending()) == 1


async def test_flush_delivers_in_order_and_marks_done(store):
    reqs = []
    d = Dispatcher(store, [NtfyNotifier(URL, client=make_client(record=reqs))], wall=lambda: NOW)
    d.enqueue([ev(msg="one"), ev(msg="two"), ev(msg="three")])
    assert await d.flush() == 3
    assert [r.content for r in reqs] == [b"one", b"two", b"three"]
    assert store.outbox_pending() == []


async def test_flush_stops_at_first_failure(store):
    class Flaky:
        name = "flaky"

        def __init__(self):
            self.seen = []

        async def send(self, event):
            self.seen.append(event.message)
            return event.message != "two"

    f = Flaky()
    d = Dispatcher(store, [f], wall=lambda: NOW)
    d.enqueue([ev(msg="one"), ev(msg="two"), ev(msg="three")])
    assert await d.flush() == 1
    assert f.seen == ["one", "two"]
    assert len(store.outbox_pending()) == 2


async def test_late_event_has_time_prefix(store):
    reqs = []
    notifier = NtfyNotifier(URL, client=make_client(record=reqs))
    d = Dispatcher(store, [notifier], wall=lambda: NOW + 301)
    d.enqueue([ev(wall=NOW)])
    assert await d.flush() == 1
    assert reqs[0].content.decode().startswith("[2027-01-15 08:00 UTC] SoC 10%")


async def test_recent_event_has_no_prefix(store):
    reqs = []
    notifier = NtfyNotifier(URL, client=make_client(record=reqs))
    d = Dispatcher(store, [notifier], wall=lambda: NOW + 299)
    d.enqueue([ev()])
    await d.flush()
    assert reqs[0].content == b"SoC 10%"


async def test_stale_repeat_dropped(store):
    reqs = []
    notifier = NtfyNotifier(URL, client=make_client(record=reqs))
    d = Dispatcher(store, [notifier], wall=lambda: NOW + 301)
    d.enqueue([ev(kind="repeat")])
    await d.flush()
    assert reqs == []
    assert store.outbox_pending() == []


async def test_malformed_row_dropped(store):
    store.outbox_add("not json")
    d = Dispatcher(store, [LogNotifier()], wall=lambda: NOW)
    d.enqueue([ev()])
    assert await d.flush() == 1
    assert store.outbox_pending() == []


async def test_log_notifier_true(caplog):
    with caplog.at_level("INFO"):
        assert await LogNotifier().send(ev()) is True
    assert "soc_urgent" in caplog.text


@pytest.mark.parametrize("code, failure", [
    (204, None), (302, "HTTP 302"), (404, "HTTP 404")])
async def test_deadman_ping_needs_a_2xx(code, failure, caplog):
    assert await deadman_ping(URL, make_client(status=code)) == failure
    ours = [r.getMessage() for r in caplog.records if r.name == "bluepowmon.notify"]
    assert ours == ([f"dead-man ping failed: {failure}"] if failure else [])


async def test_deadman_ping():
    assert await deadman_ping(URL, make_client(status=200)) is None
    assert await deadman_ping(URL, make_client(status=503)) == "HTTP 503"
    assert await deadman_ping(URL, make_client(error=httpx.ConnectError(URL))) == "ConnectError"


class BrokenStore:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise RuntimeError(f"store.{name} broken")

        return fail


class Rec:
    name = "rec"

    def __init__(self, ok=True):
        self.ok = ok
        self.events = []

    async def send(self, event):
        self.events.append(event)
        return self.ok


async def test_send_now_bypasses_store():
    r = Rec()
    d = Dispatcher(BrokenStore(), [r], wall=lambda: NOW)
    assert await d.send_now(ev()) is True
    assert r.events == [ev()]


async def test_send_now_false_when_a_notifier_fails():
    good, bad = Rec(), Rec(ok=False)
    d = Dispatcher(BrokenStore(), [bad, good], wall=lambda: NOW)
    assert await d.send_now(ev()) is False
    assert good.events == [ev()] and bad.events == [ev()]  # every notifier is tried


async def test_send_now_notifier_exception_is_a_failure():
    class Raises:
        name = "raises"

        async def send(self, event):
            raise RuntimeError("boom")

    good = Rec()
    d = Dispatcher(BrokenStore(), [Raises(), good], wall=lambda: NOW)
    assert await d.send_now(ev()) is False
    assert good.events == [ev()]


# --- Task 8: no repeats, no permanent block ---------------------------------

class Scripted:
    """Fails the first `fail` sends, then accepts."""

    def __init__(self, name, fail=0):
        self.name = name
        self.fail = fail
        self.calls = 0

    async def send(self, event):
        self.calls += 1
        if self.calls <= self.fail:
            return False
        return True


async def test_log_notifier_not_repeated_while_ntfy_down(store):
    first, second = Scripted("first"), Scripted("second", fail=3)
    d = Dispatcher(store, [first, second], wall=lambda: NOW)
    d.enqueue([ev()])
    for _ in range(3):
        assert await d.flush() == 0
        assert len(store.outbox_pending()) == 1
    assert await d.flush() == 1
    assert first.calls == 1
    assert store.outbox_pending() == []
    assert d._sent == {}


@pytest.mark.parametrize("code", [400, 401, 403, 404, 413])
async def test_permanent_4xx_drops_event_and_queue_moves_on(store, code, caplog):
    reqs = []
    status_codes = iter([code, 200])

    def handler2(request):
        reqs.append(request)
        return httpx.Response(next(status_codes))

    d = Dispatcher(
        store,
        [NtfyNotifier(URL, client=httpx.AsyncClient(transport=httpx.MockTransport(handler2)))],
        wall=lambda: NOW,
    )
    d.enqueue([ev(msg="bad"), ev(msg="next")])
    with caplog.at_level("ERROR"):
        assert await d.flush() == 2
    assert [r.content for r in reqs] == [b"bad", b"next"]
    assert store.outbox_pending() == []
    assert any(r.levelname == "ERROR" for r in caplog.records)


@pytest.mark.parametrize("code", [429, 500])
async def test_429_and_500_are_retried(store, code):
    d = Dispatcher(store, [NtfyNotifier(URL, client=make_client(status=code))], wall=lambda: NOW)
    d.enqueue([ev()])
    assert await d.flush() == 0
    assert len(store.outbox_pending()) == 1


async def test_title_header_is_ascii():
    reqs = []
    n = NtfyNotifier(URL, client=make_client(record=reqs))
    assert await n.send(ev(key="caf\u00e9")) is True
    reqs[0].headers["Title"].encode("ascii")
    assert reqs[0].headers["Title"] == "bluepowmon: caf?"


async def test_flush_notifier_exception_is_a_failure(store):
    class Raises:
        name = "raises"

        async def send(self, event):
            raise RuntimeError("boom")

    d = Dispatcher(store, [Raises()], wall=lambda: NOW)
    d.enqueue([ev()])
    assert await d.flush() == 0
    assert d.backlog() == 1


async def test_stale_partially_delivered_repeat_leaves_no_sent_entry(store):
    now = {"t": NOW}
    ok, flaky = Scripted("ok"), Scripted("flaky", fail=1)
    d = Dispatcher(store, [ok, flaky], wall=lambda: now["t"])
    d.enqueue([ev(kind="repeat")])
    assert await d.flush() == 0
    assert len(d._sent) == 1
    now["t"] = NOW + LATE_AFTER_S + 1
    await d.flush()
    assert d._sent == {}
    assert store.outbox_pending() == []


# --- final review: a permanent drop is recorded for the dead-man check --------

async def test_dispatcher_records_time_of_permanent_drop(store):
    now = {"t": 500.0}
    d = Dispatcher(store, [NtfyNotifier(URL, client=make_client(status=403))],
                   wall=lambda: NOW, mono=lambda: now["t"])
    assert d.last_drop_at is None
    d.enqueue([ev()])
    assert await d.flush() == 1  # still dropped: the queue moves on
    assert store.outbox_pending() == []
    assert d.last_drop_at == 500.0


async def test_dispatcher_send_now_records_permanent_drop():
    now = {"t": 700.0}
    d = Dispatcher(BrokenStore(), [NtfyNotifier(URL, client=make_client(status=401))],
                   wall=lambda: NOW, mono=lambda: now["t"])
    assert await d.send_now(ev()) is True  # dropped, not retried
    assert d.last_drop_at == 700.0


async def test_dispatcher_no_drop_recorded_for_retryable_failure(store):
    d = Dispatcher(store, [NtfyNotifier(URL, client=make_client(status=500))],
                   wall=lambda: NOW, mono=lambda: 1.0)
    d.enqueue([ev()])
    await d.flush()
    assert await d.send_now(ev()) is False
    assert d.last_drop_at is None


# --- urgent first --------------------------------------------------------------

class Phone:
    """Takes ``limit`` messages, then answers False like a server with 429."""

    name = "phone"

    def __init__(self, limit=1000):
        self.limit, self.got, self.tried, self.hook = limit, [], [], None

    async def send(self, event):
        self.tried.append(event.message)
        if self.hook is not None:
            self.hook(event)
        if len(self.got) >= self.limit:
            return False
        self.got.append(event.message)
        return True


async def test_flush_sends_urgent_then_warning_then_info(store):
    p = Phone()
    d = Dispatcher(store, [p], wall=lambda: NOW)
    d.enqueue([ev(Tier.INFO, "note", "a", "i1"), ev(Tier.WARNING, "note", "b", "w1"),
               ev(Tier.URGENT, key="c", msg="u1"), ev(Tier.INFO, "note", "d", "i2"),
               ev(Tier.WARNING, "note", "e", "w2"), ev(Tier.URGENT, key="f", msg="u2")])
    assert await d.flush() == 6
    assert p.got == ["u1", "u2", "w1", "w2", "i1", "i2"]
    assert store.outbox_count() == 0


async def test_an_urgent_event_behind_a_long_refused_queue_goes_next(store):
    p = Phone(limit=5)
    d = Dispatcher(store, [p], wall=lambda: NOW)
    d.enqueue([ev(Tier.WARNING, "note", "setting_changed", f"w{i}") for i in range(200)])
    assert await d.flush() == 5
    d.enqueue([ev(key="cell_high", msg="cell too high")])
    p.limit = 6
    assert await d.flush() == 1
    assert p.got[-1] == "cell too high"
    p.limit = 1000
    while store.outbox_count():
        assert await d.flush() > 0
    assert p.got == [f"w{i}" for i in range(5)] + ["cell too high"] + [
        f"w{i}" for i in range(5, 200)]  # each once, in order


async def test_an_urgent_event_posted_during_a_flush_goes_next(store):
    p = Phone()
    d = Dispatcher(store, [p], wall=lambda: NOW)

    def post(event):
        if event.message == "w1":
            d.enqueue([ev(msg="urgent")])

    p.hook = post
    d.enqueue([ev(Tier.WARNING, "note", "k", f"w{i}") for i in range(4)])
    assert await d.flush() == 5
    assert p.got == ["w0", "w1", "urgent", "w2", "w3"]


async def test_the_events_of_one_alert_keep_their_order(store):
    """Its tier can rise. Another device's alert with the same key is another alert."""
    def of(device, tier, kind, msg):
        return AlertEvent(wall=NOW, key="k", tier=tier, kind=kind, message=msg, device=device)

    p = Phone()
    d = Dispatcher(store, [p], wall=lambda: NOW)
    d.enqueue([of("b", Tier.WARNING, "raised", "b raised"),
               ev(Tier.WARNING, "note", "other", "other"),
               of("a", Tier.WARNING, "raised", "a raised"),
               of("a", Tier.URGENT, "raised", "a urgent"),
               of("a", Tier.URGENT, "repeat", "a repeat"),
               of("a", Tier.WARNING, "cleared", "a cleared")])
    await d.flush()
    assert p.got == ["a raised", "a urgent", "a repeat", "b raised", "other", "a cleared"]


async def test_a_refused_urgent_event_stops_the_round_and_is_not_repeated_elsewhere(store):
    first, p = Phone(), Phone(limit=0)
    p.name = "second"
    d = Dispatcher(store, [first, p], wall=lambda: NOW)
    d.enqueue([ev(Tier.WARNING, "note", "k", "w"), ev(msg="u")])
    assert await d.flush() == 0
    assert p.tried == ["u"]
    p.limit = 9
    assert await d.flush() == 2
    assert first.got == ["u", "w"] and p.got == ["u", "w"]
    assert d._sent == {}


async def test_a_round_is_limited_and_what_is_dropped_does_not_count(store):
    p = Phone()
    d = Dispatcher(store, [p], wall=lambda: NOW + LATE_AFTER_S + 1)
    d.enqueue([ev(kind="repeat", key=f"k{i}", msg="old") for i in range(60)])
    store.outbox_add("not json")
    d.enqueue([ev(Tier.WARNING, "note", "k", f"w{i}", wall=NOW + 300) for i in range(60)])
    assert await d.flush() == ROUND_MAX == 50
    assert store.outbox_count() == 10
    assert p.got == [f"w{i}" for i in range(50)]


# --- a long outage --------------------------------------------------------------

def repeat(msg, key="soc_urgent", device="", wall=NOW):
    return AlertEvent(wall=wall, key=key, tier=Tier.URGENT, kind="repeat", message=msg,
                      device=device)


def queued(store):
    return [json.loads(text)["message"] for _, text in store.outbox_pending()]


class DeleteSpy:
    """Wraps a Store and notes each call that removes rows; may refuse them."""

    def __init__(self, inner, broken=False):
        self.inner, self.broken, self.deletes = inner, broken, []

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name not in ("outbox_done", "outbox_done_many"):
            return attr

        def delete(arg):
            self.deletes.append(name)
            if self.broken:
                raise sqlite3.OperationalError("disk I/O error")
            return attr(arg)

        return delete


async def test_a_repeat_replaces_the_unsent_one_before(store):
    p = Phone(limit=0)
    d = Dispatcher(store, [p], wall=lambda: NOW)
    d.enqueue([ev(msg="raised")])
    for i in range(100):
        d.enqueue([repeat(f"r{i}")])
        assert await d.flush() == 0
    assert queued(store) == ["raised", "r99"]
    p.limit = 9
    assert await d.flush() == 2
    assert p.got == ["raised", "r99"]


def test_repeats_of_other_alerts_and_devices_stay(store):
    d = Dispatcher(store, [], wall=lambda: NOW)
    d.enqueue([repeat("a"), repeat("b", key="other"), repeat("c", device="second"),
               ev(msg="raised"), ev(Tier.WARNING, "cleared", msg="cleared"),
               ev(Tier.INFO, "note", msg="note"), repeat("a2")])
    assert queued(store) == ["b", "c", "raised", "cleared", "note", "a2"]


def returned(msg, **kw):
    return replace(repeat(msg, **kw), kind="returned")


def test_a_return_replaces_only_the_unsent_return_of_the_same_alert(store):
    d = Dispatcher(store, [], wall=lambda: NOW)
    d.enqueue([ev(msg="raised"), ev(kind="cleared", msg="cleared"), repeat("r1"), returned("b1"),
               returned("other", key="other"), returned("second", device="second")])
    d.enqueue([returned("b2")])
    d = Dispatcher(store, [], wall=lambda: NOW)  # after a restart
    d.enqueue([returned("b3"), repeat("r2")])
    assert queued(store) == ["raised", "cleared", "other", "second", "b3", "r2"]


async def test_a_return_waits_for_delivery_however_old_it_is(store):
    p = Phone()
    d = Dispatcher(store, [p], wall=lambda: NOW)
    d.enqueue([returned("back", wall=NOW - 86400)])
    await d.flush()
    assert len(p.got) == 1 and p.got[0].endswith("back")


async def test_a_repeat_one_notifier_has_taken_is_replaced_too(store):
    first, second = Phone(), Phone(limit=0)
    second.name = "second"
    d = Dispatcher(store, [first, second], wall=lambda: NOW)
    d.enqueue([repeat("r1")])
    assert await d.flush() == 0
    assert len(d._sent) == 1
    d.enqueue([repeat("r2")])
    assert d._sent == {}
    assert queued(store) == ["r2"]
    second.limit = 9
    assert await d.flush() == 1
    assert first.got == ["r1", "r2"] and second.got == ["r2"]
    assert d._sent == {} and d._repeats == {}


@pytest.mark.parametrize("limit, left", [(0, ["r1", "r2"]), (9, [])])
@pytest.mark.parametrize("kind", ["repeat", "returned"])
async def test_a_repeat_being_sent_is_not_dropped(store, limit, left, kind):
    p = Phone(limit)
    d = Dispatcher(store, [p], wall=lambda: NOW)
    during = []

    def post(event):
        if event.message == "r1":
            d.enqueue([replace(repeat("r2"), kind=kind)])
            during.extend(queued(store))

    p.hook = post
    d.enqueue([replace(repeat("r1"), kind=kind)])
    await d.flush()
    assert during == ["r1", "r2"]
    assert queued(store) == left
    assert p.tried == (["r1"] if left else ["r1", "r2"])
    p.hook = None
    # the newest one is known, whether r1 went out or not
    d.enqueue([replace(repeat("r3"), kind=kind)])
    assert queued(store) == left[:1] + ["r3"]


async def test_stale_repeats_go_in_one_transaction(store):
    for i in range(500):
        store.outbox_add(_to_json(repeat(f"r{i}")))
    store.outbox_add(_to_json(ev(msg="raised", wall=NOW + LATE_AFTER_S)))
    spy, p = DeleteSpy(store), Phone()
    d = Dispatcher(spy, [p], wall=lambda: NOW + LATE_AFTER_S + 1)
    assert await d.flush() == 1
    assert p.got == ["raised"]
    assert spy.deletes == ["outbox_done_many", "outbox_done"]  # the stale ones, the sent one
    assert store.outbox_count() == 0


async def test_an_alert_goes_out_although_stale_repeats_cannot_be_removed(store):
    for event in (ev(msg="raised", wall=NOW + LATE_AFTER_S), repeat("old")):
        store.outbox_add(_to_json(event))
    p = Phone()
    d = Dispatcher(DeleteSpy(store, broken=True), [p], wall=lambda: NOW + LATE_AFTER_S + 1)
    with pytest.raises(sqlite3.OperationalError):
        await d.flush()
    assert p.got == ["raised"]


async def test_a_repeat_that_gets_stale_during_a_flush_is_dropped(store):
    now = {"t": NOW}
    p = Phone()
    d = Dispatcher(store, [p], wall=lambda: now["t"])
    p.hook = lambda event: now.update(t=NOW + LATE_AFTER_S + 1)
    d.enqueue([ev(msg="raised"), repeat("r")])
    assert await d.flush() == 1
    assert p.got == ["raised"]
    assert store.outbox_count() == 0 and d._repeats == {}


def test_replacing_works_after_a_restart(store):
    store.outbox_add("not json")
    Dispatcher(store, [], wall=lambda: NOW).enqueue([ev(msg="raised"), repeat("r1")])
    d = Dispatcher(store, [], wall=lambda: NOW)
    d.enqueue([repeat("r2")])
    rows = [text for _, text in store.outbox_pending()]
    assert rows == ["not json", _to_json(ev(msg="raised")), _to_json(repeat("r2"))]


def test_a_repeat_that_cannot_be_queued_leaves_the_one_before(store, monkeypatch):
    d = Dispatcher(store, [], wall=lambda: NOW)
    d.enqueue([repeat("r1")])
    with monkeypatch.context() as m:
        m.setattr(store, "outbox_replace", BrokenStore().outbox_replace)
        with pytest.raises(RuntimeError):
            d.enqueue([repeat("r2")])
    assert queued(store) == ["r1"]
    d.enqueue([repeat("r2")])
    assert queued(store) == ["r2"]


async def test_forget_queue_reads_the_queue_again(store):
    d = Dispatcher(store, [Scripted("ok"), Scripted("down", fail=9)], wall=lambda: NOW)
    d.enqueue([repeat("r1")])
    await d.flush()
    d.enqueue([ev(msg="raised")])
    [old, _] = store.outbox_pending()
    store.outbox_done(old[0])  # another database: other rows, other ids
    store.outbox_add(old[1])
    d.forget_queue()
    assert d._sent == {} and not d._added
    d.enqueue([repeat("r2")])
    assert queued(store) == ["raised", "r2"]


# --- what waits, and why ------------------------------------------------------------------

async def test_waiting_follows_the_outbox(store):
    now = {"t": 100.0}
    status = {"code": 500}
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(status["code"])))
    d = Dispatcher(store, [NtfyNotifier(URL, client=client)], wall=lambda: NOW,
                   mono=lambda: now["t"])
    d.enqueue([ev(), ev(Tier.INFO, "note", "n")])
    d.enqueue([ev(Tier.WARNING, "returned", "k")], waited_s=40)
    now["t"] += 10
    assert d.waiting(False) == [10, 50]
    d.enqueue([ev(Tier.WARNING, "returned", "k")])  # news of an alert that waits already
    assert d.waiting(False) == [10, 50]
    await d.flush()
    assert d.waiting(True) == [10, 50] and d.last_failure == (NOW, "HTTP 500")
    now["t"] += 5
    assert d.failure_within(5) == "HTTP 500" and d.failure_within(4) is None
    status["code"] = 200
    await d.flush()
    assert d.waiting(True) == [] and d.last_drop() is None
    d.enqueue([ev()])
    d.forget_queue()  # another database
    assert d.waiting(True) == []


async def test_waiting_does_not_believe_a_time_from_before_the_clock_was_set(store):
    Dispatcher(store, [], wall=lambda: 5.0).enqueue([ev(wall=5.0)])
    d = Dispatcher(store, [NtfyNotifier(URL, client=make_client(status=500))],
                   wall=lambda: NOW, mono=lambda: 1.0)
    await d.flush()
    assert d.waiting(True) == [0]


@pytest.mark.parametrize("error, reason", [
    (PermanentRejection("HTTP 404"), "HTTP 404"),
    (PermanentRejection(f"no {URL}"), "PermanentRejection"), (OSError(URL), "OSError")])
async def test_the_reason_never_has_the_text_of_an_error(store, error, reason):
    class Broken:
        name = "x"

        async def send(self, event):
            raise error

    d = Dispatcher(store, [Broken()], wall=lambda: NOW)
    await d.send_now(ev())
    assert d.last_failure == (NOW, reason)
