import pytest

from bluepowmon.clock import MIN_PLAUSIBLE_WALL, ClockWatch, read_boot_id

WALL = 1_766_000_000.0


class Clocks:
    def __init__(self, wall=WALL):
        self.mono_t, self.wall_t = 50.0, wall
        self.watch = ClockWatch(lambda: self.mono_t, lambda: self.wall_t)

    def look(self, after, jump=0.0):
        """Look after that many seconds, in which the wall clock also jumped."""
        self.mono_t += after
        self.wall_t += after + jump
        trusted = self.watch.observe()
        assert self.watch.trusted is trusted
        return trusted

    def looks(self, seconds, jump=0.0):
        """A look every 30 s; the last answer."""
        return [self.look(30, jump) for _ in range(seconds // 30)][-1]


def test_not_trusted_in_the_first_five_minutes():
    c = Clocks()
    assert not c.watch.trusted
    assert not c.look(0)
    assert not c.looks(270)
    assert not c.look(29)
    assert c.look(1)


@pytest.mark.parametrize("jump", [3600, -3600, 31, -31])
def test_a_jump_ends_the_trust_for_five_minutes(jump):
    c = Clocks()
    assert c.looks(300)
    assert not c.look(30, jump)
    assert not c.looks(270)
    assert c.look(30)


@pytest.mark.parametrize("drift", [1, -1])
def test_a_slow_drift_is_no_jump(drift):
    c = Clocks()
    assert c.looks(300, drift)
    assert all(c.look(30, drift) for _ in range(200))


def test_a_clock_that_is_not_set_is_never_trusted():
    c = Clocks(wall=1000.0)
    assert not c.looks(86400)
    assert not c.look(30, WALL)  # network time arrives
    assert c.looks(300)


def test_the_first_time_that_can_be_right():
    c = Clocks(wall=MIN_PLAUSIBLE_WALL - 301)
    assert not c.look(300)
    assert c.look(1)


def test_for_how_long_it_has_not_been_trusted():
    c = Clocks()
    c.looks(270)
    assert c.watch.untrusted_s == 270
    c.look(30)
    assert c.watch.untrusted_s is None
    c.look(30, jump=1000)
    assert c.watch.untrusted_s == 0  # from that look on
    c.look(30)
    assert c.watch.untrusted_s == 30


def test_a_jump_far_ahead_is_told_for_a_day():
    c = Clocks()
    c.looks(300)
    assert c.watch.jumped_s is None
    c.look(30, jump=3 * 86400)
    assert c.watch.jumped_s is None  # it is not trusted yet
    c.looks(300)
    assert c.watch.jumped_s == 3 * 86400
    c.looks(86400 - 60)
    assert c.watch.jumped_s == 3 * 86400
    c.looks(60)
    assert c.watch.jumped_s is None


@pytest.mark.parametrize("jump", [86000, -3 * 86400])
def test_a_small_jump_or_one_back_is_not_told(jump):
    c = Clocks()
    c.looks(300)
    c.look(30, jump)
    c.looks(300)
    assert c.watch.jumped_s is None


def test_a_jump_ahead_that_is_taken_back_is_not_told_any_more():
    c = Clocks()
    c.looks(300)
    for jump in (3 * 86400, -3 * 86400):
        c.look(30, jump)
        c.looks(300)
    assert c.watch.jumped_s is None


def test_the_first_time_after_a_start_is_no_jump():
    c = Clocks()
    c.look(30, jump=40 * 86400)  # network time
    c.looks(300)
    assert c.watch.jumped_s is None


@pytest.mark.parametrize("content, found", [
    (b"0f3c-11\n", "0f3c-11"), (b"", None), (b" \n", None), (b"\xff\xfe", None), (None, None)])
def test_the_boot_id_or_none_if_it_cannot_be_read(tmp_path, content, found):
    path = tmp_path / "boot_id"
    if content is not None:
        path.write_bytes(content)
    assert read_boot_id(path) == found
    assert read_boot_id(tmp_path) is None  # a folder: another error than a missing file
