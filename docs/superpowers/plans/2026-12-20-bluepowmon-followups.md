# bluepowmon Follow-ups Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the items in `docs/followups-core-service.md` that need no Raspberry Pi and no real battery, so that only bench checks remain before the 48-hour run and the camper install.

**Architecture:** No structural change. Each task is a contained change with its own tests.

**Spec:** `docs/superpowers/specs/2026-12-20-bluepowmon-design.md`. Earlier plans: `docs/superpowers/plans/2026-12-20-bluepowmon-core-service.md` and `docs/superpowers/plans/2026-12-20-bluepowmon-review-fixes.md`; both Global Constraints sections apply in full.

## Global Constraints

- Every constraint in both earlier plans applies. In particular: the only frames ever written to the battery are the two Charge MOS frames; the cold rule is never weakened; a confirmed command is never re-sent; nothing may cause "Charge MOS on" to be sent in a case where it is not sent at the start of this plan, except where a task says so explicitly.
- Tests never touch Bluetooth or the network; use the fakes and the existing test helpers.
- After every task `uv run pytest -q` passes (441 at the start; the count only goes up) and `uv run ruff check src tests` is clean.
- One commit per task, message as given. Each task updates `docs/followups-core-service.md` for the items it closes, in the same commit.
- Unit timing constants in `deploy/bluepowmon.service` stay pinned by `tests/test_deploy.py`; a task that adds HTTP or driver calls to a poll updates the budget there and the unit values the tests then require.

---

### Task 1: Alert hold timers count only fresh readings

**Problem:** a reading that is not refreshed (battery busy, phone app connected) is passed to the alert engine for up to `temp_max_age_s` (300 s), so hold timers keep advancing on one old sample. Review-fixes Review Focus 1 asks that the hold timer must not advance on frozen data.

**Files:** `src/bluepowmon/service.py` (`_context`), tests in `tests/test_service.py`.

- Behaviour: `Context.battery` is the latest reading only when it was obtained in this poll; otherwise `None` (hold timers pause, active alerts hold, per review-fixes Task 1). Same for `Context.charger` with the charger reading. `battery_age_s` / `charger_age_s` are unchanged. The controller is not affected (it keeps its own 300 s rule).
- [ ] Failing tests: `test_hold_does_not_advance_on_unrefreshed_reading` (max cell 3.66 V once, then 4 failed polls 60 s apart, then 3.66 V readings: `cell_high` hold counts only time covered by a fresh sample: the engine credits up to the first missed poll, so it needs 840 s in the test); `test_shutdown_and_verify_polls_unaffected` (a verify poll 15 s after a fresh reading still passes a fresh reading).
- [ ] Implement, run the suite. Commit: `fix: alert hold timers advance only on fresh readings`

### Task 2: Controller edge cases

**Files:** `src/bluepowmon/controller.py`, `tests/test_controller.py`.

- `write_undelivered`: clear `_undelivered_since` when charging is cold-blocked (rule 3: nothing is being sent) and on `confirm_sent(delivered=True)`. A delivered send returns the retry interval to `write_retry_s`; this is never more often than at the start of the review-fixes plan.
- Back-off after `write_failed`: advance `_failed_resends` only when the re-send was delivered (an undelivered one leaves the exponent alone).
- Calibration clock guards: while calibrating, skip the start reset and the time limit when `wall < MIN_PLAUSIBLE_WALL`; when `last_calibration` is later than `wall` (clock went back), set it to `wall`.
- [ ] Failing tests for each bullet. Implement, run the suite. Commit: `fix: controller clears write_undelivered when nothing is sent, back-off counts delivered re-sends, calibration clock guards`

### Task 3: Poll budget and retry pacing

**Files:** `src/bluepowmon/service.py`, `src/bluepowmon/config.py`, `config.example.toml`, `.gitignore`, `tests/test_service.py`, `tests/test_config.py`, `tests/test_deploy.py`, `deploy/bluepowmon.service`.

- Direct sends while the database is failing: at most `DIRECT_SENDS_PER_POLL = 1` per poll, urgent before warning, oldest first; events not sent stay in `_unqueued` and are eligible for a direct send on later polls (still removed once delivered). Count that one request in `POLL_WORST_S` and raise the unit values the deploy tests then require.
- Daily cold-limit re-read: after a failed re-read, wait `LIMITS_RETRY_S = 3600` before the next attempt (old limits stay in force). The initial read is unchanged (every poll until obtained).
- Config: reject `notify.deadman_fail_after_s < notify.deadman_interval_s` (a drop must be visible to at least one ping).
- `.gitignore`: add `/python/` (bench-setup installs the fallback interpreter in `/opt/bluepowmon/python`).
- [ ] Failing tests for each. Implement, run the suite. Commit: `fix: one direct send per poll inside the watchdog budget, hourly cold-limit retry, dead-man window check`

### Task 4: Driver hardening

**Files:** `src/bluepowmon/drivers/renogy.py`, `src/bluepowmon/drivers/wattcycle.py`, `src/bluepowmon/drivers/fake.py`, `src/bluepowmon/readings.py` if needed, matching tests.

- Charger temperatures outside -40..100 C become `None` (`ChargerReading.controller_temp_c` / `battery_temp_c` become `int | None`); every consumer (store, alerts `charger_hot`, CLI output) handles `None`.
- `WattcycleBattery`, `RenogyCharger`, `FakeBattery`, `FakeCharger` declared against the `BatteryDriver` / `ChargerDriver` protocols (explicit subclassing or a typing check in tests).
- Replace `assert` statements in production code (`drivers/fake.py`, `store.py`) with explicit checks.
- Tests: Renogy frame with trailing bytes, short register list, model text with invalid bytes (`errors="replace"`).
- [ ] Failing tests first. Implement, run the suite. Commit: `fix: charger temperature plausibility, drivers typed against their protocols, no asserts in production code`

### Task 5: Store and config hygiene

**Files:** `src/bluepowmon/store.py`, `src/bluepowmon/config.py`, `tests/test_store.py`, `tests/test_config.py`.

- `ChargerReading` built from named columns, not `*row`.
- Store tests: prune cutoff boundary, `keep_days`, duplicate timestamps; tests use public methods instead of `store._db` where a public method exists.
- `tests/test_config.py` loads `config.example.toml` relative to the repository root, not the working directory.
- `_TOP_LEVEL` derived from the `Config` dataclass fields.
- [ ] Tests first where behaviour is pinned. Implement, run the suite. Commit: `chore: store and config hygiene`

### Task 6: Scrub identifiers from the plan text

**Files:** `docs/superpowers/plans/2026-12-20-bluepowmon-core-service.md`.

- The Task 9 step 1 check quotes partial identifiers of the owner's devices. Replace the literal pattern with a description ("grep docs/ for the battery's MAC prefix, its advertised name and the charger serial prefix, taken from the private notes") so the committed text carries none of them. Git history still contains them: note this for the owner (rewriting history is the owner's decision).
- [ ] Check: `git grep` for each of the three removed terms prints nothing (the controller supplies the terms; they must not be written into any committed file, this one included). Commit: `docs: remove device identifiers from the plan text`
