# bluepowmon Core Service Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A single Python service that polls the WattCycle battery and Renogy charger over BLE, stores readings, holds 50-60% charge in storage mode by switching the battery's Charge MOS, and sends alerts by ntfy with a dead-man ping; proven on the bench Pi 2.

**Architecture:** One asyncio process. Device drivers return plain typed readings; a pure-logic charge controller and alert engine consume them and are tested without Bluetooth; a thin service loop wires drivers, store, controller, alert engine and notifiers together.

**Tech Stack:** Python 3.11+, `uv`, `bleak`, `wattcycle_ble` (git dependency pinned to commit `624428dab56bf7f927581eb56a866e36333592f7` of `https://github.com/qume/wattcycle_ble`), `httpx`, stdlib `sqlite3` and `tomllib`, `pytest` + `pytest-asyncio`, systemd.

**Spec:** `docs/superpowers/specs/2026-12-20-bluepowmon-design.md` (sections 5, 6, 7, 10, 11, 12; build order steps 1-3). Protocol facts: `spike/FINDINGS.md`.

**Out of this plan (later plans):** Home Assistant forwarding and backfill (spec 8), panel hardware and GPIO (spec 9), Pi Zero 2 W migration and power tuning. Until the panel exists, mode comes from config.

## Global Constraints

- Licence MIT. No dependency under GPL. Do not import or copy from `vendor-ref/` or `spike/`.
- The only frames the service may ever write to the battery are these two, as literal constants:
  - Charge MOS off: `1e 00 01 06 00 82 00 01 00 1e b2 0d`
  - Charge MOS on: `1e 00 01 06 00 82 00 01 01 de 73 0d`
- The Renogy driver sends Modbus function `03` (read) only.
- **Cold rule:** never send "Charge MOS on" while cell temperature is below the battery's charge low-temperature trip value, has not yet risen to the recover value after being below trip, or is unknown or older than 300 s. Never send "off" because of cold.
- Never re-send a Charge MOS command that is already confirmed.
- Nothing device-specific or secret in the repo: MAC addresses, names, serials, topics, URLs and tokens live in the config file. Tests and docs use `AA:BB:CC:DD:EE:01` / `AA:BB:CC:DD:EE:02`.
- `.gitignore` must exclude `captures/`, `vendor-ref/`, `spike/`, `*.db`, `config.toml` before the first commit.
- Timers and ages use a monotonic clock; stored timestamps use wall-clock UTC seconds.
- All thresholds come from config with the spec's defaults.
- Real-battery steps (Task 9) are run with the owner informed; unit tests never touch Bluetooth.

## Review Focus

1. Phone app is connected, so the battery is not advertising: the poll fails cleanly, the service keeps running, and no alert fires before 30 minutes. (Task 8)
2. A truncated or corrupted BLE reply (bad CRC, short frame, wrong function byte): the reading is discarded, never parsed into plausible-looking wrong values. (Tasks 2, 3)
3. A nonsense temperature (raw 0 = -273 C, or outside -40..100 C): treated as unknown, so the cold rule blocks "on". (Tasks 2, 5)
4. The Pi boots with the wrong date and NTP later jumps the clock by years: hold timers, repeats and the cold-rule age check are unaffected. (Tasks 5, 6)
5. The service restarts while Charge MOS is commanded off: it resumes from the saved state and sends nothing if the battery already matches. (Tasks 5, 8)

## File Structure

```
pyproject.toml  LICENSE  README.md  .gitignore  config.example.toml
src/bluepowmon/
  config.py            load and validate TOML into dataclasses
  readings.py          BatteryReading, ChargerReading
  drivers/wattcycle.py battery: read snapshot, read cold limits, set Charge MOS
  drivers/renogy.py    charger: Modbus-over-BLE read snapshot
  drivers/fake.py      scripted drivers for tests and PC runs
  store.py             SQLite: readings, key-value state, alert outbox, history queries
  controller.py        charge controller (pure logic)
  alerts.py            alert rules and engine (pure logic)
  notify.py            ntfy notifier, log notifier, dead-man ping, outbox delivery
  service.py           poll loop wiring everything
  cli.py               `bluepowmon run|snapshot`
deploy/bluepowmon.service
docs/protocols.md
tests/  (one test file per module, same names)
```

---

### Task 1: Repository, packaging and config

**Files:** Create `.gitignore`, `LICENSE`, `README.md`, `pyproject.toml`, `config.example.toml`, `src/bluepowmon/__init__.py`, `src/bluepowmon/config.py`, `tests/test_config.py`.

**Interfaces — Produces:**
```python
@dataclass(frozen=True)
class DeviceConfig: address: str; enabled: bool = True
@dataclass(frozen=True)
class ControlConfig:
    mode: str = "travel"            # "storage" | "travel"
    low_soc: int = 50; high_soc: int = 60
    calibration_days: int = 30      # 0 disables
    shore_power_in_storage: bool = True
    discharge_guard_a: float = 5.0; discharge_guard_hold_s: int = 30
    discharge_release_a: float = 1.0; discharge_release_s: int = 600
    temp_max_age_s: int = 300; write_attempts: int = 3; write_retry_s: int = 15
    allow_writes: bool = False      # master switch; False = log what would be sent
@dataclass(frozen=True)
class PollConfig: interval_s: int = 60; verify_interval_s: int = 15
@dataclass(frozen=True)
class NotifyConfig:
    ntfy_url: str = ""; ntfy_token: str = ""; deadman_url: str = ""
    deadman_interval_s: int = 300; urgent_repeat_s: int = 1800
@dataclass(frozen=True)
class Config:
    battery: DeviceConfig; charger: DeviceConfig; control: ControlConfig
    poll: PollConfig; notify: NotifyConfig
    alerts: dict[str, float]        # threshold overrides by name, see Task 6
    db_path: str = "/var/lib/bluepowmon/bluepowmon.db"
def load_config(path: str | Path) -> Config   # raises ConfigError with the offending key
```

- [ ] **Step 1:** `git init`; write `.gitignore` with the entries in Global Constraints plus `.venv/`, `__pycache__/`, `.pytest_cache/`. Run `git status --short` and confirm `captures/`, `spike/`, `vendor-ref/` do not appear.
- [ ] **Step 2:** Write `pyproject.toml` (package `bluepowmon`, `src` layout, dependencies from Tech Stack, script `bluepowmon = "bluepowmon.cli:main"`, pytest `asyncio_mode = "auto"`), MIT `LICENSE`, and `README.md` containing the sentence: "This software switches a battery's charging path on and off. It comes with no warranty; use it at your own risk."
- [ ] **Step 3:** Write failing tests in `tests/test_config.py`:
```python
def test_example_config_loads():
    cfg = load_config("config.example.toml")
    assert cfg.control.low_soc == 50 and cfg.control.high_soc == 60
    assert cfg.control.allow_writes is False
    assert cfg.battery.address == "AA:BB:CC:DD:EE:01"
def test_unknown_key_rejected(tmp_path): ...      # ConfigError names the key
def test_low_must_be_below_high(tmp_path): ...    # low_soc=60, high_soc=50 -> ConfigError
def test_bad_mode_rejected(tmp_path): ...         # mode="parked" -> ConfigError
```
- [ ] **Step 4:** Run `uv run pytest tests/test_config.py -v`; expect failures (module missing).
- [ ] **Step 5:** Implement `config.py` and `config.example.toml` (placeholders only). Run tests; expect PASS.
- [ ] **Step 6:** Commit: `chore: project scaffold and config loading`.

### Task 2: Readings and the WattCycle driver

**Files:** Create `src/bluepowmon/readings.py`, `src/bluepowmon/drivers/__init__.py`, `src/bluepowmon/drivers/wattcycle.py`, `tests/test_wattcycle.py`.

**Interfaces — Produces:**
```python
@dataclass(frozen=True)
class BatteryReading:
    ts: float; soc: int; voltage: float
    current: float                       # amps, positive = into the battery
    cell_voltages: tuple[float, ...]
    cell_temp_c: float | None            # lowest cell sensor; None if implausible
    mos_temp_c: float | None; pcb_temp_c: float | None
    remaining_ah: float; full_ah: float; design_ah: float; cycles: int
    charge_mos_on: bool; discharge_mos_on: bool
    protections: tuple[str, ...]; faults: tuple[str, ...]; warnings: tuple[str, ...]
@dataclass(frozen=True)
class ColdLimits: trip_c: float; recover_c: float

CHARGE_MOS_OFF: bytes; CHARGE_MOS_ON: bytes; WRITE_ACK: bytes   # ack = 7e 00 01 06 00 82 00 00 5a ef 0d
class DriverError(Exception)
class BatteryDriver(Protocol):
    async def read(self) -> BatteryReading            # raises DriverError
    async def read_cold_limits(self) -> ColdLimits    # raises DriverError
    async def set_charge_mos(self, on: bool) -> None  # raises DriverError if no ack
class WattcycleBattery(BatteryDriver):
    def __init__(self, address: str, clock: Callable[[], float] = time.time)
def parse_cold_limits(dp1_payload: bytes) -> ColdLimits
def to_reading(aq: AnalogQuantity, wi: WarningInfo, ts: float) -> BatteryReading
```
Each driver call opens a connection, sets `frame_head = 0x1E`, does its work and disconnects (the battery allows one connection at a time). Status register 3: bit `0x02` = charge MOS on, `0x04` = discharge MOS on. Temperatures outside -40..100 C become `None`. Cold limits come from data point 1 (read frame `1e 00 01 03 00 01 00 00 9a d4 0d`): each item is six big-endian 16-bit values (value, max, min, recover, recover max, recover min) in deci-Kelvin, `C = (raw - 2730) / 10`; "charge low temp" is the second item (verified values: trip 0 C, recover 2 C). The library's current sign is unverified: put the normalisation in one function `_normalise_current` with a module constant `CURRENT_SIGN = 1`, to be confirmed in Task 9.

- [ ] **Step 1:** Write failing tests:
```python
def test_frames_are_the_captured_bytes():
    assert CHARGE_MOS_OFF.hex(" ") == "1e 00 01 06 00 82 00 01 00 1e b2 0d"
    assert CHARGE_MOS_ON.hex(" ")  == "1e 00 01 06 00 82 00 01 01 de 73 0d"
def test_status_bits():            # reg3=6 -> both on; reg3=4 -> charge off, discharge on
def test_implausible_temp_is_none():   # cell temp -273.0 -> cell_temp_c is None
def test_lowest_cell_temp_used():
DP1 = bytes.fromhex("0cd0 0d66 0bd6 0c9e 0c9e 0b72  0aaa 0adc 0a46 0abe 0b0e 0adc  0d02 0d98 0c3a 0cd0 0cd0 0b72"
                    "  09e2 0a46 091a 0a14 0b0e 0a14  0e60 0e92 0d02 0e2e 0e2e 0b72")   # captured payload, 60 bytes
def test_parse_cold_limits():      # parse_cold_limits(DP1) == ColdLimits(0.0, 2.0)
def test_parse_cold_limits_short_payload_raises():   # DriverError
async def test_set_charge_mos_requires_ack():        # stub client returns None -> DriverError
async def test_set_charge_mos_rejects_bad_ack():     # returns 86-error frame -> DriverError
async def test_read_rejects_missing_warning_info():  # library returns None -> DriverError
```
Use a stub in place of `WattcycleClient` (inject via a `client_factory` parameter defaulting to the real class).
- [ ] **Step 2:** Run `uv run pytest tests/test_wattcycle.py -v`; expect FAIL.
- [ ] **Step 3:** Implement `readings.py` and `drivers/wattcycle.py`. `set_charge_mos` sends exactly one of the two constants via `client.send_command` and requires the reply to equal `WRITE_ACK`.
- [ ] **Step 4:** Run tests; expect PASS.
- [ ] **Step 5:** Commit: `feat: WattCycle driver with Charge MOS control`.

### Task 3: Renogy driver

**Files:** Create `src/bluepowmon/drivers/renogy.py`, `tests/test_renogy.py`. Modify `src/bluepowmon/readings.py`.

**Interfaces — Produces:**
```python
@dataclass(frozen=True)
class ChargerReading:
    ts: float; battery_voltage: float; charge_current: float
    controller_temp_c: int; battery_temp_c: int
    alternator_voltage: float; alternator_current: float
    pv_voltage: float; pv_current: float
    charging_state: int; fault_bits: int; model: str
class ChargerDriver(Protocol):
    async def read(self) -> ChargerReading     # raises DriverError
class RenogyCharger(ChargerDriver):
    def __init__(self, address: str, device_id: int = 0x60, clock=time.time)
def modbus_crc(data: bytes) -> bytes           # 2 bytes, low byte first
def build_read(device_id: int, register: int, count: int) -> bytes
def parse_read_reply(frame: bytes, device_id: int, count: int) -> list[int]   # raises DriverError
def to_charger_reading(regs: list[int], model: str, ts: float) -> ChargerReading
```
BLE: write characteristic `0000ffd1-0000-1000-8000-00805f9b34fb` (write without response), notify `0000fff1-0000-1000-8000-00805f9b34fb`; replies may span several notifications, so collect until `3 + 2*count + 2` bytes. Reads: model = register `0x000C` x 8 (ASCII, strip spaces); live block = register `0x0101` x `0x22`. Field map, index into the live block: `[0]` battery V x0.1; `[1]` charge current x0.01; `[2]` high byte controller C, low byte battery C (bit 7 = negative); `[3]` alternator V x0.1; `[4]` alternator A x0.01; `[6]` PV V x0.1; `[7]` PV A x0.01; `[10]`/`[11]` min/max battery V today x0.1 (not stored); `[31]` charging state (low byte); `[32]` fault bits. Only `[0]` and `[2]` are verified against the bench unit; mark the others `# unverified until an input is connected` in code.

- [ ] **Step 1:** Write failing tests using captured frames:
```python
def test_build_read_matches_capture():
    assert build_read(0x60, 0x0101, 0x22).hex(" ") == "60 03 01 01 00 22 9d 9e"
    assert build_read(0x60, 0x000C, 8).hex(" ") == "60 03 00 0c 00 08 8c 7e"
LIVE = bytes.fromhex("60 03 44 00 84 00 00 18 19" + " 00 00"*7 + " 00 7e 00 84" + " 00 00"*8 + " 00 01" + " 00 00"*13 + " d6 5d")   # CRC verified
def test_parse_live_block():
    regs = parse_read_reply(LIVE, 0x60, 0x22)
    r = to_charger_reading(regs, "RBC30D1S-G5", 0.0)
    assert r.battery_voltage == 13.2 and r.controller_temp_c == 24 and r.battery_temp_c == 25
def test_model_reply():      # "60 03 10 52 42 43 33 30 44 31 53 2d 47 35 20 20 20 20 20 e5 fc" -> "RBC30D1S-G5"
def test_bad_crc_raises(): def test_short_frame_raises(): def test_wrong_device_id_raises():
def test_exception_reply_raises():     # function byte 0x83
def test_negative_temperature():       # byte 0x85 -> -5
```
- [ ] **Step 2:** Run; expect FAIL. **Step 3:** Implement. **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit: `feat: Renogy DC-DC charger read driver`.

### Task 4: Store

**Files:** Create `src/bluepowmon/store.py`, `tests/test_store.py`.

**Interfaces — Produces:**
```python
class Store:
    def __init__(self, path: str)                 # ":memory:" allowed; WAL mode; creates schema
    def add_battery(self, r: BatteryReading) -> None
    def add_charger(self, r: ChargerReading) -> None
    def get_state(self, key: str) -> str | None
    def set_state(self, key: str, value: str) -> None
    def soc_at_or_before(self, ts: float) -> int | None
    def cell_temp_at_or_before(self, ts: float) -> float | None
    def max_full_ah(self) -> float | None
    def outbox_add(self, event_json: str) -> int
    def outbox_pending(self, limit: int = 50) -> list[tuple[int, str]]
    def outbox_done(self, row_id: int) -> None
    def prune(self, now: float, keep_days: int = 90) -> None   # rolls older rows into hourly summaries
    def close(self) -> None
```
- [ ] **Step 1:** Write failing tests: round-trip of both reading types; state get/set and overwrite; `soc_at_or_before` returns the nearest earlier row and `None` when there is none; outbox add / pending order / done; `prune` keeps rows newer than 90 days, removes older ones and leaves one hourly summary row per hour; reopening a file database keeps state.
- [ ] **Step 2:** Run; expect FAIL. **Step 3:** Implement with stdlib `sqlite3`. **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit: `feat: SQLite store for readings, state and alert outbox`.

### Task 5: Charge controller

**Files:** Create `src/bluepowmon/controller.py`, `tests/test_controller.py`.

**Interfaces — Consumes:** `BatteryReading`, `ColdLimits`, `ControlConfig`. **Produces:**
```python
class Mode(Enum): STORAGE = "storage"; TRAVEL = "travel"
class Command(Enum): NONE = 0; CHARGE_ON = 1; CHARGE_OFF = 2
@dataclass(frozen=True)
class Decision:
    command: Command
    wanted_on: bool | None        # None = no opinion (no usable data)
    cold_blocked: bool            # wanted on, but the cold rule forbids sending it
    self_protecting: bool         # battery reports charge off with a protection flag while on is wanted
    guard_active: bool; calibrating: bool
    write_failed: bool            # attempts exhausted with no protection active
    events: tuple[str, ...]       # "mode_changed", "charge_on_sent", "charge_off_sent", "guard_on", "calibration_start", "calibration_done", ...
class ChargeController:
    def __init__(self, cfg: ControlConfig, limits: ColdLimits, saved: dict[str, str] | None = None)
    def step(self, mono: float, wall: float, mode: Mode | None, reading: BatteryReading | None, reading_age_s: float | None) -> Decision
    def confirm_sent(self, mono: float, command: Command, ok: bool) -> None
    def shutdown_command(self, reading: BatteryReading | None, reading_age_s: float | None) -> Command
    def snapshot(self) -> dict[str, str]          # persist via Store.set_state("controller", json)
```
Rules, in priority order:
1. No reading, or `reading_age_s > temp_max_age_s`: `Command.NONE`, `wanted_on=None`. (The spec's "no data for 30 minutes -> charge on" can never fire, because without data the temperature is unknown and the cold rule forbids it. This is intended.)
2. Wanted state: travel or `mode is None` -> on. Storage: on at `soc <= low_soc`, off at `soc >= high_soc`, otherwise unchanged (initial value = what the battery reports). Discharge guard: current <= `-discharge_guard_a` for `discharge_guard_hold_s` while charge is off -> wanted on until current has stayed above `-discharge_release_a` for `discharge_release_s`. Calibration: in storage, when `calibration_days > 0`, `shore_power_in_storage` is true and `wall - last_calibration >= calibration_days * 86400`, wanted on until `soc >= 100` or an over-voltage protection flag appears; then record `last_calibration = wall`.
3. Cold rule: if wanted on and the battery reports charge off, and (`cell_temp_c is None` or `cell_temp_c < trip_c`, or it was below trip and has not reached `recover_c`): `Command.NONE`, `cold_blocked=True`.
4. Battery reports charge off, wanted on, any protection flag active: `Command.NONE`, `self_protecting=True`, attempt counter reset.
5. Reported state equals wanted state: `Command.NONE`, attempt counter reset.
6. Otherwise send the command, at most `write_attempts` times, `write_retry_s` apart (monotonic). After that `write_failed=True` and no more sends until wanted state or mode changes.
`shutdown_command` returns `CHARGE_ON` only if the battery reports charge off and rule 3 allows it; otherwise `NONE`.

- [ ] **Step 1:** Write failing tests (helper `reading(soc=, current=, temp=, charge_on=, protections=())`):
```python
def test_travel_turns_charge_on(): def test_travel_already_on_sends_nothing():
def test_storage_off_at_60(): def test_storage_on_at_50(): def test_storage_between_keeps_state():
def test_storage_enter_above_band_turns_off():
def test_no_resend_when_confirmed():                  # 100 steps, exactly one command
def test_cold_blocks_on_below_trip():                 # temp -1.0 -> NONE, cold_blocked
def test_cold_hysteresis_until_recover():             # -1 -> 1.0 still blocked -> 2.0 sends
def test_cold_never_turns_off():                      # charge on, temp -10, travel -> NONE
def test_unknown_temp_blocks_on():                    # cell_temp_c None
def test_stale_reading_blocks_everything():           # age 301 s
def test_mode_none_fails_toward_charging_when_warm(): def test_mode_none_respects_cold_rule():
def test_self_protecting_not_resent():                # protections=("cell_ov",) -> NONE, no write_failed
def test_three_attempts_then_write_failed():          # 15 s apart, 4th never sent
def test_retry_uses_monotonic_not_wall():             # wall jumps +5 years, spacing unchanged
def test_discharge_guard_on_after_30s_over_5a(): def test_discharge_guard_releases_after_10min_under_1a():
def test_discharge_guard_respects_cold_rule():
def test_calibration_starts_after_30_days_and_ends_at_100():
def test_calibration_skipped_without_shore_power(): def test_calibration_ends_on_over_voltage_flag():
def test_restore_from_snapshot_sends_nothing_if_matching():
def test_shutdown_on_when_warm_and_off(): def test_shutdown_none_when_cold(): def test_shutdown_none_without_reading():
```
- [ ] **Step 2:** Run; expect FAIL. **Step 3:** Implement as a pure class (no I/O, no clock calls). **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit: `feat: charge controller with cold rule and fail-safes`.

### Task 6: Alert engine

**Files:** Create `src/bluepowmon/alerts.py`, `tests/test_alerts.py`.

**Interfaces — Consumes:** readings, `Decision`, `Mode`. **Produces:**
```python
class Tier(Enum): URGENT = "urgent"; WARNING = "warning"; INFO = "info"
@dataclass(frozen=True)
class AlertEvent: wall: float; key: str; tier: Tier; kind: str; message: str   # kind: "raised" | "cleared" | "repeat" | "note"
@dataclass(frozen=True)
class Context:
    mono: float; wall: float; mode: Mode | None
    battery: BatteryReading | None; battery_age_s: float | None
    charger: ChargerReading | None; charger_age_s: float | None
    decision: Decision; limits: ColdLimits
    soc_24h_ago: int | None; cell_temp_1min_ago: float | None; max_full_ah: float | None
    charger_enabled: bool; shore_power_in_storage: bool
class AlertEngine:
    def __init__(self, thresholds: dict[str, float], urgent_repeat_s: int, saved: dict | None = None)
    def evaluate(self, ctx: Context) -> list[AlertEvent]
    def snapshot(self) -> dict
DEFAULT_THRESHOLDS: dict[str, float]
```
Each rule: key, tier, raise condition, clear condition, hold time (condition must persist this long before raising; monotonic). Defaults (names are the `alerts` config keys):

| key | tier | raise | clear | hold |
|---|---|---|---|---|
| `protection` | urgent | any protection/fault flag not listed as expected below | none | 0 |
| `soc_urgent` | urgent | soc < 15 | soc >= 18 | 60 s |
| `cell_low` | urgent | min cell < 3.00 V | >= 3.05 | 60 s |
| `cell_high` | urgent | max cell > 3.70 V, or > 3.65 V for 600 s | <= 3.60 | 0 / 600 s |
| `cell_temp_high` | urgent | cell temp > 50 C | <= 47 | 60 s |
| `mos_temp_high` | urgent | MOS temp > 80 C | <= 75 | 60 s |
| `cell_temp_low` | urgent | cell temp < -15 C | >= -13 | 60 s |
| `battery_silent_urgent` | urgent | no battery data for 7200 s | data arrives | 0 |
| `write_failed` | urgent | `decision.write_failed` | false | 0 |
| `battery_warning_flag` | warning | any BMS warning flag | none | 60 s |
| `battery_silent` | warning | no battery data for 1800 s | data arrives | 0 |
| `soc_low` | warning | soc < 25 | soc >= 28 | 60 s |
| `cell_spread` | warning | max-min cell > 0.050 V with abs(current) < 1 A | < 0.040 | 600 s |
| `temp_high` | warning | cell temp > 45 C | <= 43 | 60 s |
| `temp_rising` | warning | cell temp rose > 1.0 C in 60 s | not rising | 0 |
| `no_charge_current` | warning (info if no shore power) | wanted on, charge reported on, not cold-blocked, not self-protecting, current < 0.5 A | current >= 0.5 A or not wanted | 600 s |
| `soc_falling` | warning | storage mode, charge off, soc dropped > 2 in 24 h | drop <= 1 | 0 |
| `unrequested_mos_off` | warning | charge off while wanted on (not cold/self-protect), or discharge MOS off | matches | 120 s |
| `discharge_guard` | warning | `decision.guard_active` | false | 0 |
| `mos_warm_charge_off` | warning | charge off and MOS temp > 60 C | <= 55 | 60 s |
| `capacity_drop` | warning | full_ah < 0.95 x max_full_ah | >= 0.96 x | 0 |
| `cold_blocked_long` | warning | `decision.cold_blocked` for 86400 s, or cold-blocked with soc < 40 | not blocked | 0 |
| `above_band` | warning | storage mode and soc > 65 for 7 days | soc <= 65 | 604800 s |
| `charger_fault` | warning | charger fault_bits != 0 | 0 | 60 s |
| `charger_hot` | warning | charger controller temp > 60 C | <= 55 | 60 s |
| `charger_silent` | warning | charger enabled, no data 1800 s | data arrives | 0 |
| `voltage_mismatch` | warning | abs(battery V - charger battery V) > 0.3 | <= 0.2 | 600 s |

Expected states, emitted as INFO `note` events once per episode and never as `protection`: a charge low-temperature flag while cell temp < `recover_c` (becomes `protection` if it persists with cell temp > 5 C for 600 s); an over-voltage flag while soc >= 99. INFO notes are also emitted for each string in `decision.events`. Urgent alerts emit `repeat` every `urgent_repeat_s` while active. The exact flag strings come from `wattcycle_ble`'s `WarningInfo.protections`; classify by substring ("low" + "charge" + "temp"; "over" + "volt") in one function `classify_flag(flag: str) -> str`.

- [ ] **Step 1:** Write failing tests: one raise test and one clear test per row (parametrised from a table of `(key, raising ctx, clearing ctx)`), plus:
```python
def test_hold_time_prevents_flap():            # soc 14 for 30 s then 16 -> nothing raised
def test_hysteresis():                         # soc 14 raised; 16 still active; 18 cleared
def test_urgent_repeats_every_30_min(): def test_warning_does_not_repeat():
def test_cold_charge_protection_is_info_below_recover():
def test_cold_charge_protection_becomes_urgent_when_warm_for_10_min():
def test_over_voltage_at_full_is_info(): def test_over_voltage_at_60_percent_is_urgent():
def test_silent_warning_at_30_min_urgent_at_2_h():
def test_no_charge_current_is_info_without_shore_power():
def test_no_alerts_when_cold_blocked_short():  # cold-blocked 1 h, soc 48 -> no warning
def test_wall_clock_jump_does_not_fire_holds_or_repeats():
def test_threshold_override_from_config(): def test_unknown_threshold_key_rejected():
def test_snapshot_restore_keeps_active_alerts_without_reraising():
```
- [ ] **Step 2:** Run; expect FAIL. **Step 3:** Implement rules as data (a list of rule objects) evaluated by one engine loop. **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit: `feat: alert engine with tiers, hold times and hysteresis`.

### Task 7: Notifiers, outbox and dead-man

**Files:** Create `src/bluepowmon/notify.py`, `tests/test_notify.py`.

**Interfaces — Consumes:** `AlertEvent`, `Store` outbox, `NotifyConfig`. **Produces:**
```python
class Notifier(Protocol):
    name: str
    async def send(self, event: AlertEvent) -> bool      # False = try again later
class LogNotifier(Notifier)                               # always True; logs every event
class NtfyNotifier(Notifier):
    def __init__(self, url: str, token: str = "", client: httpx.AsyncClient | None = None)
class Dispatcher:
    def __init__(self, store: Store, notifiers: list[Notifier])
    def enqueue(self, events: list[AlertEvent]) -> None   # writes to the outbox
    async def flush(self) -> int                          # delivers pending; returns count delivered
async def deadman_ping(url: str, client: httpx.AsyncClient) -> bool
```
ntfy: HTTP POST to the full topic URL with the message as the body and headers `Title` ("bluepowmon: <key>"), `Priority` (urgent `5`, warning `3`), `Tags` (urgent `rotating_light`, warning `warning`), and `Authorization: Bearer <token>` when set. INFO events are not sent to ntfy (return True). Messages for events older than 300 s are prefixed with the event's UTC time. `repeat` events older than 300 s are dropped, not delivered late. Timeout 10 s; any exception or status >= 400 returns False.

- [ ] **Step 1:** Write failing tests with `httpx.MockTransport`: headers and body for urgent and warning; info not posted; token header present only when set; HTTP 500 and connection error return False and the outbox row stays; `flush` delivers in order and marks done; late event carries the time prefix; stale `repeat` dropped; `deadman_ping` True on 200, False on error; empty `deadman_url` means the service never calls it (assert in Task 8).
- [ ] **Step 2:** Run; expect FAIL. **Step 3:** Implement. **Step 4:** Run; expect PASS.
- [ ] **Step 5:** Commit: `feat: ntfy notifier, outbox dispatcher and dead-man ping`.

### Task 8: Service loop, fake drivers, CLI and systemd unit

**Files:** Create `src/bluepowmon/drivers/fake.py`, `src/bluepowmon/service.py`, `src/bluepowmon/cli.py`, `deploy/bluepowmon.service`, `tests/test_service.py`.

**Interfaces — Consumes:** everything above. **Produces:**
```python
class FakeBattery(BatteryDriver):     # scripted: list of BatteryReading | DriverError; records set_charge_mos calls; applies them to later readings
class FakeCharger(ChargerDriver)
class Service:
    def __init__(self, cfg: Config, battery: BatteryDriver, charger: ChargerDriver | None,
                 store: Store, dispatcher: Dispatcher, mono=time.monotonic, wall=time.time,
                 sleep=asyncio.sleep, http: httpx.AsyncClient | None = None)
    async def poll_once(self) -> None
    async def run(self, stop: asyncio.Event) -> None
    async def shutdown(self) -> None
def main(argv: list[str] | None = None) -> int     # `bluepowmon run --config PATH`, `bluepowmon snapshot --config PATH`
```
`poll_once`: read battery (on `DriverError`, keep the last reading and its age); read charger if enabled; store; `controller.step`; if a command is returned and `allow_writes` is true, call `set_charge_mos` then `confirm_sent` (with `allow_writes` false, log "would send" and call `confirm_sent(ok=False)` without raising alerts for it); persist controller and alert snapshots; `engine.evaluate`; `dispatcher.enqueue` then `flush`; dead-man ping when due. One failing step must not stop the others (catch, log, continue). Cold limits are read once at start and retried each poll until obtained; until then the controller is not stepped. `run`: loop at `interval_s`, or `verify_interval_s` while the last command is unconfirmed; notify systemd (`READY=1`, then `WATCHDOG=1` each loop) through `$NOTIFY_SOCKET` when present, using the stdlib socket. `shutdown`: take one fresh reading, apply `controller.shutdown_command`, flush. `snapshot` prints one reading of each device and exits (read-only). Unit: `Type=notify`, `WatchdogSec=300`, `Restart=always`, `RestartSec=10`, `StateDirectory=bluepowmon`, runs as a dedicated user, `ExecStart=/opt/bluepowmon/.venv/bin/bluepowmon run --config /etc/bluepowmon/config.toml`.

- [ ] **Step 1:** Write failing tests:
```python
async def test_storage_cycle_end_to_end():       # fake soc 61 -> off sent; ... 50 -> on sent; exactly two writes
async def test_allow_writes_false_sends_nothing():
async def test_battery_unreachable_keeps_running_no_alert_before_30_min():   # 29 polls of DriverError
async def test_battery_unreachable_warns_at_30_min():
async def test_charger_error_does_not_block_battery_logic():
async def test_ntfy_down_alerts_queue_and_deliver_later():
async def test_restart_with_charge_off_sends_nothing():   # second Service on same db, battery already off, soc 55
async def test_shutdown_turns_charge_on_when_warm(): async def test_shutdown_leaves_off_when_cold():
async def test_no_step_until_cold_limits_read():
async def test_deadman_not_called_when_url_empty(): async def test_deadman_called_every_300_s():
def test_cli_snapshot_is_read_only():            # fake drivers: zero set_charge_mos calls
```
- [ ] **Step 2:** Run; expect FAIL. **Step 3:** Implement. **Step 4:** Run `uv run pytest -v`; expect the whole suite to PASS.
- [ ] **Step 5:** Commit: `feat: service loop, CLI and systemd unit`.

### Task 9: Protocol document and bench bring-up on the Pi 2

**Files:** Create `docs/protocols.md`, `docs/bench-setup.md`.

- [ ] **Step 1:** Write `docs/protocols.md` from `spike/FINDINGS.md`: WattCycle frame format, data points, status bits, the two Charge MOS frames and ack, Sleep Timeout (documented, not implemented); Renogy BLE characteristics, register map, setting-write registers (documented, not implemented), firmware-update sequence noted as observed. Replace every MAC, device name and serial with placeholders. Check: grep `docs/` (case-insensitive) for the battery's MAC prefix, its advertised name and the charger serial prefix, taken from the private notes; it prints nothing.
- [ ] **Step 2:** Write `docs/bench-setup.md`: flash Raspberry Pi OS Lite (64-bit where supported, 32-bit for the Pi 2), enable SSH, fit the USB Bluetooth adapter, install `uv`, clone to `/opt/bluepowmon`, `uv sync`, copy `config.example.toml` to `/etc/bluepowmon/config.toml`, install and enable the unit, and enable the hardware watchdog (`RuntimeWatchdogSec=30` in `/etc/systemd/system.conf`).
- [ ] **Step 3 (owner present):** Provision the Pi 2 following the document. Run `bluepowmon snapshot`; expect one battery and one charger reading matching the phone apps within rounding.
- [ ] **Step 4 (owner present):** With the NOCO charger connected, run `snapshot` and confirm the battery current is positive while charging; if negative, set `CURRENT_SIGN = -1`, add a test pinning it, and commit.
- [ ] **Step 5:** Run the service with `allow_writes = false`, `mode = "storage"` for 2 hours. Check the log shows the intended commands as "would send" and that readings land in the database every 60 s.
- [ ] **Step 6 (owner approval before starting):** Set `allow_writes = true` and a test band one point either side of the current level (for example `low_soc = 60`, `high_soc = 61` at 61%). Run 48 hours. During it: open the phone app for 10 minutes twice; unplug and replug the adapter; drop and restore the network; stop the service once with `systemctl stop`. Pass when: every Charge MOS change in the log matches the band, no command was re-sent while confirmed, `systemctl stop` left Charge MOS on, alerts arrived by ntfy for the adapter unplug beyond 30 minutes only, and the dead-man service flagged the network drop.
- [ ] **Step 7:** Record results and the open-question answers observed (spec section 14) in `docs/bench-setup.md`. Restore `low_soc = 50`, `high_soc = 60`. Commit: `docs: protocols and bench bring-up results`.
