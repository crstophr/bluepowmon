import pytest

from bluepowmon.config import ControlConfig
from bluepowmon.controller import ChargeController, Command, Mode
from bluepowmon.readings import BatteryReading, ColdLimits

LIMITS = ColdLimits(trip_c=0.0, recover_c=2.0)
WALL = 1_766_000_000.0  # a plausible 2025 wall clock
DAY = 86400
S, T = Mode.STORAGE, Mode.TRAVEL


def reading(soc=55, current=0.0, temp=20.0, charge_on=True, protections=(), ts=0.0,
            cells=(3.3, 3.3, 3.3, 3.3)):
    return BatteryReading(
        ts=ts, soc=soc, voltage=13.2, current=current,
        cell_voltages=cells, cell_temp_c=temp,
        mos_temp_c=25.0, pcb_temp_c=25.0, remaining_ah=55.0, full_ah=100.0,
        design_ah=100.0, cycles=7, charge_mos_on=charge_on, discharge_mos_on=True,
        protections=tuple(protections), faults=(), warnings=(),
    )


def ctl(saved=None, **cfg):
    return ChargeController(ControlConfig(**cfg), LIMITS, saved)


def step(c, mono, mode, r, age=5.0, wall=None, clock_ok=True):
    return c.step(mono, WALL + mono if wall is None else wall, mode, r, age, clock_ok=clock_ok)


# --- wanted state -----------------------------------------------------------

def test_travel_turns_charge_on():
    d = step(ctl(), 0, T, reading(charge_on=False))
    assert d.command is Command.CHARGE_ON
    assert d.wanted_on is True
    assert "charge_on_sent" in d.events


def test_travel_already_on_sends_nothing():
    d = step(ctl(), 0, T, reading(charge_on=True))
    assert d.command is Command.NONE
    assert d.wanted_on is True


def test_storage_off_at_60():
    d = step(ctl(), 0, S, reading(soc=60, charge_on=True))
    assert d.command is Command.CHARGE_OFF
    assert d.wanted_on is False
    assert "charge_off_sent" in d.events


def test_storage_on_at_50():
    d = step(ctl(), 0, S, reading(soc=50, charge_on=False))
    assert d.command is Command.CHARGE_ON


def test_storage_between_keeps_state():
    c = ctl()
    assert step(c, 0, S, reading(soc=55, charge_on=False)).command is Command.NONE
    assert step(c, 60, S, reading(soc=55, charge_on=False)).wanted_on is False
    c2 = ctl()
    d = step(c2, 0, S, reading(soc=55, charge_on=True))
    assert d.command is Command.NONE and d.wanted_on is True
    # charge up to 60, off, then drift down through the band: stays off until 50
    assert step(c2, 60, S, reading(soc=60, charge_on=True)).command is Command.CHARGE_OFF
    assert step(c2, 120, S, reading(soc=58, charge_on=False)).command is Command.NONE
    d = step(c2, 180, S, reading(soc=51, charge_on=False))
    assert d.command is Command.NONE and d.wanted_on is False
    assert step(c2, 240, S, reading(soc=50, charge_on=False)).command is Command.CHARGE_ON


def test_storage_enter_above_band_turns_off():
    c = ctl()
    assert step(c, 0, T, reading(soc=90, charge_on=True)).command is Command.NONE
    d = step(c, 60, S, reading(soc=90, charge_on=True))
    assert d.command is Command.CHARGE_OFF
    assert "mode_changed" in d.events


def test_no_resend_when_confirmed():
    c = ctl()
    sent = []
    on = False
    for i in range(100):
        d = step(c, i * 60, T, reading(charge_on=on))
        if d.command is not Command.NONE:
            sent.append(d.command)
            c.confirm_sent(i * 60 + 1, d.command, True)
            on = True
    assert sent == [Command.CHARGE_ON]


# --- cold rule --------------------------------------------------------------

def test_cold_blocks_on_below_trip():
    d = step(ctl(), 0, T, reading(temp=-1.0, charge_on=False))
    assert d.command is Command.NONE
    assert d.cold_blocked is True
    assert d.wanted_on is True


def test_cold_hysteresis_until_recover():
    c = ctl()
    assert step(c, 0, T, reading(temp=-1.0, charge_on=False)).cold_blocked
    d = step(c, 60, T, reading(temp=1.0, charge_on=False))
    assert d.command is Command.NONE and d.cold_blocked
    d = step(c, 120, T, reading(temp=2.0, charge_on=False))
    assert d.command is Command.CHARGE_ON and not d.cold_blocked


def test_cold_between_trip_and_recover_allowed_if_never_below_trip():
    d = step(ctl(), 0, T, reading(temp=1.0, charge_on=False))
    assert d.command is Command.CHARGE_ON


def test_cold_latch_tracked_while_charge_on():
    c = ctl()
    step(c, 0, T, reading(temp=-1.0, charge_on=True))  # latch set while on
    d = step(c, 60, T, reading(temp=1.0, charge_on=False))  # battery cut charge
    assert d.command is Command.NONE and d.cold_blocked


def test_cold_never_turns_off():
    d = step(ctl(), 0, T, reading(temp=-10.0, charge_on=True))
    assert d.command is Command.NONE
    assert d.cold_blocked is False


def test_unknown_temp_blocks_on():
    d = step(ctl(), 0, T, reading(temp=None, charge_on=False))
    assert d.command is Command.NONE and d.cold_blocked


def test_implausible_temp_blocks_on():
    for t in (-273.0, -41.0, 101.0):
        d = step(ctl(), 0, T, reading(temp=t, charge_on=False))
        assert d.command is Command.NONE and d.cold_blocked, t


def test_stale_reading_blocks_everything():
    c = ctl()
    for r in (reading(charge_on=False), reading(soc=90, charge_on=True)):
        d = step(c, 0, S, r, age=301)
        assert d.command is Command.NONE and d.wanted_on is None
    d = c.step(0, WALL, T, None, None)
    assert d.command is Command.NONE and d.wanted_on is None


def test_stale_step_does_not_touch_latch():
    c = ctl()
    step(c, 0, T, reading(temp=-1.0, charge_on=False))
    step(c, 60, T, reading(temp=5.0, charge_on=False), age=301)  # ignored
    assert step(c, 120, T, reading(temp=1.0, charge_on=False)).cold_blocked


def test_mode_none_fails_toward_charging_when_warm():
    d = step(ctl(), 0, None, reading(soc=90, charge_on=False))
    assert d.command is Command.CHARGE_ON


def test_mode_none_respects_cold_rule():
    d = step(ctl(), 0, None, reading(temp=-5.0, charge_on=False))
    assert d.command is Command.NONE and d.cold_blocked


# --- self protection and retries -------------------------------------------

def test_self_protecting_not_resent():
    c = ctl()
    for i in range(10):
        d = step(c, i * 60, T, reading(charge_on=False, protections=("charge_low_temp",)))
        assert d.command is Command.NONE
        assert d.self_protecting is True
        assert d.write_failed is False


def test_overdischarge_flag_does_not_block_on():
    # I2: an over-discharged battery is exactly the one that must charge
    c = ctl(mode="storage")
    d = step(c, 0, S, reading(soc=50, charge_on=False, protections=("cell_overdischarge",)))
    assert d.command is Command.CHARGE_ON
    assert d.self_protecting is False


def test_charge_blocking_flag_is_self_protecting():
    c = ctl()
    d = step(c, 0, T, reading(charge_on=False, protections=("cell_overcharge",)))
    assert d.command is Command.NONE and d.self_protecting is True


def test_three_attempts_then_write_failed():
    c = ctl()
    off = reading(charge_on=False)
    sends = []
    failed_events = 0
    for t in range(0, 120, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            sends.append(t)
            c.confirm_sent(t, d.command, True)
        failed_events += "write_failed" in d.events
    assert sends == [0, 15, 30]
    assert d.write_failed is True
    assert failed_events == 1


def test_failed_ack_is_retried():
    c = ctl()
    off = reading(charge_on=False)
    d = step(c, 0, T, off)
    c.confirm_sent(1, d.command, False)
    assert step(c, 10, T, off).command is Command.NONE
    assert step(c, 16, T, off).command is Command.CHARGE_ON


def test_undelivered_write_does_not_consume_an_attempt():
    # C1: phone app connected / adapter busy: the command never reached the battery
    c = ctl()
    off = reading(charge_on=False)
    sends = []
    for t in range(0, 600, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            sends.append(t)
            c.confirm_sent(t, d.command, ok=False, delivered=False)
        assert d.write_failed is False
    assert sends == list(range(0, 600, 15))


def test_undelivered_then_acked_ignored_still_gets_all_attempts():
    c = ctl()
    off = reading(charge_on=False)
    d = step(c, 0, T, off)
    c.confirm_sent(0, d.command, ok=False, delivered=False)
    sends = []
    for t in range(15, 200, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            sends.append(t)
            c.confirm_sent(t, d.command, ok=True)
    assert sends == [15, 30, 45]
    assert d.write_failed is True


def test_dry_run_unacked_still_counts_attempts():
    c = ctl()
    off = reading(charge_on=False)
    sends = []
    for t in range(0, 120, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            sends.append(t)
            c.confirm_sent(t, d.command, ok=False)
    assert sends == [0, 15, 30]
    assert d.write_failed is True


def test_write_failed_with_on_wanted_first_retry_after_600_s():
    c = ctl()
    off = reading(charge_on=False)
    sends, failed_events = [], 0
    for t in range(0, 1900, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            assert d.command is Command.CHARGE_ON
            sends.append(t)
            c.confirm_sent(t, d.command, ok=True)
        failed_events += "write_failed" in d.events
        if t >= 45:
            assert d.write_failed is True  # alert stays raised
    assert sends == [0, 15, 30, 630, 1830]  # gaps 600, 1200 (backed off)
    assert failed_events == 1


def _on_sends_until(c, off, end, start=0, step_s=5):
    sends = []
    for t in range(start, end, step_s):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            assert d.command is Command.CHARGE_ON
            sends.append(t)
            c.confirm_sent(t, d.command, ok=True)
    return sends


def test_on_retry_backs_off_after_write_failed():
    c = ctl()
    sends = _on_sends_until(c, reading(charge_on=False), 82_000)
    assert sends[:3] == [0, 15, 30]
    gaps = [b - a for a, b in zip(sends[2:], sends[3:], strict=False)]
    assert gaps == [600, 1200, 2400, 4800, 9600, 19200, 21600, 21600]


def test_backoff_resets_when_confirmed():
    c = ctl()
    off = reading(charge_on=False)
    sends = _on_sends_until(c, off, 2000)
    assert sends == [0, 15, 30, 630, 1830]  # second gap is 1200
    # the battery finally reports on: confirmed, state resets
    assert step(c, 2000, T, reading(charge_on=True)).command is Command.NONE
    # a later new failure starts from the first gap again
    sends = _on_sends_until(c, off, 4000, start=2005)
    assert sends[:4] == [2005, 2020, 2035, 2635]


def test_write_failed_off_stays_latched():
    c = ctl(mode="storage")
    high = reading(soc=61, charge_on=True)
    sends = []
    for t in range(0, 1900, 5):
        d = step(c, t, S, high)
        if d.command is not Command.NONE:
            sends.append(t)
            c.confirm_sent(t, d.command, ok=True)
    assert sends == [0, 15, 30]
    assert d.write_failed is True


def _reversing(c, end, on_after_s, start=0, step_s=60):
    """A battery that switches charging back on so long after each "off". (times of the
    "off" commands, times at which the alert is asked for)"""
    sends, told, off_at = [], [], None
    for t in range(start, end, step_s):
        if off_at is not None and t - off_at >= on_after_s:
            off_at = None
        d = step(c, t, S, reading(soc=61, charge_on=off_at is None, ts=t))
        if d.command is not Command.NONE:
            assert d.command is Command.CHARGE_OFF
            sends.append(t)
            c.confirm_sent(t, d.command, ok=True)
            off_at = t
        if d.off_reversed:
            told.append(t)
    return sends, told


def test_off_backs_off_when_the_battery_switches_on_again_each_time():
    c = ctl(mode="storage")
    sends, told = _reversing(c, 90_000, 120)
    assert sends[:3] == [0, 120, 240]
    assert [b - a for a, b in zip(sends[2:], sends[3:], strict=False)] == [
        600, 1200, 2400, 4800, 9600, 19200, 21600, 21600]
    assert told[0] == 360 and told[-1] == 90_000 - 60  # the third time, and from then on


def test_an_off_that_holds_ends_the_count_of_reversals():
    c = ctl(mode="storage")
    sends, told = _reversing(c, 4000, 120)
    assert told
    end = 4000 + 21_600 + 60
    for t in range(4000, end, 60):
        d = step(c, t, S, reading(soc=61, charge_on=False, ts=t))
        assert d.command is Command.NONE
    assert not d.off_reversed
    # that it is on now is the first of a new row
    sends, told = _reversing(c, end + 240, 120, start=end)
    assert sends == [end, end + 120] and told == []


def test_a_reversal_now_and_then_is_no_reason_to_back_off():
    sends, told = _reversing(ctl(mode="storage"), 200_000, 21_720)
    assert sends == list(range(0, 200_000, 21_720)) and told == []


def test_reversals_do_not_change_when_on_is_sent():
    c = ctl(mode="storage")
    _, told = _reversing(c, 4000, 120)
    assert told
    d = step(c, 4000, S, reading(soc=50, charge_on=False, ts=4000))
    assert d.command is Command.CHARGE_ON and not d.off_reversed
    c.confirm_sent(4000, d.command, ok=True)
    # wanted off anew: at once, as ever
    d = step(c, 4060, S, reading(soc=60, charge_on=True, ts=4060))
    assert d.command is Command.CHARGE_OFF


def test_a_changed_charging_option_ends_the_back_off_of_off():
    c = ctl(mode="storage")
    _reversing(c, 4000, 120)
    assert step(c, 4000, S, reading(soc=61, ts=4000)).command is Command.NONE
    c.set_charging("off")
    assert step(c, 4001, S, reading(soc=61, ts=4001)).command is Command.CHARGE_OFF


def test_an_off_that_was_not_ours_is_no_reversal():
    c = ctl(mode="storage")
    for t in range(0, 1200, 60):  # someone switches it off and on with a phone app
        on = t % 120 == 0
        d = step(c, t, S, reading(soc=61, charge_on=on, ts=t))
        if d.command is not Command.NONE:
            c.confirm_sent(t, d.command, ok=False)  # as in a dry run
        assert not d.off_reversed


def test_write_failed_on_retry_that_lands_clears_failure():
    c = ctl()
    off = reading(charge_on=False)
    for t in range(0, 50, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            c.confirm_sent(t, d.command, ok=True)
    assert d.write_failed
    assert step(c, 630, T, off).command is Command.CHARGE_ON
    d = step(c, 645, T, reading(charge_on=True))
    assert d.write_failed is False and d.command is Command.NONE


def test_retry_spacing_from_confirm_time():
    c = ctl()
    off = reading(charge_on=False)
    d = step(c, 0, T, off)
    c.confirm_sent(10, d.command, True)  # slow write
    assert step(c, 20, T, off).command is Command.NONE
    assert step(c, 25, T, off).command is Command.CHARGE_ON


def test_write_failed_cleared_by_mode_change():
    c = ctl()
    for t in range(0, 60, 15):
        step(c, t, T, reading(soc=55, charge_on=False))
    assert step(c, 60, T, reading(soc=55, charge_on=False)).write_failed
    d = step(c, 75, S, reading(soc=40, charge_on=False))
    assert d.write_failed is False and d.command is Command.CHARGE_ON


def test_retry_uses_monotonic_not_wall():
    c = ctl()
    off = reading(charge_on=False)
    five_years = 5 * 365 * DAY
    assert c.step(0, WALL, T, off, 5).command is Command.CHARGE_ON
    assert c.step(10, WALL + five_years, T, off, 5).command is Command.NONE
    assert c.step(15, WALL + five_years, T, off, 5).command is Command.CHARGE_ON


# --- discharge guard --------------------------------------------------------

def guarded(c, temp=20.0):
    """Drive storage at 55 % with charge off and a 6 A draw for 30 s."""
    step(c, 0, S, reading(soc=55, charge_on=False))
    ds = [step(c, t, S, reading(soc=55, current=-6.0, temp=temp, charge_on=False))
          for t in (60, 75, 90)]
    return ds


def test_discharge_guard_on_after_30s_over_5a():
    c = ctl()
    d1, d2, d3 = guarded(c)
    assert d1.command is Command.NONE and d2.command is Command.NONE
    assert d3.guard_active and "guard_on" in d3.events
    assert d3.command is Command.CHARGE_ON


def test_discharge_guard_timer_resets_on_break():
    c = ctl()
    step(c, 0, S, reading(soc=55, current=-6.0, charge_on=False))
    step(c, 20, S, reading(soc=55, current=-2.0, charge_on=False))
    d = step(c, 35, S, reading(soc=55, current=-6.0, charge_on=False))
    assert not d.guard_active
    d = step(c, 60, S, reading(soc=55, current=-6.0, charge_on=False))
    assert not d.guard_active
    assert step(c, 65, S, reading(soc=55, current=-6.0, charge_on=False)).guard_active


def on(cur, soc=55, **kw):
    return reading(soc=soc, current=cur, charge_on=True, **kw)


def simulate(c, hours, current, soc=58, start=0, capacity_ah=None, seen=None):
    """A battery in storage mode, read once a minute, whose Charge MOS follows the
    commands. current: of the time since the start, in minutes. The state of charge
    follows the current if there is a capacity; else it is held, so that the band alone
    would leave charging off. seen: gets each (state of charge, decision).
    Returns the commands and the guard's events, each with its time in seconds."""
    commands, events, charge_on = [], [], False
    for minute in range(round(hours * 60)):
        t = start + 60 * minute
        amps = current(minute)
        if not charge_on:
            amps = min(amps, 0.0)  # no charge current without the Charge MOS
        if capacity_ah:
            if soc >= 100:
                amps = min(amps, 0.0)  # full
            soc = min(100.0, soc + amps / 60 / capacity_ah * 100)
        d = step(c, t, S, reading(soc=int(soc), current=amps, charge_on=charge_on, ts=t))
        if seen is not None:
            seen.append((soc, d))
        events += [(t, e) for e in d.events if e.startswith("guard")]
        if d.command is not Command.NONE:
            commands.append((t, d.command))
            c.confirm_sent(t, d.command, ok=True)
            charge_on = d.command is Command.CHARGE_ON
    return commands, events


def test_a_cycling_load_does_not_flap():
    # a fridge: 6 A for 12 minutes, 0.3 A for 18, no charger
    commands, events = simulate(ctl(), 48, lambda m: -6.0 if m % 30 < 12 else -0.3)
    assert len(commands) <= 2, len(commands)
    assert [e for _, e in events] == ["guard_on"]


def test_a_cycling_load_on_weak_solar_is_bounded():
    # the solar current shows for 15 minutes between the loads
    commands, _ = simulate(ctl(), 24, lambda m: -6.0 if m % 27 < 12 else 2.0)
    assert 2 <= len(commands) <= 24, len(commands)


def test_with_a_charger_present_the_guard_ends_after_ten_minutes():
    # 61 %: the band wants charging off, so the charger must not go on for hours
    commands, events = simulate(ctl(), 24, lambda m: -6.0 if m < 5 else 8.0, soc=61)
    assert commands == [(60, Command.CHARGE_ON), (300 + 600, Command.CHARGE_OFF)]
    assert events == [(60, "guard_on"), (900, "guard_off")]


def test_only_a_discharge_restarts_the_wait_for_a_charger():
    c = ctl()
    guarded(c)
    assert step(c, 100, S, on(8.0)).guard_active
    assert step(c, 600, S, on(-0.1)).guard_active  # starts again
    assert step(c, 660, S, on(8.0)).guard_active
    assert step(c, 900, S, on(0.0)).guard_active  # goes on
    assert step(c, 1259, S, on(0.1)).guard_active
    assert "guard_off" in step(c, 1260, S, on(8.0)).events


def test_no_current_at_all_is_not_a_charger():
    # a battery can report 0 A for the small current of a load that pauses
    commands, events = simulate(ctl(), 48, lambda m: -6.0 if m % 30 < 12 else 0.0)
    assert len(commands) == 1 and [e for _, e in events] == ["guard_on"]


def charger_release_s(c, start):
    """Start the guard, connect a charger: how long until the guard ends."""
    draw = reading(soc=61, current=-6.0, charge_on=False)
    step(c, start, S, draw)
    assert step(c, start + 30, S, draw).guard_active
    for s in range(0, 20_000, 60):
        if not step(c, start + 60 + s, S, on(8.0, soc=61)).guard_active:
            return s
    raise AssertionError("the guard did not end")


def test_each_release_with_a_charger_doubles_the_time_to_the_next():
    c, t, seen = ctl(), 0, []
    for _ in range(5):
        seen.append(charger_release_s(c, t))
        t += 60 + seen[-1] + 60
    assert seen == [600, 1200, 2400, 4800, 4800]  # at most 8 times
    assert charger_release_s(c, t + 21600) == 600  # the releases are long ago


@pytest.mark.parametrize("soc,waits", [
    (63, 4800),  # above the band, but not 3 points above the start
    (64, 600)])
def test_an_overshoot_ends_the_doubling(soc, waits):
    c, t = ctl(), 0
    for _ in range(3):  # the chain begins at 61 %
        t += 120 + charger_release_s(c, t)
    draw = reading(soc=61, current=-6.0, charge_on=False)
    step(c, t, S, draw)
    assert step(c, t + 30, S, draw).guard_active
    assert step(c, t + 60, S, on(8.0, soc=soc)).guard_active
    assert step(c, t + 60 + waits - 1, S, on(8.0, soc=soc)).guard_active
    assert "guard_off" in step(c, t + 60 + waits, S, on(8.0, soc=soc)).events


def test_a_guard_below_the_band_has_no_overshoot():
    c = ctl()
    guarded(c)  # at 55 %
    for soc in (58, 59, 60):  # the band ends at 60 %
        d = step(c, 120, S, on(8.0, soc=soc))
        assert (d.guard_above_soc is not None) is (soc == 60)


def test_a_guard_that_starts_again_keeps_the_start_of_the_chain():
    def again(c, t, soc):
        """The guard starts at this state of charge: does 64 % count as an overshoot?"""
        draw = reading(soc=soc, current=-6.0, charge_on=False)
        step(c, t, S, draw)
        assert step(c, t + 30, S, draw).guard_active
        return step(c, t + 60, S, on(8.0, soc=64)).guard_above_soc == 60

    c = ctl()
    off = 60 + charger_release_s(c, 0)  # the chain begins at 61 %
    assert again(c, off + 21000, 63)
    c = ctl()
    charger_release_s(c, 0)
    step(c, off + 21600, S, reading(soc=63, charge_on=False))  # off for 6 h: chain over
    assert not again(c, off + 21660, 63)


def test_loads_above_the_band_are_reported_once_in_a_chain():
    c = ctl()
    draw = reading(soc=61, current=-6.0, charge_on=False)
    step(c, 0, S, draw)
    assert step(c, 30, S, draw).guard_above_soc is None

    def above(t, soc, cur=-3.0, mode=S):
        return step(c, t, mode, on(cur, soc=soc)).guard_above_soc

    assert above(60, 63) is None
    assert above(120, 64) == 60
    # until the chain ends, also in the band and below it: the loads can go on for days
    assert above(180, 59) == 60
    assert above(240, 45) == 60
    assert above(300, 70) == 60


def test_the_report_of_loads_above_the_band_ends_with_the_chain_or_the_mode():
    for t, mode, reported in ((900 + 21599, S, 60), (900 + 21600, S, None), (960, T, None)):
        c = ctl()
        step(c, 0, S, reading(soc=61, current=-6.0, charge_on=False))
        step(c, 30, S, reading(soc=61, current=-6.0, charge_on=False))
        step(c, 300, S, on(8.0, soc=70))
        d = step(c, 900, S, on(8.0, soc=71))
        assert not d.guard_active and d.guard_above_soc == 60  # the guard is off
        assert step(c, t, mode, reading(soc=71, charge_on=False)).guard_above_soc == reported


@pytest.mark.parametrize("why", ["on", "calibration", "low cell"])
def test_charging_above_the_band_for_another_reason_is_not_put_on_the_loads(why):
    c = low_cell_ctl() if why == "low cell" else ctl()
    if why == "on":
        c.set_charging("on")
    c._calibrating = why == "calibration"
    draw = reading(soc=61, current=-6.0, charge_on=False)
    for t in (60, 90):
        step(c, t, S, draw)
    d = step(c, 120, S, on(-6.0, soc=70))
    assert d.guard_active and d.guard_above_soc is None


# (i) weak solar with loads ends the guard once, then a strong charger comes
def solar_then_strong(m):
    return -6.0 if m < 5 or 30 <= m < 35 else 2.0 if m < 35 else 60.0


# (iii) a strong charger whose current reads 0 now and then
def strong_with_gaps(m):
    return -6.0 if m < 5 else 0.0 if m % 9 == 0 else 60.0


@pytest.mark.parametrize("current,soc", [(solar_then_strong, 61), (strong_with_gaps, 65)])
def test_a_strong_charger_does_not_charge_far_above_the_band(current, soc):
    seen = []
    commands, _ = simulate(ctl(), 24, current, soc=soc, capacity_ah=100, seen=seen)
    # what 60 A gives a 100 Ah battery in the 10 minutes, and a minute more
    assert max(s for s, _ in seen) - soc <= 11
    assert commands[-1][1] is Command.CHARGE_OFF and len(commands) <= 4


# (ii) a strong charger and a load every half hour
def strong_and_loads(m):
    return -6.0 if m % 30 < 3 else 20.0


def test_a_strong_charger_with_frequent_loads():
    # The loads win: after two early ends the battery charges until they stop, rather than
    # the Charge MOS switching with every load.
    seen = []
    commands, events = simulate(
        ctl(), 24, strong_and_loads, soc=65, capacity_ah=100, seen=seen)
    assert len(commands) <= 8, commands
    assert commands[-1][1] is Command.CHARGE_ON and events[-1][1] == "guard_on"
    # one report and one chain, from their start to the end of the day
    for flags in ([d.guard_above_soc is not None for _, d in seen],
                  [d.guard_chain for _, d in seen]):
        assert flags == sorted(flags) and flags[-1]


def early_end(c, t, soc=70):
    """Start the guard and connect a charger, both at this state of charge: does the
    guard end after 10 minutes? The time is the first of 120 s with a load."""
    draw = reading(soc=soc, current=-6.0, charge_on=False)
    for s in (0, 60):
        step(c, t + s, S, draw)
    step(c, t + 120, S, on(20.0, soc=soc))
    return not step(c, t + 720, S, on(20.0, soc=soc)).guard_active


def two_early_ends():
    """A chain that began at 61 % and has had its two early ends, until 2660 s."""
    c = ctl()
    charger_release_s(c, 0)  # below the overshoot, so not one of them
    assert early_end(c, 1000) and early_end(c, 2000)
    return c


def test_after_two_early_ends_only_the_end_of_the_loads_ends_the_guard():
    c = two_early_ends()
    assert not early_end(c, 3000)  # the last load at 3060 s
    for t in range(3780, 3060 + 21600, 60):
        d = step(c, t, S, on(20.0, soc=90))
        assert d.guard_active and d.wanted_on and d.command is Command.NONE
    d = step(c, 3060 + 21600, S, on(20.0, soc=90))
    assert "guard_off" in d.events and d.command is Command.CHARGE_OFF


@pytest.mark.parametrize("why", ["on", "calibration", "low cell"])
def test_an_early_end_that_does_not_switch_charging_off_is_not_counted(why):
    c = low_cell_ctl() if why == "low cell" else ctl()
    charger_release_s(c, 0)  # the chain begins at 61 %
    if why == "on":
        c.set_charging("on")
    c._calibrating = why == "calibration"
    c._low_cell = why == "low cell"
    for t in (1000, 2000, 3000):
        assert early_end(c, t)
        assert step(c, t + 780, S, on(20.0, soc=70)).wanted_on  # for the other reason
    c.set_charging("auto")
    c._calibrating = c._low_cell = False
    assert early_end(c, 4000) and early_end(c, 5000)  # both are still there
    assert not early_end(c, 6000)


def test_an_early_end_counts_with_the_option_off():
    c = ctl()
    c.set_charging("off")
    charger_release_s(c, 0)
    assert early_end(c, 1000) and early_end(c, 2000)
    assert not early_end(c, 3000)


def test_a_new_chain_has_its_early_ends_again():
    c = two_early_ends()
    d = step(c, 2720 + 21600, S, reading(soc=61, charge_on=False))
    assert not d.guard_chain
    charger_release_s(c, 25_000)
    assert early_end(c, 26_000)


def test_a_change_of_mode_ends_the_chain():
    c = two_early_ends()
    d = step(c, 2800, T, reading(soc=61, charge_on=True))
    assert not d.guard_chain and d.guard_above_soc is None
    step(c, 2860, S, reading(soc=61, charge_on=False))
    charger_release_s(c, 2900)
    # the early ends count anew, and the overshoot is from the 61 % of this chain
    draw = reading(soc=61, current=-6.0, charge_on=False)
    step(c, 9000, S, draw)
    step(c, 9060, S, draw)
    assert step(c, 9120, S, on(20.0, soc=63)).guard_above_soc is None
    assert step(c, 9180, S, on(20.0, soc=64)).guard_above_soc == 60


def test_a_change_of_mode_while_the_guard_is_on_begins_a_new_chain():
    c = ctl()
    for t in (0, 30):
        step(c, t, T, reading(soc=90, current=-6.0, charge_on=False))
    d = step(c, 60, S, on(-6.0, soc=70))  # not from the 90 % in travel mode
    assert d.guard_active and d.guard_chain
    assert step(c, 120, S, on(20.0, soc=72)).guard_above_soc is None
    assert step(c, 180, S, on(20.0, soc=73)).guard_above_soc == 60


def test_the_chain_lasts_until_the_guard_has_been_off_for_hours():
    c = ctl()
    assert not step(c, 0, S, reading(soc=61, charge_on=False)).guard_chain
    off = 1000 + 60 + charger_release_s(c, 1000)
    for t, chain in ((off, True), (off + 21599, True), (off + 21600, False)):
        d = step(c, t, S, reading(soc=61, charge_on=False))
        assert not d.guard_active and d.guard_chain is chain


def test_the_guard_ends_after_the_loads_have_been_gone_for_hours():
    c = ctl()
    guarded(c)
    assert step(c, 1000, S, on(-5.0)).guard_active  # the last load at the guard current
    for t in (1060, 2000, 1000 + 21599):
        d = step(c, t, S, on(-0.5))
        assert d.guard_active and d.wanted_on and d.command is Command.NONE
    d = step(c, 1000 + 21600, S, on(-0.5))
    assert not d.guard_active and "guard_off" in d.events
    # back to band logic: the band last wanted off and 55 % keeps that state
    assert d.wanted_on is False and d.command is Command.CHARGE_OFF


def test_a_small_steady_load_keeps_the_guard_on():
    commands, events = simulate(ctl(), 24, lambda m: -6.0 if m < 5 else -3.0)
    assert commands == [(60, Command.CHARGE_ON)] and events == [(60, "guard_on")]


def test_discharge_guard_releases_after_10min_under_1a():
    # once the loads have been gone for the linger time, the current must still have
    # been below the release current for 10 minutes
    c = ctl(discharge_guard_linger_s=1000)
    guarded(c)  # the last load at 90 s
    assert step(c, 100, S, on(-3.0)).guard_active
    assert step(c, 700, S, on(-0.5)).guard_active
    assert step(c, 1000, S, on(-1.0)).guard_active  # at the limit: release timer reset
    assert step(c, 1100, S, on(-0.5)).guard_active
    assert step(c, 1699, S, on(-0.5)).guard_active
    d = step(c, 1700, S, on(-0.5))
    assert not d.guard_active and "guard_off" in d.events
    assert d.wanted_on is False and d.command is Command.CHARGE_OFF


def test_a_low_cell_goes_on_charging_when_the_guard_ends():
    c = ctl()
    guarded(c)
    for t in range(120, 780, 60):
        d = step(c, t, S, on(8.0, cells=(3.3, 3.0, 3.3, 3.3), ts=t))
    assert d.events == ("guard_off", "low_cell_on")
    assert d.wanted_on and d.command is Command.NONE


@pytest.mark.parametrize("why", [
    {"temp": -1.0}, {"temp": None}, {"temp": 200.0}, {"stale": True}])
def test_a_guard_above_the_band_respects_the_cold_rule(why):
    why = dict(why)
    age = 301.0 if why.pop("stale", False) else 5.0
    c = ctl()
    for t in (0, 30):
        step(c, t, S, reading(soc=61, current=-6.0, charge_on=False))
    assert step(c, 60, S, on(20.0, soc=70)).guard_above_soc == 60
    for i in range(1, 30):  # a load again, and the battery has switched charging off
        t = 60 + 600 * i
        r = reading(soc=70, current=-6.0, charge_on=False, ts=t, **why)
        d = step(c, t, S, r, age=age)
        assert d.guard_active and d.command is Command.NONE
        assert (d.wanted_on is None) if age > 300 else d.cold_blocked
        assert c.shutdown_command(r, age) is Command.NONE


@pytest.mark.parametrize("why", [
    {"temp": -1.0}, {"temp": None}, {"temp": 200.0}, {"stale": True}])
def test_a_guard_without_early_ends_respects_the_cold_rule(why):
    why = dict(why)
    age = 301.0 if why.pop("stale", False) else 5.0
    c = two_early_ends()
    assert not early_end(c, 3000)
    for i in range(1, 30):  # the battery has switched charging off
        t = 3720 + 600 * i
        r = reading(soc=90, current=-6.0, charge_on=False, ts=t, **why)
        d = step(c, t, S, r, age=age)
        assert d.guard_active and d.command is Command.NONE
        assert (d.wanted_on is None) if age > 300 else d.cold_blocked
        assert c.shutdown_command(r, age) is Command.NONE


def test_discharge_guard_respects_cold_rule():
    c = ctl()
    *_, d = guarded(c, temp=-3.0)
    assert d.guard_active and d.wanted_on
    assert d.command is Command.NONE and d.cold_blocked


@pytest.mark.parametrize("why", [
    {"temp": -1.0}, {"temp": None}, {"temp": 200.0}, {"stale": True}])
def test_a_lingering_guard_respects_the_cold_rule(why):
    # the loads are gone, the guard still wants charging, and the MOS is off again
    why = dict(why)
    age = 301.0 if why.pop("stale", False) else 5.0
    c = ctl()
    guarded(c)
    step(c, 120, S, on(-0.3))
    for i in range(1, 30):
        t = 120 + 600 * i  # every retry is due
        r = reading(current=-0.3, charge_on=False, ts=t, **why)
        d = step(c, t, S, r, age=age)
        assert d.guard_active and d.command is Command.NONE
        assert (d.wanted_on is None) if age > 300 else d.cold_blocked
        assert c.shutdown_command(r, age) is Command.NONE


def test_a_lingering_guard_waits_for_the_recover_temperature():
    c = ctl()
    guarded(c)
    for t, temp in ((120, -1.0), (180, 1.0)):  # above the trip only is not enough
        d = step(c, t, S, reading(current=-0.3, charge_on=False, temp=temp))
        assert d.guard_active and d.cold_blocked and d.command is Command.NONE
    d = step(c, 240, S, reading(current=-0.3, charge_on=False, temp=2.0))
    assert d.command is Command.CHARGE_ON


# --- calibration ------------------------------------------------------------

CAL = 120 * DAY  # the default calibration_days


def test_calibration_starts_after_120_days_and_ends_at_100():
    c = ctl()
    assert step(c, 0, S, reading(soc=60, charge_on=False), wall=WALL).command is Command.NONE
    d = step(c, 60, S, reading(soc=58, charge_on=False), wall=WALL + CAL - 1)
    assert not d.calibrating
    d = step(c, 120, S, reading(soc=58, charge_on=False), wall=WALL + CAL)
    assert d.calibrating and "calibration_start" in d.events
    assert d.command is Command.CHARGE_ON
    d = step(c, 180, S, reading(soc=99, charge_on=True), wall=WALL + CAL + DAY)
    assert d.calibrating and d.command is Command.NONE
    d = step(c, 240, S, reading(soc=100, charge_on=True), wall=WALL + CAL + 2 * DAY)
    assert not d.calibrating and "calibration_done" in d.events
    assert d.command is Command.CHARGE_OFF
    assert c.snapshot()["last_calibration"] == repr(WALL + CAL + 2 * DAY)


def _start_calibration(**cfg):
    """Storage mode, calibration begins at WALL + 120 days (mono 120)."""
    c = ctl(**cfg)
    step(c, 0, S, reading(soc=60, charge_on=False), wall=WALL)
    d = step(c, 120, S, reading(soc=58, charge_on=False), wall=WALL + CAL)
    assert d.calibrating and "calibration_start" in d.events
    return c


def calibrate(c, start, hours, every=300, wall=None, clock_ok=True, **kw):
    """Polls that end that long after start, the battery charging but never full; the
    decision of the last. The calibration must not end before."""
    kw = {"soc": 97, **kw}
    for t in range(start + every, int(start + hours * 3600) + 1, every):
        d = step(c, t, S, reading(ts=t, **kw), clock_ok=clock_ok,
                 wall=WALL + CAL - 120 + t if wall is None else wall)
        assert d.calibrating or t + every > start + hours * 3600
    return d


def test_calibration_times_out_after_48_h():
    c = _start_calibration()
    end = 120 + 48 * 3600
    d = calibrate(c, 120, 48 - 1 / 12)
    assert d.calibrating and "calibration_timeout" not in d.events
    assert step(c, end - 1, S, reading(soc=97)).calibrating
    d = step(c, end, S, reading(soc=97))
    assert d.calibrating is False
    assert "calibration_timeout" in d.events
    assert d.command is Command.CHARGE_OFF and d.wanted_on is False


def test_a_long_gap_between_steps_counts_as_five_minutes():
    c = _start_calibration(calibration_max_hours=1)
    for i in range(1, 12):
        assert step(c, 120 + i * DAY, S, reading(soc=97)).calibrating
        # a reading that is too old says nothing about the time since the last one
        assert step(c, 150 + i * DAY, S, reading(soc=97), age=301.0).calibrating
    assert "calibration_timeout" in step(c, 120 + 12 * DAY, S, reading(soc=97)).events


def _timed_out():
    """A calibration that timed out at mono 172920, wall WALL + 122 days."""
    c = _start_calibration()
    assert "calibration_timeout" in calibrate(c, 120, 48).events
    return c, 120 + 48 * 3600, WALL + CAL + 48 * 3600


def test_calibration_timeout_sets_last_calibration():
    c, _, end = _timed_out()
    snap = c.snapshot()
    assert snap["last_calibration"] == repr(end) and snap["calibration_retry"] == "1"
    assert "calibration_started" not in snap and "calibration_elapsed_s" not in snap


@pytest.mark.parametrize("restart", [False, True])
def test_a_timeout_is_tried_again_after_three_days(restart):
    c, mono, end = _timed_out()
    if restart:
        c = ctl(saved=c.snapshot())
    off = reading(soc=58, charge_on=False)
    assert not step(c, mono + 60, S, off, wall=end + 3 * DAY - 1).calibrating
    d = step(c, mono + 120, S, off, wall=end + 3 * DAY)
    assert "calibration_start" in d.events and d.command is Command.CHARGE_ON
    # with the whole limit again, and completing it ends the short interval
    assert c.snapshot()["calibration_elapsed_s"] == "0"
    done = end + 4 * DAY
    assert "calibration_done" in step(c, mono + 180, S, reading(soc=100), wall=done).events
    assert c.snapshot()["calibration_retry"] == "0"
    assert not step(c, mono + 240, S, off, wall=done + CAL - 1).calibrating
    assert step(c, mono + 300, S, off, wall=done + CAL).calibrating


def test_a_retry_does_not_wait_longer_than_calibration_days():
    c, mono, end = _timed_out()
    c.reconfigure(ControlConfig(calibration_days=1))
    off = reading(soc=58, charge_on=False)
    assert not step(c, mono + 60, S, off, wall=end + DAY - 1).calibrating
    assert step(c, mono + 120, S, off, wall=end + DAY).calibrating


def test_the_time_of_a_calibration_survives_a_restart():
    c = _start_calibration()
    calibrate(c, 120, 47.25)
    snap = c.snapshot()
    assert snap["calibration_elapsed_s"] == str(47 * 3600)
    assert all(isinstance(v, str) for v in snap.values())
    c2 = ctl(saved=snap)
    step(c2, 0, S, reading(soc=97), wall=1000.0, clock_ok=False)  # the time off does not count
    assert calibrate(c2, 0, 1 - 1 / 12, wall=1000.0, clock_ok=False).calibrating
    d = step(c2, 3600, S, reading(soc=97), wall=1000.0, clock_ok=False)
    assert not d.calibrating and "calibration_timeout" in d.events


def test_the_elapsed_time_is_saved_in_half_hours():
    c = _start_calibration()
    snaps = []
    for t in range(180, 120 + 2 * 3600, 60):
        step(c, t, S, reading(soc=97), wall=WALL + CAL)
        if not snaps or c.snapshot() != snaps[-1]:
            snaps.append(c.snapshot())
    assert [s["calibration_elapsed_s"] for s in snaps] == ["0", "1800", "3600", "5400"]


def test_restore_ignores_bad_calibration_elapsed_and_last_calibration():
    for bad in (None, "garbage", "nan", "inf", "-inf", "-3600"):
        saved = {"calibrating": "1", "mode": "storage", "last_calibration": repr(WALL),
                 "calibration_started": repr(WALL)}  # from an older version
        if bad is not None:
            saved["calibration_elapsed_s"] = bad
        c = ctl(saved=saved, calibration_max_hours=2)
        assert step(c, 0, S, reading(soc=97)).calibrating, bad
        assert "calibration_started" not in c.snapshot()
        assert calibrate(c, 0, 2 - 1 / 12).calibrating, bad
        assert "calibration_timeout" in step(c, 7200, S, reading(soc=97)).events, bad
    # a non-finite last_calibration is treated as unset (re-seeded from the clock)
    for bad in ("nan", "inf"):
        c = ctl(saved={"last_calibration": bad})
        step(c, 0, S, reading(soc=58, charge_on=False), wall=WALL)
        assert c.snapshot()["last_calibration"] == repr(WALL), bad


@pytest.mark.parametrize("days", [90, -90])
def test_a_wall_clock_jump_neither_starts_nor_ends_a_calibration(days):
    # 40 days after the last one, so 90 days more would make it due
    c = ctl(saved={"last_calibration": repr(WALL - 40 * DAY)})
    off = reading(soc=58, charge_on=False)
    d = step(c, 0, S, off, wall=WALL + days * DAY, clock_ok=False)
    assert not d.calibrating and d.events == ()
    assert c.snapshot()["last_calibration"] == repr(WALL - 40 * DAY)
    assert not step(c, 60, S, off, wall=WALL).calibrating
    # and one that is running goes on, for its 48 hours
    c = _start_calibration()
    jumped = WALL + CAL + days * DAY
    assert calibrate(c, 120, 48 - 1 / 12, wall=jumped, clock_ok=False).calibrating
    d = step(c, 120 + 48 * 3600, S, reading(soc=97), wall=jumped, clock_ok=False)
    assert "calibration_timeout" in d.events


COLD = [{"temp": -1.0}, {"temp": 1.0}, {"temp": None}, {"temp": 200.0}]


@pytest.mark.parametrize("charge_on", [False, True])
@pytest.mark.parametrize("why", COLD)
def test_no_calibration_starts_while_cold(why, charge_on):
    c = ctl(saved={"last_calibration": repr(WALL - 121 * DAY), "cold_latched": "1",
                   "storage_on": "0"})
    for t in (0, 60, 120):
        d = step(c, t, S, reading(charge_on=charge_on, **why))
        assert not d.calibrating and d.command is not Command.CHARGE_ON
    d = step(c, 180, S, reading(charge_on=False, temp=2.0))
    assert "calibration_start" in d.events and d.command is Command.CHARGE_ON


def test_no_calibration_starts_while_the_limits_are_in_doubt():
    c = ctl(saved={"last_calibration": repr(WALL - 121 * DAY), "storage_on": "0"})
    c.doubt_limits()
    r = reading(charge_on=False, temp=2.0)
    assert not step(c, 0, S, r).calibrating
    c.set_limits(LIMITS)
    assert step(c, 60, S, r).calibrating


@pytest.mark.parametrize("why", COLD)
def test_cold_time_does_not_count_towards_the_limit(why):
    c = _start_calibration()
    calibrate(c, 120, 47)
    cold = 120 + 47 * 3600
    step(c, cold + 300, S, reading(charge_on=False, temp=-1.0))
    for t in range(cold + 600, cold + 10 * DAY, 600):
        d = step(c, t, S, reading(charge_on=False, **why))
        assert d.calibrating and d.cold_blocked and d.command is Command.NONE
    warm = cold + 10 * DAY
    d = step(c, warm, S, reading(soc=97, charge_on=False, temp=2.0))
    assert d.calibrating and d.command is Command.CHARGE_ON
    assert calibrate(c, warm, 1 - 1 / 12).calibrating
    assert "calibration_timeout" in step(c, warm + 3600, S, reading(soc=97)).events


def test_calibration_no_limit_when_zero():
    c = _start_calibration(calibration_max_hours=0)
    d = calibrate(c, 120, 100)
    assert d.calibrating and "calibration_timeout" not in d.events


def test_calibration_cancelled_on_travel():
    c = _start_calibration()
    before = c.snapshot()["last_calibration"]
    d = step(c, 180, T, reading(soc=97, charge_on=True), wall=WALL + CAL + 3600)
    assert d.calibrating is False
    assert "calibration_timeout" not in d.events and "calibration_done" not in d.events
    snap = c.snapshot()
    assert snap["calibrating"] == "0" and "calibration_elapsed_s" not in snap
    assert snap["last_calibration"] == before


def test_calibration_skipped_without_shore_power():
    c = ctl(shore_power_in_storage=False)
    step(c, 0, S, reading(soc=58, charge_on=False), wall=WALL)
    d = step(c, 60, S, reading(soc=58, charge_on=False), wall=WALL + 200 * DAY)
    assert not d.calibrating and d.command is Command.NONE


def test_calibration_disabled_with_zero_days():
    c = ctl(calibration_days=0)
    step(c, 0, S, reading(soc=58, charge_on=False), wall=WALL)
    assert not step(c, 60, S, reading(soc=58, charge_on=False), wall=WALL + 200 * DAY).calibrating


def test_calibration_ends_on_over_voltage_flag():
    c = ctl(saved={"last_calibration": repr(WALL - 121 * DAY)})
    d = step(c, 0, S, reading(soc=58, charge_on=False), wall=WALL)
    assert d.calibrating
    d = step(c, 60, S, reading(soc=97, charge_on=False, protections=("cell_overcharge",)),
             wall=WALL + 3600)
    assert not d.calibrating and "calibration_done" in d.events
    assert d.wanted_on is False and d.command is Command.NONE


def test_calibration_not_started_with_unset_clock():
    c = ctl()
    for i, wall in enumerate((1_000.0, 1_000.0 + 200 * DAY)):
        d = step(c, i * 60, S, reading(soc=58, charge_on=False), wall=wall)
        assert not d.calibrating
    assert "last_calibration" not in c.snapshot()
    # once the clock is right, it initialises and waits the full period
    assert not step(c, 120, S, reading(soc=58, charge_on=False), wall=WALL).calibrating
    assert c.snapshot()["last_calibration"] == repr(WALL)


# --- snapshot / restore -----------------------------------------------------

def test_restore_from_snapshot_sends_nothing_if_matching():
    c = ctl()
    step(c, 0, S, reading(soc=60, charge_on=True))
    saved = c.snapshot()
    c2 = ctl(saved=saved)
    d = step(c2, 0, S, reading(soc=55, charge_on=False))
    assert d.command is Command.NONE and d.wanted_on is False
    assert d.events == ()


def test_restore_keeps_band_memory_against_reported_state():
    # saved wanted-off; battery somehow reports on at 55 %: turn it back off
    c = ctl(saved={"storage_on": "0", "mode": "storage"})
    assert step(c, 0, S, reading(soc=55, charge_on=True)).command is Command.CHARGE_OFF


def test_cold_latch_persists_across_snapshot():
    c = ctl()
    step(c, 0, T, reading(temp=-1.0, charge_on=True))
    c2 = ctl(saved=c.snapshot())
    d = step(c2, 0, T, reading(temp=1.0, charge_on=False))
    assert d.command is Command.NONE and d.cold_blocked


def test_snapshot_round_trip_and_mode_change_event():
    c = ctl(saved={"last_calibration": repr(WALL - 121 * DAY)})
    step(c, 0, S, reading(soc=58, charge_on=False), wall=WALL)
    snap = c.snapshot()
    assert snap["calibrating"] == "1" and snap["mode"] == "storage"
    assert all(isinstance(v, str) for v in snap.values())
    c2 = ctl(saved=snap)
    d = step(c2, 0, T, reading(soc=58, charge_on=True), wall=WALL)
    assert "mode_changed" in d.events


def test_malformed_snapshot_ignored():
    saved = {"storage_on": "maybe", "cold_latched": "x", "last_calibration": "soon",
             "calibrating": "2", "mode": "party", "other": "1"}
    c = ctl(saved=saved)
    d = step(c, 0, S, reading(soc=55, charge_on=False), wall=WALL)
    assert d.command is Command.NONE and not d.calibrating and d.events == ()
    assert c.snapshot()["last_calibration"] == repr(WALL)


def test_first_step_has_no_mode_changed_event():
    assert step(ctl(), 0, S, reading()).events == ()


# --- shutdown ---------------------------------------------------------------

def test_shutdown_on_when_warm_and_off():
    assert ctl().shutdown_command(reading(charge_on=False), 5) is Command.CHARGE_ON
    assert ctl().shutdown_command(reading(charge_on=True), 5) is Command.NONE


def test_shutdown_none_when_cold():
    assert ctl().shutdown_command(reading(temp=-1.0, charge_on=False), 5) is Command.NONE
    assert ctl().shutdown_command(reading(temp=None, charge_on=False), 5) is Command.NONE
    c = ctl()
    step(c, 0, T, reading(temp=-1.0, charge_on=True))
    assert c.shutdown_command(reading(temp=1.0, charge_on=False), 5) is Command.NONE


def test_shutdown_none_without_reading():
    assert ctl().shutdown_command(None, None) is Command.NONE
    assert ctl().shutdown_command(reading(charge_on=False), 301) is Command.NONE


def test_shutdown_judges_the_cold_latch_by_its_fresh_reading():
    def latched():
        c = ctl()
        step(c, 0, T, reading(temp=-1.0, charge_on=False))
        return c

    def command(c, temp, age=5):
        return c.shutdown_command(reading(temp=temp, charge_on=False), age)

    assert command(latched(), 2.0) is Command.CHARGE_ON  # recovered since the last step
    c = latched()
    assert command(c, 1.9) is Command.NONE  # between trip and recover
    assert command(c, 20.0, age=301) is Command.NONE  # stale: allows nothing...
    assert command(c, 1.9) is Command.NONE  # ...and is not remembered
    assert command(c, None) is command(c, 200.0) is Command.NONE
    assert command(c, 1.9) is Command.NONE
    c = ctl()  # cold for the first time at shutdown
    assert command(c, -1.0) is command(c, 1.0) is Command.NONE


# --- undelivered writes: alert after write_undelivered_s, then slow down ----------

def _undelivered_run(c, command_mode, r, end, step_s=5):
    """Step every step_s seconds, every send undelivered. Returns (sends, flags)."""
    sends, flags = [], {}
    for t in range(0, end, step_s):
        d = step(c, t, command_mode, r)
        flags[t] = d.write_undelivered
        if d.command is not Command.NONE:
            sends.append(t)
            c.confirm_sent(t, d.command, ok=False, delivered=False)
    return sends, flags


def test_undelivered_for_10_min_sets_write_undelivered():
    c = ctl()
    sends, flags = _undelivered_run(c, T, reading(charge_on=False), 700)
    assert not any(flags[t] for t in flags if t < 600)
    assert all(flags[t] for t in flags if t >= 600)
    assert sends[:5] == [0, 15, 30, 45, 60]  # every write_retry_s until then
    assert all(b - a == 15 for a, b in zip(sends, sends[1:], strict=False) if b <= 600)


def test_undelivered_slows_to_failed_retry_interval():
    c = ctl()
    sends, flags = _undelivered_run(c, T, reading(charge_on=False), 2400)
    late = [t for t in sends if t >= 600]
    assert late  # still tries, just slowly
    assert all(b - a >= 600 for a, b in zip(late, late[1:], strict=False))
    assert len(late) <= 4


def test_undelivered_slows_off_commands_too():
    c = ctl()
    sends, flags = _undelivered_run(c, S, reading(soc=65, charge_on=True), 2400)
    assert flags[600] is True
    late = [t for t in sends if t >= 600]
    assert late  # still tries, just slowly
    assert all(b - a >= 600 for a, b in zip(late, late[1:], strict=False))
    assert len(late) <= 4


def test_undelivered_clears_when_state_confirmed():
    c = ctl()
    _undelivered_run(c, T, reading(charge_on=False), 700)
    d = step(c, 700, T, reading(charge_on=True))
    assert d.write_undelivered is False
    # the timer is gone too: a fresh failure run starts counting from scratch
    d = step(c, 705, T, reading(charge_on=False))
    assert d.write_undelivered is False
    c.confirm_sent(705, d.command, ok=False, delivered=False)
    assert step(c, 705 + 599, T, reading(charge_on=False)).write_undelivered is False


def test_undelivered_never_sets_write_failed():
    c = ctl()
    off = reading(charge_on=False)
    for t in range(0, 3000, 5):
        d = step(c, t, T, off)
        assert d.write_failed is False
        if d.command is not Command.NONE:
            c.confirm_sent(t, d.command, ok=False, delivered=False)


def test_set_limits_applies_from_next_step_and_keeps_the_latch():
    c = ctl()
    assert step(c, 0, T, reading(temp=-1.0, charge_on=False)).cold_blocked  # latched
    c.set_limits(ColdLimits(trip_c=-5.0, recover_c=-3.0))
    # 1 C is above the new recover value, but the latch only clears via the step
    d = step(c, 60, T, reading(temp=-4.0, charge_on=False))
    assert d.cold_blocked and d.command is Command.NONE  # still latched, below new recover
    d = step(c, 120, T, reading(temp=-3.0, charge_on=False))
    assert not d.cold_blocked and d.command is Command.CHARGE_ON
    d = step(c, 180, T, reading(temp=-6.0, charge_on=False))
    assert d.cold_blocked  # the new trip value is in force


# --- follow-ups task 2: edge cases ------------------------------------------------

def test_undelivered_clears_while_cold_blocked():
    c = ctl()
    off = reading(charge_on=False)
    _undelivered_run(c, T, off, 700)
    d = step(c, 700, T, reading(temp=-1.0, charge_on=False))
    assert d.cold_blocked and d.command is Command.NONE
    assert d.write_undelivered is False
    # warm again: the first undelivered send starts a fresh 600 s count
    d = step(c, 710, T, reading(temp=3.0, charge_on=False))
    assert d.command is Command.CHARGE_ON and d.write_undelivered is False
    c.confirm_sent(710, d.command, ok=False, delivered=False)
    assert step(c, 710 + 599, T, off).write_undelivered is False


def test_delivered_send_returns_retry_interval_to_write_retry_s():
    c = ctl()
    off = reading(charge_on=False)
    _undelivered_run(c, T, off, 700)
    t = 700
    while (d := step(c, t, T, off)).command is Command.NONE:
        assert d.write_undelivered is True
        t += 5
    c.confirm_sent(t, d.command, ok=True)  # delivered, battery just has not changed yet
    assert step(c, t + 5, T, off).write_undelivered is False
    assert step(c, t + 10, T, off).command is Command.NONE
    assert step(c, t + 15, T, off).command is Command.CHARGE_ON  # write_retry_s again


def test_undelivered_resend_after_write_failed_keeps_backoff_exponent():
    c = ctl()
    off = reading(charge_on=False)
    sends = []
    for t in range(0, 3000, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            sends.append(t)
            # the 630 re-send never reaches the battery; the rest do
            c.confirm_sent(t, d.command, ok=t != 630, delivered=t != 630)
    # gap 600 (undelivered, exponent stays), 600 again (delivered), then 1200
    assert sends == [0, 15, 30, 630, 1230, 2430]


def test_the_limit_does_not_need_the_wall_clock():
    c = _start_calibration()
    assert calibrate(c, 120, 48 - 1 / 12, wall=1000.0).calibrating  # clock unset
    d = step(c, 120 + 48 * 3600, S, reading(soc=97), wall=1000.0)
    assert "calibration_timeout" in d.events


def test_last_calibration_does_not_go_back():
    # the clock is some days late: the date stays, and the interval counts from it
    last = WALL + 100 * DAY
    c = ctl(saved={"last_calibration": repr(last)})
    off = reading(soc=58, charge_on=False)
    step(c, 0, S, off, wall=WALL)
    assert c.snapshot()["last_calibration"] == repr(last)
    assert not step(c, 60, S, off, wall=last + CAL - 1).calibrating
    assert step(c, 120, S, off, wall=last + CAL).calibrating
    # nor when a calibration is done
    d = step(c, 180, S, reading(soc=100), wall=last - DAY)
    assert "calibration_done" in d.events
    assert c.snapshot()["last_calibration"] == repr(last)


def test_a_date_far_in_the_future_is_replaced():
    far = WALL + CAL + 1
    c = ctl(saved={"last_calibration": repr(far)})
    off = reading(soc=58, charge_on=False)
    step(c, 0, S, off, wall=WALL, clock_ok=False)
    assert c.snapshot()["last_calibration"] == repr(far)
    step(c, 60, S, off, wall=WALL)
    assert c.snapshot()["last_calibration"] == repr(WALL)
    assert step(c, 120, S, off, wall=WALL + CAL).calibrating


@pytest.mark.parametrize("wall", [1000.0, WALL + 900 * DAY])
@pytest.mark.parametrize("restart", [False, True])
def test_a_calibration_done_without_a_trusted_clock_is_dated_later(wall, restart):
    c = _start_calibration()
    d = step(c, 180, S, reading(soc=100, charge_on=True), wall=wall, clock_ok=False)
    assert "calibration_done" in d.events and not d.calibrating
    assert "last_calibration" not in c.snapshot()
    if restart:
        c = ctl(saved=c.snapshot())
    off = reading(soc=58, charge_on=False)
    assert not step(c, 200, S, off, wall=wall, clock_ok=False).calibrating
    now = WALL + CAL + 10 * DAY
    assert not step(c, 240, S, off, wall=now).calibrating
    assert c.snapshot()["last_calibration"] == repr(now)
    assert not step(c, 300, S, off, wall=now + CAL - 1).calibrating
    d = step(c, 360, S, off, wall=now + CAL)
    assert d.calibrating and "calibration_start" in d.events


def test_a_calibration_dated_later_does_not_go_back():
    c = _start_calibration()
    step(c, 180, S, reading(soc=100), wall=1000.0, clock_ok=False)
    step(c, 240, S, reading(soc=58, charge_on=False), wall=WALL - DAY)
    assert c.snapshot()["last_calibration"] == repr(WALL)


def test_rejected_resend_in_write_failed_still_backs_off():
    c = ctl()
    off = reading(charge_on=False)
    sends = []
    for t in range(0, 2000, 5):
        d = step(c, t, T, off)
        if d.command is not Command.NONE:
            sends.append(t)
            c.confirm_sent(t, d.command, ok=False, delivered=True)
    assert sends == [0, 15, 30, 630, 1830]


# --- charging override and reconfigure ---------------------------------------

def forced(value, saved=None, **cfg):
    c = ctl(saved, **cfg)
    c.set_charging(value)
    return c


def test_charging_off_in_travel_sends_off():
    d = step(forced("off"), 0, T, reading(charge_on=True))
    assert d.command is Command.CHARGE_OFF and d.wanted_on is False


def test_charging_off_holds_in_storage_below_the_band():
    d = step(forced("off"), 0, S, reading(soc=40, charge_on=True))
    assert d.command is Command.CHARGE_OFF


def test_charging_on_in_storage_above_the_band():
    d = step(forced("on"), 0, S, reading(soc=90, charge_on=False))
    assert d.command is Command.CHARGE_ON and d.wanted_on is True


def test_cold_rule_blocks_charging_on():
    for temp in (-1.0, None):
        d = step(forced("on"), 0, S, reading(temp=temp, charge_on=False))
        assert d.command is Command.NONE and d.cold_blocked
    # the latch set while off holds after switching to "on"
    c = forced("off")
    step(c, 0, T, reading(temp=-1.0, charge_on=False))
    c.set_charging("on")
    d = step(c, 60, T, reading(temp=1.0, charge_on=False))
    assert d.command is Command.NONE and d.cold_blocked


def test_protection_still_stops_charging_on():
    d = step(forced("on"), 0, S, reading(charge_on=False, protections=("cell_overcharge",)))
    assert d.command is Command.NONE and d.self_protecting


def test_discharge_guard_wins_over_charging_off():
    c = forced("off")
    drawing = reading(current=-6.0, charge_on=False)
    assert step(c, 0, T, drawing).command is Command.NONE
    d = step(c, 30, T, drawing)
    assert d.guard_active and d.command is Command.CHARGE_ON
    c.confirm_sent(30, d.command, True)
    step(c, 60, T, reading(current=0.0, charge_on=True))
    assert step(c, 660, T, reading(current=0.0, charge_on=True)).guard_active
    d = step(c, 30 + 21600, T, reading(current=0.0, charge_on=True))
    assert not d.guard_active and d.command is Command.CHARGE_OFF  # off again


def test_back_to_auto_in_storage_resumes_the_band():
    c = ctl()
    step(c, 0, S, reading(soc=60, charge_on=True))  # band says off
    c.set_charging("on")
    assert step(c, 60, S, reading(soc=55, charge_on=False)).command is Command.CHARGE_ON
    c.set_charging("auto")
    assert step(c, 120, S, reading(soc=57, charge_on=True)).command is Command.CHARGE_OFF
    # and the other way round
    step(c, 180, S, reading(soc=50, charge_on=False))  # band says on
    c.set_charging("off")
    assert step(c, 240, S, reading(soc=55, charge_on=True)).command is Command.CHARGE_OFF
    c.set_charging("auto")
    assert step(c, 300, S, reading(soc=55, charge_on=False)).command is Command.CHARGE_ON


def test_band_follows_the_charge_during_an_override():
    c = forced("on")
    step(c, 0, S, reading(soc=50, charge_on=True))
    step(c, 60, S, reading(soc=80, charge_on=True))  # past the top of the band
    c.set_charging("auto")
    assert step(c, 120, S, reading(soc=58, charge_on=True)).command is Command.CHARGE_OFF


def test_charging_off_cancels_calibration_and_auto_starts_it_again():
    c = ctl(saved={"last_calibration": repr(WALL - 121 * DAY)})
    r = reading(soc=55, charge_on=True)
    assert step(c, 0, S, r).calibrating
    c.set_charging("off")
    d = step(c, 60, S, r)
    assert not d.calibrating and d.command is Command.CHARGE_OFF
    # not waiting for a full charge that cannot come: no timeout, no new start
    d = step(c, 3 * DAY, S, reading(soc=55, charge_on=False))
    assert not d.calibrating and d.events == ()
    c.set_charging("auto")
    d = step(c, 3 * DAY + 60, S, reading(soc=55, charge_on=False))
    assert "calibration_start" in d.events and d.command is Command.CHARGE_ON


def test_set_charging_refuses_other_values():
    c = ctl()
    with pytest.raises(ValueError, match="charging"):
        c.set_charging("maybe")
    assert step(c, 0, T, reading(charge_on=True)).wanted_on is True


def test_charging_override_is_not_in_the_snapshot():
    assert ctl().snapshot() == forced("off").snapshot()


def test_reconfigured_band_applies_at_the_next_step():
    c = ctl()
    assert step(c, 0, S, reading(soc=55, charge_on=True)).wanted_on is True
    c.reconfigure(ControlConfig(low_soc=30, high_soc=40))
    assert step(c, 60, S, reading(soc=55, charge_on=True)).command is Command.CHARGE_OFF
    c.reconfigure(ControlConfig(low_soc=70, high_soc=80))
    assert step(c, 120, S, reading(soc=55, charge_on=False)).command is Command.CHARGE_ON


def test_reconfigure_keeps_attempts_and_latches():
    c = ctl(write_attempts=2)
    r = reading(temp=20.0, charge_on=False)
    for t in (0, 15):
        assert step(c, t, T, r).command is Command.CHARGE_ON
        c.confirm_sent(t, Command.CHARGE_ON, True)
    c.reconfigure(ControlConfig(write_attempts=2, low_soc=40))
    assert step(c, 20, T, r).command is Command.NONE  # still waiting to retry
    assert step(c, 30, T, r).write_failed
    c.reconfigure(ControlConfig(write_attempts=2, low_soc=45))
    assert step(c, 45, T, r).write_failed
    step(c, 60, T, reading(temp=-1.0, charge_on=True))
    c.reconfigure(ControlConfig())
    assert step(c, 120, T, reading(temp=1.0, charge_on=False)).cold_blocked


def test_shutdown_command_ignores_the_override():
    for value in ("auto", "on", "off"):
        c = forced(value)
        assert c.shutdown_command(reading(charge_on=False), 5) is Command.CHARGE_ON
        assert c.shutdown_command(reading(temp=-1.0, charge_on=False), 5) is Command.NONE


@pytest.mark.parametrize("change", [{"calibration_days": 0}, {"shore_power_in_storage": False}])
@pytest.mark.parametrize("restart", [False, True])
def test_calibration_stops_when_it_is_disabled(change, restart):
    c = ctl(saved={"last_calibration": repr(WALL - 121 * DAY), "storage_on": "0"})
    assert step(c, 0, S, reading(soc=55, charge_on=True)).calibrating
    if restart:
        c = ctl(saved=c.snapshot(), **change)
    else:
        c.reconfigure(ControlConfig(**change))
    d = step(c, 60, S, reading(soc=55, charge_on=True))
    assert not d.calibrating and d.command is Command.CHARGE_OFF
    assert d.events == ("charge_off_sent",)
    # cancelled, not completed: it is still due once enabled again
    c.reconfigure(ControlConfig())
    assert "calibration_start" in step(c, 120, S, reading(soc=55, charge_on=False)).events


def _off_write_failed():
    """Charging "off" in travel mode, every attempt used up."""
    c = forced("off", write_attempts=1)
    r = reading(charge_on=True)
    assert step(c, 0, T, r).command is Command.CHARGE_OFF
    c.confirm_sent(0, Command.CHARGE_OFF, True)
    assert step(c, 15, T, r).write_failed
    return c, r


def test_changed_charging_option_is_tried_again_after_write_failed():
    c, r = _off_write_failed()
    c.set_charging("auto")
    c.set_charging("off")  # no step in between, so the wanted state never changed
    d = step(c, 20, T, r)
    assert d.command is Command.CHARGE_OFF and not d.write_failed


def test_same_charging_option_again_keeps_write_failed():
    c, r = _off_write_failed()
    c.set_charging("off")
    d = step(c, 20, T, r)
    assert d.command is Command.NONE and d.write_failed


def test_changing_the_charging_option_keeps_the_cold_latch():
    c = ctl()
    step(c, 0, T, reading(temp=-1.0, charge_on=True))
    c.set_charging("off")
    c.set_charging("on")
    d = step(c, 60, T, reading(temp=1.0, charge_on=False))
    assert d.command is Command.NONE and d.cold_blocked


# --- a low cell: the state of charge is probably wrong -----------------------------

LOW = (3.3, 3.09, 3.3, 3.3)
EMPTY_FLAG = ("cell_overdischarge",)


def feed(c, start, count, mode=S, **kw):
    """That many new readings, a minute apart; the decision of the last."""
    kw = {"charge_on": False, "cells": LOW, **kw}
    for i in range(count):
        d = step(c, start + 60 * i, mode, reading(ts=start + 60 * i, **kw))
    return d


def low_cell_ctl(**cfg):
    """A controller in storage mode, inside the band, that charges for a low cell."""
    c = ctl(**cfg)
    feed(c, 0, 1, protections=EMPTY_FLAG)
    assert c.low_cell
    return c


def test_low_cell_in_three_readings_wants_charge():
    c = ctl()
    feed(c, 0, 2)
    d = feed(c, 120, 1)
    assert c.low_cell and d.wanted_on and d.command is Command.CHARGE_ON
    assert d.events == ("low_cell_on", "charge_on_sent")
    assert "low_cell_on" not in feed(c, 180, 1).events


def test_two_low_readings_are_not_enough():
    c = ctl()
    feed(c, 0, 2)
    feed(c, 120, 1, cells=(3.10,) * 4)  # the limit itself is not low
    d = feed(c, 180, 2)
    assert not c.low_cell and d.wanted_on is False and d.command is Command.NONE


def test_the_same_reading_counts_once():
    c = ctl()
    r = reading(charge_on=False, cells=LOW, ts=7.0)
    for t in (0, 60, 120, 180):
        assert step(c, t, S, r, age=5.0 + t).wanted_on is False
    assert not c.low_cell


def test_a_reading_without_cells_neither_counts_nor_resets():
    c = ctl()
    feed(c, 0, 2)
    feed(c, 120, 3, cells=())
    assert not c.low_cell
    feed(c, 300, 1)
    assert c.low_cell


@pytest.mark.parametrize("flag", ["cell_overdischarge", "total_overdischarge"])
def test_an_over_discharge_flag_acts_at_once(flag):
    c = ctl()
    d = feed(c, 0, 1, cells=(), protections=(flag,))
    assert c.low_cell and d.command is Command.CHARGE_ON


def test_zero_turns_the_voltage_part_off():
    c = ctl(low_cell_v=0.0)
    assert feed(c, 0, 5).wanted_on is False
    assert feed(c, 300, 1, protections=EMPTY_FLAG).wanted_on is True


def test_low_cell_is_held_until_full():
    c = low_cell_ctl()
    for i, soc in enumerate((55, 60, 70, 80)):
        d = feed(c, 60 + 60 * i, 1, soc=soc, charge_on=True, cells=(3.35,) * 4)
        assert c.low_cell and d.wanted_on and d.command is Command.NONE
    d = feed(c, 600, 1, soc=80, charge_on=True, cells=(3.4, 3.50, 3.4, 3.4))
    assert not c.low_cell and d.command is Command.CHARGE_OFF
    assert d.events == ("low_cell_off", "charge_off_sent")


@pytest.mark.parametrize("full", [{"soc": 100}, {"protections": ("cell_overcharge",)}])
def test_other_signs_of_a_full_battery_end_the_low_cell_charge(full):
    c = low_cell_ctl()
    d = feed(c, 60, 1, charge_on=True, cells=(3.4,) * 4, **full)
    assert not c.low_cell and "low_cell_off" in d.events


def test_a_wrong_full_count_does_not_stop_the_charge_of_a_low_cell():
    # a count that says 100 % while the cells are empty must not start and end it in turn
    c = ctl()
    seen = [e for i in range(10) for e in feed(c, 60 * i, 1, soc=100, charge_on=i > 2).events]
    assert c.low_cell
    assert [e for e in seen if e.startswith("low_cell")] == ["low_cell_on"]


def test_a_full_cell_beside_a_low_one_does_not_start_the_charge():
    c = ctl()
    assert feed(c, 0, 5, cells=(3.0, 3.5, 3.4, 3.4)).wanted_on is False
    assert not c.low_cell


FULL_BUT_LOW = (3.0, 3.50, 3.4, 3.4)


def low_cell_day(c, start=0, hours=24, resting=FULL_BUT_LOW[:1] + (3.4,) * 3,
                 charging=FULL_BUT_LOW, mode=S, **kw):
    """Polls once a minute of a battery that obeys; (commands, low-cell events)."""
    commands, notes, on = [], [], False
    for t in range(start, start + hours * 3600, 60):
        d = step(c, t, mode, reading(ts=t, charge_on=on, cells=charging if on else resting, **kw))
        notes += [e for e in d.events if e.startswith("low_cell")]
        if d.command is not Command.NONE:
            commands.append(d.command)
            on = d.command is Command.CHARGE_ON
            c.confirm_sent(t, d.command, True)
    return commands, notes


def held_ctl(**kw):
    """A controller whose low-cell charge ended at full, at 180 s, with the cell still low."""
    c = ctl(**kw)
    feed(c, 0, 3)
    d = feed(c, 180, 1, charge_on=True, cells=FULL_BUT_LOW)
    assert not c.low_cell and d.command is Command.CHARGE_OFF
    assert d.events == ("low_cell_stays", "charge_off_sent")
    return c


@pytest.mark.parametrize("protections", [(), EMPTY_FLAG])
def test_a_bad_cell_does_not_switch_charging_on_and_off_all_day(protections):
    c = ctl()
    commands, notes = low_cell_day(c, protections=protections)
    assert commands == [Command.CHARGE_ON, Command.CHARGE_OFF]
    assert notes == ["low_cell_on", "low_cell_stays"]
    # and once more each day after that
    commands, notes = low_cell_day(c, start=DAY, hours=72, protections=protections)
    assert len(commands) == 6 and notes == ["low_cell_on", "low_cell_stays"] * 3


def test_a_cell_that_is_low_only_at_rest_does_not_either():
    # charging lifts its voltage, so it is not low in the reading that says full
    c = ctl()
    commands, notes = low_cell_day(c, charging=(3.2, 3.50, 3.4, 3.4))
    assert len(commands) == 4
    assert notes == ["low_cell_on", "low_cell_off", "low_cell_on", "low_cell_stays"]
    commands, _ = low_cell_day(c, start=DAY, hours=48, charging=(3.2, 3.50, 3.4, 3.4))
    assert len(commands) <= 8


def test_low_cell_charge_starts_again_once_the_cell_has_recovered():
    c = held_ctl()
    feed(c, 240, 5)
    feed(c, 540, 5, cells=())  # says nothing about the cells
    assert not c.low_cell
    feed(c, 840, 1, cells=(3.3,) * 4, protections=EMPTY_FLAG)  # the flag is still there
    feed(c, 900, 5)
    assert not c.low_cell
    feed(c, 1200, 1, cells=(3.10,) * 4)
    feed(c, 1260, 2)
    assert not c.low_cell
    d = feed(c, 1380, 1)
    assert c.low_cell and d.command is Command.CHARGE_ON


def test_low_cell_charge_starts_again_after_a_change_of_mode():
    c = held_ctl()
    assert feed(c, 240, 5).wanted_on is False
    feed(c, 540, 1, mode=T)
    assert feed(c, 600, 1).wanted_on is True and c.low_cell


@pytest.mark.parametrize("restart", [False, True])
def test_low_cell_charge_starts_again_after_a_day(restart):
    c = held_ctl()
    if restart:
        c = ctl(saved=c.snapshot())
    assert feed(c, 240, 5).wanted_on is False
    if restart:
        c = ctl(saved=c.snapshot())
    assert feed(c, 180 + DAY - 60, 1).wanted_on is False
    d = feed(c, 180 + DAY, 2)  # after a restart the low readings are counted anew
    assert c.low_cell and d.command is Command.CHARGE_ON


def test_the_wait_of_a_day_survives_a_clock_that_is_wrong():
    c = ctl()
    r = {"charge_on": False, "cells": LOW, "protections": EMPTY_FLAG}
    step(c, 0, S, reading(ts=0, **r), wall=1000.0)  # not set yet
    step(c, 60, S, reading(ts=60, **{**r, "charge_on": True, "cells": FULL_BUT_LOW}), wall=1060.0)
    for t, wall in ((120, 1120.0), (180, WALL), (240, WALL - DAY), (300, WALL - 60)):
        step(c, t, S, reading(ts=t, **r), wall=wall)
        assert not c.low_cell
        c = ctl(saved=c.snapshot())
    step(c, 360, S, reading(ts=360, **r), wall=WALL)
    assert c.low_cell  # a day after the time that the clock went back to


def two_low_cell_charges(**clock):
    """Two of them that ended at full (at 60 s and 180 s), and the same cell low since."""
    c = ctl()
    r = {"cells": LOW, "protections": EMPTY_FLAG}
    for t in (0, 120):
        assert "low_cell_on" in step(c, t, S, reading(ts=t, charge_on=False, **r), **clock).events
        full = reading(ts=t + 60, cells=(3.2, 3.5, 3.4, 3.4))
        d = step(c, t + 60, S, full, **clock)
    assert "low_cell_stays" in d.events
    return c


# a clock that is never set, and one that is wrong by another amount at each look
@pytest.mark.parametrize("clock", [{"wall": 1000.0}, {"wall": WALL, "clock_ok": False}])
@pytest.mark.parametrize("restart", [False, True])
def test_the_wait_of_a_day_ends_without_a_clock(clock, restart):
    c, full_at = two_low_cell_charges(**clock), 180
    if restart:
        c, full_at = ctl(saved=c.snapshot()), 7  # the service starts at 7 s
        step(c, 7, S, None, age=None, **clock)
    low = {"charge_on": False, "cells": LOW, "protections": EMPTY_FLAG}
    for t in range(full_at + 60, full_at + DAY, 600):
        assert step(c, t, S, reading(ts=t, **low), **clock).wanted_on is False
    end = full_at + DAY
    assert step(c, end - 1, S, reading(ts=end - 1, **low), **clock).wanted_on is False
    d = step(c, end, S, reading(ts=end, **low), **clock)
    assert "low_cell_on" in d.events and d.command is Command.CHARGE_ON


@pytest.mark.parametrize("why", [*COLD, {"stale": True}])
def test_the_cold_rule_holds_when_the_wait_ends_without_a_clock(why):
    why = dict(why)
    age = 301.0 if why.pop("stale", False) else 5.0
    c = two_low_cell_charges(wall=1000.0)
    low = {"charge_on": False, "cells": LOW, "protections": EMPTY_FLAG}
    step(c, 240, S, reading(ts=240, temp=-1.0, **low), wall=1000.0)  # cold latch
    for t in range(300, 3 * DAY, 600):
        d = step(c, t, S, reading(ts=t, **low, **why), age=age, wall=1000.0)
        assert d.command is Command.NONE
    assert c.low_cell == (age == 5.0)
    t = 3 * DAY
    d = step(c, t, S, reading(ts=t, temp=2.0, **low), wall=1000.0)
    assert d.command is Command.CHARGE_ON


def test_a_clock_jump_does_not_end_the_wait_of_a_day():
    c = held_ctl()
    low = {"charge_on": False, "cells": LOW, "protections": EMPTY_FLAG}
    for i, days in enumerate((90, -90)):
        t = 240 + 60 * i
        step(c, t, S, reading(ts=t, **low), wall=WALL + days * DAY, clock_ok=False)
    step(c, 360, S, reading(ts=360, **low))
    assert not c.low_cell


@pytest.mark.parametrize("bad", ["x", "nan", "-1", ""])
def test_a_damaged_low_cell_state_is_ignored(bad):
    snap = held_ctl().snapshot()
    keys = [k for k in snap if k.startswith("low_cell_")]
    assert keys
    c = ctl(saved={**snap, **dict.fromkeys(keys, bad)})
    feed(c, 240, 3)
    assert c.low_cell


@pytest.mark.parametrize("temp", [-1.0, None, 1.0])
def test_the_cold_rule_holds_while_a_low_cell_charge_starts_again(temp):
    c = held_ctl()
    step(c, 240, S, reading(ts=240, temp=-1.0, charge_on=False, cells=LOW))  # cold latch
    commands, notes = low_cell_day(c, start=300, hours=50, temp=temp, protections=EMPTY_FLAG)
    assert commands == [] and notes == ["low_cell_on"]


@pytest.mark.parametrize("why", [
    {"temp": -1.0}, {"temp": None}, {"temp": 200.0}, {"stale": True}])
def test_low_cell_respects_the_cold_rule(why):
    why = dict(why)
    age = 301.0 if why.pop("stale", False) else 5.0
    c = low_cell_ctl()  # charging for the low cell already; the battery has not switched yet
    c.confirm_sent(0, Command.CHARGE_ON, ok=True)
    for i in range(1, 30):
        t = 600.0 * i  # every retry is due
        r = reading(charge_on=False, cells=LOW, ts=t, protections=EMPTY_FLAG, **why)
        d = step(c, t, S, r, age=age)
        assert d.command is Command.NONE
        assert (d.wanted_on is None) if age > 300 else d.cold_blocked
        assert c.shutdown_command(r, age) is Command.NONE


def test_low_cell_found_in_the_cold_waits_for_the_recover_temperature():
    c = ctl()
    d = feed(c, 0, 3, temp=-1.0)
    assert c.low_cell and d.wanted_on and d.cold_blocked and d.command is Command.NONE
    assert feed(c, 180, 1, temp=1.0).command is Command.NONE  # above the trip only
    assert feed(c, 240, 1, temp=2.0).command is Command.CHARGE_ON


def test_a_stale_reading_does_not_count_as_low():
    c = ctl()
    for t in (0, 60, 120):
        step(c, t, S, reading(ts=t, charge_on=False, protections=EMPTY_FLAG), age=301.0)
    assert not c.low_cell


def test_low_cell_survives_a_restart():
    snap = low_cell_ctl().snapshot()
    assert snap["low_cell"] == "1"
    c = ctl(saved=snap)
    assert c.low_cell
    d = feed(c, 0, 1, cells=(3.3,) * 4)
    assert d.command is Command.CHARGE_ON and "low_cell_on" not in d.events
    assert not ctl(saved={**snap, "low_cell": "x"}).low_cell
    # a mode changed while the service was stopped ends it as well
    c = ctl(saved=snap)
    feed(c, 0, 1, mode=T, cells=(3.3,) * 4)
    assert not c.low_cell


def test_low_cell_does_nothing_in_travel_mode():
    c = ctl()
    d = feed(c, 0, 5, mode=T, protections=EMPTY_FLAG, charge_on=True)
    assert not c.low_cell and d.wanted_on and d.events == ()


def test_low_cell_wins_over_charging_off_in_travel_mode():
    c = forced("off")
    d = feed(c, 0, 3, mode=T)
    assert c.low_cell and d.command is Command.CHARGE_ON


def test_a_change_of_mode_ends_the_low_cell_charge_and_it_can_start_again():
    c = low_cell_ctl()
    d = feed(c, 60, 1, mode=T, cells=(3.3,) * 4)
    assert not c.low_cell and "low_cell_off" in d.events and d.wanted_on
    assert feed(c, 120, 1, cells=(3.3,) * 4).wanted_on is False
    assert feed(c, 180, 3).wanted_on is True and c.low_cell


# --- judging "on" again before it is sent -------------------------------------

@pytest.mark.parametrize("certain", [False, True])
@pytest.mark.parametrize(("temp", "age"), [
    (-0.1, 5.0), (None, 5.0), (-273.0, 5.0), (150.0, 5.0), (20.0, 301.0), (20.0, None)])
def test_on_may_never_go_out_cold_or_unknown(temp, age, certain):
    assert not ctl().may_send_on(reading(charge_on=False, temp=temp), age, certain)


def test_on_may_go_out_by_certain_limits_or_at_the_highest_trip():
    c = ctl()
    assert not c.may_send_on(None, None, certain=True)
    assert c.may_send_on(reading(temp=0.0), 300.0, certain=True)
    assert not c.may_send_on(reading(temp=9.9), 5.0, certain=False)
    assert c.may_send_on(reading(temp=10.0), 5.0, certain=False)
    c.doubt_limits()  # certain does not overrule what the controller knows
    assert not c.may_send_on(reading(temp=9.9), 5.0, certain=True)
    c = ctl(saved={"cold_latched": "1"})
    assert not c.may_send_on(reading(temp=1.9), 5.0, certain=True)


@pytest.mark.parametrize("temp", [5.0, 12.0, 25.0])
def test_refused_limits_block_on_until_others_are_accepted(temp):
    c = ctl()
    c.refuse_limits()
    c.doubt_limits()  # does not end it
    r = reading(charge_on=False, temp=temp)
    d = step(c, 0, T, r)
    assert d.command is Command.NONE and d.cold_blocked and d.events == ()
    assert not c.may_send_on(r, 5.0, certain=True)
    assert c.shutdown_command(r, 5.0) is Command.NONE
    c.set_limits(LIMITS)
    assert step(c, 60, T, r).command is Command.CHARGE_ON


def test_judging_on_again_remembers_a_cold_cell():
    c = ctl()
    r = reading(charge_on=False, temp=7.9)
    assert step(c, 0, T, r).command is Command.CHARGE_ON
    c.set_limits(ColdLimits(8.0, 10.0))
    assert not c.may_send_on(r, 5.0, certain=True)
    assert not c.may_send_on(reading(temp=8.1), 5.0, certain=True)
    assert c.may_send_on(reading(temp=10.0), 5.0, certain=True)


def test_unchanged_limits_do_not_make_a_recovered_cell_cold():
    c = ctl()
    for t, temp in enumerate((-1.0, 3.0, 1.0)):
        step(c, t, T, reading(temp=temp))
    c.set_limits(LIMITS)
    assert c.may_send_on(reading(temp=1.0), 5.0, certain=True)


@pytest.mark.parametrize(("limits", "temps", "new"), [
    # latched by the first reading; the last one reaches the recover value of ``limits``
    (ColdLimits(5.0, 5.0), (2.0, 4.9, 5.0), ColdLimits(0.0, 8.0)),
    (ColdLimits(0.0, 2.0), (-1.0, 1.9, 2.0, 3.8), ColdLimits(0.0, 5.0))])
def test_a_latch_that_ended_by_old_limits_holds_by_the_new_ones(limits, temps, new):
    c = ChargeController(ControlConfig(), limits)
    for t, temp in enumerate(temps):
        d = step(c, t * 60, T, reading(charge_on=False, temp=temp))
    assert d.command is Command.CHARGE_ON
    c.set_limits(new)
    assert not c.may_send_on(reading(temp=temps[-1]), 5.0, certain=True)
    assert not c.may_send_on(reading(temp=new.recover_c - 0.1), 5.0, certain=True)
    assert c.may_send_on(reading(temp=new.recover_c), 5.0, certain=True)


def test_an_unknown_cold_state_that_ended_by_old_limits_holds_by_the_new_ones():
    c = ctl()
    c.note_cold(-float("inf"))
    c.set_limits(LIMITS)  # as at a start with a new database
    for t, temp in enumerate((0.0, 3.8)):
        d = step(c, t * 60, T, reading(charge_on=False, temp=temp))
    assert d.command is Command.CHARGE_ON
    c.set_limits(ColdLimits(0.0, 5.0))
    assert not c.may_send_on(reading(temp=3.8), 5.0, certain=True)


def test_a_reading_at_the_new_recover_value_ends_the_latch_at_once():
    c = ctl()
    for t, temp in enumerate((-1.0, 9.0)):
        step(c, t * 60, T, reading(charge_on=False, temp=temp))
    c.set_limits(ColdLimits(0.0, 8.0))
    assert c.cold_latched
    assert c.may_send_on(reading(temp=9.0), 5.0, certain=True)


def test_a_latch_that_ended_before_the_last_read_does_not_come_back():
    c = ctl()
    for t, temp in enumerate((-1.0, 3.0)):
        step(c, t * 60, T, reading(temp=temp))
    c.set_limits(LIMITS)  # the battery had them when the latch had ended
    c.set_limits(ColdLimits(0.0, 8.0))
    assert c.may_send_on(reading(temp=3.0), 5.0, certain=True)


@pytest.mark.parametrize("latched", ["0", "1"])
def test_a_latch_that_ended_before_a_restart_holds_by_new_limits(latched):
    c = ChargeController(ControlConfig(), LIMITS, {"cold_latched": latched}, limits_saved=True)
    step(c, 0, T, reading(charge_on=False, temp=3.0))
    c.set_limits(ColdLimits(0.0, 5.0))
    assert not c.may_send_on(reading(temp=3.0), 5.0, certain=True)
    assert c.may_send_on(reading(temp=5.0), 5.0, certain=True)


def test_limits_accepted_while_a_command_waits_count_that_command():
    c = ctl(write_attempts=1)
    c.doubt_limits()
    off = reading(charge_on=False, temp=12.0)
    d = step(c, 0, T, off)
    assert d.command is Command.CHARGE_ON
    c.set_limits(LIMITS)
    c.confirm_sent(1, d.command, ok=True)
    assert step(c, 5, T, off).command is Command.NONE  # write_retry_s after the first
    d = step(c, 16, T, off)
    assert d.command is Command.NONE and d.write_failed
    # between two polls there is no such command: the attempts start afresh
    c.doubt_limits()
    c.set_limits(LIMITS)
    assert step(c, 32, T, off).command is Command.CHARGE_ON


def test_a_command_that_did_not_go_out_after_new_limits_uses_no_attempt():
    c = ctl(write_attempts=1)
    c.doubt_limits()
    off = reading(charge_on=False, temp=12.0)
    d = step(c, 0, T, off)
    c.set_limits(LIMITS)
    c.confirm_sent(1, d.command, ok=False, delivered=False)
    assert step(c, 16, T, off).command is Command.CHARGE_ON
