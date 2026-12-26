# bluepowmon Review Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the problems found in the full project review of 2026-12-20 (commit `0dda1a8`), plus the items already deferred in `docs/followups-core-service.md`, so the service is safe to run unattended on the bench and then in the camper.

**Architecture:** No structural change. Each task is a contained change to one or two existing modules with its own tests. The controller and alert engine stay pure logic (no I/O, no clock calls); the service loop stays the only place that touches drivers, store and notifiers.

**Tech Stack:** unchanged (Python 3.11+, `uv`, `bleak`, `wattcycle_ble`, `httpx`, stdlib `sqlite3`/`tomllib`, `pytest` + `pytest-asyncio`, systemd).

**Spec:** `docs/superpowers/specs/2026-12-20-bluepowmon-design.md`. Earlier plan: `docs/superpowers/plans/2026-12-20-bluepowmon-core-service.md` (its Global Constraints still apply in full). Deferred list: `docs/followups-core-service.md`.

**Order relative to the earlier plan's Task 9 (bench bring-up):**
- **Phase A (Tasks 1-6)** must be done before Task 9 step 5 (the 2-hour dry run) and step 6 (48 hours with real writes).
- **Phase B (Tasks 7-11)** must be done before the camper install. It can run while the bench test is in progress, but restart the bench service afterwards.
- **Phase C (Tasks 12-13)** must be done before the repository is published.
- Task 9 steps 1-4 (protocol document, bench setup document, first `snapshot`, current sign) do not depend on this plan.

## Global Constraints

- Every constraint in the earlier plan's Global Constraints section applies. In particular: the only frames ever written to the battery are the two Charge MOS frames; the cold rule is never weakened; a confirmed command is never re-sent.
- No change in this plan may cause "Charge MOS on" to be sent in a case where it is not sent today. Task 4 and Task 3 only make sends *less* frequent.
- Timers and ages use the monotonic clock. The one new wall-clock timer (Task 2, calibration time limit) must tolerate the clock jumping in either direction.
- New config keys get a default, an entry in `config.example.toml` with a one-line comment, and a test in `tests/test_config.py` that the example file still loads.
- New alert thresholds go in `DEFAULT_THRESHOLDS` in `src/bluepowmon/alerts.py` using the existing naming (`<key>`, `<key>_clear`, `<key>_hold_s`).
- Tests never touch Bluetooth or the network. Use the fakes in `src/bluepowmon/drivers/fake.py` and the helpers already at the top of each test file (`bat()`, `chg()`, `config()`, `clock`, `store` in `tests/test_service.py`).
- After every task: `uv run pytest -q` passes (313 tests at the start of this plan; the count only goes up).
- One commit per task, message as given in the task. Commit messages end with the `Co-Authored-By` line in use for this repository.

## Review Focus

1. The battery stops answering (phone app connected) right after a reading that is over a threshold with a hold time: no alert may be raised from the frozen reading, and the hold timer must not have advanced when readings return. (Task 1)
2. The converter never brings the battery to 100% during a calibration charge: charging must return to the 50-60% band after the time limit and the owner must be told. (Task 2)
3. Reads work but every write times out for an hour: the owner must get an urgent alert within 10 minutes, and writes must slow down. (Task 3)
4. The database becomes unwritable while the service is running (disk full, corruption): an urgent alert must still reach ntfy. (Task 5)
5. A Bluetooth call never returns: the poll must end within the timeout, the loop must keep going, and the next poll must work. (Task 6)

## File Structure

No new source files. Files touched:

```
src/bluepowmon/
  config.py            new keys, range checks, ChargerConfig          (Tasks 2, 3, 4, 10)
  controller.py        calibration limit, undelivered cap, back-off   (Tasks 2, 3, 4, 11)
  alerts.py            hold-timer pause, new rules, tuning            (Tasks 1, 2, 3, 11)
  service.py           stale data, internal errors, driver timeout,
                       caches, state-on-change, dead-man fail ping    (Tasks 1, 5, 6, 7, 8, 9, 11)
  notify.py            per-notifier delivery, 4xx drop, send_now      (Tasks 5, 8)
  store.py             bounded SOC lookup, synchronous, open_store    (Tasks 7, 9)
  cli.py               exit codes                                      (Task 10)
  drivers/renogy.py    model cache, device id from config             (Tasks 10, 11)
deploy/bluepowmon.service   exit status, sandboxing                    (Task 10)
config.example.toml  pyproject.toml  README.md  .github/workflows/ci.yml
tests/  (same file per module as today)
```

---

## Phase A: before the bench dry run

### Task 1: Alerts ignore stale readings; hold timers pause on missing data

**Problem (confirmed by running it):** `Service._context` always passes the last reading, however old. One sample at 3.66 V followed by ten minutes of failed reads raised the urgent `cell_high` alert and the `cell_spread` warning. The stale charger reading has the same effect on `voltage_mismatch`.

**Files:**
- Modify: `src/bluepowmon/service.py` (`_context`, `_temp_1min_ago`)
- Modify: `src/bluepowmon/alerts.py` (`AlertEngine._step`, `AlertEngine.__init__`)
- Test: `tests/test_service.py`, `tests/test_alerts.py`

**Interfaces:**
- Produces: `Context.battery` and `Context.charger` are `None` when the reading is older than `cfg.control.temp_max_age_s`. `battery_age_s` / `charger_age_s` are unchanged (still the true age).
- Produces: in `AlertEngine`, a trigger condition returning `None` *pauses* its hold timer instead of resetting it. `False` still resets it.

- [ ] **Step 1: Write failing tests in `tests/test_alerts.py`**
  - `test_hold_timer_pauses_while_data_missing`: condition true at t=0 and t=60 (max cell 3.66 V), battery `None` from t=120 to t=1200, true again at t=1260. Assert no `cell_high` event at t=1260 (only 120 s of real evidence), and that it raises once a further 480 s of true readings have accumulated.
  - `test_hold_timer_resets_on_false_after_pause`: true, `None`, false, true: the hold starts again from zero.
  - `test_active_alert_holds_while_data_missing`: an active `soc_low` stays active (no `cleared` event) while battery is `None`.
- [ ] **Step 2: Write failing tests in `tests/test_service.py`**
  - `test_frozen_reading_raises_no_sustained_alert`: `FakeBattery([bat(...cell 3.66...), DriverError("busy")])`, 13 polls 60 s apart. Assert no event with key `cell_high` or `cell_spread`.
  - `test_stale_charger_reading_gives_no_voltage_mismatch`: charger read once at 13.2 V then fails; battery voltage moves to 13.7 V and stays for 15 minutes. Assert no `voltage_mismatch` event (and `charger_silent` still raises at 30 minutes).
  - `test_battery_silent_still_raises_with_stale_reading_hidden`: existing 30-minute and 2-hour silent alerts are unaffected.
- [ ] **Step 3: Run them; expect the new tests to fail.** `uv run pytest tests/test_alerts.py tests/test_service.py -q`
- [ ] **Step 4: Implement.**
  - `service.py`: in `_context`, pass `battery=None` when `bat_age is None or bat_age > self._cfg.control.temp_max_age_s`; same for the charger with `chg_age`. `_temp_1min_ago` returns `None` in the same case.
  - `alerts.py`: add `self._paused: dict[tuple[str, int], float]` (monotonic, not persisted). In `_step`, for each trigger: result `None` records `self._paused.setdefault(k, mono)` and leaves `_pending[k]` alone; result true first shifts `_pending[k]` forward by `mono - self._paused.pop(k)` if a pause was recorded, then applies the existing hold test; result `False` pops both. `_raise` pops both for every trigger of the rule. Update the module docstring sentence about `None`.
- [ ] **Step 5: Run the whole suite; expect all pass.** `uv run pytest -q`
- [ ] **Step 6: Commit.** `fix: alerts ignore stale readings and pause hold timers on missing data`

### Task 2: Calibration charge has a time limit

**Problem:** calibration ends only at 100% or on an over-voltage flag. If the converter holds 13.6 V the battery may never report either, so Charge MOS stays on for good and storage mode is defeated. Also (deferred item, Task 5 of the earlier plan) `calibrating` stays set after a switch to travel mode.

**Files:**
- Modify: `src/bluepowmon/config.py` (`ControlConfig`), `config.example.toml`
- Modify: `src/bluepowmon/controller.py` (`_update_calibration`, `snapshot`, `_restore`)
- Modify: `src/bluepowmon/alerts.py` (`AlertEngine.evaluate`)
- Test: `tests/test_controller.py`, `tests/test_alerts.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `ControlConfig.calibration_max_hours: int = 48` (0 = no limit).
- Produces: controller event string `"calibration_timeout"`; persisted key `"calibration_started"` (wall-clock seconds, `repr(float)`).
- Produces: `alerts._EVENT_TIERS: dict[str, Tier] = {"calibration_timeout": Tier.WARNING}` and `alerts._EVENT_MESSAGES: dict[str, str] = {"calibration_timeout": "Calibration charge stopped: battery did not reach full in the time allowed"}`. Any `decision.events` name not in these maps keeps today's behaviour (INFO note, name with underscores replaced by spaces).

- [ ] **Step 1: Write failing tests in `tests/test_controller.py`**
  - `test_calibration_times_out_after_48_h`: storage mode, calibration starts, SOC stays at 97% with no protection flag; at start + 48 h the decision has `calibrating is False`, `"calibration_timeout"` in `events`, and the next step wants charge off (SOC above `high_soc`).
  - `test_calibration_timeout_sets_last_calibration`: after a timeout the next calibration is not due until `calibration_days` later.
  - `test_calibration_started_survives_restart`: snapshot mid-calibration, restore into a new controller, the limit is measured from the original start.
  - `test_calibration_clock_jump_back_restarts_limit`: wall clock moves back by a year mid-calibration: no timeout fires then, and the limit counts from the new time.
  - `test_calibration_no_limit_when_zero`: `calibration_max_hours=0` never times out.
  - `test_calibration_cancelled_on_travel`: switching to travel mid-calibration clears `calibrating` without setting `last_calibration` and without a `calibration_timeout` event.
- [ ] **Step 2: Write a failing test in `tests/test_alerts.py`**: `test_calibration_timeout_event_is_a_warning_note`: a decision with `events=("calibration_timeout",)` yields one `AlertEvent` with `tier is Tier.WARNING`, `kind == "note"` and the message above.
- [ ] **Step 3: Run; expect failures.**
- [ ] **Step 4: Implement.** In `_update_calibration`: when calibration starts, set `self._calibration_started = wall`. While calibrating: if `mode is not Mode.STORAGE`, clear `_calibrating` and `_calibration_started` and return; if `_calibration_started is None or wall < self._calibration_started`, set it to `wall`; if the limit is non-zero and `wall - self._calibration_started >= calibration_max_hours * 3600`, clear both, set `_last_calibration = wall`, append `"calibration_timeout"`. The existing "done at 100% or over-voltage" check runs first. In `evaluate`, look up tier and message in the two new maps.
- [ ] **Step 5: Run the whole suite.**
- [ ] **Step 6: Commit.** `fix: calibration charge gives up after a time limit and says so`

### Task 3: Writes that never get through raise an alert and slow down

**Problem:** an undelivered write (`confirm_sent(delivered=False)`) hands its attempt back, so it retries every 15 s for ever and `write_failed` never fires. For a stuck "off" nothing tells the owner until the 7-day `above_band` warning.

**Files:**
- Modify: `src/bluepowmon/config.py`, `config.example.toml`
- Modify: `src/bluepowmon/controller.py` (`Decision`, `step`, `confirm_sent`, `_reset_attempts`, `_decision`)
- Modify: `src/bluepowmon/service.py` (`NO_DECISION`, `_control`)
- Modify: `src/bluepowmon/alerts.py` (`RULES`, `DEFAULT_THRESHOLDS`)
- Test: `tests/test_controller.py`, `tests/test_alerts.py`, `tests/test_service.py`

**Interfaces:**
- Produces: `ControlConfig.write_undelivered_s: int = 600`.
- Produces: `Decision.write_undelivered: bool` (new field, placed after `write_failed`; `NO_DECISION` sets it `False`).
- Produces: alert rule key `write_undelivered`, tier URGENT, title `"Charge MOS command not getting through"`, raise `_flag("write_undelivered")`, clear its negation, threshold `"write_undelivered_hold_s": 0`, fixed message `"Charge MOS command is not reaching the battery"`.

- [ ] **Step 1: Write failing tests in `tests/test_controller.py`**
  - `test_undelivered_for_10_min_sets_write_undelivered`: every `confirm_sent` is `delivered=False`; before 600 s `write_undelivered is False` and commands come every `write_retry_s`; from 600 s after the first undelivered send it is `True`.
  - `test_undelivered_slows_to_failed_retry_interval`: once `write_undelivered` is true, commands (on *and* off) are issued no more often than every `write_failed_retry_s`.
  - `test_undelivered_clears_when_state_confirmed`: a reading that matches the wanted state clears the flag and the timer.
  - `test_undelivered_never_sets_write_failed`: `write_failed` stays `False` throughout (existing behaviour, pinned).
- [ ] **Step 2: Write failing tests**: `tests/test_alerts.py::test_write_undelivered_raises_urgent_and_clears`; `tests/test_service.py::test_undelivered_write_alerts_after_10_min` (FakeBattery with `write_error=DriverError("timeout")`, real writes allowed: an urgent `write_undelivered` `raised` event appears between minute 10 and minute 11, and fewer than 10 writes are attempted in the following hour).
- [ ] **Step 3: Run; expect failures.**
- [ ] **Step 4: Implement.** Controller: `self._undelivered_since: float | None`, set in `confirm_sent` on the first `delivered=False` (keep the earliest), cleared in `_reset_attempts`. In `step` rule 6, compute `stuck = self._undelivered_since is not None and mono - self._undelivered_since >= cfg.write_undelivered_s`; when `stuck`, the "due" interval is `write_failed_retry_s` instead of `write_retry_s`. `_decision` reports `write_undelivered=stuck` (compute once per step and store on `self` so every return path reports it). Service: when `d.write_undelivered`, set `self._awaiting = None` so polling returns to the normal interval.
- [ ] **Step 5: Run the whole suite.** The existing `test_undelivered_write_keeps_retrying_without_write_failed` must still pass for the first 10 minutes it covers; extend it only if it runs longer than 600 s.
- [ ] **Step 6: Commit.** `fix: undelivered Charge MOS writes alert after 10 minutes and slow down`

### Task 4: Back off the "charge on" retry after write_failed

**Problem:** after `write_failed`, "on" is re-sent every 600 s for ever: 144 writes a day to the battery's settings memory if the battery reports Charge MOS off at full charge without a protection flag (an open question, see "Check during Task 9" in the followups file).

**Files:**
- Modify: `src/bluepowmon/config.py`, `config.example.toml`
- Modify: `src/bluepowmon/controller.py` (`step` rule 6, `_reset_attempts`)
- Test: `tests/test_controller.py`

**Interfaces:**
- Produces: `ControlConfig.write_failed_retry_max_s: int = 21600`.
- Behaviour: the gap before the k-th re-send after `write_failed` (k = 0, 1, 2, ...) is `min(write_failed_retry_s * 2**k, write_failed_retry_max_s)`: 10 min, 20 min, 40 min, ... capped at 6 h.

- [ ] **Step 1: Write failing tests**
  - `test_on_retry_backs_off_after_write_failed`: battery ignores every write; record the times of `CHARGE_ON` commands after `write_failed`; assert the gaps are 600, 1200, 2400, 4800, 9600, 19200, 21600, 21600.
  - `test_backoff_resets_when_confirmed`: after a confirmed "on" and a later new failure, the first gap is 600 again.
  - `test_off_still_latched_after_write_failed`: unchanged behaviour, pinned.
- [ ] **Step 2: Run; expect failures.**
- [ ] **Step 3: Implement** with a counter `self._failed_resends: int`, zeroed in `_reset_attempts`.
- [ ] **Step 4: Run the whole suite.** Update `test_rejected_write_counts_as_attempt_then_on_retried_every_600_s` in `tests/test_service.py` (rename to `..._then_on_retry_backs_off`) to the new gaps.
- [ ] **Step 5: Commit.** `fix: back off charge-on retries after write_failed`
- [ ] **Step 6: Add one line to `docs/followups-core-service.md` under "Check during Task 9":** "Before `allow_writes = true`: charge to full in travel mode and note whether status bit 0x02 drops, and with which flags. If it drops with no flag, add an 'expected at full' case to controller rule 4 before the 48-hour run."

### Task 5: Internal failures raise an alert; alert events survive a database failure

**Problem:** every stage of `poll_once` catches its own exception and only logs it. A controller or database that fails on every poll is invisible: the watchdog is fed and the dead-man ping succeeds. If the database fails, `enqueue` fails and the events are lost, because the engine has already recorded the alert as active (and that state is saved before the events are queued).

**Files:**
- Modify: `src/bluepowmon/service.py` (`_stage`, `poll_once`, `Service.__init__`)
- Modify: `src/bluepowmon/notify.py` (`Dispatcher`)
- Test: `tests/test_service.py`, `tests/test_notify.py`

**Interfaces:**
- Produces: `Dispatcher.send_now(self, event: AlertEvent) -> bool`: sends to every notifier without touching the store; true if all accepted it.
- Produces: `service.INTERNAL_ERROR_AFTER = 3` (consecutive failures of the same stage) and alert key `internal_error` (tier URGENT), built in the service, not in the alert engine: kind `raised` with message `"Internal error in <stage>: <repr(exc)>"` when a stage's count reaches 3, kind `repeat` every `cfg.notify.urgent_repeat_s` while any stage is still failing, kind `cleared` with message `"Cleared: internal error"` when no stage has a count of 3 or more.
- Produces: `Service._unqueued: list[AlertEvent]` holding events whose `enqueue` failed, capped at 200 (oldest dropped), retried at the start of the next poll's enqueue stage.

- [ ] **Step 1: Write failing tests in `tests/test_notify.py`**: `test_send_now_bypasses_store` (a store whose every method raises; `send_now` still reaches the notifier and returns true); `test_send_now_false_when_a_notifier_fails`.
- [ ] **Step 2: Write failing tests in `tests/test_service.py`**
  - `test_controller_exception_raises_internal_error_after_3_polls`: monkeypatch `ChargeController.step` to raise `RuntimeError("boom")`; after 2 polls no `internal_error`; after the 3rd exactly one urgent `raised` event whose message contains `controller` and `boom`.
  - `test_internal_error_clears_when_stage_recovers`.
  - `test_one_off_stage_failure_is_only_logged`: a single failure followed by success produces no event.
  - `test_alert_reaches_notifier_when_store_is_broken`: a store wrapper that raises `sqlite3.OperationalError` from every write method after the first poll; drive a reading that raises `soc_urgent`; assert the recording notifier received the `soc_urgent` `raised` event (via `send_now`) and an `internal_error` event.
  - `test_unqueued_events_are_queued_when_store_recovers`.
  - `test_events_are_queued_before_alert_state_is_saved`: order check with a store spy: `outbox_add` is called before `set_state("alerts", ...)`.
- [ ] **Step 3: Run; expect failures.**
- [ ] **Step 4: Implement.** Turn `_stage` into a method `self._stage(name)` that keeps `self._stage_failures: dict[str, int]` (count up on exception with the exception kept in `self._stage_errors[name]`, set to 0 on success). In `poll_once`: swap the "persist alerts" and "enqueue" stages so events are queued first. The enqueue stage first tries `self._unqueued`, then the new events; on failure it keeps them in `self._unqueued` and calls `send_now` for each event that is not INFO tier. At the end of `poll_once` (before the flush stage) build the `internal_error` event if due and pass it through the same enqueue-or-`send_now` path. Do not route `internal_error` through `AlertEngine`.
- [ ] **Step 5: Run the whole suite.**
- [ ] **Step 6: Commit.** `fix: repeated internal failures raise an urgent alert; alerts survive a database failure`

### Task 6: Every driver call has an overall time limit

**Problem:** `bleak` bounds `connect()` (10 s) but not `start_notify` or `write_gatt_char`. A hung BlueZ call stalls the loop until the 300 s systemd watchdog kills the service, and a watchdog kill skips the "charge on at shutdown" step.

**Files:**
- Modify: `src/bluepowmon/service.py`
- Test: `tests/test_service.py`

**Interfaces:**
- Produces: `service.DRIVER_TIMEOUT_S = 45.0`; `Service.__init__` gains keyword `driver_timeout_s: float = DRIVER_TIMEOUT_S`.
- Produces: `async def _bounded(self, awaitable: Awaitable[T]) -> T` raising `DriverError(f"timed out after {timeout:g} s")`.

- [ ] **Step 1: Write failing tests** (use a fake driver whose method awaits an `asyncio.Event` that is never set, and `driver_timeout_s=0.05`)
  - `test_hung_battery_read_times_out_and_poll_continues`: `poll_once` returns; the charger is still read; the next poll with a working driver stores a reading.
  - `test_hung_charger_read_does_not_block_battery_logic`.
  - `test_hung_write_counts_as_undelivered`: `set_charge_mos` hangs; the controller sees `delivered=False`.
  - `test_hung_shutdown_write_gives_up`: `shutdown()` returns after `SHUTDOWN_WRITE_ATTEMPTS` timeouts.
  - `test_hung_cleanup_does_not_block`: the fake's `finally:` block also hangs after cancellation; `_bounded` still returns in time.
- [ ] **Step 2: Run; expect failures.** Without the fix these tests hang, so wrap each test body in `asyncio.wait_for(..., 2)` so a hang shows as a failure.
- [ ] **Step 3: Implement `_bounded`** so that a hung cleanup cannot block it: create a task, `await asyncio.wait({task}, timeout=...)`, and if it is not done call `task.cancel()`, attach a done-callback that retrieves and discards the result, and raise `DriverError` *without awaiting the task*. Do not use `asyncio.wait_for` (it waits for the cancelled task to finish). Wrap `read_cold_limits`, `battery.read`, `charger.read` and both `set_charge_mos` call sites.
- [ ] **Step 4: Run the whole suite.**
- [ ] **Step 5: Commit.** `fix: bound every driver call so a hung Bluetooth call cannot stall the loop`

---

## Phase B: before the camper install

### Task 7: History lookups are bounded and cached

**Problem:** `soc_at_or_before(wall - 86400)` returns the newest reading at least 24 h old with no limit on how old, so after a month off the "SOC falling" check compares against last month. `max_full_ah()` scans the whole 90-day table on every poll.

**Files:** Modify `src/bluepowmon/store.py`, `src/bluepowmon/service.py`. Test: `tests/test_store.py`, `tests/test_service.py`.

**Interfaces:**
- Produces: `Store.soc_at_or_before(self, ts: float, max_gap_s: float | None = None) -> int | None`: `None` when the row found is older than `ts - max_gap_s`.
- Produces: `service.SOC_LOOKBACK_GAP_S = 7200`; `Service._max_full_ah: float | None`, loaded once from `store.max_full_ah()` in `__init__` and raised by each new reading's `full_ah`.

- [ ] **Step 1: Failing tests:** `test_soc_at_or_before_respects_max_gap` (row 30 h old, `ts` = 24 h ago: `max_gap_s=7200` gives `None`, `max_gap_s=None` gives the value; boundary row exactly `max_gap_s` older is returned); `test_soc_falling_not_raised_after_long_gap` (service: readings a month apart, SOC 60 then 55, charge off, storage: no `soc_falling` event); `test_max_full_ah_queried_once` (store spy: one call across 5 polls, and the context value follows a higher `full_ah` reading).
- [ ] **Step 2: Run; expect failures. Step 3: Implement. Step 4: Run the whole suite.**
- [ ] **Step 5: Commit.** `fix: bound the 24-hour SOC lookup and cache the best full capacity`

### Task 8: Outbox delivery: no repeats, no permanent block, tell the dead-man service

**Problem:** when ntfy is unreachable the head event is re-sent to the log notifier on every poll (journal spam and SD wear for as long as the camper is offline). A permanent ntfy 4xx blocks the queue for ever (followups file). A non-ASCII alert key would break the HTTP header. Nothing tells the owner that alerts cannot be delivered while the dead-man ping is healthy.

**Files:** Modify `src/bluepowmon/notify.py`, `src/bluepowmon/store.py`, `src/bluepowmon/service.py`, `src/bluepowmon/config.py`, `config.example.toml`. Test: `tests/test_notify.py`, `tests/test_service.py`, `tests/test_store.py`.

**Interfaces:**
- Produces: `Dispatcher._sent: dict[int, set[str]]` (row id to names of notifiers that already accepted it; memory only; entry removed when the row is done).
- Produces: `notify.PERMANENT_STATUS = frozenset({400, 401, 403, 404, 413})`: `NtfyNotifier.send` logs at ERROR and returns `True` (drop) for these; other statuses of 400 or above return `False` as today.
- Produces: `Store.outbox_count(self) -> int`; `Dispatcher.backlog(self) -> int`.
- Produces: `NotifyConfig.deadman_fail_after_s: int = 3600` and `NotifyConfig.deadman_fail_suffix: str = "/fail"` (empty disables). `deadman_ping(url, client)` is unchanged; the service chooses the URL.

- [ ] **Step 1: Failing tests in `tests/test_notify.py`:** `test_log_notifier_not_repeated_while_ntfy_down` (two notifiers, second fails three flushes then succeeds: the first received the event exactly once, the row is deleted after the fourth flush); `test_permanent_4xx_drops_event_and_queue_moves_on` (parametrised over the five codes; the following event is delivered); `test_429_and_500_are_retried`; `test_title_header_is_ascii` (event key `"caf\u00e9"`: the `Title` header encodes as ASCII).
- [ ] **Step 2: Failing tests in `tests/test_service.py`:** `test_deadman_fail_url_pinged_when_outbox_stuck_for_an_hour` (ntfy returns 500 throughout, one warning queued: pings go to the plain URL for the first hour, then to `url + "/fail"`; back to the plain URL after ntfy recovers and the backlog is 0); `test_deadman_fail_disabled_when_suffix_empty`.
- [ ] **Step 3: Run; expect failures.**
- [ ] **Step 4: Implement.** Service keeps `self._backlog_since: float | None` (monotonic): set after a flush that leaves `dispatcher.backlog() > 0`, cleared when the backlog is 0. In `_deadman`, use the fail URL when `_backlog_since` is older than `deadman_fail_after_s`. Build the `Title` header with `event.key.encode("ascii", "replace").decode()`.
- [ ] **Step 5: Run the whole suite. Step 6: Commit.** `fix: outbox no longer repeats delivered copies or blocks on permanent errors; stuck alerts fail the dead-man check`

### Task 9: Database durability and wear

**Problem (followups file):** `open_store` treats every `sqlite3.DatabaseError`, including "database is locked" and "disk is full", as corruption and moves the database aside, losing state and history. `synchronous=FULL` with four or more commits per poll wears the SD card. State is rewritten every poll even when unchanged.

**Files:** Modify `src/bluepowmon/store.py`, `src/bluepowmon/service.py`. Test: `tests/test_store.py`, `tests/test_service.py`.

**Interfaces:**
- Produces: `store._CORRUPT_CODES = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})`. `open_store` moves the file aside only when `exc.sqlite_errorcode in _CORRUPT_CODES` (compare the primary code: `code & 0xFF`); any other error propagates to the caller (`cli._run` already reports it and exits).
- Produces: `Store.__init__` runs `PRAGMA synchronous=NORMAL` after enabling WAL (file databases only) and `PRAGMA busy_timeout=2000`.
- Produces: `Service._saved_state: dict[str, str]`: `set_state` is called only when the JSON text differs from the last value written for that key.

- [ ] **Step 1: Failing tests:** `test_open_store_locked_database_is_not_moved` (hold an exclusive lock from a second connection: `open_store` raises `sqlite3.OperationalError`, the file is still at `path`, no `.corrupt-*` file exists); `test_open_store_garbage_file_is_moved` (existing behaviour, pinned); `test_synchronous_is_normal_for_file_database` (`PRAGMA synchronous` returns 1); `test_state_written_only_on_change` (service with a store spy: 5 identical polls give one `set_state("controller", ...)` and one `set_state("alerts", ...)`).
- [ ] **Step 2: Run; expect failures. Step 3: Implement. Step 4: Run the whole suite.**
- [ ] **Step 5: Commit.** `fix: only real corruption resets the database; fewer and cheaper writes`

### Task 10: Config range checks, exit codes, charger device id, systemd unit

**Problem:** config values are type-checked but not range-checked (followups file). A config error exits with code 2 and `Restart=always` restarts the service every 10 s for ever. The Renogy Modbus device id (0x60) is hard-coded. The unit has no sandboxing.

**Files:** Modify `src/bluepowmon/config.py`, `src/bluepowmon/cli.py`, `src/bluepowmon/drivers/renogy.py` (no change needed there beyond being passed the id), `deploy/bluepowmon.service`, `config.example.toml`. Test: `tests/test_config.py`, `tests/test_service.py` (the CLI tests live there), `tests/test_deploy.py`.

**Interfaces:**
- Produces: `config.ChargerConfig(address: str, enabled: bool = True, device_id: int = 96)`; `Config.charger: ChargerConfig`. `cli.build_drivers` passes `device_id=cfg.charger.device_id`.
- Produces: `cli.EXIT_CONFIG = 78`. Returned for: `ConfigError`, an unknown `[alerts]` key, `battery.enabled = false` with `run`. A database that cannot be opened returns `1`.
- Range rules (each failure is a `ConfigError` naming the key):

| key | rule |
|---|---|
| `battery.address`, `charger.address` | not empty |
| `charger.device_id` | 1..255 |
| `control.low_soc`, `control.high_soc` | 0..100, and `low_soc < high_soc` (existing) |
| `control.calibration_days`, `control.calibration_max_hours` | >= 0 |
| `control.discharge_guard_a`, `control.discharge_release_a` | > 0, and release < guard |
| `control.temp_max_age_s` | 1..300 |
| `control.write_attempts` | 1..10 |
| every other `control.*_s`, and `poll.*_s` | >= 1 |
| `poll.interval_s` | >= 5; `poll.verify_interval_s <= poll.interval_s` |
| `notify.deadman_interval_s` | >= 30 |
| `notify.urgent_repeat_s` | >= 60 |
| every float, and every `[alerts]` value | finite (no NaN, no infinity) |

- Unit file additions: `RestartPreventExitStatus=78`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`. `StateDirectory=bluepowmon` already makes `/var/lib/bluepowmon` writable.

- [ ] **Step 1: Failing tests in `tests/test_config.py`:** one parametrised test `test_out_of_range_value_is_rejected` with a case per row of the table (bad value, expected key name in the message), plus `test_charger_device_id_default_and_override` and `test_nan_alert_threshold_rejected`.
- [ ] **Step 2: Failing tests for the CLI:** `test_config_error_exits_78`, `test_unknown_alert_key_exits_78`, `test_battery_disabled_exits_78`, `test_unopenable_database_exits_1`; in `tests/test_deploy.py`: `test_unit_does_not_restart_on_config_error` and `test_unit_is_sandboxed` (assert the five lines above are present).
- [ ] **Step 3: Run; expect failures. Step 4: Implement. Step 5: Run the whole suite.**
- [ ] **Step 6: Commit.** `fix: range-check the config; config errors stop the unit instead of looping; sandbox the unit`
- [ ] **Step 7 (bench, during Task 9 of the earlier plan):** confirm the service still reaches BlueZ over D-Bus with `ProtectSystem=strict` on the Pi. If it does not, remove that one line, note why in `docs/bench-setup.md`, and update `test_unit_is_sandboxed`.

### Task 11: Alert tuning and small clean-ups

**Files:** Modify `src/bluepowmon/alerts.py`, `src/bluepowmon/service.py`, `src/bluepowmon/controller.py`, `src/bluepowmon/drivers/renogy.py`. Test: matching test files.

**Interfaces:**
- Produces: `Context.cell_temp_rise_per_min: float | None` replaces `Context.cell_temp_1min_ago`. The service computes `(now_temp - prev_temp) / (gap_s / 60)` when the gap is inside `TEMP_RISE_WINDOW_S` and both temperatures are plausible, else `None`. `alerts.RISE` returns this field. Default `"temp_rising_hold_s"` becomes `120`.
- Produces: `ChargeController.set_limits(self, limits: ColdLimits) -> None`; `service.LIMITS_REFRESH_S = 86400` (cold limits re-read once a day; a failed re-read keeps the old limits; a changed value is logged at INFO and passed to `set_limits`).
- Produces: `RenogyCharger` reads the model registers once per instance and reuses the text.

- [ ] **Step 1: Failing tests**
  - `tests/test_service.py::test_temp_rise_is_per_minute`: 1.0 C over 120 s gives a rate of 0.5 and no `temp_rising`; 2.5 C over 60 s on two consecutive polls raises it; a single spike does not.
  - `tests/test_alerts.py::test_above_band_and_soc_falling_clear_on_leaving_storage`: each is active in storage; the first evaluation in travel mode emits `cleared`.
  - `tests/test_alerts.py::test_cold_blocked_long_message_without_soc`: with no battery reading the message reads `"Charging blocked by cold"` with no `"None%"`.
  - `tests/test_service.py::test_cold_limits_reread_daily` (replaces `test_cold_limits_read_only_once`): one read at start, a second after 86400 s; new limits reach the controller; a failing re-read leaves the old limits in force and the controller still steps.
  - `tests/test_renogy.py::test_model_read_once_per_instance`: two `read()` calls send three requests in total (model, live, live).
- [ ] **Step 2: Run; expect failures. Step 3: Implement.** For the two storage-only rules, change the clear condition to "the existing clear, or mode is not storage". `set_limits` only replaces `self._limits`; the cold latch is left as it is.
- [ ] **Step 4: Run the whole suite. Step 5: Commit.** `fix: per-minute temperature rise, storage-only alerts clear in travel, daily cold-limit refresh, model read once`

---

## Phase C: before publishing

### Task 12: Packaging, lint and CI

**Files:** Modify `pyproject.toml`, `uv.lock`; create `.github/workflows/ci.yml`; fix lint findings in `src/` and `tests/`.

- [ ] **Step 1:** In `pyproject.toml` replace the `wattcycle_ble` dependency and the `[tool.uv.sources]` table with a direct reference so plain `pip install .` works: `"wattcycle_ble @ git+https://github.com/qume/wattcycle_ble@624428dab56bf7f927581eb56a866e36333592f7"`, and add `[tool.hatch.metadata]` with `allow-direct-references = true`. Run `uv lock` and `uv sync`; `uv run pytest -q` passes.
- [ ] **Step 2:** Add `ruff` to the `dev` dependency group and a `[tool.ruff]` section: `line-length = 100`, `target-version = "py311"`, `[tool.ruff.lint] select = ["E", "F", "I", "UP", "B"]`. Run `uv run ruff check src tests` and fix what it reports (at the time of the review: one unsorted import block in `tests/test_wattcycle.py`, `asyncio.TimeoutError` in `drivers/renogy.py`, `timezone.utc` in `notify.py`, a call in a default argument in `drivers/fake.py`). Expected: `All checks passed!`
- [ ] **Step 3:** Create `.github/workflows/ci.yml`: on push and pull request; `ubuntu-latest`; matrix Python `3.11` and `3.13`; steps: checkout, `astral-sh/setup-uv`, `uv sync --python ${{ matrix.python }}`, `uv run ruff check src tests`, `uv run pytest -q`. (This is the first time the tests run on Linux; fix anything Windows-specific it shows.)
- [ ] **Step 4: Commit.** `chore: pip-installable dependency, ruff config, CI`

### Task 13: README and repository backup

**Files:** Modify `README.md`.

- [ ] **Step 1 (owner):** create a private remote repository and push `main`. The repository has no remote today, so this PC holds the only copy. `spike/FINDINGS.md` is git-ignored and has no backup at all until Task 9 step 1 of the earlier plan turns it into `docs/protocols.md`; do that step first or copy the file somewhere safe.
- [ ] **Step 2:** Expand `README.md` to these sections, in this order: what it does (two sentences); **Safety** (it switches a battery's charge path; no warranty; the cold rule in one sentence; writes are off until `allow_writes = true`); supported hardware (the battery and charger models the spec names, a Linux board with Bluetooth LE); install (link to `docs/bench-setup.md`); configuration (link to `config.example.toml`; say that the ntfy topic name is effectively a password and the config file should be readable only by root and the service user); running (`bluepowmon snapshot`, `bluepowmon run`, and that `snapshot` fails while the service holds the battery's single connection); recommended extras (a battery-backed clock module such as a DS3231, because a Pi has no clock of its own and timestamps are wrong after a power cut with no network); development (`uv sync`, `uv run pytest`); licence.
- [ ] **Step 3:** Check no identifiers slipped in: `git grep -n -i -E "([0-9a-f]{2}:){5}[0-9a-f]{2}" -- . ':!uv.lock'` prints only the `AA:BB:CC:DD:EE:0x` placeholders.
- [ ] **Step 4: Commit.** `docs: README for first publication`

---

## Considered and not planned

- **Minimum time between Charge MOS changes for the discharge guard.** A cycling load above 5 A could toggle Charge MOS each cycle, but delaying "off" would overshoot the 60% limit on a 60 A converter, and the guard already needs 10 minutes under 1 A to release. Revisit only if the bench or camper logs show frequent `guard_on` / `guard_off` pairs.
- **Persisting alert hold timers across restarts** (the 7-day `above_band` and 24-hour `cold_blocked_long` timers restart with the service). Restarts are rare; the cost is a later warning, never a missed urgent alert.
- **Collapsing stale raised/cleared pairs when a long offline backlog is delivered.** Cosmetic.
- **Muting or acknowledging repeated urgent pushes.** Belongs with the panel mute button (spec section 9), a later plan.
- **Remaining minor items in `docs/followups-core-service.md`** not named in a task above (driver typing against the Protocol, shared Renogy receive buffer, charger temperature plausibility, extra store tests, `alerts.py` length): leave on that list.
