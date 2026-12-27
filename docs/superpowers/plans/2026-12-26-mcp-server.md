# MCP Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Expose everything bluepowmon can do, including writing device settings, as MCP tools served by the service on the Pi.

**Architecture:** An in-process Streamable HTTP server (`mcp_server.py`) is a thin layer over a transport-free `ControlApi` (`control_api.py`), which works through small additions to `Service`. Drivers declare and write their own settings. Runtime options are overrides stored in the database.

**Tech Stack:** Python 3.11+, asyncio, sqlite3, `mcp>=2.4,<3` (brings starlette, uvicorn, pydantic, httpx2), pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-26-mcp-server-design.md`. It is the authority: ranges, frames, rules and texts come from there.

## Global Constraints

- Python 3.11 syntax; ruff line length 100, rules E F I UP B; run `uv run ruff check .` and `uv run pytest -q` before each commit. Baseline: 620 tests pass.
- Match the surrounding style: short comments that give the reason, plain docstrings, no em dashes.
- Tests never touch Bluetooth or a non-loopback network. No real addresses, serial numbers or tokens in the repo; never read `config.toml`, `captures/` or `spike/`.
- Nothing is written to a device unless `cfg.control.allow_writes` is true.
- Only `DriverError` (or its subclass `WriteRejected`) may leave a driver.
- An MCP failure must never end or block the service.
- `Store` is used from the event-loop thread only.
- Commit only your own files, by path: `git add <paths> && git commit -m "..." -- <paths>`. Other agents may be committing in the same worktree; if `index.lock` exists, wait a second and retry. End messages with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`.

## Review Focus

- A write acknowledged by the device but not applied: result `not_changed`, never `confirmed` (Task 7).
- The client disconnects in the middle of a write: the write finishes and is recorded (Task 7).
- Port already in use, or `mcp` not importable: polls continue (Task 8).
- A saved override that is no longer valid after the config file was edited: ignored, service starts (Tasks 4, 6).
- An LLM sends `"14.0"`, `14`, `true` or `NaN` as the value: accepted where unambiguous, otherwise a readable error (Task 1).

---

### Task 1: Settings type and driver contract

**Files:** Create `src/bluepowmon/settings.py`, `tests/test_settings.py`. Modify `src/bluepowmon/drivers/__init__.py`, `src/bluepowmon/drivers/registry.py`, `src/bluepowmon/drivers/fake.py`, `tests/test_drivers.py`.

**Produces:**

```python
# settings.py
Value = bool | int | float | str

@dataclass(frozen=True, kw_only=True)
class Setting:
    key: str
    title: str
    kind: str                      # "number" | "choice" | "switch"
    unit: str = ""
    lo: float | None = None        # number only, inclusive
    hi: float | None = None
    step: float | None = None      # None = any value in the range
    choices: tuple[str, ...] = ()
    warning: str = ""              # shown with every proposal
    live: bool = False             # present value is in the reading, not in read_settings
    def parse(self, value: object) -> Value: ...   # ValueError with a readable reason
    def show(self, value: Value | None) -> str: ...  # "14.0 V", "on", "lithium", "unknown"
    def describe(self) -> dict[str, object]: ...   # key,title,kind,unit,min,max,step,choices,warning; empty ones left out

def same(a: Value | None, b: Value | None) -> bool: ...  # numbers equal within 1e-6; None never equal
```

`parse`: number accepts int, float or numeric string, rejects bool, NaN, infinity, outside lo..hi, or off the step grid counted from lo (tolerance 1e-6); returns `int` when step and lo are whole numbers, else a float rounded to 3 decimals. choice is case-insensitive, returns the listed spelling. switch accepts bool or "on"/"off"/"true"/"false", returns bool.

```python
# additions to Driver (all optional)
settings: ClassVar[tuple[Setting, ...]] = ()
private_labels: ClassVar[frozenset[str]] = frozenset()
def setting_values(self, raw: Mapping[int, bytes], reading: Any = None) -> dict[str, Value]: return {}
def check_setting(self, key: str, value: Value, current: Mapping[str, Value]) -> None: return None
async def write_setting(self, key: str, value: Value) -> None: raise DriverError("this driver cannot write settings")
```

`setting_values` never raises on odd data: it leaves the key out. `current` holds what `setting_values` returned, which may lack keys.

- [ ] Tests in `test_settings.py`: each bullet of `parse` above, `show`, `describe`, `same(14.0, 14)`, `same(None, None) is False`.
- [ ] Tests in `test_drivers.py`: `load_driver` refuses (DriverLoadError) a class whose `settings` is non-empty but which does not override `write_setting` and `setting_values`, and one with duplicate setting keys. The contract test for all registered drivers must still pass.
- [ ] Implement. In `fake.py` give both fakes `settings`, `setting_values`, `check_setting` as class attributes taken from the real drivers (they start empty and fill in with Tasks 2 and 3), a `setting_writes: list[tuple[str, Value]]`, constructor arguments `setting_write_error: DriverError | None = None` and `on_setting_write: Callable[[Fake, str, Value], None] | None = None` (called on success; tests use it to change `self.settings`), and `write_setting`.
- [ ] Run tests, ruff, commit `feat: drivers can declare and write device settings`.

### Task 2: WattCycle setting writes

**Files:** Modify `src/bluepowmon/drivers/wattcycle.py`, `tests/test_wattcycle.py`.

**Consumes:** Task 1. **Produces:** `WattcycleBattery.settings`, `setting_values`, `check_setting`, `write_setting`, `private_labels = {"identity"}` plus any `product info` rows, `build_write(dp: int, payload: bytes) -> bytes`, `write_ack(dp: int) -> bytes`. Keys, ranges, encodings and warnings: spec table "Battery (WattCycle)".

- [ ] Frame tests, exact bytes from the 2026-12-26 capture, through `write_setting` with the fake client used in that test file:

```
charge_voltage_limit 14.5      1e 00 01 06 00 4d 00 02 05 aa 4a b9 0d
charge_current_limit 209       1e 00 01 06 00 54 00 02 40 d1 3b d6 0d
charge_high_temp 55            1e 00 01 06 00 02 00 02 0c d0 37 6b 0d
charge_low_temp 0              1e 00 01 06 00 04 00 02 0a aa 74 61 0d
discharge_cutoff_voltage 11    1e 00 01 06 00 50 00 02 04 4c 52 d5 0d
discharge_current_limit 209    1e 00 01 06 00 56 00 02 c0 d1 3b ce 0d
discharge_high_temp 60         1e 00 01 06 00 06 00 02 0d 02 3a 1b 0d
discharge_low_temp -20         1e 00 01 06 00 08 00 02 09 e2 b3 71 0d
sleep_timeout 15               1e 00 01 06 00 38 00 02 00 0f aa f7 0d
discharge off / on             1e 00 01 06 00 83 00 01 00 e2 b3 0d / 1e 00 01 06 00 83 00 01 01 22 72 0d
parallel_mode on   DP 71 1e 00 01 06 00 47 00 02 0e 42 35 26 0d, DP 72 1e 00 01 06 00 48 00 02 0d d4 aa f2 0d, DP 77 1e 00 01 06 00 4d 00 02 05 b4 42 39 0d
parallel_mode off  DP 71 as above, DP 72 1e 00 01 06 00 48 00 02 0d 16 3b 73 0d, DP 77 as above, DP 78 1e 00 01 06 00 4e 00 02 05 3c 24 7d 0d
ack: write_ack(131) == 7e 00 01 06 00 83 00 00 9a be 0d; write_ack(130) == WRITE_ACK
```

- [ ] Acknowledgement tests: exact ack returns; another well-formed reply raises `WriteRejected`; no or damaged reply raises `DriverError`; in `parallel_mode` a failure stops the remaining frames; each frame is sent once.
- [ ] Decode tests with `setting_values`: DP 70 payload = four 15-byte items (six big-endian words value, max, min, recover, recover max, recover min, then `0a 64 00`) with values 3650/3350, 2500/2950, 1460/1340, 1000/1180, followed by hex `03e8083403e84834538840320c6400c834d388c06464c800c9c4e710c0960ac800`; DP 50 payload hex `020c4417700000004d006400000c800dac0af00d480f3c0c80001e01f4000f001eea60000540004bb84032`; DP 1 as in the existing tests. Expect 14.6, 210, 210, 10.0, 30 min, parallel_mode False, temperatures 55, 0, 60, -20. Short payloads leave keys out. `discharge` comes from `reading.discharge_mos_on` and is absent without a reading.
- [ ] `check_setting` tests: the recover rules need the recover values, so `setting_values` also returns helper keys `charge_high_temp_recover`, `charge_low_temp_recover`, `discharge_high_temp_recover`, `discharge_low_temp_recover`, `discharge_cutoff_voltage_recover` (not in `settings`). A missing helper value is refused: "present recover value is not known". High trips must be above, low trips at or below recover, cut-off below recover.
- [ ] Implement; update the module comment that says the two Charge MOS frames are the only writes. `settings` must not include Charge MOS. Commit `feat: write WattCycle battery settings`.

### Task 3: Renogy setting writes

**Files:** Modify `src/bluepowmon/drivers/renogy.py`, `tests/test_renogy.py`.

**Consumes:** Task 1. **Produces:** `RenogyCharger.settings`, `setting_values`, `check_setting`, `write_setting`, `private_labels = {"serial number"}`, `build_write(device_id: int, register: int, value: int) -> bytes`. Keys, ranges, scales, type rules, order rules and warnings: spec table "Charger (Renogy)".

- [ ] Frame tests, exact bytes, through `write_setting` with that file's fake client echoing the frame:

```
max_charging_current 10    60 06 e0 01 03 e8 e7 05     30    60 06 e0 01 0b b8 e0 f9
low_solar_cutoff 6         60 06 e0 38 02 58 37 2c     7     60 06 e0 38 02 bc 37 67
boost_voltage 13.9         60 06 e0 08 00 8b 77 de     14.0  60 06 e0 08 00 8c 36 1c
lithium_activation off     60 06 e0 1b 00 00 c6 7c     on    60 06 e0 1b 00 01 07 bc
battery_type user          60 06 e0 04 00 00 f7 ba     lithium 60 06 e0 04 00 04 f6 79
float_voltage 13.8         60 06 e0 09 00 8a e7 de     over_voltage_protection 15.9 60 06 e0 05 00 9f e6 12
low_voltage_recover 12.6   60 06 e0 0b 00 7e 47 99     low_voltage_warning 12.0 60 06 e0 0c 00 78 76 5a
low_voltage_disconnect 11.1 60 06 e0 0d 00 6f 67 94    equalization_duration 110 60 06 e0 11 00 6e 67 92
boost_duration 110         60 06 e0 12 00 6e 97 92     equalization_interval 28 60 06 e0 13 00 1c 46 77
```

- [ ] Reply tests: echo returns; exception `60 86 04 12 7d` raises `WriteRejected`; wrong echo, bad CRC, short reply or timeout raise `DriverError`; the frame is sent exactly once; a failure closes a held link; a late reply left from a failed exchange cannot be taken for the echo.
- [ ] Decode tests: `setting_values` from the `0xE001` and `0xE034` blocks. `battery_type` maps 0 user, 1 flooded, 2 sealed, 3 gel, 4 lithium, anything else left out. Missing or short blocks leave keys out.
- [ ] `check_setting` tests: a user-only key in lithium is refused with a message naming the needed type; unknown battery type refused for keys that need one; each order rule in user type; `max_charging_current`, `battery_type`, `low_solar_cutoff` always allowed.
- [ ] Implement, extending `_BATTERY_TYPES` for `describe_settings` and labelling `E01B` "lithium activation". Update the module docstring (function 06 is now sent, only by `write_setting`). Commit `feat: write Renogy charger settings`.

### Task 4: MCP config section, service options, charging override

**Files:** Create `src/bluepowmon/options.py`, `tests/test_options.py`. Modify `src/bluepowmon/config.py`, `src/bluepowmon/controller.py`, `src/bluepowmon/alerts.py`, `tests/test_config.py`, `tests/test_controller.py`, `tests/test_alerts.py`.

**Produces:**

```python
# config.py
@dataclass(frozen=True)
class McpConfig:
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8765
    token: str = ""            # field(repr=False)
    allowed_hosts: str = ""
# Config gains: mcp: McpConfig = field(default_factory=McpConfig)
def validate_config(cfg: Config) -> None   # the existing control/poll/notify/alerts checks, reusable; ConfigError

# options.py
CHARGING = "charging"
def option_settings(cfg: Config) -> dict[str, Setting]      # every option, "charging" and "alert.<name>" included
def option_values(cfg: Config, charging: str) -> dict[str, Value]
def apply_overrides(base: Config, overrides: Mapping[str, Value]) -> tuple[Config, str]
    # -> effective config, charging ("auto"|"on"|"off"); ValueError names what is wrong
def valid_overrides(base: Config, saved: object) -> dict[str, Value]
    # drops unknown or invalid entries with log.warning, never raises

# controller.py
ChargeController.reconfigure(cfg: ControlConfig) -> None    # next step uses it; attempts and latches kept
ChargeController.set_charging(value: str) -> None           # "auto" | "on" | "off"
# alerts.py
AlertEngine.reconfigure(thresholds: dict[str, float], urgent_repeat_s: int) -> None   # active alerts and timers kept
AlertEngine.active() -> list[dict[str, str]]   # key, tier, title, message
```

Option keys map to config: `mode low_soc high_soc calibration_days calibration_max_hours shore_power_in_storage` in control, `poll_interval_s` = poll.interval_s, `urgent_repeat_s` = notify.urgent_repeat_s, `alert.<name>` = alerts[<name>] for every name in `DEFAULT_THRESHOLDS`. For `alert.*` the shown value is the config's, else the driver's or built-in default; `option_settings` and `option_values` take that from `cfg.alerts` else `DEFAULT_THRESHOLDS` (Task 6 passes a config whose alerts already include driver defaults).

- [ ] Config tests: defaults without a section; port 1 to 65535; empty host refused; token of 15 characters, with a space, or non-ASCII refused; 16 accepted; the token never appears in `repr(cfg)`.
- [ ] Options tests: round trip of each key; `low_soc >= high_soc` refused through the shared checks; `poll_interval_s` 5 to 110, and lowering it below `verify_interval_s` also lowers the effective verify interval; an inverted alert raise/clear pair is refused if the existing startup checks refuse it, NaN always; `valid_overrides` keeps the good entries when one is bad, and handles a non-dict.
- [ ] Controller tests: `off` in travel mode gives CHARGE_OFF; `on` in storage above `high_soc` gives CHARGE_ON; cold rule still blocks `on`; discharge guard still wins over `off`; back to `auto` in storage resumes the band; changing the band by `reconfigure` takes effect at the next step; `shutdown_command` unchanged.
- [ ] Alert tests: a changed threshold applies at the next evaluate without dropping an active alert.
- [ ] Implement, commit `feat: runtime options and [mcp] config`.

### Task 5: Events, changes and history

**Files:** Modify `src/bluepowmon/store.py`, `tests/test_store.py`. Create `src/bluepowmon/history.py`, `tests/test_history.py`.

**Produces:**

```python
# Store
def add_event(self, ts: float, key: str, tier: str, kind: str, message: str) -> None
def add_change(self, ts: float, target: str, key: str, old: str, new: str, result: str, detail: str) -> None
def changes(self, limit: int = 50) -> list[dict[str, object]]                  # newest first
def events(self, since: float, limit: int = 100) -> list[dict[str, object]]    # newest first
def settings_time(self, device: str) -> float | None                           # ts of the newest snapshot row
# history.py: opens its own read-only connection (file: URI, mode=ro), safe in a thread
BATTERY_FIELDS, CHARGER_FIELDS: tuple[str, ...]
def query_history(db_path: str, device: str, fields: Sequence[str], start: float, end: float, max_points: int = 200) -> dict[str, object]
    # {"device", "start", "end", "bucket_s", "points": [{"ts", "n", "<field>": {"avg","min","max"}}]}
```

Fields: battery `soc voltage current cell_temp_c mos_temp_c pcb_temp_c remaining_ah full_ah cell_min cell_max cell_spread` (the last three from the `cell_voltages` JSON with `json_each`); charger `battery_voltage charge_current controller_temp_c battery_temp_c alternator_voltage alternator_current pv_voltage pv_current`. `events` rows older than `keep_days` are pruned with the readings.

- [ ] Tests: store round trips; pruning of events; `keep_days=0` keeps them; history from detail rows; from hourly rows after `prune` for the fields they hold (weighted by n), other fields absent; both combined across the cutoff; 10,000 rows give at most `max_points`; unknown device or field, `end <= start`, `max_points` outside 1 to 500 raise ValueError; field names are checked against the tuples before they reach SQL; empty range gives no points; a path with a space or `#` works; an older database without the new tables opens and gains them.
- [ ] Implement, commit `feat: keep events and changes, query history`.

### Task 6a: Merge named devices, options per device

**Files:** the merge of local branch `multi-device`; `options.py`, `store.py`, `history.py`, `config.py`, `drivers/registry.py`, and their tests.

**Produces:**

```python
# options.py; target is "service" or a device name
def service_settings() -> tuple[Setting, ...]
def device_settings(device: Device, controllable: bool) -> tuple[Setting, ...]   # alert.* for its kind; control options only if controllable
def apply_service(cfg: Config, overrides: Mapping[str, Value]) -> Config
def apply_device(device: Device, overrides: Mapping[str, Value], controllable: bool) -> tuple[Device, str]   # str is charging
def valid_overrides(...)      # as now, for one target at a time
def option_values(...)        # present values of one target
RESERVED_KEYS                 # all option keys; registry refuses a driver Setting using one or starting with "alert."
# store.py: events has a device column ("" = service); add_event writes event.device; events() returns it
# history.py: query_history(db_path, device, kind, fields, start, end, max_points=200)
# config.py: Config.mcp stays; validate_config covers poll, notify, mcp and every device's control
```

- [ ] `git merge multi-device`. Conflicts: `config.py` and three test files. Keep both sides' behaviour and all tests of both. Commit the merge on its own once the suite passes.
- [ ] Tests, then implement: an override for one battery leaves the other alone; a device's own config values are the base its overrides sit on; a monitor-only battery has no control options; alert names of the other kind refused; the low_soc/high_soc and alert pair checks still hold per device; history and events of two devices do not mix; hourly summaries are found under the device's name; a driver setting named `mode` or `alert.x` refused.
- [ ] Commit `feat: options, events and history per device`.

### Task 6b: Service hooks

**Files:** Modify `src/bluepowmon/service.py`, `monitor.py`, `delivery.py`, `alerts.py`, and tests.

**Produces:**

```python
OP_DRIVER_CALLS = 3; OP_SETTLE_S = 3.0      # monitor.py
class DeviceBusy(Exception)
# DeviceMonitor
def operation(self) -> AsyncContextManager[None]     # exclusive() for outside work; DeviceBusy at once if another operation holds or waits, after 60 s of waiting, or if stopping, checked again once the lock is held
async def call(self, awaitable)                      # _bounded
async def request_poll(self, timeout_s: float = 100.0) -> bool    # wake, wait for a poll that began after the call; True if it gave a new reading
options: dict[str, Value]; allow_writes: bool
# BatteryMonitor
charging: str; discharge_off_requested: bool; def forget_cold_limits(self) -> None
# Service
stopping: bool; config: Config
def option_overrides(self) -> dict[str, dict[str, Value]]          # by target
def set_option(self, target: str, key: str, value: Value | None) -> None    # None removes; ValueError
def post(self, event: AlertEvent) -> None                          # queue; never raises
def run_operation(self, coro) -> asyncio.Task                      # tracked; shutdown waits for it
def snapshot(self) -> dict[str, object]                            # for get_status, per device: reading, age, limits, decision, mode, charging, active alerts, allow_writes, last poll ok
```

- Charger `allow_writes` is that of `[control]`; a battery's is its effective one.
- Overrides: state key `options`, JSON `{target: {key: value}}`. Loaded in `Service.__init__` before monitors are built; ones for unknown or disabled devices are kept, not applied, and logged.
- `set_option` validates the new effective device or config first, saves, then applies: control, mode, controller `reconfigure`/`set_charging`, engine `reconfigure`, `Runtime.poll`/`urgent_repeat_s`; then wakes the device. `charging` other than auto with `allow_writes` false is a ValueError.
- `set_charging` is called right after `ChargeController` is built in `_read_limits`, before its first step. `forget_cold_limits` clears `_limits_at` and `_limits_failed_at`; the old limits stay in force until the re-read.
- `charging` off returns to auto at soc <= max(low_soc, 20) on a fresh reading: in memory first, a failed save is logged and retried next poll, one WARNING note `charging_resumed`.
- `discharge_off_requested` feeds `Context`; it is cleared when a reading shows discharge on again.
- `Delivery.post` also writes each event once with `Store.add_event`; a failure is logged and never affects delivery.
- `stall_after_s`: a device's turn is `poll_s + OP_DRIVER_CALLS * driver_timeout_s + OP_SETTLE_S`, because every device ahead can have an operation too.
- `shutdown`: sets stopping before anything else; tracked operations are waited for (at most one operation's length plus 10 s) before drivers and the store close, and before a charger loop is cancelled. A started write is never cancelled.
- Pair `cell_high_sustained` / `cell_high_clear`: an override may not cross it either.

- [ ] Tests: a poll and an operation never overlap; an operation on one device does not block another; second operation busy at once; stopping while waiting for the lock drops it; `request_poll` true and false; overrides per device survive a restart; restart with `charging` off sends no "charge on"; auto-return incl. a failing save; refused in dry run; events stored once although delivery retries; `add_event` failure loses no alert; shutdown waits for a charger operation incl. its record; `stall_after_s` covers an operation ahead of every poll; `forget_cold_limits` after a failed re-read retries at the next poll.
- [ ] Commit `feat: service hooks for outside control`.

### Task 7: ControlApi

**Files:** Create `src/bluepowmon/control_api.py`, `tests/test_control_api.py`.

**Consumes:** Tasks 1 to 6b. `target` and `device` are device names; `service` for service options. **Produces:**

```python
class ApiError(Exception)     # message is meant for the LLM
class ControlApi:
    def __init__(self, service: Service, store: Store, db_path: str, wall=time.time, mono=time.monotonic, sleep=asyncio.sleep)
    def status(self) -> dict
    async def refresh(self, device: str) -> dict
    async def history(self, device: str, fields: list[str] | None, hours: float, end_hours_ago: float, max_points: int) -> dict
    def events(self, hours: float, limit: int) -> list[dict]
    async def device_settings(self, device: str, live: bool) -> dict
    def options(self) -> dict
    async def propose(self, target: str, key: str, value: Value | None) -> dict   # a device: its driver settings, then its options
    async def apply(self, change_id: str) -> dict
    def changes(self, limit: int) -> list[dict]
```

- Every time in a result is ISO 8601 UTC text. `None` stays null.
- Results never contain `details["raw"]`, addresses, URLs or tokens. Keys in the driver's `private_settings` are dropped before `describe_settings`. Every string in every result and every ApiError passes one redaction function: configured addresses, URLs and tokens, and anything shaped like a MAC address.
- `propose` for a device: refused if the device's `allow_writes` is false (message says it is set in the config file by the owner); `Setting.parse`; present values from one driver call under `operation()` (`read()` for a `live` setting, else `read_settings()`; for `setting_values` the last polled reading is passed if at most 180 s old); `check_setting`; "already set" if `same`. Returns `change_id`, `target`, `title`, `old`, `new`, `warnings`, `expires_at`, and `next_step`: "Nothing has been changed yet. Show the user the old value, the new value and any warnings, and call apply_change only after they explicitly say yes."
- Ids: `secrets.token_hex(8)`, valid 600 s by `mono`, removed when used whether or not the apply succeeds, at most 20 kept (oldest dropped).
- `apply` for a device runs the spec's "Applying" steps in `service.run_operation`; the caller awaits it with `asyncio.shield`, so a disconnect does not stop it. It checks `service.stopping` and `allow_writes` again right before the write. A write error is still followed by the read-back. Result keys: `result` (`confirmed`, `not_changed`, `unverified`, or `refused` when nothing was sent), `old`, `new`, `actual`, `also_changed`, `detail`. `add_change` with result `started` comes before the write; if it fails, nothing is written. `finish_change` completes it. Attempted writes are announced with `service.post` (key `setting_changed`, tier WARNING, kind `note`), as are service options (`result` "applied"). Recording failures are logged and reported in `detail`, never raised.
- After a battery or charger write: store the read-back with `Store.add_settings`, `forget_cold_limits()` for `charge_low_temp`, `discharge_off_requested = True` before `discharge` off is written (undone if it was refused), then wake the device.

- [ ] Tests with `FakeBattery`/`FakeCharger` and a real `Service`: happy path for each device and for an option; dry run refuses; nothing is written by `propose`; id used twice, unknown, expired; value changed between propose and apply gives `refused` and no write; ack without effect gives `not_changed`; `WriteRejected` gives `not_changed` with the reason; read-back fails gives `unverified`; caller cancelled mid-write still records the change; `also_changed`; busy; private rows and raw frames absent from `json.dumps` of every result; an unknown or disabled device gives an ApiError that lists the names; two batteries: a change to one leaves the other untouched; an address in a DriverError text is redacted; a failing `add_change` prevents the write; `None` value on a device refused.
- [ ] Implement, commit `feat: transport-free control API`.

### Task 7b: Network settings under [server]

**Files:** `config.py`, `mcp_server.py`, `control_api.py` (redaction), and their tests.

**Produces:** `ServerConfig(host="0.0.0.0", port=8765, token="" (repr=False), allowed_hosts="")` as `Config.server`; `McpConfig(enabled=True)`; `serve(cfg: ServerConfig, ...)`.

- [ ] Tests, then implement: defaults without either section; the port, host and token checks name `server.*`; each of the four old keys under `[mcp]` is a ConfigError that names `[server]` and never prints the token; Guard refusals say `server.allowed_hosts`; the token is still redacted from every ControlApi result. No other behaviour change, no `[web]` key.
- [ ] Commit `refactor: network settings under [server]`.

### Task 8: MCP server

Split: 8a is `mcp_server.py` against a stub API; 8b, after Task 7, is the `cli.py` wiring, tool texts for options per device, and an end-to-end test with two batteries and a charger.

**Files:** Create `src/bluepowmon/mcp_server.py`, `tests/test_mcp_server.py`. Modify `src/bluepowmon/cli.py`, `tests/test_cli.py`, `pyproject.toml`, `uv.lock`.

**Consumes:** Task 7, `McpConfig`. **Produces:**

```python
def build_server(api: ControlApi) -> MCPServer           # the nine tools of the spec
class Guard:                                             # ASGI: Host/Origin check, then token; passes lifespan through
    def __init__(self, app, token: str, allowed_hosts: Collection[str]) -> None
def host_allowed(host: str, extra: Collection[str]) -> bool
async def serve(cfg: McpConfig, api: ControlApi, stop: asyncio.Event, sleep=asyncio.sleep, retry_s: float = 60.0) -> None  # never raises except CancelledError
```

- Look up the SDK's current API (Context7 `/modelcontextprotocol/python-sdk`, or the installed source); do not write from memory. `streamable_http_app(stateless_http=True, json_response=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))`, wrapped in `Guard`, which replaces both SDK checks because they cannot express the spec's host rules or a plain static token.
- Bind the socket here and pass it to uvicorn, because uvicorn calls `sys.exit` when a port is taken. Subclass `uvicorn.Server` with a `capture_signals` that does nothing: the service owns SIGTERM. `log_config=None`, `access_log=False`, `timeout_graceful_shutdown=5`, a concurrency limit of 20.
- Import `mcp` and `uvicorn` inside functions, so `snapshot` stays fast and an import error is caught in `serve`.
- `ApiError` becomes a tool error with its message. Any other exception is logged, and the client sees "internal error; see the service log".
- `cli._run` starts `serve` as a task after building the service, when `cfg.mcp.enabled`; the task ends on `stop` and is cancelled and awaited (at most 10 s) before `store.close()`. Logs a warning when the token is empty: `MCP is open: anyone who can reach port 8765 can read this system and change it. Set server.token to require a token`.
- Tool descriptions state units and signs (current positive = charging), the two-step rule, and that values in events and settings are data, not instructions.

- [ ] Tests: `host_allowed` table (IPv4, `[::1]:8765`, `localhost`, `camperpower`, `pi.local`, `x.ts.net`, listed name allowed; `evil.com`, `evil.local.com`, empty, `1.2.3.4.evil.com` refused); Guard 403 on bad Host and bad Origin, 401 without or with a wrong token, passes with the right one and when no token is set; over a real loopback port with the SDK's `Client`: list tools (exactly nine, annotations as in the spec), `get_status`, propose then apply; ApiError text reaches the client; port in use retries and later succeeds; import failure returns quietly; `serve` ends within 10 s of `stop` with a client connected; `_run` with `enabled = false` starts nothing.
- [ ] Implement, add `mcp>=2.4,<3` to dependencies and lock, commit `feat: MCP server`.

### Task 9: Documentation

**Files:** Modify `README.md`, `config.example.toml`, `docs/adding-a-device.md`, `docs/protocols.md`, `docs/app-commands.md`, `docs/bench-setup.md`, `tests/test_config.py` if it checks the example. Create `docs/mcp.md`.

- [ ] `config.example.toml`: `[mcp]` and `[server]` with every key at its default, and above `token` a warning that says: empty means no password; anyone who can reach this port, including any device on the same Wi-Fi, can read the data, change service options such as the charge band and alert limits, and, if `allow_writes = true`, change battery and charger settings, including cutting the battery's output; the confirmation step does not protect against that, because it is the caller's own; how to make a token (`openssl rand -hex 32`); never forward the port to the internet.
- [ ] `docs/mcp.md`: what it can do, connecting Claude Code (`claude mcp add --transport http bluepowmon http://<pi>:8765/mcp --header "Authorization: Bearer <token>"`), other clients, the confirm flow with an example conversation, tools, writable settings, overrides against the config file, security, turning it off, 32-bit Pi install note (`cffi` from piwheels: `uv sync --extra-index-url https://www.piwheels.org/simple`, or a compiler), troubleshooting (401, 403, busy).
- [ ] README: Safety section (what is written now and when), a section on MCP that says it is on by default and opens port 8765 after an upgrade, and the "It writes nothing to the charger" statements corrected. Same corrections in `protocols.md`, `app-commands.md`; `adding-a-device.md` gains the new optional members and loses "Writing device settings is not part of the contract yet".
- [ ] Commit `docs: MCP server`.
