# Core service: deferred follow-ups (from SDD reviews, 2026-12-20)

Minor findings deferred during Tasks 1-8 reviews; the final review triaged them as safe to leave until after Task 9 unless noted.

- Parked (minor, T1): (range checks, NaN and empty address CLOSED by review-fixes Task 10; wattcycle_ble direct reference CLOSED by review-fixes Task 12); (test cwd-relative config.example.toml and _TOP_LEVEL duplicating Config fields CLOSED by follow-ups Task 5.)
- Parked (minor, T2): _payload does not check reply start address == requested DP (late notification could be misparsed); implausible sensor dropped from min (spec: battery has one cell sensor, so mostly moot); (WattcycleBattery not explicitly typed against Protocol CLOSED by follow-ups Task 4: the drivers subclass their protocols.)
- Task 3: minor (deferred): (_signed_temp unbounded CLOSED by follow-ups Task 4: charger temperatures outside -40..100 C become None, the store migrates old NOT NULL columns, charger_hot ignores None;) (model re-read every poll CLOSED by review-fixes Task 11;) (errors="replace", trailing-bytes frame and short regs list tests CLOSED by follow-ups Task 4;) still open: late notification.
- Task 3: minor (deferred): shared _Rx buffer across requests — late chunk could land in next request's buffer (CRC check would reject it).
- Task 4: minor (deferred): (assert in prod code CLOSED by follow-ups Task 4;) (ChargerReading(*row) positional, and the missing cutoff-boundary/keep_days/dup-ts tests, CLOSED by follow-ups Task 5; tests reading store._db remain only where no public method gives the same check.)
- Task 5: minor (deferred): typing of _mode/reading narrowing. (Closed by follow-ups Task 2: backward wall jump leaves last_calibration in future, now clamped; calibration ignores an unset wall clock. Closed: calibrating=True persisting in travel mode after restore, fixed by review-fixes plan Task 2.)
- Task 6: minor (deferred): (above_band / soc_falling not clearing on leaving storage mode, and cold_blocked_long message showing "None%", CLOSED by review-fixes Task 11;) callable tier fixed at raise; alerts.py ~530 lines.
- Task 7: minor (deferred): NtfyNotifier own client never closed (T8 owns lifecycle). CLOSED (fixed by review-fixes Task 8): header ASCII-safety; multi-notifier partial success re-sends; notifier exception not caught in flush; permanent 4xx blocks queue forever.
- Task 8: minor (deferred, flag for final review — the first two touch brief/spec intent): dry-run still emits charge_*_sent / write_failed INFO notes (brief: "without raising alerts"); shutdown fallback to pre-command reading can leave charge off after recent OFF (fail-toward-charging); restart test can't distinguish restore vs no restore; Focus 1 only tested from cold start; (unit lacks SupplementaryGroups=bluetooth CLOSED: the unit has it, pinned by test_bluetooth_group_for_bluez_dbus;) cli http client leak if build_drivers raises.

## Plan
The full review of 2026-12-20 turned these items and its own findings into a plan: docs/superpowers/plans/2026-12-20-bluepowmon-review-fixes.md. Phase A (Tasks 1-6) comes before Task 9 step 5; Phase B before the camper install. Items it does not take up are listed at its end and stay here.

## Check during Task 9
- CLOSED (bench, 2026-12-20, from the PC): read replies echo the requested data point in bytes 4-5; `bluepowmon snapshot` and a dry run read the real battery with the strict check.
- Real 0x86 error frame passes CRC (else rejected writes fall back to undelivered retry every 15 s).
- CLOSED (bench, 2026-12-20): CURRENT_SIGN = 1 is correct (positive while charging).
- CLOSED (bench, 2026-12-21, 10 A charger to full): status bit 0x02 drops at full together with a `cell_overcharge` protection flag, so controller rule 4 (battery protecting itself) already covers it; no 'expected at full' case needed. The `cell_overcharge` warning that precedes it for a few minutes at 99% no longer raises a battery warning alert (full-charge-warning fix).
- Open: the top-of-charge spread was about 240 mV (one cell at the 3.65 V limit while another was at 3.40 V). The battery does balance, passively, without setting any flag; the INFO `balancing` alert now shows when (see protocols.md 1.5a). Watch the spread over the next few full charges; if it stays near 200 mV or more, take the logs to WattCycle.
- Open: when Charge MOS comes back on after a full-charge cutoff. On 2026-12-21 it was back on between 17:23 and 18:11 (logger gap), almost 8 hours after the 10:32 cutoff, with the highest cell still at about 3.42 V, not the 3.35 V cell over-voltage recover value. Balancing stopped at the same time. See the private bench notes (`docs/bench-status.md`, not in the repo).
- An abandoned (timed-out) driver call whose disconnect is still hung can overlap the next call's connect on the same adapter (drivers build a new client per call, no lock): watch for this on the Pi.

## Before the camper install
- CLOSED (fixed by review-fixes Task 8): ntfy permanent 4xx blocks the outbox - now drop+log 400/401/403/404/413.
- CLOSED (fixed by review-fixes Task 10): config numeric range checks; charger Modbus device id now configurable (`charger.device_id`); config errors exit 78 and the unit does not restart on them.
- CLOSED (final review fixes): alerts lost without failing the dead-man check. A permanently rejected ntfy alert (400/401/403/404/413), and a non-INFO alert held in memory because the outbox cannot be written (parked from review-fixes Task 8: `_unqueued` not counted toward the dead-man backlog), now switch pings to deadman_url + deadman_fail_suffix for deadman_fail_after_s. A failed 24 h SoC history read no longer skips every alert rule.

## Left open after the final review (deliberate)
- CLOSED (follow-ups plan Task 1): a frozen battery reading no longer counts toward alert hold timers; alerts see a battery or charger reading only in the poll that obtained it.
- CLOSED (follow-ups plan Task 3): direct sends while the database is failing are limited to one per poll (urgent before warning, then oldest first; held ones stay eligible on later polls) and that request is counted in the watchdog budget (tests/test_deploy.py); WatchdogSec raised from 360 to 420.
- CLOSED (follow-ups plan Task 2): write_undelivered is cleared while charging is cold-blocked and by a delivered send; the write_failed back-off advances only on delivered re-sends.
- The cold-protection escalation timer (`_cold_warm_since` in alerts.py) counts time across missed polls, so after a gap it can escalate slightly early (errs toward alerting).
- CLOSED (follow-ups plan Task 3): a failing daily cold-limit re-read is retried an hour later (`LIMITS_RETRY_S`), not every poll; the old limits stay in force meanwhile.
- CLOSED (follow-ups plan Task 3): config rejects `notify.deadman_fail_after_s` below `notify.deadman_interval_s`, so a permanent drop is always reported by at least one dead-man ping.
- CLOSED (follow-ups plan Task 6): the core-service plan's Task 9 step 1 check no longer quotes partial device identifiers; it describes the check instead. Earlier commits still contain them; rewriting history is the owner's decision.
- CLOSED (hardening plan Task 10: the limit no longer uses the wall clock): Calibration with an unset wall clock (follow-ups Task 2): while the wall clock is before MIN_PLAUSIBLE_WALL the calibration time limit is not checked, so after a reboot mid-calibration with no network and no saved clock, charging stays wanted until SoC 100 or over-voltage protection. fake-hwclock normally prevents this; check on the Pi that the clock is restored at boot.
- CLOSED (full-capture plan Task 2): store.py kept the charger table definition twice; it is now defined once (`_CHARGER_COLUMNS`) and used for the schema, the rebuild, inserts and reads.
- CLOSED (app's code and captures, 2026-12-26, see app-commands.md): Parallel Mode (battery) is not a value of its own but a set of protection settings, Lithium Activation (charger) is `E01B`, and Total kWh Generated (charger) is `011C` and `011D`.
- Open (full-capture bench): battery DP 70 bytes from offset 60 (current limit flag fields, possibly heater thresholds) and the three bytes `0a 64 00` after each item are not decoded.
