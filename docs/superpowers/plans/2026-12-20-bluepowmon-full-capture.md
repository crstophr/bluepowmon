# bluepowmon full capture Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The service records everything the battery and the charger report: every live value, every switch and status bit, and every setting. Owner requirement, 2026-12-20: "capture absolutely everything from these devices, both stats, and state of switches, settings etc."

**Architecture:** Each poll keeps the library's full decode of the battery's two live data points plus their raw frames, and every charger live register, alongside the existing columns. Settings data points and register blocks are read at startup and daily into a `device_settings` table; a change in a real setting raises an INFO note. `snapshot --full` prints all of it with names and units where known.

**Tech Stack:** Python 3.11, asyncio, bleak, wattcycle_ble, sqlite3, pytest, uv.

**Spec:** docs/superpowers/specs/2026-12-20-bluepowmon-design.md (the service design), plus the owner requirement above and the bench findings below. docs/protocols.md is the protocol reference.

## Global Constraints

- Every constraint in the earlier plans applies. In particular: the only write frames ever sent to the battery are the two Charge MOS frames; nothing is ever written to the charger; the cold rule is never weakened; a confirmed command is never re-sent.
- New reads use read functions only (battery function `0x03`, charger Modbus function `03`) and only data points and registers the phone apps were seen reading: battery DP 1, 30, 50, 70, 140, 141, 146; charger `0x000C` (8), `0x0014` (2), `0x001F` (9), `0x0101` (37), `0xE001` (47), `0xE034` (5).
- Serial numbers and identity strings read from the devices go into the local database and the owner's terminal only. Never in committed files, test fixtures or docs; tests use made-up values (`TESTSERIAL01`). Device addresses in tests and docs are `AA:BB:CC:DD:EE:01` / `AA:BB:CC:DD:EE:02`.
- `read_cold_limits()` stays exactly as it is and stays its own call; nothing about the other settings may delay or block the cold limits or the controller.
- A failed settings read never blocks control or alerts and never raises internal_error.
- Any driver call added to a poll is counted in tests/test_deploy.py and the unit values follow.
- Existing columns, controller and alert behaviour are unchanged.
- Tests never touch Bluetooth or the network. After every task `uv run pytest -q` passes (473 at the start; the count only goes up) and `uv run ruff check src tests` is clean. One commit per task, message as given, ending with the repository's Co-Authored-By line.

## Review Focus

- An existing database from before this plan opens without losing rows, including one old enough to need the charger temperature rebuild (Task 1 and Task 2 tests).
- A settings data point that does not answer must not stop the others, the cold limits or control (Task 3 tests).
- The charger clock and live-looking values inside settings blocks change on every read and must not raise `settings_changed` (Task 3 tests).
- The first settings read after install has nothing to compare with and raises no note (Task 3 test).
- Unknown or short settings payloads print as raw hex in `snapshot --full` and never raise (Task 4 test).

### Bench findings, 2026-12-20 (raw dump compared with phone-app screenshots)

Charger (`0xE001` block, index = register - `0xE001`):

| Register | Raw | App label | Decoded |
|---|---|---|---|
| `0xE001` | 3000 | Max Charging Amps | 30 A (x0.01) |
| `0xE002` | 200 | (not shown) | battery capacity 200 Ah |
| `0xE003` | `0x0C0C` | (not shown) | system voltage 12 V / 12 V (assumed) |
| `0xE004` | 4 | Battery Type | Lithium |
| `0xE005` | 158 | Over Volts Protection | 15.8 V |
| `0xE006` | 154 | (not shown) | charge limit 15.4 V (assumed) |
| `0xE007` | 142 | Equalization Volts | 14.2 V (confirmed in the app after the settings change; the 14.4 V screenshot predates it) |
| `0xE008` | 142 | Boost Volts | 14.2 V |
| `0xE009` | 142 | Float Volts | 14.2 V |
| `0xE00A` | 133 | (not shown) | boost return 13.3 V (assumed) |
| `0xE00B` | 126 | Low Volts Recover | 12.6 V |
| `0xE00C` | 120 | Low Volts Warning | 12.0 V |
| `0xE00D` | 111 | Low Volts Disconnect | 11.1 V |
| `0xE00E` | 106 | (not shown) | discharge limit 10.6 V (assumed) |
| `0xE010` | 5 | (not shown) | over-discharge delay 5 s (assumed) |
| `0xE011` | 0 | Equalization Duration | 0 min |
| `0xE012` | 120 | Boost Duration | 120 min |
| `0xE013` | 28 | Equalization Interval | 28 days (confirmed in the app; it was 0 before the firmware update) |
| `0xE022`-`0xE027` | 2026,12,21,2,59,24 | (not shown) | charger clock; matched UTC at read time |
| `0xE038` | 700 | Low Solar Current Shutdown | 7 A (x0.01) |

Not yet located: "Lithium Activation" (on), "Total kWh Generated" (0). Live block: index 2 = `0x1819`, high byte 24 C = "DC-DC MPPT Temperature" (75.2 F), low byte 25 C = "Auxiliary Battery Temperature" (77 F), which confirms the driver's byte order; index 10/11 = 12.6/13.2 V (min/max battery voltage today); index 20 = 2 (working days). Registers 34-36 of a 37-register live read answer with 0.

Battery: DP 146 holds the firmware string the app shows (and the serial: keep out of the repo). DP 70 contains `0x0834` = 2100 and `0x4834` (2100 with flag `0x4000`), matching the app's 210 A charge current limit (x0.1 A). DP 50 contains `0x0C44` (314.0 Ah), mV values 3200/3500/2800/3400/3900/3200, and two `0x001E` (30) values, one of which may be the 30-minute Sleep Timeout. "Parallel Mode" (off) is shown by the app but not located; DP 30 (`00 01`) is a candidate. Three temperature sensors are reported (MOS, board, one cell).


Bench DP 1 payload (temperature limits; no identifiers), for Task 4 tests:
`0cd00d660bd60c9e0c9e0b720aaa0adc0a460abe0b0e0adc0d020d980c3a0cd00cd00b7209e20a46091a0a140b0e0a140e600e920d020e2e0e2e0b72`

## File structure

| File | Change |
|---|---|
| `src/bluepowmon/readings.py` | `BatteryReading.details`, `ChargerReading.registers` |
| `src/bluepowmon/drivers/wattcycle.py` | full decode into `details`; `read_settings()` |
| `src/bluepowmon/drivers/renogy.py` | 37-register live read into `registers`; `read_settings()` |
| `src/bluepowmon/drivers/__init__.py`, `drivers/fake.py` | protocol methods and fakes for `read_settings()` |
| `src/bluepowmon/store.py` | new columns with migration; `device_settings` table |
| `src/bluepowmon/service.py` | daily settings read, change notes |
| `src/bluepowmon/decode.py` (new) | names and units for known settings and live registers |
| `src/bluepowmon/cli.py` | `snapshot --full` |
| `deploy/bluepowmon.service`, `tests/test_deploy.py`, `src/bluepowmon/config.py` comment, `docs/bench-setup.md` | watchdog budget for two more driver calls |

---

### Task 1: Battery: every decoded value and the raw frames, every poll

**Files:** modify `src/bluepowmon/readings.py`, `src/bluepowmon/drivers/wattcycle.py`, `src/bluepowmon/store.py`; tests in `tests/test_wattcycle.py`, `tests/test_store.py`.

**Interfaces:**
- Produces: `BatteryReading.details: dict[str, Any]`, last field, `field(default_factory=dict)` (every existing constructor keeps working). Contents from the driver: `{"analog": dataclasses.asdict(aq), "warning": dataclasses.asdict(wi), "raw": {"140": "<hex of the full DP 140 reply frame>", "141": "<hex of the full DP 141 reply frame>"}}`.
- `to_reading(aq, wi, ts, raw: dict[str, str] | None = None) -> BatteryReading` fills `details`.
- Store: battery table gains `details TEXT` (nullable, JSON). `latest_battery()` returns `details` (`{}` when NULL).

- [ ] **Step 1: Failing tests.**
  - `test_to_reading_details_keep_every_library_field`: build `AnalogQuantity` / `WarningInfo` with three temperature sensors (`cell_temperatures=[23.6]`, `mos_temperature=23.7`, `pcb_temperature=24.2`), `balance_states=[False, True, False, False]`, `battery_mode=2`, `status_register_1=1`, `status_register_3=6`, `warning_register_2=4`; assert `r.details["analog"]["pcb_temperature"] == 24.2`, `r.details["warning"]["balance_states"] == [False, True, False, False]`, `r.details["warning"]["battery_mode"] == 2`, `r.details["warning"]["status_register_1"] == 1`, `r.details["warning"]["warning_register_2"] == 4`.
  - `test_read_records_raw_frames`: with the existing fake client in `tests/test_wattcycle.py`, `r.details["raw"]["140"]` and `["141"]` equal the hex of the reply frames the fake returned.
  - `test_battery_details_round_trip` (store): add a reading with `details={"warning": {"battery_mode": 2}}`; `latest_battery().details == {"warning": {"battery_mode": 2}}`.
  - `test_old_battery_table_gains_details_column`: create a database with the battery table as it is before this task (copy the current `CREATE TABLE battery` text into the test), insert one row, open `Store`; the row is still there and `latest_battery().details == {}`.
- [ ] **Step 2:** Run `uv run pytest tests/test_wattcycle.py tests/test_store.py -q`; the new tests fail.
- [ ] **Step 3: Implement.** Add the field; fill it in `read()` (keep each reply frame); in the store add the column to `_SCHEMA` and `_BATTERY_COLS`, and a migration `_add_column(db, table, column, decl)` that runs `ALTER TABLE ... ADD COLUMN` when `PRAGMA table_info` lacks the column (Task 2 reuses it). Controller and alerts are not touched.
- [ ] **Step 4:** `uv run pytest -q` and `uv run ruff check src tests` pass.
- [ ] **Step 5: Commit** `feat: record every battery value and status bit each poll`

### Task 2: Charger: every live register, every poll

**Files:** modify `src/bluepowmon/readings.py`, `src/bluepowmon/drivers/renogy.py`, `src/bluepowmon/store.py`; tests in `tests/test_renogy.py`, `tests/test_store.py`.

**Interfaces:**
- Consumes: `_add_column` from Task 1.
- Produces: `ChargerReading.registers: tuple[int, ...] = ()`, last field: every register of the live block. `_LIVE_COUNT = 37` (all 37 answered on the bench); `to_charger_reading(regs, model, ts)` sets `registers=tuple(regs)` and still requires at least 34 registers (`_LIVE_MIN = 34`), so a 34-register reply still decodes.
- Store: charger table gains `registers TEXT` (JSON list); `latest_charger()` returns a tuple (`()` when NULL).

- [ ] **Step 1: Failing tests.**
  - `test_live_read_asks_for_37_registers`: the request frame the driver writes is `build_read(0x60, 0x0101, 37)`.
  - `test_registers_kept`: `to_charger_reading(list(range(37)), "M", 1.0).registers == tuple(range(37))`; with 34 registers it still decodes and keeps 34.
  - `test_charger_registers_round_trip` (store).
  - `test_temps_rebuild_on_a_table_without_registers`: a database with the oldest charger table (NOT NULL temperatures, no `registers` column) and one row opens; the row survives, temperatures are nullable, `latest_charger().registers == ()`.
- [ ] **Step 2:** Run the two test files; the new tests fail.
- [ ] **Step 3: Implement.** Define the charger table's columns once and build both the `_SCHEMA` entry and the rebuild DDL from it (removes the duplicate definition noted in docs/followups-core-service.md). The temperature rebuild copies only the columns the old table has (intersection of `PRAGMA table_info` names with the new column list). Run the temperature rebuild before `_add_column`. `latest_charger()` converts the JSON column before building the dataclass.
- [ ] **Step 4:** `uv run pytest -q`, ruff clean.
- [ ] **Step 5: Commit** `feat: record every charger register each poll`

### Task 3: Settings snapshots, daily, with change notes

**Files:** modify `src/bluepowmon/drivers/__init__.py`, `drivers/wattcycle.py`, `drivers/renogy.py`, `drivers/fake.py`, `store.py`, `service.py`, `deploy/bluepowmon.service`, `tests/test_deploy.py`, `src/bluepowmon/config.py` (budget comment only), `docs/bench-setup.md` (unit timings if quoted); tests in `tests/test_wattcycle.py`, `tests/test_renogy.py`, `tests/test_store.py`, `tests/test_service.py`, `tests/test_deploy.py`.

**Interfaces:**
- `BatteryDriver.read_settings() -> dict[int, bytes]`: data point -> payload, for `BATTERY_SETTINGS_DPS = (1, 30, 50, 70, 146)`, one connection, each a function `0x03` read frame (same layout as the existing DP 1 frame), each reply validated with `_payload`. A data point with no valid reply is left out (logged at WARNING); `DriverError` only if none answers. `read_cold_limits()` is unchanged and stays a separate call: the cold rule must not depend on the other data points.
- `ChargerDriver.read_settings() -> dict[int, list[int]]`: start register -> registers, for `CHARGER_SETTINGS_BLOCKS = ((0x000C, 8), (0x0014, 2), (0x001F, 9), (0xE001, 47), (0xE034, 5))` (`0xE003` x 27 lies inside `0xE001` x 47). Same omission rule.
- Fakes: `FakeBattery(..., settings: dict[int, bytes] | None = None, settings_failures: int = 0)`, `FakeCharger(..., settings: dict[int, list[int]] | None = None, settings_failures: int = 0)`; defaults return a small fixed dict; `settings_reads` counter.
- Store: `device_settings(ts REAL NOT NULL, device TEXT NOT NULL, address INTEGER NOT NULL, raw TEXT NOT NULL, PRIMARY KEY (device, address, ts))`; `add_settings(ts: float, device: str, values: dict[int, str]) -> None` (hex strings, one transaction); `latest_settings(device: str) -> dict[int, str]` (newest row per address). Not pruned (about ten rows a day).
- Service: `SETTINGS_REFRESH_S = 86400`, `SETTINGS_RETRY_S = 3600`, tracked per device. In `poll_once`, after the cold limits and before the battery read: if due, read battery settings, then charger settings (if the charger is enabled), each through `_bounded`. A failure is logged, sets that device's retry time, is not a counted stage (no internal_error) and never affects control or alerts. On success: compare with `latest_settings(device)`, store the new values, and for each watched address whose value differs from a previously stored one, add an INFO `AlertEvent(wall, key="settings_changed", tier=Tier.INFO, kind="note", message=f"{device} setting {address:#06x} changed")` to this poll's events. Watched: battery DP 1 and DP 70; charger `0x000C`, `0x0014`, `0xE001` and `0xE034`. For `0xE001` the comparison ignores the charger clock, registers `0xE022` to `0xE027` (block indices 33 to 38). Battery DP 30, 50 and 146 and charger `0x001F` are stored but not watched (DP 50 appears to carry live values).
- Budget: worst poll is now cold limits, two settings reads, battery, charger, one write: `POLL_WORST_S = 6 * DRIVER_TIMEOUT_S + (DIRECT_SENDS_PER_POLL + 2) * HTTP_REQUEST_S` = 360 s. Unit: `WatchdogSec=480` (> 110 + 360), `TimeoutStartSec=360`, `TimeoutStopSec=600` (>= 360 + 220).

- [ ] **Step 1: Failing driver tests.** `test_battery_read_settings_reads_each_dp` (frames written are the function-3 reads for 1, 30, 50, 70, 146; result maps each to its payload); `test_battery_read_settings_skips_a_silent_dp` (fake returns None for DP 30: result lacks 30, has the rest); `test_battery_read_settings_all_silent_raises`; `test_battery_read_settings_writes_only_read_frames` (every frame written has function byte `0x03`); the same three for the charger (`test_charger_read_settings_*`, every frame written has function `0x03`).
- [ ] **Step 2: Failing store tests.** `test_settings_round_trip`, `test_latest_settings_is_newest_per_address`, `test_old_database_gets_settings_table`.
- [ ] **Step 3: Failing service tests** (use the existing helpers in `tests/test_service.py`):
  - `test_settings_read_at_start_and_daily`: first poll reads both; a poll 1 h later does not; one after `SETTINGS_REFRESH_S` does.
  - `test_first_settings_read_raises_no_note`.
  - `test_changed_setting_raises_info_note`: second read with DP 70 changed -> one `settings_changed` INFO note naming `battery` and `0x0046`.
  - `test_charger_clock_change_is_not_a_settings_change`: `0xE001` block differs only at indices 33 to 38 -> no note.
  - `test_unwatched_change_is_stored_without_note`: DP 50 changes -> stored, no note.
  - `test_settings_failure_does_not_block_control_or_count`: `settings_failures=5` on the battery: cold limits are read, the controller steps, no internal_error after 5 polls, retry not before `SETTINGS_RETRY_S`.
- [ ] **Step 4:** Update `tests/test_deploy.py` (`POLL_WORST_S` counts 6 driver calls; comment lists the two settings reads); it fails against the unit.
- [ ] **Step 5: Implement** drivers, fakes, store, service; then the unit values above; the comment in `config.py` naming the budget (270 -> 360, 420 -> 480); `docs/bench-setup.md` if it quotes the timings.
- [ ] **Step 6:** `uv run pytest -q`, ruff clean.
- [ ] **Step 7: Commit** `feat: daily settings snapshots for battery and charger`

### Task 4: `snapshot --full` shows everything, named where known

**Files:** create `src/bluepowmon/decode.py`; modify `src/bluepowmon/cli.py`; tests in `tests/test_decode.py` (new), `tests/test_cli.py` (new, or the existing CLI tests if any).

**Interfaces:**
- `decode_battery_settings(settings: dict[int, bytes]) -> list[tuple[str, str]]` and `decode_charger_settings(settings: dict[int, list[int]]) -> list[tuple[str, str]]`: (label, value) rows. Known items get a name and unit, using the "Bench findings" table above: charger `0xE001` 30 A (x0.01 A), `0xE002` Ah, `0xE004` battery type (1 to 4 by number; 4 = "lithium"), voltages x0.1 V for `0xE005` to `0xE00E`, `0xE010` s, `0xE011`/`0xE012` min, `0xE013` days, clock `0xE022`-`0xE027` as `YYYY-MM-DD hh:mm:ss`, `0xE038` A (x0.01); model (ASCII), software version (`[1, 515]` -> "1.2.3": high/low bytes of the second register), serial (ASCII). Battery DP 1: five items as trip/recover in C ((raw - 2730) / 10); DP 70: the four voltage items (cell values in V from mV, pack values x0.01 V); DP 146: ASCII strings split on NUL/space padding. Everything else: one row per item with its raw hex. Unknown never raises.
- `decode_charger_live(registers: tuple[int, ...]) -> list[tuple[str, str]]`: index 10/11 min/max battery voltage today (x0.1 V), index 20 working days, plus raw rows for the rest.
- CLI: `bluepowmon snapshot --config PATH [--full]`. Without `--full` output is unchanged. With it: each reading (including `details` / `registers`, decoded rows for the charger live block), then the settings of each device (`read_settings()`), decoded. A failed settings read prints an error to stderr and exit status 1, like a failed read.

- [ ] **Step 1: Failing tests.** Use the bench values (no identifiers: model `RBC30D1S-G5` is a product name and may appear; serial and battery strings use made-up values like `TESTSERIAL01`): `test_charger_settings_named` (rows include `("max charging current", "30.00 A")`, `("battery type", "lithium")`, `("boost voltage", "14.2 V")`, `("equalization interval", "28 days")`, `("low solar current shutdown", "7.00 A")`, `("clock", "2026-12-21 02:59:24")`); `test_software_version` (`[1, 515]` -> `"1.2.3"`); `test_battery_dp1_items` (bench DP 1 payload bytes from the plan's dump, written into the test as hex: charge low trip `0.0 C` recover `2.0 C`, charge high `55.0 C` / `50.0 C`); `test_unknown_settings_are_raw_hex`; `test_snapshot_full_prints_settings` (CLI with fake drivers patched into `build_drivers`; output contains `max charging current`); `test_snapshot_without_full_unchanged`.
- [ ] **Step 2:** Run; fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** `uv run pytest -q`, ruff clean.
- [ ] **Step 5: Commit** `feat: snapshot --full prints every value and setting`

### Task 5: Docs

**Files:** `README.md`, `docs/protocols.md`, `docs/followups-core-service.md`.

- [ ] **Step 1:** README: what is recorded (every poll; daily settings), `snapshot --full`, the `settings_changed` note. docs/protocols.md: the bench findings above (identifiers replaced), DP 50/70 partial decodes, charger settings map and clock register, live registers 10, 11, 20, the 37-register read. docs/followups-core-service.md: close the duplicated charger table definition; list as open "Parallel Mode, Lithium Activation, Total kWh not located".
- [ ] **Step 2:** `git grep` for the battery MAC prefix, its advertised name, the charger serial prefix and the BT-2 address/name (terms supplied by the controller) prints nothing.
- [ ] **Step 3: Commit** `docs: full capture`
