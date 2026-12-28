"""When Bluetooth is restarted, and how. Nothing here has been tried with BlueZ."""
import asyncio
import json
import sys

import pytest

from bluepowmon import recovery
from bluepowmon.recovery import Recovery, Step, run_command

MIN, HOUR = 60, 3600
UP = 10 * 24 * HOUR  # the Pi has been up for long


def steps(r, until_s, boot_s=UP, start_s=0):
    """(minute, step) of a silence that is looked at once a minute. boot_s: how long the Pi
    had been up when it began."""
    found = []
    for t in range(start_s, until_s + 1, MIN):
        if (step := r.next(t, boot_s + t)) is not None:
            found.append((t // MIN, step))
    return found


P, C, R = Step.POWER, Step.COMMAND, Step.REBOOT


@pytest.mark.parametrize(("command", "reboot", "expected"), [
    (False, False, [(15, P)]),
    (True, False, [(15, P), (30, C)]),
    (False, True, [(15, P), (45, R)]),
    (True, True, [(15, P), (30, C), (45, R)]),
])
def test_the_first_round(command, reboot, expected):
    assert steps(Recovery(command, reboot), HOUR) == expected


def test_nothing_before_15_minutes():
    r = Recovery(True, True)
    assert not r.due(899) and r.next(899, UP) is None
    assert r.due(900)


def test_the_waits_between_the_rounds_grow():
    # 1, 2, 4, then every 6 hours after the last step
    assert [t for t, _ in steps(Recovery(False, False), 32 * HOUR)] == [
        15, 75, 195, 435, 795, 1155, 1515, 1875]
    assert steps(Recovery(True, False), 5 * HOUR) == [
        (15, P), (30, C), (90, P), (105, C), (225, P), (240, C)]


def test_steps_that_come_late_are_still_apart():
    assert steps(Recovery(True, True), 7 * HOUR, start_s=5 * HOUR) == [
        (300, P), (315, C), (330, R), (390, P), (405, C), (420, R)]


def test_a_step_that_comes_late_moves_the_next_one():
    r = Recovery(True, True)
    assert r.next(900, UP) is P and r.next(2600, UP) is C
    assert r.next(3499, UP) is None
    assert r.next(3500, UP) is R


def test_an_absence_ends_the_round_but_not_the_waits():
    r = Recovery(True, True)
    r.away()  # before any step: nothing to end
    assert r.next(900, UP) is P
    r.away()
    r.away()
    assert not r.due(900 + 3599) and r.next(4500, UP) is P  # not the command
    assert r.next(5400, UP) is C
    r.away()
    assert not r.due(5400 + 7199) and r.next(5400 + 7200, UP) is P
    r.lasted()
    assert r.next(900, UP) is P and r.next(1800, UP) is C


def test_a_reboot_that_is_not_allowed_is_not_counted():
    r = Recovery(False, True)
    assert r.next(900, UP) is P and r.next(2700, UP, may_reboot=False) is None
    assert r.reboots == 0 and r.next(2700 + 3600, UP) is P


@pytest.mark.parametrize(("seconds", "text"), [
    (900, "15 min"), (7140, "119 min"), (7200, "2 hours"), (47.9 * HOUR, "47 hours"),
    (48 * HOUR, "2 days"), (432480, "5 days")])
def test_how_a_long_time_is_written(seconds, text):
    assert recovery.duration(seconds) == text


def test_no_reboot_within_6_hours_of_a_boot():
    found = steps(Recovery(False, True), 24 * HOUR, boot_s=0)
    # its turns: 0:45, 2:15, 4:45, 9:15, ...
    assert [t for t, s in found if s is R][0] == 9 * 60 + 15


def test_reboots_get_further_apart_also_in_the_next_run():
    saved = None
    waits = []
    for _ in range(4):  # each run begins with a boot
        r = Recovery(False, True, saved)
        t = next(t for t in range(0, 48 * HOUR, MIN) if r.next(t, t) is R)
        waits.append(t / HOUR)
        saved = r.snapshot()
        assert r.reboots == len(waits)
    assert waits[0] >= 6 and waits[1] >= 12 and 24 <= waits[2] == waits[3] <= 31


def test_the_pauses_go_on_in_the_next_run():
    """A run every 40 minutes: the steps come after 1, 2, 4, then every 6 hours all the same."""
    saved, found = None, []
    for began in range(0, 48 * HOUR, 40 * MIN):
        r = Recovery(True, False, saved, UP + began)
        found += [(began // MIN + t, s) for t, s in steps(r, 39 * MIN, UP + began)]
        saved = r.snapshot()
    power = [t for t, s in found if s is P]
    assert power[0] == 15 and len(power) <= 10
    assert all(b - a >= wait for a, b, wait in zip(
        power, power[1:], [60, 120, 240, *[360] * 10], strict=False))
    # the other step follows each time, if need be in the next run
    assert [s for _, s in found] == [P, C] * (len(found) // 2) + [P] * (len(found) % 2)


def test_a_reboot_does_not_come_sooner_after_a_restart():
    """What was heard before it is not known any more, so 15 minutes would not be enough."""
    r = Recovery(True, True)
    assert r.next(900, UP) is P
    run = Recovery(True, True, r.snapshot(), UP + 60)
    assert steps(run, HOUR, UP + 60) == [(15, C), (45, R)]
    assert r.next(1800, UP + 900) is C
    run = Recovery(True, True, r.snapshot(), UP + 960)  # the reboot would be next
    assert steps(run, 100 * MIN, UP + 960) == [(59, P), (74, C), (89, R)]


def test_a_silence_that_began_before_the_run_counts_but_a_reboot_still_waits():
    """The silence is 20 minutes old when the run begins."""
    r = Recovery(True, True, None, UP + 1200, None, UP)
    assert steps(r, 2 * HOUR, start_s=1200) == [(20, P), (35, C), (65, R)]
    # and with a step of the earlier run, 5 minutes ago
    r = Recovery(True, True)
    assert r.next(900, UP + 900) is P
    r = Recovery(True, True, r.snapshot(), UP + 1200, None, UP)
    assert steps(r, 2 * HOUR, start_s=1200) == [(30, C), (65, R)]


def test_an_absence_after_a_restart_ends_the_round():
    r = Recovery(True, False)
    r.next(900, UP)
    r = Recovery(True, False, r.snapshot(), UP + 60)
    r.away()
    assert not r.due(3539) and r.next(3540, UP + 3600) is P


def test_a_step_that_was_taken_out_of_the_config_is_not_waited_for():
    r = Recovery(True, True)
    r.next(900, UP)
    assert steps(Recovery(False, False, r.snapshot(), UP), 2 * HOUR, UP) == [(60, P)]


def test_the_pause_does_not_outlive_a_boot_of_the_pi():
    r = Recovery(True, True)
    steps(r, HOUR)
    after = Recovery(True, True, r.snapshot(), 30)
    assert after.reboots == 1 and steps(after, HOUR, 30) == [(15, P), (30, C)]


def test_a_boot_is_known_by_its_id_whatever_the_time_since():
    r = Recovery(False, False, None, 0, "one")
    steps(r, 10 * HOUR, boot_s=0)
    same = Recovery(False, False, r.snapshot(), 11 * HOUR, "one")
    other = Recovery(False, False, r.snapshot(), 11 * HOUR, "two")
    assert same.restored and not same.due(900) and same.count == r.count > 1
    assert not other.restored and other.due(900) and other.count == 0


def test_a_reading_ends_the_pause_also_for_the_next_run():
    r = Recovery(False, False)
    steps(r, 10 * HOUR)
    r = Recovery(False, False, r.snapshot(), UP + 10 * HOUR)
    assert not r.due(900) and r.begun
    r.lasted()
    assert r.due(900) and not r.begun and r.snapshot() == "0"


def test_after_a_relapse_the_round_goes_on():
    r = Recovery(True, True)
    assert r.next(900, UP + 900) is P
    r.readings_back(UP + 1000)
    r.relapse()
    assert r.next(899, UP + 1899) is None and r.next(900, UP + 1900) is C
    r.readings_back(UP + 2000)  # the last of several
    r.readings_back(UP + 2600)
    r.relapse()
    assert r.next(900, UP + 3500) is R and r.reboots == 1 and r.count == 3


def test_steps_that_help_for_a_while_only_keep_the_first_pause():
    """An hour between the rounds, not more each time: a step brings readings back."""
    r, t, found = Recovery(False, False), 0, []
    for _ in range(6):
        t += 900  # stuck again after 100 s of readings
        while r.next(t - (found[-1] + 100 if found else 0), UP + t) is None:
            t += 60
        found.append(t)
        r.readings_back(UP + t + 100)
        r.relapse()
    assert all(3600 <= b - a <= 3660 for a, b in zip(found, found[1:], strict=False))


def test_a_reading_that_has_not_lasted_yet_is_remembered_in_the_next_run():
    r = Recovery(True, False, None, 0, "one")
    r.next(900, 900)
    r.readings_back(1000)
    later = Recovery(True, False, r.snapshot(), 5000, "one")
    assert later.back_at == 1000 and later.restored and later.count == 1
    later.relapse()
    assert later.next(900, 5900) is C
    assert Recovery(True, False, r.snapshot(), 5000, "two").back_at is None
    # and after a reboot by the service
    r = Recovery(False, True, "1", 0, "two")
    r.readings_back(100)
    later = Recovery(False, True, r.snapshot(), 5000, "two")
    assert (later.back_at, later.reboots) == (100, 1)


GOOD = {"reboots": 1, "rounds": 1, "index": 0, "stepped": 5, "count": 2, "urgent_at": 5,
        "boot": None}


def test_the_state_below_is_good_apart_from_what_is_changed():
    r = Recovery(True, True, json.dumps(GOOD), UP)
    assert (r.reboots, r.count, r.urgent_at, r.unread, r.restored) == (1, 2, 5, False, True)


@pytest.mark.parametrize("saved", [
    "[1]", "true", "1.5", "-1", "{", "", '{"reboots": 1}', *(
        json.dumps({**GOOD, key: value}) for key, value in [
            ("reboots", -1), ("rounds", "x"), ("index", 1.5), ("stepped", float("nan")),
            ("count", None), ("urgent_at", "x"), ("urgent_at", -1), ("boot", 3),
            ("back", "x"), ("back", -1)])])
def test_a_state_that_makes_no_sense_counts_as_many_reboots_and_holds_nothing_up(saved):
    r = Recovery(True, True, saved, UP)
    assert r.reboots == 10 and r.next(900, UP) is P


def test_a_count_that_cannot_be_read_counts_as_many():
    r = Recovery(False, True, "nonsense")
    r.next(900, 0)
    assert r.next(2700, 24 * HOUR - 1) is None
    r = Recovery(False, True, "nonsense")
    r.next(900, 0)
    assert r.next(2700, 24 * HOUR) is R


def test_a_good_reading_starts_all_over():
    r = Recovery(True, True)
    steps(r, 10 * HOUR)
    assert r.snapshot() != "0"
    r.lasted()
    assert r.snapshot() == "0"
    assert steps(r, HOUR) == [(15, P), (30, C), (45, R)]


# --- commands -------------------------------------------------------------------------

async def forever(_s):
    await asyncio.Event().wait()


async def test_a_command_and_the_end_of_its_output():
    code = "import sys; print('x' * 9000); print('the end', file=sys.stderr); sys.exit(3)"
    status, output = await run_command([sys.executable, "-c", code], forever)
    assert status == 3 and output.endswith("the end") and len(output) <= 500


async def test_a_command_that_hangs_is_killed():
    async def limit(s):
        assert s == 60
        await asyncio.sleep(0.05)

    started = []

    async def start(*command, **kw):
        started.append(await asyncio.create_subprocess_exec(*command, **kw))
        return started[0]

    status, _ = await run_command(
        [sys.executable, "-c", "import time; time.sleep(600)"], limit, start)
    assert status is None and started[0].returncode is not None


async def test_nothing_is_left_running_when_cancelled():
    started = []

    async def start(*command, **kw):
        started.append(await asyncio.create_subprocess_exec(*command, **kw))
        return started[0]

    task = asyncio.create_task(run_command(
        [sys.executable, "-c", "import time; time.sleep(600)"], forever, start))
    while not started:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started[0].returncode is not None


@pytest.mark.parametrize(("output", "refused"), [
    ("Failed to restart bluetooth.service: Interactive authentication required.", True),
    ("Failed to restart bluetooth.service: Access denied", True),
    ("Failed to restart bluetooth.service: Unit bluetooth.service not found.", False),
])
def test_what_systemctl_says_without_the_rule(output, refused):
    assert recovery._refused(output) is refused
