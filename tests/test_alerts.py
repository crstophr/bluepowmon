import inspect
import json
import math
import re
from dataclasses import replace

import pytest

from bluepowmon import controller
from bluepowmon.alerts import DEFAULT_THRESHOLDS, RULES, AlertEngine, Context, Tier
from bluepowmon.controller import Command, Decision, Mode
from bluepowmon.readings import BatteryReading, ChargerReading, ColdLimits

LIMITS = ColdLimits(trip_c=0.0, recover_c=2.0)
WALL = 1_766_000_000.0
S, T = Mode.STORAGE, Mode.TRAVEL
LONG = 700_000  # longer than every hold time (the longest is 7 days)

BAT = BatteryReading(
    ts=0.0, soc=55, voltage=13.2, current=0.0,
    cell_voltages=(3.3, 3.3, 3.3, 3.3), cell_temp_c=20.0,
    mos_temp_c=25.0, pcb_temp_c=25.0, remaining_ah=55.0, full_ah=100.0,
    design_ah=100.0, cycles=7, charge_mos_on=True, discharge_mos_on=True,
    protections=(), faults=(), warnings=(),
)
CHG = ChargerReading(
    ts=0.0, battery_voltage=13.2, charge_current=0.0, controller_temp_c=25,
    battery_temp_c=20, alternator_voltage=0.0, alternator_current=0.0,
    pv_voltage=0.0, pv_current=0.0, charging_state=0, fault_bits=0, model="RBC30D1S",
)
DEC = Decision(
    command=Command.NONE, wanted_on=True, cold_blocked=False, self_protecting=False,
    guard_active=False, calibrating=False, write_failed=False, write_undelivered=False,
    events=(),
)


def bat(**kw):
    return replace(BAT, **kw)


def chg(**kw):
    return replace(CHG, **kw)


def dec(**kw):
    return replace(DEC, **kw)


def ctx(mono=0.0, wall=None, **kw):
    """A healthy travel-mode context: battery on and charging allowed, charger present."""
    base = {
        "mode": T, "battery": BAT, "battery_age_s": 5.0, "charger": CHG, "charger_age_s": 5.0,
        "decision": DEC, "limits": LIMITS, "soc_24h_ago": None, "cell_temp_rise_per_min": None,
        "max_full_ah": None, "charger_enabled": True, "shore_power_in_storage": True,
    }
    base.update(kw)
    return Context(mono=mono, wall=WALL + mono if wall is None else wall, **base)


def engine(saved=None, repeat=1800, boot_id="boot-1", **thresholds):
    return AlertEngine(thresholds, urgent_repeat_s=repeat, saved=saved, boot_id=boot_id)


def kinds(events, key):
    return [e.kind for e in events if e.key == key]


def run(eng, monos, **kw):
    """Evaluate the same context at each monotonic time; return all events."""
    out = []
    for m in monos:
        out += eng.evaluate(ctx(mono=m, **kw))
    return out


def test_healthy_context_raises_nothing():
    assert run(engine(), [0, LONG]) == []


# --- one raise and one clear per row -----------------------------------------

def cells(*v):
    return bat(cell_voltages=v)


ROWS = [
    ("protection", Tier.URGENT,
     {"battery": bat(protections=("cell_overdischarge",))}, {}),
    ("soc_urgent", Tier.URGENT, {"battery": bat(soc=14)}, {"battery": bat(soc=18)}),
    ("cell_low", Tier.URGENT,
     {"battery": cells(2.99, 3.3, 3.3, 3.3)}, {"battery": cells(3.05, 3.3, 3.3, 3.3)}),
    ("cell_high", Tier.URGENT,
     {"battery": cells(3.71, 3.3, 3.3, 3.3)}, {"battery": cells(3.60, 3.3, 3.3, 3.3)}),
    ("cell_temp_high", Tier.URGENT,
     {"battery": bat(cell_temp_c=51.0)}, {"battery": bat(cell_temp_c=47.0)}),
    ("mos_temp_high", Tier.URGENT,
     {"battery": bat(mos_temp_c=81.0)}, {"battery": bat(mos_temp_c=75.0)}),
    ("cell_temp_low", Tier.URGENT,
     {"battery": bat(cell_temp_c=-16.0)}, {"battery": bat(cell_temp_c=-13.0)}),
    ("battery_silent_urgent", Tier.URGENT,
     {"battery": None, "battery_age_s": 7200.0}, {}),
    ("write_failed", Tier.URGENT, {"decision": dec(write_failed=True)}, {}),
    ("write_undelivered", Tier.URGENT, {"decision": dec(write_undelivered=True)}, {}),
    ("charge_off_reversed", Tier.WARNING, {"decision": dec(off_reversed=True)}, {}),
    ("limits_unread_urgent", Tier.URGENT, {"limits_unread_s": 21600.0}, {}),
    ("limits_unread", Tier.WARNING, {"limits_unread_s": 1800.0}, {}),
    ("limits_refused_urgent", Tier.URGENT, {"limits_refused": ColdLimits(15.0, 17.0)}, {}),
    ("limits_refused", Tier.WARNING, {"limits_refused": ColdLimits(15.0, 17.0)}, {}),
    ("battery_warning_flag", Tier.WARNING,
     {"battery": bat(warnings=("cell_overdischarge",))}, {}),
    ("battery_silent", Tier.WARNING, {"battery": None, "battery_age_s": 1800.0}, {}),
    ("soc_low", Tier.WARNING, {"battery": bat(soc=24)}, {"battery": bat(soc=28)}),
    ("cell_spread", Tier.WARNING,
     {"battery": cells(3.30, 3.36, 3.3, 3.3)}, {"battery": cells(3.30, 3.33, 3.3, 3.3)}),
    ("temp_high", Tier.WARNING,
     {"battery": bat(cell_temp_c=46.0)}, {"battery": bat(cell_temp_c=43.0)}),
    ("temp_rising", Tier.WARNING,
     {"battery": bat(cell_temp_c=22.0), "cell_temp_rise_per_min": 1.5},
     {"battery": bat(cell_temp_c=22.0), "cell_temp_rise_per_min": 0.0}),
    ("no_charge_current", Tier.WARNING,
     {"mode": S, "battery": bat(current=0.1)},
     {"mode": S, "battery": bat(current=0.6)}),
    ("soc_falling", Tier.WARNING,
     {"mode": S, "battery": bat(soc=50, charge_mos_on=False), "decision": dec(wanted_on=False),
          "soc_24h_ago": 53},
     {"mode": S, "battery": bat(soc=50, charge_mos_on=False), "decision": dec(wanted_on=False),
          "soc_24h_ago": 51}),
    ("unrequested_mos_off", Tier.WARNING, {"battery": bat(discharge_mos_on=False)}, {}),
    ("discharge_guard", Tier.WARNING, {"decision": dec(guard_chain=True)}, {}),
    ("guard_above_band", Tier.WARNING, {"mode": S, "decision": dec(guard_above_soc=60)}, {}),
    ("mos_warm_charge_off", Tier.WARNING,
     {"battery": bat(charge_mos_on=False, mos_temp_c=61.0), "decision": dec(wanted_on=False)},
     {"battery": bat(charge_mos_on=False, mos_temp_c=55.0), "decision": dec(wanted_on=False)}),
    ("capacity_drop", Tier.WARNING, {"max_full_ah": 106.0}, {"max_full_ah": 104.0}),
    ("cold_blocked_long", Tier.WARNING,
     {"battery": bat(soc=30, charge_mos_on=False, cell_temp_c=-5.0),
          "decision": dec(cold_blocked=True)},
     {"battery": bat(soc=30, charge_mos_on=False, cell_temp_c=-5.0)}),
    ("cold_blocked_low", Tier.WARNING,
     {"battery": bat(soc=39, charge_mos_on=False, cell_temp_c=-5.0),
          "decision": dec(cold_blocked=True)},
     {"battery": bat(soc=39, charge_mos_on=False, cell_temp_c=-5.0)}),
    ("above_band", Tier.WARNING,
     {"mode": S, "battery": bat(soc=70, charge_mos_on=False), "decision": dec(wanted_on=False)},
     {"mode": S, "battery": bat(soc=65, charge_mos_on=False), "decision": dec(wanted_on=False)}),
    ("charger_fault", Tier.WARNING, {"charger": chg(fault_bits=4)}, {}),
    ("charger_hot", Tier.WARNING,
     {"charger": chg(controller_temp_c=61)}, {"charger": chg(controller_temp_c=55)}),
    ("charger_silent", Tier.WARNING, {"charger": None, "charger_age_s": 1800.0}, {}),
    ("voltage_mismatch", Tier.WARNING,
     {"charger": chg(battery_voltage=13.6)}, {"charger": chg(battery_voltage=13.35)}),
    ("balancing", Tier.INFO,
     {"battery": bat(cell_voltages=(3.46, 3.38, 3.54, 3.50), pcb_temp_c=32.0, mos_temp_c=25.5)},
     {"battery": bat(cell_voltages=(3.46, 3.38, 3.54, 3.50), pcb_temp_c=28.0, mos_temp_c=25.5)}),
]


@pytest.mark.parametrize("key,tier,raising,clearing", ROWS, ids=[r[0] for r in ROWS])
def test_row_raises(key, tier, raising, clearing):
    events = run(engine(), [0, LONG], **raising)
    raised = [e for e in events if e.key == key and e.kind == "raised"]
    assert len(raised) == 1
    assert raised[0].tier is tier
    assert raised[0].message


@pytest.mark.parametrize("key,tier,raising,clearing", ROWS, ids=[r[0] for r in ROWS])
def test_row_clears(key, tier, raising, clearing):
    eng = engine()
    run(eng, [0, LONG], **raising)
    cleared = [e for e in run(eng, [LONG + 1], **clearing) if e.key == key]
    assert [e.kind for e in cleared] == ["cleared"]
    assert cleared[0].tier is tier


def test_every_rule_has_a_table_row_and_a_hold_time():
    keys = [r[0] for r in ROWS]
    assert sorted(r.key for r in RULES) == sorted(keys)
    for key in keys:
        assert f"{key}_hold_s" in DEFAULT_THRESHOLDS


# --- named behaviour ---------------------------------------------------------

def test_write_undelivered_raises_urgent_and_clears():
    eng = engine()
    [ev] = [e for e in run(eng, [0], decision=dec(write_undelivered=True))
            if e.key == "write_undelivered"]
    assert ev.kind == "raised" and ev.tier is Tier.URGENT
    assert [r.title for r in RULES if r.key == "write_undelivered"] == [
        "Charge MOS command not getting through"]
    assert ev.message == "Charge MOS command is not reaching the battery"
    cleared = [e for e in run(eng, [1], decision=dec(write_undelivered=False))
               if e.key == "write_undelivered"]
    assert [e.kind for e in cleared] == ["cleared"]


def test_unread_limits_say_whether_charging_is_controlled():
    eng = engine()
    unknown = ColdLimits(math.nan, math.nan)  # what the service gives without a controller

    def text():
        return {a["key"]: a["message"] for a in eng.active()}

    start = "The battery's charge low-temperature limit cannot be read, so charging is "
    assert run(eng, [0], limits_unread_s=1799.0) == []
    run(eng, [1], limits_unread_s=1800.0, limits=unknown)
    assert text() == {"limits_unread": start + "not controlled"}
    # also while the battery is silent, and only a fresh read ends it (after a restart
    # the count begins at 0)
    run(eng, [2], limits_unread_s=0.0, battery=None)
    assert text() == {"limits_unread": start + "switched on only at 10 C or warmer"}
    assert kinds(run(eng, [3], limits_unread_s=None), "limits_unread") == ["cleared"]


def test_refused_limits_say_if_that_was_before_a_restart():
    eng = engine(saved={"active": {"limits_refused": "warning"}})

    def text():
        [a] = [a for a in eng.active() if a["key"] == "limits_refused"]
        return a["message"]

    refused = ColdLimits(15.0, 17.0)
    assert run(eng, [0], limits_refused=refused, limits_refused_before=True, battery=None) == []
    assert "before the service restarted, the battery reported" in text()
    assert "of 15.0 C with recovery at 17.0 C" in text() and "not been read since" in text()
    run(eng, [1], limits_refused=ColdLimits(math.nan, math.nan), limits_refused_before=True)
    assert "nan" not in text() and "limit, which the service does not accept" in text()
    assert run(eng, [2], limits_refused=refused) == []
    assert "the battery reports a" in text() and "since" not in text()


def test_hold_time_prevents_flap():
    eng = engine()
    events = run(eng, [0, 30], battery=bat(soc=14)) + run(eng, [31, 200], battery=bat(soc=16))
    assert kinds(events, "soc_urgent") == []


def test_hold_time_raises_after_60_s():
    eng = engine()
    assert kinds(run(eng, [0, 59], battery=bat(soc=14)), "soc_urgent") == []
    assert kinds(run(eng, [60], battery=bat(soc=14)), "soc_urgent") == ["raised"]


def test_hysteresis():
    eng = engine()
    assert kinds(run(eng, [0, 60], battery=bat(soc=14)), "soc_urgent") == ["raised"]
    assert kinds(run(eng, [61], battery=bat(soc=16)), "soc_urgent") == []
    assert kinds(run(eng, [62], battery=bat(soc=17)), "soc_urgent") == []
    assert kinds(run(eng, [63], battery=bat(soc=18)), "soc_urgent") == ["cleared"]


def test_hold_timer_pauses_while_data_missing():
    eng = engine()
    high = {"battery": cells(3.66, 3.3, 3.3, 3.3)}
    assert kinds(run(eng, [0, 60], **high), "cell_high") == []
    assert kinds(run(eng, [120, 600, 1200], battery=None), "cell_high") == []
    # only 120 s of real evidence so far
    assert kinds(run(eng, [1260], **high), "cell_high") == []
    assert kinds(run(eng, [1739], **high), "cell_high") == []
    assert kinds(run(eng, [1740], **high), "cell_high") == ["raised"]


def test_hold_timer_resets_on_false_after_pause():
    eng = engine()
    high = {"battery": cells(3.66, 3.3, 3.3, 3.3)}
    assert kinds(run(eng, [0], **high), "cell_high") == []
    assert kinds(run(eng, [60], battery=None), "cell_high") == []
    assert kinds(run(eng, [120], battery=cells(3.3, 3.3, 3.3, 3.3)), "cell_high") == []
    assert kinds(run(eng, [180, 779], **high), "cell_high") == []
    assert kinds(run(eng, [780], **high), "cell_high") == ["raised"]


def test_active_alert_holds_while_data_missing():
    eng = engine()
    assert kinds(run(eng, [0, 60], battery=bat(soc=20)), "soc_low") == ["raised"]
    assert kinds(run(eng, [120, LONG], battery=None), "soc_low") == []
    assert "soc_low" in eng.snapshot()["active"]


def test_cell_high_sustained_needs_600_s():
    eng = engine()
    high = {"battery": cells(3.66, 3.3, 3.3, 3.3)}
    assert kinds(run(eng, [0, 599], **high), "cell_high") == []
    assert kinds(run(eng, [600], **high), "cell_high") == ["raised"]
    # between 3.60 and 3.65 it stays active
    assert kinds(run(eng, [601], battery=cells(3.62, 3.3, 3.3, 3.3)), "cell_high") == []


def test_urgent_repeats_every_30_min():
    eng = engine(repeat=1800)
    low = {"battery": bat(soc=14)}
    assert kinds(run(eng, [0, 60], **low), "soc_urgent") == ["raised"]
    assert kinds(run(eng, [1859], **low), "soc_urgent") == []
    assert kinds(run(eng, [1860], **low), "soc_urgent") == ["repeat"]
    assert kinds(run(eng, [3659], **low), "soc_urgent") == []
    assert kinds(run(eng, [3660], **low), "soc_urgent") == ["repeat"]


def test_warning_does_not_repeat():
    eng = engine(repeat=1800)
    events = run(eng, [0, 60, 2000, 4000, 100_000], battery=bat(soc=24))
    assert kinds(events, "soc_low") == ["raised"]


def test_cold_charge_protection_is_info_below_recover():
    eng = engine()
    cold = {"battery": bat(cell_temp_c=1.0, charge_mos_on=False,
                            protections=("charge_low_temp",))}
    events = run(eng, [0, 60, LONG], **cold)
    assert kinds(events, "protection") == []
    notes = [e for e in events if e.kind == "note"]
    assert len(notes) == 1  # once per episode
    assert notes[0].tier is Tier.INFO


def test_cold_charge_protection_note_again_in_new_episode():
    eng = engine()
    cold = {"battery": bat(cell_temp_c=1.0, protections=("charge_low_temp",))}
    first = run(eng, [0, 10], **cold)
    run(eng, [20])  # flag gone: episode over
    second = run(eng, [30], **cold)
    assert len([e for e in first if e.kind == "note"]) == 1
    assert len([e for e in second if e.kind == "note"]) == 1


def test_cold_charge_protection_becomes_urgent_when_warm_for_10_min():
    eng = engine()
    warm = {"battery": bat(cell_temp_c=6.0, protections=("charge_low_temp",))}
    assert kinds(run(eng, [0, 599], **warm), "protection") == []
    events = run(eng, [600], **warm)
    raised = [e for e in events if e.key == "protection"]
    assert [e.kind for e in raised] == ["raised"]
    assert raised[0].tier is Tier.URGENT
    assert "charge_low_temp" in raised[0].message


def test_cold_charge_between_recover_and_5_c_is_not_protection():
    eng = engine()
    events = run(eng, [0, LONG], battery=bat(cell_temp_c=4.0, protections=("charge_low_temp",)))
    assert kinds(events, "protection") == []


def test_cold_charge_warm_timer_resets_when_it_cools():
    eng = engine()
    flag = ("charge_low_temp",)
    run(eng, [0, 500], battery=bat(cell_temp_c=6.0, protections=flag))
    run(eng, [550], battery=bat(cell_temp_c=4.0, protections=flag))
    assert kinds(run(eng, [600, 1100], battery=bat(cell_temp_c=6.0, protections=flag)),
                 "protection") == []


def test_unknown_temp_does_not_clear_escalated_cold_charge_protection():
    eng = engine()
    flag = ("charge_low_temp",)
    assert kinds(run(eng, [0, 600], battery=bat(cell_temp_c=6.0, protections=flag)),
                 "protection") == ["raised"]
    assert kinds(run(eng, [610], battery=bat(cell_temp_c=-273.0, protections=flag)),
                 "protection") == []
    assert kinds(run(eng, [620], battery=bat(cell_temp_c=None, protections=flag)),
                 "protection") == []
    assert kinds(run(eng, [630], battery=None), "protection") == []
    assert kinds(run(eng, [640], battery=bat(cell_temp_c=6.0, protections=flag)),
                 "protection") == []


def test_unknown_temp_holds_cold_charge_warm_timer():
    eng = engine()
    flag = ("charge_low_temp",)
    run(eng, [0, 300], battery=bat(cell_temp_c=6.0, protections=flag))
    run(eng, [400], battery=bat(cell_temp_c=-273.0, protections=flag))
    assert kinds(run(eng, [600], battery=bat(cell_temp_c=6.0, protections=flag)),
                 "protection") == ["raised"]


def test_over_voltage_at_full_is_info():
    for flag in ("cell_overcharge", "total_overcharge", "charge_voltage_high"):
        eng = engine()
        events = run(eng, [0, LONG], battery=bat(soc=99, protections=(flag,)))
        assert kinds(events, "protection") == []
        notes = [e for e in events if e.kind == "note"]
        assert len(notes) == 1 and notes[0].tier is Tier.INFO


def test_over_voltage_at_60_percent_is_urgent():
    eng = engine()
    events = run(eng, [0], battery=bat(soc=60, protections=("cell_overcharge",)))
    assert [(e.kind, e.tier) for e in events if e.key == "protection"] == \
        [("raised", Tier.URGENT)]


def test_faults_always_count_as_protection():
    eng = engine()
    events = run(eng, [0], battery=bat(soc=100, faults=("charge_mos",)))
    assert kinds(events, "protection") == ["raised"]


def test_other_flag_with_expected_flag_is_still_protection():
    eng = engine()
    flags = ("charge_low_temp", "discharge_overcurrent")
    events = run(eng, [0], battery=bat(cell_temp_c=1.0, protections=flags))
    assert kinds(events, "protection") == ["raised"]


def test_silent_warning_at_30_min_urgent_at_2_h():
    eng = engine()
    early = run(eng, [0], battery=None, battery_age_s=1799.0)
    assert kinds(early, "battery_silent") == [] and kinds(early, "battery_silent_urgent") == []
    mid = run(eng, [1], battery=None, battery_age_s=1800.0)
    assert kinds(mid, "battery_silent") == ["raised"]
    assert kinds(mid, "battery_silent_urgent") == []
    late = run(eng, [2], battery=None, battery_age_s=7200.0)
    assert kinds(late, "battery_silent_urgent") == ["raised"]
    assert [e.tier for e in late if e.key == "battery_silent_urgent"] == [Tier.URGENT]


def test_silence_survives_a_restart_until_a_real_reading():
    # after a restart the age counts from the start, so a low age is no evidence
    # that the device came back (bench, 2026-12-23: false "Cleared: Charger silent")
    away = {"battery": None, "charger": None}
    keys = ("battery_silent", "battery_silent_urgent", "charger_silent")
    old = engine()
    run(old, [0], battery_age_s=7200.0, charger_age_s=7200.0, **away)
    eng = engine(saved=old.snapshot())
    events = run(eng, [0, 60], battery_age_s=60.0, charger_age_s=60.0, **away)
    assert [e for e in events if e.key in keys and e.kind != "repeat"] == []
    back = run(eng, [120])
    assert [kinds(back, k) for k in keys] == [["cleared"]] * 3


def test_charger_silent_clears_when_charger_is_disabled():
    old = engine()
    run(old, [0], charger=None, charger_age_s=1800.0)
    events = run(engine(saved=old.snapshot()), [0], charger=None, charger_enabled=False)
    assert kinds(events, "charger_silent") == ["cleared"]


def test_silence_none_age_counts_as_zero():
    assert run(engine(), [0, LONG], battery=None, battery_age_s=None,
               charger=None, charger_age_s=None) == []


def test_charger_silent_only_when_enabled():
    events = run(engine(), [0, LONG], charger=None, charger_age_s=5000.0, charger_enabled=False)
    assert kinds(events, "charger_silent") == []


def test_no_charge_current_is_info_without_shore_power():
    eng = engine()
    events = run(eng, [0, 600], mode=S, battery=bat(current=0.1), shore_power_in_storage=False)
    assert [(e.kind, e.tier) for e in events if e.key == "no_charge_current"] == \
        [("raised", Tier.INFO)]


def test_no_charge_current_waits_600_s():
    eng = engine()
    assert kinds(run(eng, [0, 599], mode=S, battery=bat(current=0.1)), "no_charge_current") == []
    assert kinds(run(eng, [600], mode=S, battery=bat(current=0.1)),
                 "no_charge_current") == ["raised"]


def test_no_charge_current_not_in_travel_mode():
    events = run(engine(), [0, LONG], mode=T, battery=bat(current=0.0))
    assert kinds(events, "no_charge_current") == []


def test_no_charge_current_clears_when_not_wanted():
    eng = engine()
    run(eng, [0, 600], mode=S, battery=bat(current=0.1))
    events = run(eng, [601], mode=S, battery=bat(current=0.1), decision=dec(wanted_on=False))
    assert kinds(events, "no_charge_current") == ["cleared"]


def test_loads_above_the_band_show_the_present_state_of_charge():
    eng = engine()

    def shown():
        return [a["message"] for a in eng.active() if a["key"] == "guard_above_band"]

    above = {"mode": S, "decision": dec(guard_above_soc=60)}
    assert kinds(run(eng, [0], battery=None, **above), "guard_above_band") == []
    [ev] = [e for e in run(eng, [60], battery=bat(soc=64), **above)
            if e.key == "guard_above_band"]
    text = ("Loads have been overriding the storage band. If they go on, a charger can charge "
            "the battery up to full, until some hours after they stop. State of charge now {}% "
            "(the band ends at 60%)")
    assert ev.kind == "raised" and ev.message == text.format(64)
    assert kinds(run(eng, [120], battery=bat(soc=71), **above), "guard_above_band") == []
    assert shown() == [text.format(71)]
    run(eng, [180], battery=None, **above)
    assert shown() == [text.format(71)]
    # at night the battery is back below the band, and the loads go on
    assert kinds(run(eng, [240], battery=bat(soc=48), **above), "guard_above_band") == []
    assert shown() == [text.format(48)]
    assert kinds(run(eng, [300], mode=S, battery=bat(soc=71)), "guard_above_band") == ["cleared"]


def test_the_discharge_guard_is_one_alert_while_it_goes_off_and_on():
    eng = engine()
    chain = [dec(guard_active=active, guard_chain=True) for active in (True, False, True, False)]
    events = [e for i, d in enumerate(chain) for e in run(eng, [60 * i], decision=d)]
    assert kinds(events, "discharge_guard") == ["raised"]
    assert kinds(run(eng, [300]), "discharge_guard") == ["cleared"]


def test_no_charge_current_waits_for_the_end_of_the_discharge_guard():
    eng = engine()
    no_current = {"mode": S, "battery": bat(current=-6.0)}
    guard = dec(guard_active=True)
    # the guard starts with Charge MOS off
    run(eng, [0], mode=S, battery=bat(current=-6.0, charge_mos_on=False),
        decision=dec(wanted_on=False))
    events = run(eng, [60, 660, 20_000], decision=guard, **no_current)
    assert kinds(events, "no_charge_current") == []
    # judged afresh: the time under the guard does not count
    assert kinds(run(eng, [20_060, 20_659], **no_current), "no_charge_current") == []
    assert kinds(run(eng, [20_660], **no_current), "no_charge_current") == ["raised"]


def test_the_discharge_guard_does_not_clear_no_charge_current():
    eng = engine()
    run(eng, [0, 600], mode=S, battery=bat(current=0.1))
    events = run(eng, [660], mode=S, battery=bat(current=2.0), decision=dec(guard_active=True))
    assert kinds(events, "no_charge_current") == []
    [alert] = [a for a in eng.active() if a["key"] == "no_charge_current"]
    assert "0.1 A" in alert["message"]
    events = run(eng, [720], mode=S, battery=bat(current=2.0))
    assert kinds(events, "no_charge_current") == ["cleared"]


def test_no_alerts_when_cold_blocked_short():
    eng = engine()
    blocked = {"mode": S, "battery": bat(soc=48, charge_mos_on=False, cell_temp_c=-5.0),
                   "decision": dec(cold_blocked=True)}
    events = run(eng, range(0, 3601, 60), **blocked)
    assert [e for e in events if e.tier is not Tier.INFO] == []


def test_cold_blocked_long_after_a_day():
    eng = engine()
    blocked = {"mode": S, "battery": bat(soc=48, charge_mos_on=False, cell_temp_c=-5.0),
                   "decision": dec(cold_blocked=True)}
    assert kinds(run(eng, [0, 86399], **blocked), "cold_blocked_long") == []
    assert kinds(run(eng, [86400], **blocked), "cold_blocked_long") == ["raised"]


def test_low_charge_while_cold_blocked_is_its_own_alert():
    eng = engine()

    def blocked(soc):
        return {"battery": bat(soc=soc, charge_mos_on=False, cell_temp_c=-5.0),
                "decision": dec(cold_blocked=True)}
    events = run(eng, [0, 86400], **blocked(60))
    assert kinds(events, "cold_blocked_long") == ["raised"]
    assert kinds(events, "cold_blocked_low") == []
    [ev] = run(eng, [86460], **blocked(39))
    assert (ev.key, ev.kind, ev.tier) == ("cold_blocked_low", "raised", Tier.WARNING)
    assert "39%" in ev.message
    assert run(eng, [86520], **blocked(38)) == []
    # both end when the cold no longer blocks, whatever the charge
    events = run(eng, [86580], battery=bat(soc=38, charge_mos_on=False))
    assert [(e.key, e.kind) for e in events] == [
        ("cold_blocked_long", "cleared"), ("cold_blocked_low", "cleared")]


def test_low_charge_while_cold_blocked_does_not_raise_the_day_long_alert():
    events = run(engine(), [0, 86399], decision=dec(cold_blocked=True),
                 battery=bat(soc=39, charge_mos_on=False, cell_temp_c=-5.0))
    assert kinds(events, "cold_blocked_low") == ["raised"]
    assert kinds(events, "cold_blocked_long") == []


def test_wall_clock_jump_does_not_fire_holds_or_repeats():
    eng = engine(repeat=1800)
    low = {"battery": bat(soc=14)}
    # the wall clock jumps by years between polls; monotonic time moves 10 s
    events = eng.evaluate(ctx(mono=0, wall=0.0, **low))
    events += eng.evaluate(ctx(mono=10, wall=WALL + 10 * 365 * 86400, **low))
    assert kinds(events, "soc_urgent") == []
    events = eng.evaluate(ctx(mono=60, wall=WALL, **low))
    assert kinds(events, "soc_urgent") == ["raised"]
    assert events[0].wall == WALL
    events = eng.evaluate(ctx(mono=70, wall=WALL + 100 * 365 * 86400, **low))
    assert kinds(events, "soc_urgent") == []  # no repeat from the wall jump


def test_threshold_override_from_config():
    eng = engine(soc_urgent=20.0, soc_urgent_clear=22.0, soc_urgent_hold_s=0)
    assert kinds(run(eng, [0], battery=bat(soc=19)), "soc_urgent") == ["raised"]
    assert kinds(run(eng, [1], battery=bat(soc=21)), "soc_urgent") == []
    assert kinds(run(eng, [2], battery=bat(soc=22)), "soc_urgent") == ["cleared"]


def test_unknown_threshold_key_rejected():
    with pytest.raises(ValueError, match="soc_urgnet"):
        engine(soc_urgnet=10.0)


def test_snapshot_restore_keeps_active_alerts_without_reraising():
    eng = engine()
    low = {"battery": bat(soc=14, cell_temp_c=1.0, protections=("charge_low_temp",))}
    run(eng, [0, 60], **low)
    snap = eng.snapshot()
    assert json.loads(json.dumps(snap)) == snap

    restored = engine(saved=snap)
    # fresh monotonic clock after a restart
    assert kinds(run(restored, [5], **low), "soc_urgent") == []
    assert [e for e in run(restored, [6], **low) if e.kind == "note"] == []
    # repeat timer restarts from the first evaluate after restore
    assert kinds(run(restored, [1804], **low), "soc_urgent") == []
    assert kinds(run(restored, [1805], **low), "soc_urgent") == ["repeat"]
    cleared = [e for e in run(restored, [1806], battery=bat(soc=18)) if e.key == "soc_urgent"]
    assert [(e.kind, e.tier) for e in cleared] == [("cleared", Tier.URGENT)]


def test_snapshot_has_no_monotonic_times():
    eng = engine()
    run(eng, [12345, 12345 + 60], battery=bat(soc=14))
    assert "12345" not in json.dumps(eng.snapshot())


def test_restore_ignores_unknown_keys():
    eng = engine(saved={"active": {"gone": "urgent", "soc_low": "bogus"}, "notes": ["x"]})
    assert run(eng, [0]) == []


def test_missing_data_holds_state():
    eng = engine()
    run(eng, [0, 60], battery=bat(soc=14))
    # no battery data: soc_urgent neither clears nor re-raises
    assert kinds(run(eng, [61, 100], battery=None), "soc_urgent") == []
    assert kinds(run(eng, [101], battery=bat(soc=18)), "soc_urgent") == ["cleared"]


def test_missing_data_pauses_pending_hold():
    eng = engine()
    run(eng, [0, 50], battery=bat(soc=14))
    run(eng, [55], battery=None)
    # 5 s without data do not count: 60 s of evidence is reached at t=65
    assert kinds(run(eng, [60, 64], battery=bat(soc=14)), "soc_urgent") == []
    assert kinds(run(eng, [65], battery=bat(soc=14)), "soc_urgent") == ["raised"]


def test_missing_optional_inputs_hold():
    events = run(engine(), [0, LONG], soc_24h_ago=None, cell_temp_rise_per_min=None,
                 max_full_ah=None, charger=None)
    for key in ("soc_falling", "temp_rising", "capacity_drop", "charger_fault",
                "charger_hot", "voltage_mismatch"):
        assert kinds(events, key) == []


# With Charge MOS off the terminals sit about 0.5 V below the cells (the current
# passes the MOS body diode), so the charger reads low with nothing wrong. Values
# from the bench, 2026-12-23.
FULL_CUTOFF = {"battery": bat(soc=100, voltage=13.96, charge_mos_on=False),
               "charger": chg(battery_voltage=13.4)}


def test_no_voltage_mismatch_while_charge_mos_is_off():
    assert kinds(run(engine(), [0, LONG], **FULL_CUTOFF), "voltage_mismatch") == []


def test_time_with_charge_mos_off_does_not_count_towards_a_voltage_mismatch():
    eng = engine()
    run(eng, [0, 5000], **FULL_CUTOFF)
    gap = {"charger": chg(battery_voltage=12.7)}
    assert kinds(run(eng, [5060, 5659], **gap), "voltage_mismatch") == []
    assert kinds(run(eng, [5660], **gap), "voltage_mismatch") == ["raised"]


def test_active_voltage_mismatch_waits_for_charge_mos_on_to_clear():
    eng = engine()
    run(eng, [0, 600], charger=chg(battery_voltage=12.7))
    agree = chg(battery_voltage=13.2)
    off = run(eng, [660], battery=bat(charge_mos_on=False), charger=agree)
    assert kinds(off, "voltage_mismatch") == []
    assert kinds(run(eng, [720], charger=agree), "voltage_mismatch") == ["cleared"]


def test_decision_events_become_info_notes():
    eng = engine()
    events = eng.evaluate(ctx(decision=dec(events=("charge_off_sent", "mode_changed"))))
    assert [(e.key, e.kind, e.tier) for e in events] == [
        ("charge_off_sent", "note", Tier.INFO), ("mode_changed", "note", Tier.INFO)]
    # every evaluate in which they appear
    events = eng.evaluate(ctx(mono=1, decision=dec(events=("charge_off_sent",))))
    assert [e.key for e in events] == ["charge_off_sent"]


def test_every_controller_event_has_a_sentence():
    source = inspect.getsource(controller)
    names = {name for call in re.findall(r"events\.append\((.+)\)", source)
             for name in re.findall(r'"(\w+)"', call)}
    assert {"charge_on_sent", "charge_off_sent", "write_failed", "guard_on"} <= names
    for name in names | {"would_charge_on", "would_charge_off"}:
        [event] = engine().evaluate(ctx(decision=dec(events=(name,))))
        assert event.kind == "note" and event.message != name.replace("_", " ")
    [event] = engine().evaluate(ctx(decision=dec(events=("some_new_one",))))
    assert event.message == "some new one"


def test_calibration_timeout_event_is_a_warning_note():
    eng = engine()
    events = eng.evaluate(ctx(decision=dec(events=("calibration_timeout",))))
    assert len(events) == 1
    e = events[0]
    assert e.key == "calibration_timeout" and e.tier is Tier.WARNING and e.kind == "note"
    assert e.message == (
        "Calibration charge stopped: battery did not reach full in the time allowed. It is tried "
        "again in 3 days, or in calibration_days if that is less")


def test_message_includes_value():
    events = run(engine(), [0, 60], battery=bat(soc=14))
    msg = next(e.message for e in events if e.key == "soc_urgent")
    assert "14" in msg and "15" in msg


def test_above_band_and_soc_falling_clear_on_leaving_storage():
    storage = {"mode": S, "battery": bat(soc=70, charge_mos_on=False),
               "decision": dec(wanted_on=False), "soc_24h_ago": 75}
    eng = engine()
    events = run(eng, [0, LONG], **storage)
    assert kinds(events, "above_band") == ["raised"]
    assert kinds(events, "soc_falling") == ["raised"]
    events = run(eng, [LONG + 1], **{**storage, "mode": T})
    assert kinds(events, "above_band") == ["cleared"]
    assert kinds(events, "soc_falling") == ["cleared"]


def test_cold_blocked_long_message_without_soc():
    eng = engine()
    blocked = {"battery": None, "decision": dec(cold_blocked=True)}
    # no battery reading: the alert for a low charge waits, this one still raises
    [ev] = [e for e in run(eng, [0, 86400], **blocked) if e.key == "cold_blocked_long"]
    assert ev.message == "Charging blocked by cold"
    assert "None" not in ev.message


def test_charger_hot_with_unknown_temperature_neither_raises_nor_crashes():
    eng = engine()
    unknown = {"charger": chg(controller_temp_c=None, battery_temp_c=None)}
    assert kinds(run(eng, [0, LONG], **unknown), "charger_hot") == []
    # an active alert holds while the temperature is unknown
    assert kinds(run(eng, [LONG + 1, 2 * LONG], charger=chg(controller_temp_c=61)),
                 "charger_hot") == ["raised"]
    assert kinds(run(eng, [3 * LONG], **unknown), "charger_hot") == []
    assert "charger_hot" in eng.snapshot()["active"]


def test_over_voltage_warning_at_full_raises_nothing():
    # bench 2026-12-21: the highest cell passed 3.60 V at 99% and the battery
    # set the cell_overcharge warning for 7 minutes before cutting charge at full
    for flag in ("cell_overcharge", "total_overcharge", "charge_voltage_high"):
        eng = engine()
        events = run(eng, [0, LONG], battery=bat(soc=99, warnings=(flag,)))
        assert kinds(events, "battery_warning_flag") == []


def test_over_voltage_warning_below_full_still_warns():
    eng = engine()
    events = run(eng, [0, LONG], battery=bat(soc=80, warnings=("cell_overcharge",)))
    assert kinds(events, "battery_warning_flag") == ["raised"]


def test_other_warning_at_full_still_warns_and_names_only_it():
    eng = engine()
    flags = ("cell_overcharge", "cell_overdischarge")
    events = run(eng, [0, LONG], battery=bat(soc=100, warnings=flags))
    raised = [e for e in events if e.key == "battery_warning_flag"]
    assert [e.kind for e in raised] == ["raised"]
    assert "cell_overdischarge" in raised[0].message
    assert "cell_overcharge" not in raised[0].message


def test_warning_clears_when_only_the_expected_one_remains():
    eng = engine()
    run(eng, [0, LONG], battery=bat(soc=97, warnings=("cell_overcharge",)))
    events = run(eng, [LONG + 60], battery=bat(soc=99, warnings=("cell_overcharge",)))
    assert kinds(events, "battery_warning_flag") == ["cleared"]


# --- balancing indicator (bench, 2026-12-21) -----------------------------------
# The battery reports no balancing; its circuit board warming against the MOS
# sensor, with a cell above 3.40 V and 30 mV of spread, is the only sign.

AT_TOP = (3.46, 3.38, 3.54, 3.50)


def balancing_events(monos, **battery):
    return [e for e in run(engine(), monos, battery=bat(**battery)) if e.key == "balancing"]


def test_balancing_raises_info_after_two_minutes_and_says_why():
    warm = {"cell_voltages": AT_TOP, "pcb_temp_c": 32.1, "mos_temp_c": 25.5}
    assert balancing_events([0, 119], **warm) == []
    events = balancing_events([0, 120], **warm)
    assert [(e.kind, e.tier) for e in events] == [("raised", Tier.INFO)]
    assert "6.6 C" in events[0].message and "160 mV" in events[0].message


def test_balancing_not_raised_when_board_warm_but_cells_below_balance_voltage():
    assert balancing_events([0, LONG], cell_voltages=(3.36, 3.30, 3.39, 3.35),
                            pcb_temp_c=32.0, mos_temp_c=25.0) == []


def test_balancing_not_raised_when_cells_close():
    assert balancing_events([0, LONG], cell_voltages=(3.45, 3.43, 3.45, 3.44),
                            pcb_temp_c=32.0, mos_temp_c=25.0) == []


def test_balancing_not_raised_with_the_normal_charging_temperature_gap():
    assert balancing_events([0, LONG], cell_voltages=AT_TOP,
                            pcb_temp_c=28.7, mos_temp_c=25.9) == []


def test_balancing_clears_when_top_cell_falls_below_balance_voltage_even_if_board_warm():
    eng = engine()
    run(eng, [0, 120], battery=bat(cell_voltages=AT_TOP, pcb_temp_c=32.0, mos_temp_c=25.0))
    events = run(eng, [121], battery=bat(cell_voltages=(3.36, 3.30, 3.39, 3.35),
                                         pcb_temp_c=32.0, mos_temp_c=25.0))
    assert kinds(events, "balancing") == ["cleared"]


def test_balancing_holds_without_a_board_temperature():
    eng = engine()
    run(eng, [0, 120], battery=bat(cell_voltages=AT_TOP, pcb_temp_c=32.0, mos_temp_c=25.0))
    events = run(eng, [121, LONG], battery=bat(cell_voltages=AT_TOP, pcb_temp_c=None,
                                               mos_temp_c=25.0))
    assert kinds(events, "balancing") == []


# --- reconfigure and active alerts -------------------------------------------

def test_new_threshold_applies_at_the_next_evaluate_and_keeps_active_alerts():
    eng = engine(soc_low_hold_s=0, soc_low_clear=28)
    low = {"battery": bat(soc=24)}
    assert kinds(run(eng, [0], **low), "soc_low") == ["raised"]
    eng.reconfigure({"soc_low": 20, "soc_low_clear": 26, "temp_high": 15,
                     "temp_high_hold_s": 0}, 1800)
    events = run(eng, [60], **low)
    assert kinds(events, "soc_low") == []  # still active, not raised again
    assert kinds(events, "temp_high") == ["raised"]
    assert kinds(run(eng, [120], battery=bat(soc=26)), "soc_low") == ["cleared"]


def test_reconfigure_goes_back_to_the_defaults_it_is_not_given():
    eng = engine(soc_low=60, soc_low_hold_s=0)
    eng.reconfigure({}, 1800)
    assert run(eng, [0, LONG]) == []


def test_reconfigure_keeps_the_hold_and_repeat_timers():
    eng = engine(soc_urgent_hold_s=60)
    very_low = {"battery": bat(soc=10)}
    run(eng, [0], **very_low)
    eng.reconfigure({"soc_urgent_hold_s": 90}, 1800)
    assert kinds(run(eng, [89], **very_low), "soc_urgent") == []
    assert kinds(run(eng, [90], **very_low), "soc_urgent") == ["raised"]
    eng.reconfigure({}, 300)
    assert kinds(run(eng, [389, 390], **very_low), "soc_urgent") == ["repeat"]


def test_reconfigure_with_an_unknown_name_changes_nothing():
    eng = engine(soc_low=60, soc_low_hold_s=0)
    with pytest.raises(ValueError, match="bogus"):
        eng.reconfigure({"bogus": 1}, 60)
    assert kinds(run(eng, [0]), "soc_low") == ["raised"]


def test_active_lists_the_alerts():
    eng = engine(soc_low_hold_s=0)
    assert eng.active() == []
    run(eng, [0], battery=bat(soc=24))
    assert eng.active() == [{
        "key": "soc_low", "tier": "warning", "title": "Low state of charge",
        "message": "State of charge 24% (limit 25%)"}]
    # after a restart the title stands in until there is a reading
    restored = engine(saved=eng.snapshot())
    assert restored.active()[0]["message"] == "Low state of charge"
    run(restored, [0], battery=None)
    assert restored.active()[0]["message"] == "Low state of charge"
    run(restored, [60], battery=bat(soc=23))
    assert restored.active()[0]["message"] == "State of charge 23% (limit 25%)"
    run(eng, [60], battery=bat(soc=55))
    assert eng.active() == []


def test_requested_discharge_off_is_not_an_unrequested_one():
    off = {"battery": bat(discharge_mos_on=False)}
    key = "unrequested_mos_off"
    assert kinds(run(engine(), [0, 200], **off), key) == ["raised"]
    eng = engine()
    assert kinds(run(eng, [0, 200], **off, discharge_off_requested=True), key) == []
    both = {"battery": bat(discharge_mos_on=False, charge_mos_on=False)}
    events = [e for e in run(eng, [300, 500], **both, discharge_off_requested=True)
              if e.key == key]
    assert [e.kind for e in events] == ["raised"]
    assert "its charge path" in events[0].message


def test_text_of_a_mos_switched_off_stays_while_there_is_no_decision():
    """Charge MOS is off too, but without a decision nobody knows if that was asked for."""
    eng = engine()
    key = "unrequested_mos_off"
    run(eng, [0, 200], battery=bat(discharge_mos_on=False))
    [before] = [a["message"] for a in eng.active() if a["key"] == key]
    assert "its discharge path" in before
    undecided = {"battery": bat(charge_mos_on=False), "decision": dec(wanted_on=None)}
    assert kinds(run(eng, [260], **undecided), key) == []
    assert [a["message"] for a in eng.active() if a["key"] == key] == [before]
    # with a decision the text follows again
    run(eng, [320], battery=bat(charge_mos_on=False))
    [after] = [a["message"] for a in eng.active() if a["key"] == key]
    assert "its charge path" in after


@pytest.mark.parametrize("name,tier,text", [
    ("low_cell_on", Tier.WARNING,
     "A cell is low, so the battery is to be charged until it is full, whatever the state of "
     "charge or the option charging says. If the state of charge shown is not low, it is "
     "probably wrong; a full charge corrects it. Nothing is sent while the cells are too cold "
     "or allow_writes is false"),
    ("low_cell_stays", Tier.WARNING,
     "Charging for a low cell ended because the battery is full, but the cell is still low or "
     "was low again soon after the last full charge. The battery probably has a bad or badly "
     "unbalanced cell. If it stays low, the next such charge is in a day"),
    ("low_cell_off", Tier.INFO,
     "Charging for a low cell ended: the battery is full or the mode was changed"),
])
def test_low_cell_events_are_notes(name, tier, text):
    [e] = engine().evaluate(ctx(decision=dec(events=(name,))))
    assert (e.key, e.kind, e.tier, e.message) == (name, "note", tier, text)


def test_requested_discharge_off_clears_the_alert_already_raised():
    eng = engine()
    off = {"battery": bat(discharge_mos_on=False)}
    run(eng, [0, 200], **off)
    events = run(eng, [260], **off, discharge_off_requested=True)
    assert kinds(events, "unrequested_mos_off") == ["cleared"]


# --- the present value, and flags that join an active alert --------------------

def test_a_repeat_has_the_present_value():
    eng = engine(repeat=1800, soc_urgent_hold_s=0)
    run(eng, [0], battery=bat(soc=14))
    [ev] = [e for e in run(eng, [1800], battery=bat(soc=9)) if e.key == "soc_urgent"]
    assert (ev.kind, ev.message) == ("repeat", "Still active: State of charge 9% (limit 15%)")


def test_active_shows_the_present_value():
    eng = engine(soc_low_hold_s=0)
    run(eng, [0], battery=bat(soc=24))
    run(eng, [60], battery=bat(soc=20))
    assert [a["message"] for a in eng.active()] == ["State of charge 20% (limit 25%)"]


def test_active_shows_the_present_value_of_a_charger():
    eng = engine(charger_hot_hold_s=0)
    run(eng, [0], charger=chg(controller_temp_c=61), battery=None)
    run(eng, [60], charger=chg(controller_temp_c=70), battery=None)
    assert [a["message"] for a in eng.active()] == ["Charger temperature 70 C (limit 60 C)"]


def test_a_repeat_without_data_keeps_the_last_text():
    eng = engine(repeat=1800, soc_urgent_hold_s=0)
    run(eng, [0], battery=bat(soc=14))
    run(eng, [60], battery=bat(soc=12))
    [ev] = [e for e in run(eng, [1800], battery=None) if e.key == "soc_urgent"]
    assert (ev.kind, ev.message) == ("repeat", "Still active: State of charge 12% (limit 15%)")


@pytest.mark.parametrize("key,raising,missing", [
    ("cell_low", {"battery": cells(2.9, 3.3, 3.3, 3.3)}, {"battery": cells()}),
    ("cell_temp_high", {"battery": bat(cell_temp_c=51.0)}, {"battery": bat(cell_temp_c=None)}),
    ("temp_rising", {"cell_temp_rise_per_min": 1.5}, {}),
    ("capacity_drop", {"max_full_ah": 120.0}, {}),
    ("charger_hot", {"charger": chg(controller_temp_c=61)},
     {"charger": chg(controller_temp_c=None)}),
    ("voltage_mismatch", {"charger": chg(battery_voltage=13.6)}, {"battery": None}),
])
def test_a_missing_value_keeps_the_last_text(key, raising, missing):
    eng = engine()

    def message():
        return {a["key"]: a["message"] for a in eng.active()}[key]
    run(eng, [0, LONG], **raising)
    before = message()
    assert kinds(run(eng, [LONG + 60], **missing), key) == []
    assert message() == before


ONE = {"battery": bat(protections=("discharge_overcurrent",))}
TWO = {"battery": bat(protections=("discharge_overcurrent", "short_circuit"))}
ONE_TEXT = "Battery protection or fault: discharge_overcurrent"
TWO_TEXT = "Battery protection or fault: discharge_overcurrent, short_circuit"


def test_a_second_protection_flag_raises_again_once():
    eng = engine(repeat=1800)
    assert kinds(run(eng, [0], **ONE), "protection") == ["raised"]
    [ev] = run(eng, [1000], **TWO)
    assert (ev.key, ev.kind, ev.tier, ev.message) == (
        "protection", "raised", Tier.URGENT, TWO_TEXT)
    # the repeat timer starts again, and a flag that goes and comes back is known
    assert run(eng, [1800], **TWO) == []
    assert run(eng, [1860], **ONE) == []
    assert eng.active()[0]["message"] == ONE_TEXT
    assert run(eng, [1920], battery=None) == []
    assert run(eng, [1980, 2799], **TWO) == []
    assert kinds(run(eng, [2800], **TWO), "protection") == ["repeat"]
    # once cleared, nothing is known any more
    assert kinds(run(eng, [2860]), "protection") == ["cleared"]
    assert kinds(run(eng, [2920], **ONE), "protection") == ["raised"]
    assert kinds(run(eng, [2980], **TWO), "protection") == ["raised"]


def test_a_second_warning_flag_raises_again_once():
    eng = engine()
    first = {"battery": bat(warnings=("cell_overdischarge",))}
    both = {"battery": bat(warnings=("cell_overdischarge", "discharge_overcurrent"))}
    assert kinds(run(eng, [0, 60], **first), "battery_warning_flag") == ["raised"]
    [ev] = run(eng, [120, 180, 240], **both)
    assert (ev.key, ev.kind, ev.tier) == ("battery_warning_flag", "raised", Tier.WARNING)
    assert ev.message == "Battery warning: cell_overdischarge, discharge_overcurrent"


def test_known_flags_survive_a_restart():
    old = engine()
    run(old, [0], **TWO)
    run(old, [60], **ONE)
    snap = json.loads(json.dumps(old.snapshot()))
    assert snap["members"] == {"protection": ["discharge_overcurrent", "short_circuit"]}
    eng = engine(saved=snap)
    assert run(eng, [0], battery=None) == []
    assert run(eng, [60], **ONE) == []
    assert run(eng, [120], **TWO) == []
    third = {"battery": bat(protections=("discharge_overcurrent",), faults=("charge_mos",))}
    assert kinds(run(eng, [180], **third), "protection") == ["raised"]
    run(eng, [240])
    assert eng.snapshot()["members"] == {}


@pytest.mark.parametrize("members", [
    {}, {"members": None}, {"members": {"protection": "x"}}, {"members": {"protection": [1]}}])
def test_a_state_saved_by_the_version_before_does_not_raise_again(members):
    eng = engine(saved={"active": {"protection": "urgent"}, "notes": [], **members})
    assert run(eng, [0], battery=None) == []
    assert run(eng, [60], **ONE) == []
    assert eng.active()[0]["message"] == ONE_TEXT
    assert kinds(run(eng, [120], **TWO), "protection") == ["raised"]


# --- texts that stay true while the alert is active ----------------------------

@pytest.mark.parametrize("key,raising,between,text", [
    ("soc_urgent", {"battery": bat(soc=14)}, {"battery": bat(soc=16)},
     "State of charge 16% (limit 15%)"),
    ("soc_low", {"battery": bat(soc=24)}, {"battery": bat(soc=27)},
     "State of charge 27% (limit 25%)"),
    ("cell_low", {"battery": cells(2.99, 3.3, 3.3, 3.3)},
     {"battery": cells(3.02, 3.3, 3.3, 3.3)}, "Lowest cell 3.020 V (limit 3 V)"),
    ("cell_temp_high", {"battery": bat(cell_temp_c=51.0)}, {"battery": bat(cell_temp_c=48.0)},
     "Cell temperature 48.0 C (limit 50 C)"),
    ("mos_temp_high", {"battery": bat(mos_temp_c=81.0)}, {"battery": bat(mos_temp_c=77.0)},
     "MOS temperature 77.0 C (limit 80 C)"),
    ("cell_temp_low", {"battery": bat(cell_temp_c=-16.0)},
     {"battery": bat(cell_temp_c=-14.0)}, "Cell temperature -14.0 C (limit -15 C)"),
    ("temp_high", {"battery": bat(cell_temp_c=46.0)}, {"battery": bat(cell_temp_c=44.0)},
     "Cell temperature 44.0 C (limit 45 C)"),
    # under load, and closer together than the limit
    ("cell_spread", {"battery": cells(3.30, 3.36, 3.3, 3.3)},
     {"battery": bat(cell_voltages=(3.30, 3.345, 3.3, 3.3), current=-20.0)},
     "Cells 45 mV apart (limit 50 mV at rest)"),
    # Charge MOS is on again
    ("mos_warm_charge_off",
     {"battery": bat(charge_mos_on=False, mos_temp_c=61.0), "decision": dec(wanted_on=False)},
     {"battery": bat(mos_temp_c=58.0)},
     "MOS temperature 58.0 C (limit 60 C with Charge MOS off)"),
    ("cold_blocked_low",
     {"battery": bat(soc=39, charge_mos_on=False), "decision": dec(cold_blocked=True)},
     {"battery": bat(soc=42, charge_mos_on=False), "decision": dec(cold_blocked=True)},
     "Charging blocked by cold, state of charge 42% (limit 40%)"),
    ("charger_hot", {"charger": chg(controller_temp_c=61)},
     {"charger": chg(controller_temp_c=57)}, "Charger temperature 57 C (limit 60 C)"),
    ("voltage_mismatch", {"charger": chg(battery_voltage=13.6)},
     {"charger": chg(battery_voltage=13.45)},
     "Battery and charger disagree by 0.25 V (limit 0.3 V)"),
])
def test_text_between_the_raise_and_the_clear_value_is_true(key, raising, between, text):
    eng = engine()
    run(eng, [0, LONG], **raising)
    assert kinds(run(eng, [LONG + 60], **between), key) == []
    assert {a["key"]: a["message"] for a in eng.active()}[key] == text


def test_a_repeat_of_a_silence_has_its_present_length():
    eng = engine(repeat=1800)
    [ev] = [e for e in run(eng, [7200], battery=None, battery_age_s=7200.0)
            if e.key == "battery_silent_urgent"]
    assert ev.message == "No battery data for 2 hours"
    [ev] = run(eng, [36000], battery=None, battery_age_s=36000.0)
    assert (ev.kind, ev.message) == ("repeat", "Still active: No battery data for 10 hours")
    assert {a["message"] for a in eng.active()} == {"No battery data for 10 hours"}


def test_active_shows_the_present_length_of_a_charger_silence():
    eng = engine()
    for age in (1800.0, 5400.0):
        run(eng, [age], charger=None, charger_age_s=age)
    assert [a["message"] for a in eng.active()] == ["No charger data for 90 min"]


# --- an alert that keeps coming back -------------------------------------------

HOUR = 3600
AGAIN = (". This keeps coming back, so it is reported as one alert until it has stayed away "
         "for 6 hours")
LOW, OK = {"battery": bat(soc=24)}, {"battery": bat(soc=55)}
URGENT_LOW = {"battery": bat(soc=14)}
BACK = "Back again: State of charge 14% (limit 15%)" + AGAIN


def shown(eng, key):
    return {a["key"]: a["message"] for a in eng.active()}.get(key)


def recurring(raising=LOW, clearing=OK, start=0, **thresholds):
    """An engine whose alert was raised for the third time at start + 2400."""
    eng = engine(soc_low_hold_s=0, soc_urgent_hold_s=0, **thresholds)
    for t in (start, start + 1200):
        run(eng, [t], **raising)
        run(eng, [t + 600], **clearing)
    run(eng, [start + 2400], **raising)
    return eng


def test_the_third_raise_in_6_hours_is_the_last_one_sent():
    eng = engine(soc_low_hold_s=0)
    sent = []
    for n in range(20):
        sent += run(eng, [n * 1200], **LOW) + run(eng, [n * 1200 + 600], **OK)
    text = "State of charge 24% (limit 25%)"
    assert [(e.kind, e.message) for e in sent] == [
        ("raised", text), ("cleared", "Cleared: Low state of charge"),
        ("raised", text), ("cleared", "Cleared: Low state of charge"),
        ("raised", text + AGAIN)]


def test_a_recurring_alert_stays_active_with_a_true_text():
    eng = recurring()
    assert shown(eng, "soc_low") == "State of charge 24% (limit 25%)" + AGAIN
    run(eng, [2460], battery=bat(soc=20))
    assert shown(eng, "soc_low") == "State of charge 20% (limit 25%)" + AGAIN
    away = "Low state of charge: cleared for now" + AGAIN
    for m, battery in [(3000, bat(soc=55)), (3060, None), (3120, bat(soc=26))]:
        assert run(eng, [m], battery=battery) == []
        assert shown(eng, "soc_low") == away
    assert run(eng, [3180], battery=bat(soc=22)) == []
    assert shown(eng, "soc_low") == "State of charge 22% (limit 25%)" + AGAIN


@pytest.mark.parametrize("key,tier,raising,clearing", ROWS, ids=[r[0] for r in ROWS])
def test_every_alert_is_damped(key, tier, raising, clearing):
    eng = engine(repeat=LONG, cold_blocked_long_s=0,
                 **{name: 0 for name in DEFAULT_THRESHOLDS if name.endswith("_hold_s")})
    sent = []
    for n in range(6):
        sent += run(eng, [n * 1200], **raising) + run(eng, [n * 1200 + 600], **clearing)
    assert kinds(sent, key) == ["raised", "cleared", "raised", "cleared", "raised"]
    assert ": cleared for now" + AGAIN in shown(eng, key)


def test_a_recurring_alert_clears_once_after_6_hours_away():
    eng = recurring()
    assert run(eng, [3000, 3000 + 5 * HOUR], **OK) == []
    assert run(eng, [3060 + 5 * HOUR], **LOW) == []  # back: the 6 hours start again
    away = 3120 + 5 * HOUR
    assert run(eng, [away, away + 6 * HOUR - 1], **OK) == []
    [ev] = run(eng, [away + 6 * HOUR, away + 6 * HOUR + 60], **OK)
    assert (ev.key, ev.kind, ev.tier, ev.message) == (
        "soc_low", "cleared", Tier.WARNING, "Cleared: Low state of charge")
    assert eng.active() == []
    # and the count is a new one
    again = away + 6 * HOUR + 120
    assert kinds(run(eng, [again], **LOW) + run(eng, [again + 60], **OK)
                 + run(eng, [again + 120], **LOW), "soc_low") == ["raised", "cleared", "raised"]
    assert AGAIN not in shown(eng, "soc_low")


def test_time_without_data_does_not_count_as_away():
    eng = recurring()
    run(eng, [3000, 4000], **OK)
    assert run(eng, [4100, 4100 + 10 * HOUR], battery=None) == []
    back = 4200 + 10 * HOUR  # away for 1100 s so far
    assert run(eng, [back, back + 6 * HOUR - 1101], **OK) == []
    assert kinds(run(eng, [back + 6 * HOUR - 1100], **OK), "soc_low") == ["cleared"]


def test_a_condition_shorter_than_its_hold_time_is_not_a_return():
    """One failed read is no silence, or the alert would never end."""
    eng = engine()
    gone = {"battery": None, "battery_age_s": 1800.0}
    for t in (0, 1200, 2400):
        run(eng, [t], **gone)
        run(eng, [t + 600])
    assert run(eng, [3600], battery=None, battery_age_s=60.0) == []
    assert shown(eng, "battery_silent") == "Battery silent: cleared for now" + AGAIN
    assert kinds(run(eng, [3000 + 6 * HOUR]), "battery_silent") == ["cleared"]


def test_raises_more_than_6_hours_apart_are_not_counted_together():
    eng = engine(soc_low_hold_s=0)
    late = 6 * HOUR + 60
    for t in (0, 3 * HOUR, late):
        assert kinds(run(eng, [t], **LOW), "soc_low") == ["raised"]
        assert AGAIN not in shown(eng, "soc_low")
        assert kinds(run(eng, [t + 600], **OK), "soc_low") == ["cleared"]
    # the third within 6 hours of the second
    [ev] = run(eng, [late + 1200], **LOW)
    assert ev.message.endswith(AGAIN)


def test_an_urgent_recurring_alert_repeats_in_one_stream():
    eng = recurring(URGENT_LOW, LOW, repeat=1800)
    assert shown(eng, "soc_urgent").endswith(AGAIN)
    sent = []
    # 10 minutes low, 10 minutes not, from the third raise at 2400 on
    for m in range(2460, 2400 + 4 * HOUR, 60):
        sent += run(eng, [m], **(URGENT_LOW if (m // 600) % 2 == 0 else LOW))
    repeats = [e for e in sent if e.key == "soc_urgent"]
    assert {(e.kind, e.message) for e in repeats} == {("returned", BACK)}
    times = [e.wall - WALL for e in repeats]
    assert all(b - a >= 1800 for a, b in zip(times, times[1:], strict=False))
    assert 5 <= len(times) <= 8


def test_an_urgent_recurring_alert_does_not_repeat_while_it_is_away():
    eng = recurring(URGENT_LOW, LOW, repeat=1800)
    assert kinds(run(eng, range(3000, 3000 + 2 * HOUR, 60), **LOW), "soc_urgent") == []
    # back after more than the repeat time: told at once, and repeated from then on
    back = 3000 + 2 * HOUR
    [ev] = run(eng, [back], **URGENT_LOW)
    assert (ev.key, ev.kind, ev.message) == ("soc_urgent", "returned", BACK)
    assert kinds(run(eng, [back + 60, back + 1799], **URGENT_LOW), "soc_urgent") == []
    [ev] = run(eng, [back + 1800], **URGENT_LOW)
    assert (ev.kind, ev.message) == (
        "repeat", "Still active: State of charge 14% (limit 15%)" + AGAIN)


def test_an_urgent_return_soon_after_a_message_is_told_when_the_next_one_is_due():
    eng = recurring(URGENT_LOW, LOW, repeat=1800)  # the last message is of 2400
    run(eng, [3000], **LOW)
    assert run(eng, [3600, 4199], **URGENT_LOW) == []
    [ev] = run(eng, [4200], **URGENT_LOW)
    assert (ev.kind, ev.message) == ("returned", BACK)
    assert kinds(run(eng, [5999, 6000], **URGENT_LOW), "soc_urgent") == ["repeat"]


def test_an_urgent_alert_that_returns_after_a_restart_is_sent_at_once():
    snap = json.loads(json.dumps(recurring(URGENT_LOW, LOW).snapshot()))
    eng = engine(saved=snap, soc_low_hold_s=0, soc_urgent_hold_s=0)
    assert kinds(run(eng, [0], **LOW), "soc_urgent") == []
    [ev] = run(eng, [600], **URGENT_LOW)
    assert (ev.key, ev.kind, ev.tier, ev.message) == (
        "soc_urgent", "returned", Tier.URGENT, BACK)
    # once per repeat time, also when it goes and comes back
    run(eng, [660], **LOW)
    assert run(eng, [720], **URGENT_LOW) == []


@pytest.mark.parametrize("silent", [[], [0, 60]], ids=["at once", "later"])
def test_an_urgent_recurring_alert_present_at_the_first_reading_after_a_restart_is_sent(silent):
    """The battery feeds the Pi, so what it reports may be why there was a restart."""
    eng = engine(saved=recurring(URGENT_LOW, LOW).snapshot(), soc_low_hold_s=0,
                 soc_urgent_hold_s=0)
    assert kinds(run(eng, silent, battery=None), "soc_urgent") == []
    [ev] = [e for e in run(eng, [120], **URGENT_LOW) if e.key == "soc_urgent"]
    # not as a repeat, which is dropped if it cannot be sent soon
    assert (ev.kind, ev.message) == (
        "returned", "Still active: State of charge 14% (limit 15%)" + AGAIN)
    # then as always: at most once per repeat time, also when it goes and comes back
    assert kinds(run(eng, [180], **LOW), "soc_urgent") == []
    assert kinds(run(eng, [240, 1919], **URGENT_LOW), "soc_urgent") == []
    assert kinds(run(eng, [1920], **URGENT_LOW), "soc_urgent") == ["returned"]
    assert kinds(run(eng, [3719, 3720], **URGENT_LOW), "soc_urgent") == ["repeat"]


@pytest.mark.parametrize("wall", [WALL, 0.0], ids=["set", "not set"])
def test_an_alert_present_after_a_restart_is_sent_once_and_not_at_each_reading(wall):
    """Also with a clock that cannot tell when it was sent."""
    eng = engine(saved=recurring(URGENT_LOW, LOW).snapshot(), soc_low_hold_s=0,
                 soc_urgent_hold_s=0)

    def look(*monos):
        return [kind for mono in monos for kind in kinds(
            eng.evaluate(ctx(mono=mono, wall=wall + mono, **URGENT_LOW)), "soc_urgent")]

    assert look(120, 180, 240, 1919) == ["returned"]
    assert look(1920) == ["repeat"]


@pytest.mark.parametrize("reboot, after, sent", [
    # only the service has restarted, so the monotonic clock goes on
    (False, 300, False), (False, 3599, False), (False, 3600, True), (False, 3 * HOUR, True),
    # after a reboot it is always sent
    (True, 600, True), (True, 3599, True), (True, 3600, True), (True, -60, True)])
def test_what_was_sent_within_an_hour_is_not_sent_again_after_a_restart(reboot, after, sent):
    eng = recurring(URGENT_LOW, LOW)  # it was sent at 2400, and here again at 4200
    assert kinds(run(eng, [4200], **URGENT_LOW), "soc_urgent") == ["repeat"]
    eng = engine(saved=json.loads(json.dumps(eng.snapshot())), soc_low_hold_s=0,
                 soc_urgent_hold_s=0, boot_id="boot-2" if reboot else "boot-1")
    at = 4200 + after
    mono, wall = 20 if reboot else at, WALL + at

    def look(later):
        return kinds(eng.evaluate(ctx(mono=mono + later, wall=wall + later, **URGENT_LOW)),
                     "soc_urgent")

    assert look(0) == (["returned"] if sent else [])
    assert look(1799) == [] and look(1800) == ["repeat"]  # the usual repeat


@pytest.mark.parametrize("later", [0, 300, 1800, 2 * HOUR, 72 * HOUR])
@pytest.mark.parametrize("sent_at", [45, 400])
@pytest.mark.parametrize("first", [44, 45, 360, 600, 3600, 3700])
def test_an_alert_is_sent_after_a_reboot_whatever_the_clocks_say(sent_at, first, later):
    """Without network and a clock of its own, the Pi can begin each time at the same moment,
    however long it was off, and that can be soon after the message."""
    eng = recurring(URGENT_LOW, LOW, start=-2400 + sent_at - 1800)
    assert kinds(run(eng, [sent_at], **URGENT_LOW), "soc_urgent") == ["repeat"]
    eng = engine(saved=eng.snapshot(), boot_id="boot-2", soc_low_hold_s=0, soc_urgent_hold_s=0)
    assert kinds(eng.evaluate(ctx(mono=first, wall=WALL + later + first, **URGENT_LOW)),
                 "soc_urgent") == ["returned"]


@pytest.mark.parametrize("before, now", [(None, None), ("boot-1", None), (None, "boot-1")])
def test_a_run_whose_boot_is_not_known_counts_as_a_new_boot(before, now):
    snap = recurring(URGENT_LOW, LOW, boot_id=before).snapshot()
    eng = engine(saved=snap, boot_id=now, soc_low_hold_s=0, soc_urgent_hold_s=0)
    assert kinds(run(eng, [2700], **URGENT_LOW), "soc_urgent") == ["returned"]


def test_a_jump_of_the_wall_clock_does_not_matter_within_a_boot():
    eng = engine(saved=recurring(URGENT_LOW, LOW).snapshot(), soc_low_hold_s=0,
                 soc_urgent_hold_s=0)
    assert eng.evaluate(ctx(mono=2700, wall=WALL + 1e7, **URGENT_LOW)) == []


@pytest.mark.parametrize("sent", [
    None, [], {"soc_urgent": None}, {"soc_urgent": [2400]}, {"soc_urgent": ["x", "boot-1"]},
    {"soc_urgent": [2400, 1]}, {"soc_urgent": [math.nan, "boot-1"]},
    {"soc_urgent": [math.inf, "boot-1"]}, {"soc_urgent": [-1, "boot-1"]},
    {"other": [2400, "boot-1"]},
    # as earlier versions saved it, with the wall time
    {"soc_urgent": [WALL + 2400, 2400]}, {"soc_urgent": [2400, 2400]},
    {"soc_urgent": [WALL + 2400, 2400, "boot-1"]}, {"soc_urgent": [None, 2400, "boot-1"]}])
def test_a_saved_time_that_cannot_be_used_does_not_hold_back_an_alert(sent):
    snap = {**recurring(URGENT_LOW, LOW).snapshot(), "sent": sent}
    eng = engine(saved=snap, soc_low_hold_s=0, soc_urgent_hold_s=0)
    assert kinds(run(eng, [2700], **URGENT_LOW), "soc_urgent") == ["returned"]


def test_the_time_of_a_message_is_saved_for_recurring_urgent_alerts_only():
    eng = engine(soc_urgent_hold_s=0)
    run(eng, [0], **URGENT_LOW)
    assert kinds(run(eng, [1800], **URGENT_LOW), "soc_urgent") == ["repeat"]
    assert eng.snapshot()["sent"] == {}  # so nothing is written for the repeats
    eng = recurring(URGENT_LOW, LOW)
    before = eng.snapshot()
    assert before["sent"] == {"soc_urgent": [2400, "boot-1"]}
    run(eng, [2460, 2520], **URGENT_LOW)
    assert eng.snapshot() == before
    # a repeat counts too
    assert kinds(run(eng, [4200], **URGENT_LOW), "soc_urgent") == ["repeat"]
    assert eng.snapshot()["sent"] == {"soc_urgent": [4200, "boot-1"]}


def test_a_recurring_warning_present_after_a_restart_is_not_sent_again():
    eng = engine(saved=recurring().snapshot(), soc_low_hold_s=0)
    assert run(eng, [0, 60, HOUR], **LOW) == []


def test_an_urgent_alert_that_does_not_recur_waits_for_its_repeat_after_a_restart():
    old = engine(soc_urgent_hold_s=0)
    run(old, [0], **URGENT_LOW)
    eng = engine(saved=old.snapshot(), soc_urgent_hold_s=0)
    assert kinds(run(eng, [0, 1799], **URGENT_LOW), "soc_urgent") == []
    assert kinds(run(eng, [1800], **URGENT_LOW), "soc_urgent") == ["repeat"]


MISMATCHED = {"charger": chg(battery_voltage=13.6)}
# voltage_mismatch has no opinion then
MOS_OFF = {"battery": bat(charge_mos_on=False), "decision": dec(wanted_on=False)}


@pytest.mark.parametrize("restart", [False, True])
def test_a_recurring_alert_without_data_for_a_day_clears(restart):
    eng = recurring(MISMATCHED, {}, voltage_mismatch_hold_s=0)
    run(eng, [3000])
    if restart:
        eng = engine(saved=eng.snapshot())
    day = 24 * HOUR
    assert run(eng, [3060, 3060 + day - 1], **MOS_OFF) == []
    [ev] = run(eng, [3060 + day, 3120 + 2 * day], **MOS_OFF)
    assert (ev.key, ev.kind, ev.message) == ("voltage_mismatch", "cleared", (
        "Ended: Voltage mismatch. There has been no data about it for a day"))
    assert eng.active() == []


def test_an_alert_that_ends_while_the_battery_is_silent_does_not_say_cleared():
    """The charge was very low when the data stopped, and then the service restarted."""
    old = recurring(URGENT_LOW, LOW)
    run(old, [2460], battery=None)
    eng = engine(saved=json.loads(json.dumps(old.snapshot())))
    events = run(eng, range(0, 25 * HOUR, 60), battery=None)
    [ev] = [e for e in events if e.key == "soc_urgent" and e.kind != "repeat"]
    assert (ev.kind, ev.wall, ev.message) == ("cleared", WALL + 24 * HOUR, (
        "Ended: Very low state of charge. There has been no data about it for a day"))


def test_a_day_without_data_does_not_clear_an_alert_that_was_present():
    """As for any other alert: the battery may be silent because it is empty."""
    eng = recurring(URGENT_LOW, LOW)
    late = 2460 + 30 * 24 * HOUR
    assert "cleared" not in kinds(run(eng, [2460, late], battery=None), "soc_urgent")
    assert shown(eng, "soc_urgent") == "State of charge 14% (limit 15%)" + AGAIN
    again = engine(saved=eng.snapshot())  # and after a restart, once it has been seen
    run(again, [0], **URGENT_LOW)
    assert "cleared" not in kinds(run(again, [60, late], battery=None), "soc_urgent")


def test_a_silence_goes_on_after_a_day():
    eng = engine()
    gone = {"battery": None, "battery_age_s": 7200.0}
    for t in (0, 1200):
        run(eng, [t], **gone)
        run(eng, [t + 600])
    assert "cleared" not in kinds(
        run(eng, range(2400, 2400 + 72 * HOUR, HOUR), **gone), "battery_silent_urgent")
    assert "battery_silent_urgent" in eng.snapshot()["recurring"]


def test_the_urgent_alert_is_sent_while_the_warning_is_recurring():
    eng = recurring()
    [ev] = run(eng, [2460], **URGENT_LOW)
    assert (ev.key, ev.kind, ev.message) == (
        "soc_urgent", "raised", "State of charge 14% (limit 15%)")


def test_a_recurring_alert_that_returns_with_a_higher_tier_is_sent():
    none = {"mode": S, "battery": bat(current=0.1)}
    some = {"mode": S, "battery": bat(current=2.0)}
    eng = recurring({**none, "shore_power_in_storage": False}, some,
                    no_charge_current_hold_s=0)
    run(eng, [3000], **some)
    [ev] = run(eng, [3600], **none)
    assert (ev.key, ev.kind, ev.tier) == ("no_charge_current", "raised", Tier.WARNING)
    assert run(eng, [3660], **some) + run(eng, [3720], **none) == []


def test_only_a_new_flag_raises_a_recurring_alert_again():
    eng = recurring(ONE, {})
    assert shown(eng, "protection") == ONE_TEXT + AGAIN
    assert run(eng, [3000]) == []
    assert run(eng, [3060], **ONE) == []
    assert run(eng, [3120]) == []
    [ev] = run(eng, [3180], **TWO)
    assert (ev.key, ev.kind, ev.message) == ("protection", "raised", TWO_TEXT + AGAIN)
    assert run(eng, [3240]) == []
    assert run(eng, [3300], **TWO) == []
    assert run(eng, [3360], **ONE) == []
    assert run(eng, [3420], **TWO) == []


def test_the_recurring_state_survives_a_restart():
    old = recurring()
    snap = json.loads(json.dumps(old.snapshot()))
    assert snap["recurring"] == ["soc_low"] and snap["raises"] == {}
    eng = engine(saved=snap, soc_low_hold_s=0)
    assert eng.snapshot() == snap
    assert shown(eng, "soc_low") == "Low state of charge" + AGAIN
    assert run(eng, [5], battery=None) == []
    assert run(eng, [60], **OK) + run(eng, [120], **LOW) + run(eng, [180], **OK) == []
    assert shown(eng, "soc_low") == "Low state of charge: cleared for now" + AGAIN
    assert kinds(run(eng, [180 + 6 * HOUR], **OK), "soc_low") == ["cleared"]
    assert eng.snapshot()["recurring"] == []


@pytest.mark.parametrize("off_s, counted", [
    (HOUR, True), (7 * HOUR, False),
    (-HOUR, True),  # the clock starts a little behind
    (-7 * HOUR, False)])
def test_raises_before_a_restart_are_counted_by_the_clock(off_s, counted):
    old = engine(soc_low_hold_s=0)
    for t in (0, 1200):
        run(old, [t], **LOW)
        run(old, [t + 600], **OK)
    snap = json.loads(json.dumps(old.snapshot()))
    assert snap["raises"] == {"soc_low": [WALL, WALL + 1200]}
    eng = engine(saved=snap, soc_low_hold_s=0)
    assert eng.snapshot() == snap
    [ev] = eng.evaluate(ctx(mono=5, wall=WALL + 1200 + off_s, **LOW))
    assert ev.kind == "raised" and ev.message.endswith(AGAIN) is counted


@pytest.mark.parametrize("saved", [
    {"recurring": None}, {"recurring": "soc_low"}, {"recurring": [1, None, ["soc_low"], {}]},
    {"recurring": ["soc_urgent", "gone"]},  # not active, not known
    {"raises": None}, {"raises": [1]}, {"raises": {"soc_low": 5, "gone": [WALL, WALL]}},
    {"raises": {"soc_low": [10**400, -10**400, 10**300]}},
    {"raises": {"soc_low": ["x", None, True, float("nan"), float("inf"), [1]]}}])
def test_a_malformed_recurring_state_is_ignored(saved):
    eng = engine(saved={"active": {"soc_low": "warning"}, "notes": [], **saved},
                 soc_low_hold_s=0)
    assert eng.snapshot()["recurring"] == [] and eng.snapshot()["raises"] == {}
    assert kinds(run(eng, [0], **OK), "soc_low") == ["cleared"]
    assert kinds(run(eng, [60], **LOW), "soc_low") == ["raised"]
    assert AGAIN not in shown(eng, "soc_low")


def test_the_snapshot_changes_only_with_an_event():
    eng = engine(soc_low_hold_s=0)
    before, changes = eng.snapshot(), 0
    for m in range(0, 14 * HOUR, 300):
        low = m < 5 * HOUR and (m // 600) % 2 == 0
        events = run(eng, [m], **(LOW if low else OK))
        assert (eng.snapshot() != before) is bool(events), m
        changes += bool(events)
        before = eng.snapshot()
    assert changes == 6  # raised and cleared twice, raised, and cleared in the end
