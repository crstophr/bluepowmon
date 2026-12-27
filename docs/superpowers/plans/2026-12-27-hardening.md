# Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** bluepowmon runs unattended for months on a Pi Zero 2 W: it recovers from Bluetooth, database, clock and network faults by itself, keeps its settings through a power cut, and shows every fault on the web page and through MCP.

**Architecture:** The service keeps its shape: one asyncio loop, one monitor per device, a pure `ChargeController` and `AlertEngine`, one delivery loop. New parts are small modules beside them: `clock.py` (is the wall clock to be trusted), `service_alerts.py` (alerts about the service itself), `keeper.py` (one task that owns fallback, backup, check, repair, roll-up), `backup.py`, `rollup.py`, `adapter.py` (BlueZ over D-Bus) and `recovery.py`. Slow database work runs in a thread on a connection of its own. All other code keeps one `Store` object whose connection can be exchanged.

**Tech Stack:** Python 3.11, asyncio, bleak 3.1 (dbus-fast on Linux), wattcycle_ble, SQLite in WAL mode, Starlette and uvicorn, Preact + htm without a build step, systemd.

**Spec:** the review findings of 2026-12-27, restated in the tasks. The base is `docs/superpowers/specs/2026-12-20-bluepowmon-design.md`. Line numbers are those of commit `99ce8c2` and move as tasks land: find the named function.

## Global Constraints

- One Python asyncio service on a Raspberry Pi Zero 2 W: 512 MB RAM, SD card, no real-time clock, minimum power. Do not write to disk on every poll beyond what is written today, and do not add timers shorter than the present ones.
- **The cold rule outranks everything.** Never send Charge MOS ON when the cell temperature is missing, implausible, older than `temp_max_age_s`, or below the battery's charge low-temperature limit. No task may weaken it. Every new reason to charge only changes what is *wanted*; the send still goes through rules 3 to 6 of `ChargeController.step`.
- **`allow_writes = false` never writes to a device.**
- When in doubt the service fails toward charging, behind the cold rule.
- Knowledge about a device stays in `src/bluepowmon/drivers`. Never assume one battery or one charger.
- Tests use fakes only: no Bluetooth, no D-Bus, no network, no real waiting (inject `mono`, `wall`, `sleep`). Reproduce a bug in a failing test before fixing it.
- Before each commit the full suite passes: `uv run pytest -q` (about 2,160 tests, 2.5 minutes) and `uv run ruff check`. If a behaviour change makes an existing test wrong, change that test and say so in the report. Do not delete tests to get green.
- Commit messages follow the repo: `fix: ...`, `feat: ...`, `docs: ...`, one plain sentence, ending with the line `Co-Authored-By: Claude <noreply@anthropic.com>` unless your own instructions prescribe another attribution line.
- Update the documents a behaviour change touches (README.md, config.example.toml, docs/*.md) in the same task. `tests/test_config.py::test_example_config_shows_the_defaults` checks that the example shows every default.
- No serial numbers, Bluetooth addresses, URLs, tokens or names of the owner's equipment in code, tests, docs or messages. Test addresses look like `AA:BB:CC:DD:EE:01`.
- The whole page stays under 200,000 bytes (`tests/test_web_static.py`). It is at about 195,100, so page code must be very small. No device words (`soc`, `wattcycle`, `renogy`, `pv_`, `cell_`) and no URLs in `web_static/js`. There are no JavaScript tests: check page changes in a browser with `uv run bluepowmon demo --port 8770`.
- Owner decisions that are not open: page and MCP work without a token by default; `keep_days = 0` (keep everything) stays possible.
- Nothing here has been tried on hardware. Say so in the docs where it matters.

## Review Focus

Failure modes that are easy to miss; each has a test in the task named.

1. A thread (history, roll-up, backup) still has the old database file open while the store changes to another file (Task 14).
2. A poll interval stretched by back-off looks like a stuck loop, so the dead-man ping stops and the watchdog restarts the service (Task 18).
3. Saved cold limits used after a restart are lower than what the battery has now, and charging is switched on in the cold (Task 11).
4. The Pi boots with an old or future clock and then jumps: readings are pruned or a calibration starts or ends (Tasks 10 and 17).
5. The database comes back after a time in memory and the in-memory defaults overwrite the saved mode or calibration schedule (Task 12).

---

## File Structure

| File | Tasks | Responsibility |
|---|---|---|
| `src/bluepowmon/drivers/wattcycle.py`, `renogy.py`, `scan.py` | 1, 3, 8, 18 | connect limit, clean end of a session, address check, nonsense readings, "not found" as its own error |
| `src/bluepowmon/notify.py`, `delivery.py` | 2, 5, 21 | what counts as delivered, bounded outbox, delivery facts |
| `src/bluepowmon/config.py`, `options.py` | 3, 8-10, 13, 19 | validation, new keys |
| `src/bluepowmon/lockfile.py` (new) | 4 | one process per database |
| `src/bluepowmon/alerts.py` | 6, 8, 11 | rules and their texts |
| `src/bluepowmon/store.py` | 7, 12, 14, 15, 17 | durable state, exchangeable connection, roll-up table, prune |
| `src/bluepowmon/controller.py` | 8, 9, 10, 12 | low-cell override, discharge guard, calibration |
| `src/bluepowmon/clock.py` (new) | 10 | whether the wall clock can be trusted |
| `src/bluepowmon/monitor.py` | 8, 10, 11, 18 | limits, back-off |
| `src/bluepowmon/service_alerts.py`, `keeper.py` (new) | 12-15 | alerts of the service; the database task |
| `src/bluepowmon/backup.py` (new) | 13, 14 | make, check, find backups; damaged files |
| `src/bluepowmon/rollup.py` (new), `history.py` | 15, 16 | hourly summaries and their use |
| `src/bluepowmon/adapter.py`, `recovery.py` (new), `radio.py` | 18, 19 | BlueZ, what to do when nothing is heard |
| `src/bluepowmon/listener.py`, `web.py`, `web_static/js/*` | 16, 20, 22 | slow links, gzip, page |
| `src/bluepowmon/control_api.py`, `mcp_server.py` | 16, 21 | faults in the status |
| `deploy/`, `README.md`, `docs/` | 23 | deployment |

---

### Task 1: Every Bluetooth session is ended and has a connect limit

**Files:**
- Modify: `src/bluepowmon/drivers/wattcycle.py` (`WattcycleBattery.__init__` 446, `_session` 461-481)
- Modify: `src/bluepowmon/drivers/renogy.py` (`RenogyCharger.__init__` 350, `_open` 397)
- Modify: `src/bluepowmon/drivers/scan.py` (comment at 45-46), `src/bluepowmon/monitor.py` (comment at 57-59)
- Test: `tests/test_wattcycle.py`, `tests/test_renogy.py`

**Why:** bleak 3 opens a D-Bus connection per `BleakClient` and closes it only in `BleakClient.disconnect()`. `WattcycleClient.disconnect()` does nothing when `_client.is_connected` is already false, so each link that drops mid-session leaks one connection; the bus allows 256. bleak's connect limit is 30 s by default, which with the 20 s scan does not fit into `DRIVER_TIMEOUT_S` (45 s).

**Interfaces:**
- Produces: `CONNECT_TIMEOUT_S = 10.0` in `drivers/scan.py`, used by both drivers. In `wattcycle.py` a private `_Client(WattcycleClient)`, the new default of `client_factory`.

**Decisions:**
- The library offers no timeout, so `_Client.connect()` repeats what `WattcycleClient.connect()` does (read it in `.venv/Lib/site-packages/wattcycle_ble/client.py`), with `BleakClient(self._address, timeout=CONNECT_TIMEOUT_S)`. Set `self._client` before awaiting `connect()`, so a failed connect is cleaned up too.
- `_session`'s `finally` first awaits `client.disconnect()` as now, then always awaits `disconnect()` on `getattr(client, "_client", None)` if that is not None. Each has its own `try`, logging at debug level. bleak returns at once if the bus is already released, so calling twice is harmless.
- Renogy: the default `client_factory` becomes `lambda target: BleakClient(target, timeout=CONNECT_TIMEOUT_S)`. `close()` already always disconnects; leave it.
- Do not change `DRIVER_TIMEOUT_S`, `FIND_TIMEOUT_S`, or the order of frames sent.

- [ ] **Step 1: failing tests** in `tests/test_wattcycle.py`, with a fake `BleakClient` patched into the driver module that counts `connect`/`disconnect` and has a settable `is_connected`:
  - `test_a_link_that_drops_mid_session_is_still_disconnected`: `is_connected` turns False during the first command; `read()` raises `DriverError`; the fake's `disconnect` ran at least once.
  - `test_a_failed_connect_is_disconnected`: `connect` raises; `disconnect` ran.
  - `test_the_connect_limit_is_passed_on`: the fake was built with `timeout == 10.0`.
  - `test_a_failing_library_disconnect_does_not_skip_the_inner_one`.
  In `tests/test_renogy.py`: `test_the_connect_limit_is_passed_on`.
- [ ] **Step 2:** `uv run pytest -q tests/test_wattcycle.py tests/test_renogy.py`; expect the new ones to fail.
- [ ] **Step 3:** implement. Correct both comments: a call takes at most 20 s to find and 10 s to connect, which leaves 15 s for the exchange before `DRIVER_TIMEOUT_S`.
- [ ] **Step 4:** run the two files, then the full suite and ruff.
- [ ] **Step 5:** commit `fix: a dropped Bluetooth link no longer leaks a D-Bus connection, and connecting is limited to 10 s`

### Task 2: Quiet logs, and only a 2xx answer counts as delivered

**Files:**
- Modify: `src/bluepowmon/cli.py` (`main` 313, `_run` 207), `src/bluepowmon/notify.py` (`NtfyNotifier.send` 67-93, `deadman_ping` 228-235)
- Test: `tests/test_cli.py`, `tests/test_notify.py`

**Why:** at INFO level httpx logs every URL, which puts the secret ntfy topic and the dead-man URL into the journal, and wattcycle_ble logs three lines per session. A 3xx answer (a captive portal, an http to https redirect) counts as delivered today, so the alert is lost.

**Interfaces:**
- Produces: `cli.setup_logging() -> None`: the present `basicConfig`, plus level WARNING for the loggers `httpx`, `httpcore` and `wattcycle_ble`. `cli.main` calls it.
- Produces: `cli.warn_insecure(cfg: Config) -> None`: one warning per key of `notify.ntfy_url`, `notify.deadman_url` that is set and does not start with `https://`. It names the key, never the URL. Called in `_run`.

**Decisions:** delivered means `200 <= status < 300`. The order in `send` stays: a `PERMANENT_STATUS` first (dropped), then any other non-2xx is a warning with the number and `return False` (retried). Redirects are not followed: the token would go along. `deadman_ping` returns True only for 2xx and logs a warning with the status otherwise.

- [ ] **Step 1: failing tests**
  - `tests/test_notify.py`: `test_a_redirect_is_not_a_delivery` (301, 302, 307: `send` is False, the outbox row stays); `test_deadman_ping_needs_a_2xx` (204 True, 302 and 404 False).
  - `tests/test_cli.py`: `test_a_send_does_not_log_the_url`: call `setup_logging()`, send through a real `httpx.AsyncClient` with a `MockTransport` to a URL with a made-up topic; the topic is in no log record. Restore logger levels in a fixture.
  - `test_plain_http_is_warned_about_without_the_url`: the key is in the log, the host is not; nothing for https or an empty value.
- [ ] **Step 2:** run them, expect failures.
- [ ] **Step 3:** implement. Check that no other log line in `notify.py` contains the URL: `%r` of an httpx exception can. Log `type(exc).__name__` for `httpx` errors instead, with a test.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: a redirect no longer counts as a delivered alert, and the log keeps the notification URLs to itself`

### Task 3: Config mistakes are found at the start

**Files:**
- Modify: `src/bluepowmon/config.py` (`_driver_config` 164, `_check_shared_address` 236, `_validate_control` 305, `_validate` 336, `_validate_alerts` 358, `load_config` 404), `src/bluepowmon/drivers/__init__.py`, `src/bluepowmon/drivers/wattcycle.py` (`from_config` 443), `src/bluepowmon/drivers/renogy.py` (`RenogyConfig.validate` 223), `docs/adding-a-device.md` ("Config keys of its own")
- Test: `tests/test_config.py`

**Interfaces:**
- Produces in `drivers/__init__.py`: `normal_address(address: str) -> str` (strip, upper case, `-` to `:`) and `check_ble_address(address: str) -> None` (ValueError unless six hex pairs joined by `:` or all by `-`, or a UUID, which bleak uses on macOS).
- Produces: `WattcycleConfig(DeviceConfig)` in `wattcycle.py` with only a `validate()`, set as `config_type`. `RenogyConfig.validate` checks the address too. Third-party drivers and the fakes are not checked: their address may be anything.

**Decisions:**

| Input | Result |
|---|---|
| file is not UTF-8 (`UnicodeDecodeError`) | `ConfigError("<path> is not UTF-8 text")`, so exit 78 |
| address with spaces around it | stripped in `_driver_config` before `validate` |
| address in no known format (built-in drivers) | ConfigError naming `<table>.address`; the message does not repeat the value |
| the same address written with `-`, `:` or another case | the same device: `_check_shared_address` compares `normal_address` |
| `ntfy_url` or `deadman_url` set but not `http://` or `https://` with a host | ConfigError naming the key, not the URL |
| `deadman_url` with a query string while `deadman_fail_suffix` is not empty | ConfigError: the suffix would be added to the query. Say: set `deadman_fail_suffix = ""` or use a URL without `?` |
| `[alerts]` value whose name ends in `_hold_s`, or a name in `options._SILENCE`, below 0 | ConfigError |
| `db_path` empty, a directory, or not absolute | ConfigError. `:memory:` is refused too. Accept an absolute Windows path on Windows (`Path.is_absolute`) |
| raise and clear threshold the wrong way round (`options.ALERT_PAIRS`) | log a warning naming both keys and go on: `options._check_alert_pairs` says that pairs in the file are the owner's business. Judge the file's values over the defaults |
| `control.low_soc` below 10 | log a warning: little is left if a charge fails |

`options` imports `config`, so import `ALERT_PAIRS` inside the function, as `_own_alerts` does with `alerts`. `validate_config` also runs for options changed while running: put the two warnings in `load_config`, so they appear once. The checks on `control.*_s` (at least 1) exist already.

- [ ] **Step 1: failing tests:** one parametrized case per row above, following `test_out_of_range_value_is_rejected`; `test_mac_formats_are_the_same_device`; `test_an_address_is_stripped`; `test_url_errors_do_not_repeat_the_url`; `test_a_third_party_driver_checks_its_own_address`.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement. Tests that use relative db paths or odd addresses with a built-in driver need new values; keep what they check.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: addresses, URLs, paths and alert limits are checked when the config is read`

### Task 4: One process per database, and starlette is a declared dependency

**Files:**
- Create: `src/bluepowmon/lockfile.py`, `tests/test_lockfile.py`
- Modify: `src/bluepowmon/cli.py` (`main` 324-330), `pyproject.toml`, `uv.lock`, `README.md` ("Running"), `docs/bench-setup.md` (section 6)
- Test: `tests/test_cli.py`

**Why:** `bluepowmon snapshot` beside a running service, or two services, compete for the one connection each device accepts and for the database.

**Interfaces:**
- Produces: `lockfile.InUse(Exception)`; `lockfile.hold(db_path: str) -> ContextManager[None]`, holding an exclusive lock on `<db_path>.lock` while entered; `cli.EXIT_IN_USE = 75`.

**Decisions:**
- `fcntl.flock(fd, LOCK_EX | LOCK_NB)`. The kernel drops the lock when the process ends in any way, so a leftover file never blocks a start. Never delete the file. Where `fcntl` cannot be imported (Windows) `hold` does nothing.
- Open with `O_RDWR | O_CREAT | O_CLOEXEC`, mode 0644. On `PermissionError` open an existing file read-only: `flock` works on that too, so another user's `snapshot` still finds the service. If neither works (no directory, read-only file system) log a warning and go on without a lock: it must not keep the service from running.
- Held: print `error: bluepowmon is already running with this database (<path>). Stop it first: sudo systemctl stop bluepowmon` and return 75. The unit has `Restart=always` and `RestartPreventExitStatus=78`, so systemd tries again every 10 s and starts once the snapshot has ended. Exit 78 would strand it.
- `run` and `snapshot` hold it; `demo` has its own temporary database and does not.
- `starlette>=1.11,<2` in `dependencies`; run `uv lock`. Only the project's own entry in `uv.lock` may change.

- [ ] **Step 1: failing tests**
  - `tests/test_lockfile.py` (skip without `fcntl`): a second `hold` in a child process raises `InUse`; after the child holding it is killed, `hold` works; a directory that does not exist logs a warning and enters.
  - Runs everywhere: with a fake `fcntl` in `sys.modules` whose `flock` raises `BlockingIOError`, `hold` raises `InUse`.
  - `tests/test_cli.py`: `run` and `snapshot` return 75 and print "already running" when `hold` raises `InUse`, and build no driver.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement; take the lock before the database is opened.
- [ ] **Step 4:** `uv lock --check`, full suite and ruff.
- [ ] **Step 5:** commit `feat: a second bluepowmon on the same database says so instead of competing for the devices`

### Task 5: The outbox stays small during a long outage

**Files:**
- Modify: `src/bluepowmon/store.py` (outbox, 377-396), `src/bluepowmon/notify.py` (`enqueue` 155, `flush` 190)
- Test: `tests/test_store.py`, `tests/test_notify.py`

**Why:** each urgent alert adds a repeat every 30 minutes. After weeks without internet there are thousands of rows; every flush parses them all, then deletes stale ones in one commit each.

**Interfaces:**
- Produces: `Store.outbox_replace(event_json: str, drop: Sequence[int]) -> int` (delete these ids and insert, in one transaction; returns the new id) and `Store.outbox_done_many(row_ids: Sequence[int]) -> None` (one transaction).

**Decisions:**
- `Dispatcher.enqueue` of an event with `kind == "repeat"` drops the queued rows with the same `(device, key)` and kind `repeat`. Raised, cleared and note rows are never dropped. Rows that a notifier has accepted already (`self._sent`) go too, with their `_sent` entry.
- A row being sent at this moment must not be dropped: `flush` awaits in between. Keep its id in `self._sending: int | None` and leave that row out.
- To find the rows without parsing the queue each time, keep `self._repeats: dict[tuple[str, str], int]` (newest repeat per alert), filled from `outbox_pending()` at the first `enqueue`, updated in `enqueue` and `_done`. Provide `Dispatcher.forget_queue() -> None`, which clears `_repeats`, `_sent` and `_added`: Task 12 calls it when the database is exchanged.
- `flush` collects the stale repeats (older than `LATE_AFTER_S`) at its start and removes them with one `outbox_done_many`.
- Ordering, `ROUND_MAX` and the handling of a refused row stay as they are.

- [ ] **Step 1: failing tests** in `tests/test_notify.py`: `test_a_repeat_replaces_the_unsent_one_before` (raised plus 100 repeats give 2 rows, the last with the newest message); `test_repeats_of_other_alerts_and_devices_stay`; `test_a_repeat_being_sent_is_not_dropped` (a notifier that enqueues during `send`); `test_stale_repeats_go_in_one_transaction` (500 stale rows: count calls with a spy store, one delete call); `test_replacing_works_after_a_restart` (a new Dispatcher on the same store). In `tests/test_store.py`: a failing insert in `outbox_replace` keeps the old rows.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: an outage no longer piles up repeats of the same alert`

### Task 6: Alerts say what is true now

**Files:**
- Modify: `src/bluepowmon/alerts.py` (`Rule` 140, RULES 377-471, `active` 538, `snapshot`/`_restore` 549-566, `_step` 584, `_raise` 620), `config.example.toml` (alert keys)
- Test: `tests/test_alerts.py`

**Why:** (a) `cold_blocked_long` has two triggers but one key: raised after 24 h at 60 %, it stays silent when the charge falls below 40 %. (b) A repeat carries the text from when the alert was raised. (c) A second protection flag that joins an active one is never reported.

**Interfaces:**
- Produces: rule key `cold_blocked_low` (warning, title "Charging blocked by cold and the charge is low"), raising on `_cold_blocked_low_soc` after `cold_blocked_low_hold_s`, clearing with `_not(_cold_blocked)`. `cold_blocked_long` keeps only its first trigger.
- Produces: `Rule.members: Callable[[_View], frozenset[str] | None] | None = None`: the flags behind the alert, None when the data is missing. Set for `protection` (`v.unexpected`) and `battery_warning_flag` (`_unexpected_warnings`).

**Decisions:**
- Thresholds: `cold_blocked_long_soc` and `cold_blocked_long_hold_s` keep their names because config files and saved options may have them. `cold_blocked_long_soc` stays the limit of the new rule. `cold_blocked_long_hold_s` is no longer read, with that comment beside it. New: `"cold_blocked_low_hold_s": 0`.
- At a repeat, and in `active()`, the message is rebuilt from the present view when the rule's data is there; otherwise the last one stays. `_step` tries `rule.message(v)` for an active alert when `v.ctx.battery` (for charger rules `v.ctx.charger`) is not None, stores it in `self._messages`, and keeps the old one if building it raises `TypeError`, `ValueError` or `AttributeError` (a missing optional value) or gives a text without flags for a rule with members.
- Members: the engine keeps the union of the flags reported since the alert was raised, `self._members: dict[str, set[str]]`. While it is active, a flag that is not in the set gives one event of kind `raised` with the present message, joins the set and restarts the repeat timer. A flag that goes and comes back does not raise again. The set is dropped when the alert clears, and is part of `snapshot()` as `"members": {key: [flags]}`. A saved state without it (from the version before) takes the flags of the first reading as known.
- No new event while the battery is only silent: missing data changes nothing.

- [ ] **Step 1: failing tests:** `test_low_charge_while_cold_blocked_is_its_own_alert` (raised at 24 h with 60 %, then 39 % raises `cold_blocked_low`); `test_a_repeat_has_the_present_value` (`soc_urgent` raised at 14 %, repeat at 9 % says 9); `test_active_shows_the_present_value`; `test_a_repeat_without_data_keeps_the_last_text`; `test_a_second_protection_flag_raises_again_once`; `test_known_flags_survive_a_restart`; `test_a_state_saved_by_the_version_before_does_not_raise_again`. Add the row of the new rule to the table behind `test_every_rule_has_a_table_row_and_a_hold_time`.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: a repeated alert has the present value, and a new protection flag or a low charge in the cold is reported`

### Task 7: The mode and all options survive a power cut

**Files:**
- Modify: `src/bluepowmon/store.py` (`add_change` 266-289, `set_state` 369), `src/bluepowmon/service.py` (`_load_options` 196, `_save_options` 230, `set_option` 235), `docs/mcp.md` ("Options and the config file"), `docs/web-ui.md`
- Test: `tests/test_store.py`, `tests/test_service.py`, `tests/test_end_to_end.py`

**Why:** the mode is saved already (state key `options`) and read again at the start. But with `synchronous=NORMAL` a power cut soon after can lose it. And if reading it fails once, `_load_options` returns `{}` and the next change overwrites everything saved.

**Interfaces:**
- Produces: `Store.set_state(key: str, value: str, *, durable: bool = False) -> None`; a private context manager `Store._durable()` holding what `add_change` does now (commit, `PRAGMA synchronous=FULL`, one transaction, back to NORMAL in `finally`), used by both.
- Produces: `Service._options_unread: bool`.

**Decisions:**
- `_save_options` writes durably. Options change rarely, so the extra sync costs nothing.
- `_load_options` tries twice. If the database raises both times, `_options_unread` is True, a warning is logged and a WARNING note event `options_unread` is posted once delivery exists: "The saved options, such as the mode, could not be read; the values of the config file apply". A text that is not JSON or not a table counts as read (nothing in it can be used).
- While `_options_unread`, `_save_options` first reads the saved text again. If that works, saved options that were not changed since the start are kept in the text that is written (they apply after the next restart), and the flag ends. If not, it raises, so `set_option` refuses the change and says that nothing was changed.
- Which mode applies is written down in the docs: the last one set on the page or through MCP; the one in the config file if none was set, the database is new, or the saved ones cannot be read. An unknown mode charges as in travel mode.

- [ ] **Step 1: failing tests**
  - `tests/test_store.py`: `test_durable_state_is_committed_with_full_sync` and one for the restore after a failure, like the two for `add_change` at 737 and 755.
  - `tests/test_service.py`: `test_the_mode_survives_without_a_clean_close`: open a file store, `set_option("battery", "mode", "storage")`, copy the `.db`, `-wal` and `-shm` files elsewhere without closing, open the copy with a new `Service`: the monitor's mode is storage. The same for travel over a config file that says storage. `test_options_that_could_not_be_read_are_not_overwritten`.
  - `tests/test_end_to_end.py`: `test_the_mode_holds_after_a_restart`: with `System`, change the mode through the web API or MCP, stop, start on the same file, ask the status: the mode is the changed one and the battery's decisions follow it.
- [ ] **Step 2:** run. The first and third are expected to fail; the copy test may pass already and stays as a guard.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: a changed mode is on the SD card at once and is never overwritten because it could not be read`

### Task 8: Nonsense readings are refused, and a low cell gets charge

**Files:**
- Modify: `src/bluepowmon/drivers/wattcycle.py` (`read` 483), `src/bluepowmon/readings.py`, `src/bluepowmon/config.py` (`ControlConfig`, `_validate_control`), `src/bluepowmon/controller.py` (`snapshot`/`_restore` 143-181, `_wanted` 277, `step` 304), `src/bluepowmon/monitor.py` (`_poll` 621, `_end_charging_off` 672), `src/bluepowmon/alerts.py` (`_EVENT_TIERS`, `_EVENT_MESSAGES`), `config.example.toml`, `docs/mcp.md` ("The charging option")
- Test: `tests/test_wattcycle.py`, `tests/test_readings.py`, `tests/test_controller.py`, `tests/test_service.py`, `tests/test_config.py`

**Why:** in storage mode only the state of charge decides, and that is a count that drifts over months. If it reads 55 % while the cells are empty, charging stays off until the battery cuts out.

**Interfaces:**
- Produces: `readings.is_low_voltage(flag: str) -> bool`: the lower-case name contains `overdischarge` (`cell_overdischarge` and `total_overdischarge` in the docstring of `readings.py`; say there that these allow charging in storage mode).
- Produces: `ControlConfig.low_cell_v: float = 3.10` (validated 2.5 to 3.3; 0 turns the voltage part off).
- Produces: `ChargeController.low_cell: bool` (property) and the events `low_cell_on`, `low_cell_off`; snapshot key `low_cell`.

**Decisions:**
- *Driver:* in `read()`, after `to_reading`, raise `DriverError("implausible reading: <what>")` for a state of charge outside 0-100, no cells, or any cell outside 1.5-4.5 V. Not in `to_reading`: its tests use partial objects. The reading is then treated as no answer.
- *Condition:* the lowest cell is below `low_cell_v` in 3 consecutive readings, or a flag for which `is_low_voltage` holds is present (at once). Three polls ride out a short load. A reading without cells neither counts nor resets. `step()` is called again with an old reading when a poll fails: count a reading only once, by its `ts`.
- *Effect:* it latches only when the other rules want charging off (the band, or `charging = "off"`), and then charging is wanted. So a low cell in travel mode does nothing new.
- *End:* the state of charge is not trusted any more, so it is held until the battery is full: `soc >= 100`, an `over_voltage` flag, or the highest cell at or above 3.50 V. A change of mode ends it as well; the condition can latch it again.
- *Safety:* it only changes `wanted`. Below the cold limit the decision is `cold_blocked` as always, and with `allow_writes = false` nothing is sent.
- *`charging = "off"`:* `_wanted` returns `self._guard_active or self._low_cell` for it. The monitor ends the option when `controller.low_cell` turns true, through `_end_charging_off`, which gets a `reason` for its message ("... at 41% state of charge" or "... because a cell is low"). `_end_charging_off` runs before the controller step in `_poll`; call it once more after the step.
- *Notes:* `low_cell_on` is a WARNING: "Charging allowed although the state of charge says it is not needed: a cell is low. The state of charge shown is probably wrong; it is corrected by a full charge". `low_cell_off` is INFO.
- The latch survives a restart through the snapshot, so a service that restarts often still finishes the charge.

- [ ] **Step 1: failing tests**
  - Driver: each kind of nonsense raises `DriverError`; the limits themselves (0 %, 100 %, 1.5 V, 4.5 V) pass.
  - Controller: `test_low_cell_in_three_readings_wants_charge`; `test_two_low_readings_are_not_enough`; `test_the_same_reading_counts_once`; `test_an_over_discharge_flag_acts_at_once`; `test_low_cell_is_held_until_full` (55 % rising to 80 %, still on; highest cell 3.50 V ends it and the band wants off); `test_low_cell_respects_the_cold_rule` (temperature below the trip, missing, and stale: no command); `test_low_cell_survives_a_restart`; `test_low_cell_does_nothing_in_travel_mode`.
  - Service: `test_a_low_cell_ends_charging_off` (the option is auto, saved, one warning); with `allow_writes = false` the fake battery got no write.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement. Extend the docstring of the controller's rules.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `feat: a battery with a low cell is charged even if its state of charge says otherwise`

### Task 9: The discharge guard no longer switches with every load cycle

**Files:**
- Modify: `src/bluepowmon/controller.py` (`_update_guard` 207-229), `src/bluepowmon/config.py` (`ControlConfig`), `src/bluepowmon/alerts.py` (rule `discharge_guard` 440), `config.example.toml`
- Test: `tests/test_controller.py`, `tests/test_service.py`

**Why:** a fridge that draws 6 A for 12 minutes and 0.3 A for 18 minutes makes the guard come and go each cycle: 96 Charge MOS writes and 192 messages a day.

**Interfaces:**
- Produces: `ControlConfig.discharge_guard_linger_s: int = 21600` (at least 1, by the existing `*_s` check).

**Decisions.** The guard starts as now (Charge MOS off, `discharge_guard_a` for `discharge_guard_hold_s`). While it is active it ends in one of two ways:

1. **A charger is there:** the current has been positive (above 0) in every reading for the release time. The release time is `discharge_release_s` (10 minutes), doubled for each such release in the last `discharge_guard_linger_s`, up to 8 times. So with a charger present and the charge at or above `high_soc`, charging goes off 10 minutes after the first load, and a load cycling on weak solar still cannot switch every few minutes.
2. **The loads have gone:** `discharge_guard_linger_s` has passed since the last reading at or beyond `-discharge_guard_a`, and the present release condition holds (above `-discharge_release_a` for `discharge_release_s`).

- Otherwise charging stays allowed. That costs nothing: without a charger the battery only discharges, and `low_soc` would switch it on anyway.
- After the end the band decides, as now. `above_band` is not touched: it looks at the state of charge.
- All of it is monotonic and not saved. After a restart the guard starts anew within `discharge_guard_hold_s`, one write at most (shutdown switches charging on anyway).
- One raised and one cleared message per episode follow from this. Change the rule's text to "Discharge guard on: charging stays allowed until the loads have been off for some hours".
- Do not change the start condition, the cold rule or the effect in travel mode.

- [ ] **Step 1: failing tests**
  - `test_a_cycling_load_does_not_flap`: a battery model stepped every 60 s for 48 h: storage, 58 %, no charger, 6 A for 12 minutes and 0.3 A for 18 minutes, Charge MOS following the commands. At most 2 commands in total, one `guard_on`, no `guard_off`.
  - `test_a_cycling_load_on_weak_solar_is_bounded`: positive current for 15 minutes between loads: at most 24 commands in 24 h.
  - `test_with_a_charger_present_the_guard_ends_after_ten_minutes`: 61 %, +8 A after the load: off is commanded 600 s after the current turned positive.
  - `test_the_guard_ends_after_the_loads_have_been_gone_for_hours`; `test_a_small_steady_load_keeps_the_guard_on` (3 A for 24 h).
  - `tests/test_service.py`: 24 h of the first pattern give one `discharge_guard` message.
  - Rewrite `test_discharge_guard_releases_after_10min_under_1a` for the new rules.
- [ ] **Step 2:** run, expect the first to fail with about 192 commands.
- [ ] **Step 3:** implement; explain both ends in the docstring and in config.example.toml.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: a load that comes and goes no longer switches charging on and off all day`

### Task 10: Calibration waits for warmth and a clock that can be trusted

**Files:**
- Create: `src/bluepowmon/clock.py`, `tests/test_clock.py`
- Modify: `src/bluepowmon/controller.py` (`MIN_PLAUSIBLE_WALL` 36, `snapshot`/`_restore`, `_update_calibration` 231-275, `step` 304), `src/bluepowmon/monitor.py` (`Runtime` 135, `_control` 776), `src/bluepowmon/service.py` (`__init__`, `_heartbeat` 446), `src/bluepowmon/config.py` (`calibration_days`), `src/bluepowmon/alerts.py` (`calibration_timeout` text), `config.example.toml`, `docs/mcp.md` (options table)
- Test: `tests/test_controller.py`, `tests/test_service.py`

**Why:** the 48 h limit runs on the wall clock, which jumps on a Pi without a real-time clock, and runs on while cold blocks charging. A timeout then costs 30 days. And monthly calibration keeps a battery on shore power near full, because nothing discharges it afterwards.

**Interfaces:**
- Produces:
  ```python
  class ClockWatch:
      def __init__(self, mono: Callable[[], float], wall: Callable[[], float]) -> None: ...
      def observe(self) -> bool      # look at both clocks now; returns trusted
      @property
      def trusted(self) -> bool
  ```
  `MIN_PLAUSIBLE_WALL` moves to `clock.py`; `controller.py` goes on exporting it.
- Produces: `Runtime.clock: ClockWatch` (default factory from `mono` and `wall`), observed at each poll and each heartbeat. `ChargeController.step(..., clock_ok: bool = True)`.
- Snapshot keys: `calibration_elapsed_s` and `calibration_retry` ("0"/"1") replace `calibration_started`, which is ignored when read.

**Decisions:**
- *Trusted:* the wall clock is at or after `MIN_PLAUSIBLE_WALL`, and for 300 s the difference between wall and monotonic time has not changed by more than 30 s between two looks. Starting up counts as a jump, so nothing is trusted for the first 5 minutes. A clock that is wrong but steady cannot be told; Task 17 limits what that costs.
- *Start:* storage mode, calibration possible as now, `clock_ok`, not cold-blocked (`_cold_blocks(r)` is False, whatever Charge MOS is), and due.
- *Due:* `calibration_days` after `last_calibration`, or 3 days (or `calibration_days` if that is less) while `calibration_retry` is set. A timeout sets `last_calibration` to now and `calibration_retry`; a completed calibration clears the flag.
- *48 h limit:* sum monotonic time between steps, at most 300 s for each, only while not cold-blocked. No wall clock is involved. Save the sum rounded down to half hours, so the state is not written at every poll; a restart loses at most half an hour of the count.
- *`last_calibration`:* set only with `clock_ok`. If a calibration ends without, keep "done but not dated" in memory and date it at the first trusted step. It never moves backwards, with one exception: if it is more than `calibration_days` in the future it came from a wrong clock, and becomes now. Otherwise calibration would be off for years.
- *Default:* `calibration_days = 120`. In config.example.toml: "On shore power nothing discharges the battery after a full charge, so each calibration leaves it near full for weeks. Every few months is enough to correct the state of charge." Saved options and existing config files keep their value.
- The timeout text says that it is tried again in 3 days.

- [ ] **Step 1: failing tests**
  - `tests/test_clock.py`: not trusted before 300 s; a jump of an hour either way ends the trust for 300 s; 1 s of drift per look does not; a clock before 2023 is never trusted.
  - `tests/test_controller.py`: `test_no_calibration_starts_while_cold`; `test_cold_time_does_not_count_towards_the_limit`; `test_a_wall_clock_jump_neither_starts_nor_ends_a_calibration` (+90 days and -90 days with `clock_ok=False`); `test_a_timeout_is_tried_again_after_three_days`; `test_last_calibration_does_not_go_back`; `test_a_date_far_in_the_future_is_replaced`; `test_the_elapsed_time_is_saved_in_half_hours`.
  - Rewrite the existing tests that rest on the wall-clock limit or on 30 days: `test_calibration_starts_after_30_days_and_ends_at_100`, `test_calibration_times_out_after_48_h`, `test_calibration_timeout_sets_last_calibration`, `test_calibration_started_survives_restart`, `test_calibration_clock_jump_back_restarts_limit`, `test_last_calibration_in_the_future_is_pulled_back_to_now`.
  - `tests/test_service.py`: a boot with a clock 200 days ahead that is corrected after a minute starts no calibration.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: calibration counts only time in which it could charge, ignores clock jumps, and is due every 120 days`

### Task 11: A battery whose cold limits cannot be read is still controlled, and reported

**Files:**
- Modify: `src/bluepowmon/monitor.py` (`_poll` 608, `_read_limits` 696-715, `_limits_refresh_due` 727, `_refresh_limits` 735, `_control` 773, `_context` 814, `shutdown` 870, `POLL_CALLS` 61), `src/bluepowmon/alerts.py` (`Context`, `DEFAULT_THRESHOLDS`, RULES), `src/bluepowmon/options.py` (`_SILENCE` 76), `config.example.toml`
- Test: `tests/test_service.py`, `tests/test_alerts.py`, `tests/test_hooks.py` (1053-1061)

**Why:** without limits there is no controller. If that read keeps failing after a restart while readings work, a battery with Charge MOS off is never charged again, and no alert says so.

**Interfaces:**
- Uses: `ChargeController.doubt_limits()` and `set_limits()`: in doubt, "on" also needs the cell at or above `COLD_TRIP_RANGE_C[1]`, 10 C, the highest trip there can be.
- Produces: state key `self._state_key("limits")` with `{"trip_c": ..., "recover_c": ...}`; `Context.limits_unread_s: float | None = None`; rules `limits_unread` (warning, 1800 s) and `limits_unread_urgent` (urgent, 21600 s) with thresholds of the same names and `_hold_s` 0; `LIMITS_BEFORE_ON_S = 3600`; `POLL_CALLS = 5`.

**Decisions:**
- *Save:* after each good read of the limits, `_save_state` (writes only on a change).
- *Start:* `_read_limits` tries the battery. If that fails and there are saved limits that pass `check_cold_limits`, build the controller from them, call `doubt_limits()` at once and leave `_limits_at = None`. The present refresh path then tries at every poll, and `set_limits` ends the doubt. Without saved limits there is no controller, as now.
- *The clock of the alert:* seconds since limits were last missing, counted only over polls that gave a reading: a silent battery has its own alert. It ends with a fresh read, not with saved limits. Text: "The battery's charge low-temperature limit cannot be read, so charging is not controlled" without a controller; "... so charging is switched on only at 10 C or warmer" with saved ones. Both names join `_SILENCE` (a duration of at least 1 s). For a driver without `controls_charge` the value is None.
- *Before ON:* if the command is `CHARGE_ON` and `_limits_at` is None or older than 3600 s, call `_refresh_limits()` first, then judge again: (a) read: if the present reading is now below the limit, do not send; (b) failed: send only if the cell is at or above 10 C. If it is not sent, tell the controller `confirm_sent(..., ok=False, delivered=False)`, so the attempt is not used up and is tried again. Only with `allow_writes`; a dry run stays without an extra read.
- Put the judgement into the controller as `ChargeController.may_send_on(reading, age_s, certain: bool) -> bool` (fresh, `_cold_blocks` false, and with `certain=False` also at least 10 C), so the cold rule stays in one file.
- *Shutdown:* `shutdown()` already reads the limits again when `_limits_at` is None; with saved limits that now applies after a restart too.
- `POLL_CALLS` is 5, as the poll can now have a second limits read. The stall limit follows; change the number in `tests/test_hooks.py:1061`.

- [ ] **Step 1: failing tests**
  - `test_saved_limits_are_used_after_a_restart`: limits cannot be read, 45 %, Charge MOS off: at 12 C "on" is sent, at 8 C it is not although the saved trip is 0 C. (Review Focus 3)
  - `test_fresh_limits_end_the_doubt`; `test_saved_nonsense_is_ignored`.
  - `test_unread_limits_warn_after_30_minutes_and_are_urgent_after_6_hours`; `test_a_silent_battery_does_not_count`; `test_the_alerts_clear_with_a_fresh_read`.
  - `test_old_limits_are_read_again_before_on`: changed on the battery from 0 C to 8 C, last read 2 h ago, cell at 5 C: nothing is sent. `test_on_with_a_failed_read_needs_ten_degrees`.
  - `test_a_dry_run_reads_no_extra_limits`.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: charging goes on with the last known cold limits when they cannot be read, and that is reported`

### Task 12: The service runs without its database, and takes it back

**Files:**
- Create: `src/bluepowmon/service_alerts.py`, `src/bluepowmon/keeper.py`, `tests/test_service_alerts.py`, `tests/test_keeper.py`
- Modify: `src/bluepowmon/store.py` (`Store.__init__`, `open_store` 463), `src/bluepowmon/service.py`, `src/bluepowmon/monitor.py` (`_saved_state` 192), `src/bluepowmon/controller.py`, `src/bluepowmon/cli.py` (`_run` 207), `src/bluepowmon/control_api.py` (`_query_history` 564), `README.md`
- Test: `tests/test_service.py` (`test_unopenable_database_exits_1` 740), `tests/test_store.py`

**Why:** if the database cannot be opened for another reason than damage (card read-only or full, permissions), the program ends with 1 and systemd restarts it for ever: no monitoring, no charging control, no alert.

**Interfaces:**
- Consumes: `Dispatcher.forget_queue()` (Task 5), `Service._load_options` and `_options_unread` (Task 7).
- Produces:
  ```python
  class ServiceAlerts:                       # alerts about the service itself, device ""
      def __init__(self, post: Callable[[AlertEvent], None], mono, wall,
                   repeat_s: Callable[[], float]) -> None: ...
      def set(self, key: str, tier: Tier, title: str, message: str | None) -> None
          # a message raises it, or repeats an urgent one once repeat_s has passed; None clears it
      def active(self) -> list[dict[str, str]]   # key, tier, title, message, since (ISO)

  class Keeper:
      def __init__(self, service: Service, store: Store, cfg: Config, *, sleep=asyncio.sleep) -> None
      async def run(self, stop: asyncio.Event) -> None   # never raises
      async def round(self) -> None                      # one look; what run() does each time
  ```
  `Store.in_memory: bool`; `Store.attach(other: Store) -> None` (close the own connection, take over the other's; `other` is unusable afterwards); `Store.trim(before: float) -> None`; `Service.alerts: ServiceAlerts`; `Service.database_returned() -> None`; `DeviceMonitor.state_lost() -> None` (empties `_saved_state`); `ChargeController.adopt(saved: dict[str, str]) -> None`.

**Decisions:**
- *One `Store` for good.* Service, monitors, delivery and `ControlApi` keep their reference; only the connection inside changes. All uses are on the event loop and no method awaits, so an exchange between two calls is safe.
- *Start:* `open_store` fails with something that is not damage: wait 5 s, try again, then use `Store(":memory:")`. The program no longer ends with 1. The options come from the config file, so the mode is the one written there. `open_store` for a damaged file stays as it is until Task 14.
- *Alert:* `database_unavailable`, urgent, repeated: "History is not being saved: the database cannot be opened (<error>). The mode and the other options are those of the config file".
- *Return:* every 10 minutes `Keeper.round` tries `open_store`. When it opens:
  1. Copy from memory into the file, in one transaction, readings, events, changes and the outbox (new ids for the outbox). Not the state.
  2. `store.attach(file)`, `dispatcher.forget_queue()`.
  3. `service.database_returned()`: apply each saved option that was not changed while in memory (track the changed `(target, key)`), skipping invalid ones with a warning; save the result; call `state_lost()` for each monitor.
  4. For each battery with a controller, `adopt` the saved controller state: `last_calibration`, `calibration_retry` and `storage_on` from the file, `cold_latched` as "either". Without this the calibration schedule would start again. A controller that finished a calibration in this run keeps its own date.
  5. Clear the alert.
  If step 1 or 2 fails, close the file and stay in memory until the next round.
- *Memory:* while in memory, `trim` readings and events to the last 24 h each round, so weeks do not fill the RAM.
- *History:* while in memory `ControlApi.history` answers with an `ApiError`: "history is not available: the database cannot be opened". `events` and `changes` work from memory.
- `run` starts `Keeper.run` beside the service in `cli._run_service`, and it ends with `stop`; `_demo` does not use one. Wait between rounds with `wait_first(sleep(...), stop)`. The keeper is not part of `_any_stalled`: a fault in it must not restart the service.
- Do not use a thread in this task. A database that opens after a failed card is small work, and the start does the same.

- [ ] **Step 1: failing tests**
  - `tests/test_service_alerts.py`: raise, no second event for the same key, repeat after `repeat_s` for urgent only, the text follows the last `set`, clear, clear without raise gives nothing.
  - `tests/test_store.py`: `attach` keeps the object usable and closes the old connection; `trim`.
  - `tests/test_keeper.py`: `test_the_file_is_taken_back_when_it_opens` (readings, outbox and events from memory are in the file); `test_the_saved_mode_applies_again_when_the_database_returns` (config travel, saved storage); `test_a_mode_changed_meanwhile_wins`; `test_the_calibration_date_of_the_file_is_kept` (all three: Review Focus 5); `test_a_failed_return_stays_in_memory`; `test_memory_is_trimmed`.
  - `tests/test_service.py`: replace `test_unopenable_database_exits_1` by one in which the service runs, polls and queues the urgent alert.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `feat: without its database the service goes on in memory and takes the file back when it opens`

### Task 13: Regular backups that are known to be good

**Files:**
- Create: `src/bluepowmon/backup.py`, `tests/test_backup.py`
- Modify: `src/bluepowmon/config.py` (`BackupConfig`, `Config.backup`), `src/bluepowmon/keeper.py`, `src/bluepowmon/demo.py` (`config`, 30: `every_days=0`), `config.example.toml`, `README.md` ("What is recorded")
- Test: `tests/test_config.py`, `tests/test_keeper.py`

**Interfaces:**
- Consumes: `Keeper.round`, `ServiceAlerts.set`, `ClockWatch.trusted` (`service` runtime).
- Produces:
  ```python
  @dataclass(frozen=True)
  class BackupConfig:
      dir: str = ""          # "" = the directory "backups" beside the database
      every_days: int = 7    # 0 = no backups
      keep: int = 2

  class Damaged(Exception): ...                       # the database itself failed the check
  def quick_check(path: str | Path, stop: Callable[[], bool]) -> str | None   # None = good
  def make(db_path: str, folder: Path, now: float, stop: Callable[[], bool]) -> Path
  def existing(folder: Path, now: float) -> list[Path]   # newest first, by name
  def thin(folder: Path, keep: int, now: float) -> None
  ```
  Files are `bluepowmon-YYYYMMDD-HHMMSS.db` in UTC. `Keeper.last_backup: tuple[float, bool, str] | None` (time, good, text), also in state key `backup`.

**Decisions:**
- `make`, in this order: create the folder; remove leftover `*.partial` files; free space at least 1.2 times the size of database and WAL plus 200 MB, else `OSError`; `quick_check` of the live file on a connection of its own (`mode=ro`), failing with `Damaged`; `VACUUM INTO` `<name>.partial`; `quick_check` of the copy; `fsync` of the file; `os.replace` to its name; `fsync` of the folder where the system allows it. Any failure removes the partial file.
- It runs in `asyncio.to_thread`, never on the event loop. Every connection has a progress handler asking `stop` (as in `history.query_history`), so the process can end during a backup.
- Due when the newest file's name is `every_days` old, or there is none and the service has run for an hour. Only while the clock is trusted and the store is not in memory. After a failure the next try is a day later. A name more than a day in the future came from a wrong clock: it does not count when working out whether one is due, and `existing` puts it last.
- `thin` runs only after a good backup and never removes the last good one.
- Good: an INFO note `backup_made` with size and duration. Failed: `alerts.set("backup_failed", WARNING, ...)`, cleared by the next good one. `Damaged`: log an error and raise `database_damaged` (urgent, "The database failed its check; ..."); Task 14 adds the repair.
- Validation: `every_days` 0 to 365, `keep` 1 to 50, `dir` empty or absolute.
- config.example.toml says: the default is on the same SD card and helps against a damaged file, not a dead card, so a USB stick or another disk is better; each copy is as large as the database (about 1 GB per year with `keep_days = 0`), which also is what the card has to write each time; a folder outside `/var/lib/bluepowmon` needs `ReadWritePaths=` in a drop-in for the unit.

- [ ] **Step 1: failing tests** in `tests/test_backup.py`: a copy opens and has the rows, also those only in the WAL; a file with overwritten pages (write garbage into the middle of a database of some MB) gives `Damaged` and no new file; too little space (patched `shutil.disk_usage`) leaves the old ones; `thin` keeps the newest two; a partial file is not listed and is removed; `stop` ends it with no file left. In `tests/test_keeper.py`: due after 7 days, not while the clock is not trusted, a failure warns once and is tried a day later, the event loop goes on during a slow backup (patch `make` to block on a threading event; another coroutine advances).
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff. Report the time and size for a one-year database from `demo_data.make`.
- [ ] **Step 5:** commit `feat: a checked copy of the database every week`

### Task 14: A damaged database is replaced by its backup

**Files:**
- Modify: `src/bluepowmon/store.py` (`_is_corrupt` 458, `open_store` 463-495, the connection), `src/bluepowmon/backup.py`, `src/bluepowmon/keeper.py`, `src/bluepowmon/cli.py` (`_run`, `_arguments` 284, `main` 313), `README.md`
- Test: `tests/test_store.py`, `tests/test_backup.py`, `tests/test_keeper.py`, `tests/test_cli.py`, `tests/test_service.py` (773)

**Interfaces:**
- Consumes: `backup.existing`, `backup.quick_check`, `Store.attach`, `Keeper` and the memory fallback with its return path (Task 12), `lockfile.hold` and `EXIT_IN_USE` (Task 4).
- Produces: `Store.damaged: sqlite3.DatabaseError | None`; `backup.salvage(path: Path) -> Salvaged`; `backup.put_aside(db_path: str, now: float) -> Path` (the renaming part of `open_store`, with `-wal` and `-shm`, same `.corrupt-<time>` names); `backup.restore(db_path: str, source: Path, stop) -> None`; CLI `bluepowmon restore --config FILE [--from FILE]`.

**Decisions:**
- *Noticing:* every damage error, in any method, sets `Store.damaged`. Use a `sqlite3.Connection` subclass whose `cursor()` returns a `sqlite3.Cursor` subclass; both record an error for which `_is_corrupt` holds, then raise it. (`Connection.execute` goes through `cursor()`; the error of a `SELECT` can come from `fetchone`/`fetchall`.) The caller sees the same error as now.
- *At open:* `open_store` also reads the newest row of `battery` and `charger` for every device present, through `latest_battery` and `latest_charger`, as part of the check that now reads two state keys.
- *Repair while running* (from `store.damaged`, or `Damaged` from the backup's check), in `Keeper.round`, which also wakes at once when `store.damaged` is set:
  1. Read what can be saved of `state`, `outbox` and `changes` into memory, best effort, table by table.
  2. Change to a new in-memory `Store` with those rows (`attach`), so polling and control go on. Options and controller state stay as they are in the running objects.
  3. In a thread: `put_aside`; find the newest backup that passes `quick_check`; copy it to `<db>.partial`, `fsync`, `os.replace`. If none is good there is no file and a new one is made.
  4. The return path of Task 12 attaches the file. State rescued in step 1 wins over the backup's; for `changes` rows with the same time, target and key are not doubled.
  5. Urgent note `database_repaired`: "The database was damaged. It was replaced by the backup of <date>; readings since then are missing. The damaged file is kept as <name>", or "... there was no good backup, so the history starts again".
- *At the start:* `open_store` finds damage: the same steps with the same text, but the service starts in memory at once and the keeper does step 3, so a large copy cannot exceed `TimeoutStartSec`. The rescued options apply from the start: read them before the `Service` is built. The event `database_reset` goes; its places in tests and docs become `database_repaired`.
- At most 3 repairs in 24 h. After that stay in memory with the alert `database_unavailable`: the card is failing. The service deletes a damaged file only when the free space is below 500 MB, and then keeps the newest 2.
- *Threads with the old file:* a history query, roll-up or backup may have it open. On Linux renaming is fine and they finish on the damaged file, or fail; their results must not be applied. Give the keeper a counter `generation`, raised at each `attach`; work begun under another number is dropped. On Windows the rename fails while a file is open: retry in the next round.
- *CLI restore:* take the lock (75 if held); without `--from` the newest good backup of the config's folder; check it; move the present files aside as `<db>.before-restore-<time>` (also `-wal`, `-shm`); copy, `fsync`, rename; if run as root on Linux, give the file the owner of its directory. Print what was done; 0 for done, 1 if there is no good backup, and then nothing was changed.

- [ ] **Step 1: failing tests**
  - `test_store.py`: an error on `execute` and one on `fetchall` set `damaged`; a locked database does not; damage in the newest reading's page is found by `open_store`.
  - `test_keeper.py`: `test_damage_while_running_restores_the_backup` (readings of the backup and new ones are there, the mode and the changes log are kept, the damaged file is kept, one urgent event); `test_without_a_backup_it_starts_again`; `test_a_damaged_backup_is_skipped`; `test_results_from_before_the_exchange_are_dropped` (Review Focus 1); `test_repairs_are_limited`; `test_polling_goes_on_during_a_repair`.
  - `test_cli.py`: restore picks the newest good one, `--from` is honoured, refuses with 75 while the lock is held, changes nothing without a good backup.
  - Adapt `test_cli_run_with_corrupt_database_starts_and_alerts`.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `feat: a damaged database is replaced by the newest good backup while the service runs`

### Task 15: Hourly summaries of every value, kept up as readings come in

**Files:**
- Create: `src/bluepowmon/rollup.py`, `tests/test_rollup.py`
- Modify: `src/bluepowmon/store.py` (schema), `src/bluepowmon/keeper.py`
- Test: `tests/test_store.py`, `tests/test_keeper.py`

**Why:** the hourly tables are filled only by pruning. With `keep_days = 0`, or 30 years, they stay empty and a chart of a year reads about 0.9 GB: near a minute on the Pi, which is the page's limit. They also hold only a few of the values.

**Interfaces:**
- Consumes: `history._value(field, declared)` (SQL for one field; make it public as `value_sql`), `Keeper.round`, the keeper's `generation`, `ClockWatch.trusted`.
- Produces the tables:
  ```sql
  CREATE TABLE hourly (device TEXT NOT NULL, field TEXT NOT NULL, hour INTEGER NOT NULL,
      n INTEGER NOT NULL, avg REAL, min REAL, max REAL,
      PRIMARY KEY (device, field, hour)) WITHOUT ROWID;
  CREATE TABLE hourly_progress (device TEXT PRIMARY KEY, done_to INTEGER NOT NULL,
      fields TEXT NOT NULL);
  ```
- Produces:
  ```python
  def signature(fields: Sequence[Field]) -> str      # changes when a key, source, scale or stepped does
  def summarise(db_path: str, kind: str, device: str, fields: Sequence[Field],
                start: int, end: int, stop: Callable[[], bool]) -> list[tuple]
      # rows for `hourly` from the readings with start <= ts < end; both are whole hours
  ```
  `Store.add_hourly(device, rows, done_to: int, fields: str) -> None` (INSERT OR REPLACE, one transaction with the progress); `Store.hourly_done(device) -> tuple[int, str] | None`; `Store.reopen_hourly(device, hour: int) -> None` (moves `done_to` back).

**Decisions:**
- One generic table and not a column per value: fields come from the drivers and change. A chart reads one range of the primary key per field. About 25 MB per device and year, against 0.5 GB of readings.
- The values are those the page shows (scale and products applied). For a stepped field `avg` is the last value of the hour, min and max as usual. A field without a value in an hour has no row. Values that are not numbers are skipped (`typeof(...) IN ('integer','real')`).
- An hour is complete 5 minutes after its end. `done_to` is the start of the first hour not yet done.
- *Each round, for each enabled device:* summarise the complete hours after `done_to` in slices of at most 24 hours, in a thread on a read-only connection, then store on the event loop. Between slices wait 4 times as long as the slice took, at least 5 s, so catching up takes at most a fifth of one core. Skip stretches without readings by jumping to the next reading's hour. The start is not delayed: this is all in the background.
- *Changed fields:* another signature than the saved one: start again from the oldest reading. Old rows are replaced as it goes; rows of keys that no longer exist are deleted at the end.
- *A reading older than `done_to`* (the clock went back): `add_battery` and `add_charger` compare with a cached value and call `reopen_hourly`. Hours before the oldest reading are never redone: their readings are gone.
- *Old summaries:* at the first run for a device, copy `battery_hourly` and `charger_hourly` into `hourly` with INSERT OR IGNORE, for the declared fields whose source is that plain column. `_HOURLY` in `history.py` has the mapping (apply the scale); import it, Task 16 moves it here. `done_to` begins at the hour of the oldest reading. The hour in which pruning stopped has both a summary and readings; its readings win.
- The old tables stay: `max_full_ah()` reads one, and pruning still fills them for devices no longer in the config.
- Only with a trusted clock, and not while the store is in memory.

- [ ] **Step 1: failing tests**
  - `test_rollup.py`: the numbers for a column, a JSON value, a scaled value, a product, a per-cell value and a stepped field over two hours of irregular readings equal those of `query_history` for the same hours; missing values give no row; text values are skipped; `stop` ends it.
  - `test_keeper.py`: complete hours only; catching up 10 days takes 10 slices with waits between; a restart goes on where it was; a changed signature starts again; a late reading is included; old summaries are taken over; with `keep_days = 0` all is filled.
  - `test_store.py`: a database of the version before gets the tables, and the version before can still write to it (no columns added to old tables).
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff. Report the time for a year from `demo_data.make`, per slice and in total, and the size of the table.
- [ ] **Step 5:** commit `feat: hourly summaries of every value are kept up as readings come in`

### Task 16: Long charts come from the hourly summaries

**Files:**
- Modify: `src/bluepowmon/history.py`, `src/bluepowmon/control_api.py` (`_device_status` 481, `history` 535), `src/bluepowmon/web_static/js/chart-data.js` (`useHistory` 42-61, `beginning` 77-93), `scripts/time_history.py`, `src/bluepowmon/mcp_server.py` (`get_history` text), `docs/mcp.md` (90), `docs/web-ui.md`
- Test: `tests/test_history.py`, `tests/test_control_api.py`

**Interfaces:**
- Consumes: tables `hourly` and `hourly_progress` (Task 15): one row per device, field key and hour with `n, avg, min, max` of the shown value; `done_to` is the first hour not summarised.
- Produces: the status of each device has `first_reading` (ISO time or null). `query_history` keeps its signature and its result.

**Decisions:**
- *Which rows, for one query:*

| bucket | hourly rows | readings |
|---|---|---|
| 1 h or longer | hours before `done_to` | from `done_to` on |
| shorter | hours before the hour of the oldest reading | all others |

  So nothing counts twice. In the first case, if a wanted field has no hourly row at all although the progress is there (it never had a value), that is simply no data.
- If the signature in `hourly_progress` is not that of the declared fields, the summaries are being redone: use the second row of the table for any bucket. Correct, only slower.
- Everything stays one statement in one read transaction. Averages are weighted by `n`; for a stepped field `avg` is that of the latest hour or reading in the bucket. An hour belongs to the bucket in which it begins, and the hour that overlaps the start is included, as now. `n` of a point is the largest `n` of the wanted fields per hour, plus the readings.
- No row in `hourly_progress` yet: as if `done_to` were the hour of the oldest reading.
- `_hourly` and the old tables are no longer used here; move `_HOURLY` to `rollup.py`, the only place that still needs it. `test_history.py` fills summaries by pruning today: use `rollup.summarise` and `Store.add_hourly` in a helper instead.
- `truncated_before` keeps its meaning: the time of the oldest reading, if the range starts before it and a wanted field has no summary older than that.
- *`first_reading`:* `min` of `MIN(ts)` of the readings and `MIN(hour)` of `hourly` for the device. Both use the primary key, so no new index. Look it up once and keep it while it is not null. In `chart-data.js` `beginning()` takes it from the status; delete the two 10-year queries and the `beginnings` map. `load()` gets the status through `useHistory`'s arguments.
- *After a failure* the page waits 1, 2, 4, 8, then 15 minutes instead of 60 s each time; a success, another range and the retry button start again. The abort already ends the query on the Pi.
- Watch the size limit: this should remove more page code than it adds.

- [ ] **Step 1: failing tests** in `test_history.py`: with buckets of 6 h, a mix of summarised hours and later readings gives the same points as readings alone, for each source form; no reading counts twice at `done_to`; with buckets of 10 minutes summaries appear only before the oldest reading; while the signature differs the readings are used; a year with 500 points reads no detail before `done_to` (check with `EXPLAIN QUERY PLAN` or by deleting those readings). In `test_control_api.py`: `first_reading` with readings, with summaries only, and null.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement. Extend `scripts/time_history.py` to one year and say whether summaries were used.
- [ ] **Step 4:** full suite and ruff. Look at 24 h, 30 d and All in the demo page. Report `scripts/time_history.py` on the same one-year database before and after; "All" should be at least 20 times faster.
- [ ] **Step 5:** commit `perf: a chart of a year reads hourly summaries instead of every reading`

### Task 17: Old readings are removed a day at a time

**Files:**
- Modify: `src/bluepowmon/store.py` (`prune` 400-450), `src/bluepowmon/service.py` (`deliver` 328, `PRUNE_EVERY_S`), `config.example.toml` (`keep_days`), `README.md` ("What is recorded")
- Test: `tests/test_store.py`, `tests/test_service.py`

**Why:** changing `keep_days` from 0 to 90 after a year deletes 0.7 GB in one transaction on the event loop: minutes without control or heartbeat. And a clock years ahead deletes everything.

**Interfaces:**
- Consumes: `Runtime.clock.trusted` (Task 10), `Store.hourly_done(device)` (Task 15).
- Produces: `Store.prune(now: float, keep_days: int = 90, *, max_days: int | None = None, hold: Mapping[str, float] | None = None) -> bool`: True if older rows are left. `hold`: for these devices nothing from that time on is removed.

**Decisions:**
- The cutoff is rounded down to a whole hour, so an hour is never half pruned.
- With `max_days=1` each device loses at most the readings of its oldest day per call, in one transaction with their old-style summary, and events of at most one day. Without `max_days` it works as now; the existing tests stay.
- `deliver` prunes with `max_days=1`, only when the clock is trusted, and with `hold` = the `done_to` of every enabled device (0 if there is none yet: then nothing is removed). If rows are left, the next call is 5 minutes later, else after `PRUNE_EVERY_S`. A year goes in about a day.
- A clock that is wrong but steady for hours costs at most a day of readings per 5 minutes, and those stay as hourly summaries. Say this in a comment.
- Removed rows leave free pages that are used again; the file does not shrink, but backups are compact. No `VACUUM`: it needs the space twice and blocks.
- config.example.toml on `keep_days`: older readings remain as hourly summaries of every value; long charts are quick with any value here; 0 keeps everything.

- [ ] **Step 1: failing tests:** `test_prune_takes_one_day_at_a_time` (10 old days: 10 calls, True until the last); `test_prune_waits_for_the_summaries`; `test_the_cutoff_is_a_whole_hour`; in `test_service.py` `test_nothing_is_pruned_before_the_clock_is_trusted` (a start 400 days ahead, corrected after 2 minutes: no row is gone, Review Focus 4) and `test_pruning_goes_on_until_done`.
- [ ] **Step 2:** run, expect failures. Tests that expect pruning at the first delivery round now need 5 minutes of virtual time.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff. Report how long one day takes on a one-year database.
- [ ] **Step 5:** commit `fix: old readings are removed a day at a time, and only when the clock can be trusted`

### Task 18: A device that does not answer is released and asked less often

**Files:**
- Create: `src/bluepowmon/adapter.py`, `tests/test_adapter.py`
- Modify: `src/bluepowmon/drivers/__init__.py`, `src/bluepowmon/drivers/scan.py` (`find` 46), `src/bluepowmon/monitor.py` (`Runtime`, `poll` 301, `interval_s` 319 and 604, `_read` 341), `src/bluepowmon/service.py` (`run` 396, `stall_after_s` 458, `_any_stalled` 470), `src/bluepowmon/cli.py`, `pyproject.toml`, `uv.lock`, `README.md`
- Test: `tests/test_scan.py`, `tests/test_service.py`, `tests/test_multi.py`

**Why:** after the service was killed, BlueZ can keep a device connected. It then never advertises, so `find()` fails until someone restarts Bluetooth. And a charger that is away for months costs a 20 s scan every minute.

**Interfaces:**
- Produces: `drivers.DeviceNotFound(DriverError)`, raised by `SharedScanner.find` on its timeout with the present text.
- Produces in `adapter.py`:
  ```python
  class Adapter(Protocol):
      async def release(self, addresses: Collection[str]) -> list[str]  # disconnect those that are connected
      async def cycle_power(self) -> None                               # used by the recovery task
  class NoAdapter: ...      # does nothing; not Linux, tests, demo
  class BluezAdapter: ...   # D-Bus
  def system_adapter() -> Adapter
  ```
  `Runtime.adapter: Adapter` (default `NoAdapter()`), `Service(..., adapter=None)`.
- Produces: `DeviceMonitor.failures: int` (polls in a row without a reading); `interval_s` includes the back-off; `BACKOFF_AFTER = 5`, `BACKOFF_MAX_S = 900`.

**Decisions:**
- `BluezAdapter` opens a system-bus connection with `dbus_fast` for each call and always closes it. `release`: `GetManagedObjects` on `org.bluez`, then `Device1.Disconnect` for each device with `Connected` true whose address is asked for (compare with `normal_address`). `cycle_power`: `Adapter1.Powered` false, 3 s, true, 2 s, for every adapter; try to switch it on again even if something fails. Each call is limited to 15 s. Errors are logged, never raised. Declare `dbus-fast>=4; sys_platform == 'linux'` in `pyproject.toml` (bleak already brings it) and import it only inside the class.
- *At the start:* `Service.run` releases the addresses of all enabled devices before the loops begin.
- *At `DeviceNotFound`:* `_read` releases that address. It holds the device's lock and radio slot, so no other session of the address is open, and a driver that holds its connection open does not call `find`. The next poll finds the device.
- *Back-off:* from the 5th failure in a row the interval doubles with each failure: 2, 4, 8 times, at most 15 minutes. A reading resets it. `wake` and `request_poll` still poll at once, and so does "Read now"; a failure from there counts.
- *Batteries* do not back off when the last known reading has Charge MOS off, when there has been no reading since the start, or while a command is awaited (`_awaiting`): there a missed poll delays charging. The verify interval wins over the back-off.
- *Stall:* `_any_stalled` allows each device `stall_after_s() - poll.interval_s + max(poll.interval_s, m.interval_s)`. Otherwise the back-off itself looks like a stuck loop, the dead-man ping stops and the watchdog restarts the service.
- `battery_silent` (30 minutes) and `charger_silent` count time, not polls: unchanged.

- [ ] **Step 1: failing tests**
  - `test_adapter.py` with a fake bus injected: only connected and wanted devices are disconnected; the connection is closed after an error; power comes back on after an error; `system_adapter()` is `NoAdapter` where the platform is not Linux.
  - `test_service.py`: addresses are released before the first poll; `DeviceNotFound` releases, another `DriverError` does not; `test_a_silent_charger_is_asked_less_often` (gaps 60, 60, 60, 60, 120, 240, 480, 900, 900); a reading resets it; a request polls at once; `test_a_battery_with_charging_off_is_asked_as_often_as_ever`.
  - `test_multi.py`: `test_back_off_does_not_look_like_a_stall`: a day of a silent charger: `_any_stalled()` is never true and the dead-man ping goes on (Review Focus 2); a loop that really hangs is still found.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement; `uv lock`.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `fix: a connection left over from a crash is released, and a device that is away is asked less often`

### Task 19: A stuck Bluetooth adapter is restarted

**Files:**
- Create: `src/bluepowmon/recovery.py`, `tests/test_recovery.py`
- Modify: `src/bluepowmon/radio.py`, `src/bluepowmon/config.py`, `src/bluepowmon/service.py`, `config.example.toml`, `docs/bench-setup.md` (new section), `README.md`
- Test: `tests/test_config.py`, `tests/test_service.py`, `tests/test_multi.py`

**Interfaces:**
- Consumes: `Adapter.cycle_power()` and `Adapter.release()` (Task 18), `ServiceAlerts.set` (Task 12), `Store.set_state(..., durable=True)` (Task 7).
- Produces: `[bluetooth]` with `recovery_command: tuple[str, ...] = ()` and `reboot_command: tuple[str, ...] = ()`, lists of strings in the file (`_check_type` learns this; an empty string in the list is refused). `Radio.paused(timeout_s: float) -> AsyncContextManager[bool]`: waits until no slot is in use and lets nobody in; False if that took too long.
- Produces:
  ```python
  class Step(Enum): POWER, COMMAND, REBOOT
  class Recovery:                               # pure, no clock of its own
      def __init__(self, command: bool, reboot: bool, saved: str | None = None) -> None
      def next(self, silent_s: float, since_boot_s: float) -> Step | None
      def good_reading(self) -> None
      def snapshot(self) -> str
  ```

**Decisions:**
- `silent_s` is the time since the last good reading of *any* enabled device, or since the start if there was none. One device that reads means the adapter works: then nothing is ever done.
- Steps at 15 minutes (power off and on), 30 minutes (command, if set) and 45 minutes (reboot, if set). After the last one the round starts again after 1, 2, 4, then every 6 hours: a camper out of range of all its devices must not be restarted all day.
- *Reboot:* only when the Pi has been up for 6 h. On Linux `time.monotonic()` counts from the boot, which survives the restart of the service and cannot be wrong by the clock. The number of reboots without a good reading since is saved durably before the command (state key `recovery`); each one doubles the wait, up to 24 h.
- *Doing it:* a task of the service checks once a minute, not in the delivery loop. It pauses the radio (at most 120 s, then goes on), does the step, wakes all monitors and resets their back-off. Commands run with `asyncio.create_subprocess_exec` (no shell), at most 60 s, exit status and the last 500 characters of output in the log.
- *Alert:* `bluetooth_recovery`, a warning from the first step, urgent from the second, cleared by the first good reading: "No device has been heard for 30 min. Tried: Bluetooth switched off and on, command run". Every step is also a note in the events.
- Skip the whole thing while stopping. In the demo there is no adapter: nothing is done.
- *Docs* (new section in bench-setup.md, marked "not tried on hardware yet"): the unit has `NoNewPrivileges=yes`, so `sudo` cannot work. Use `recovery_command = ["systemctl", "restart", "bluetooth"]` and `reboot_command = ["systemctl", "reboot"]` with a polkit rule for the user `bluepowmon` in `/etc/polkit-1/rules.d/50-bluepowmon.rules` that allows `org.freedesktop.systemd1.manage-units` for the unit `bluetooth.service` with the verb `restart`, and `org.freedesktop.login1.reboot` and `org.freedesktop.login1.reboot-multiple-sessions`. Give the full rule. Say that a reboot stops control for a minute or two and that the service first switches charging on where it is warm and the battery can be reached.

- [ ] **Step 1: failing tests**
  - `test_recovery.py`: the order and times with and without each command; nothing before 15 minutes; the growing waits; no reboot within 6 h of a boot; reboots further apart each time, also after `snapshot`; a good reading starts all over.
  - `test_multi.py`: all devices silent: `cycle_power` once at 15 minutes and no driver call during it; with one of three devices reading, a day passes without a step.
  - `test_service.py`: a command that hangs is ended after 60 s and the service goes on; the alert is raised, rises and clears; the reboot count is in the store before the command starts.
  - `test_config.py`: a string instead of a list is refused.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `feat: when no device is heard any more, Bluetooth is restarted step by step`

### Task 20: Slow links get whole answers, and the page asks less often

**Files:**
- Modify: `src/bluepowmon/listener.py` (`Connection` 426-466), `src/bluepowmon/web.py` (`build_app` 247), `src/bluepowmon/web_static/js/api.js` (`POLL_MS` 4, `LOST_AFTER` 8, `connect` 125-200), `src/bluepowmon/web_static/js/app.js` (the `useChange` callback, 35-52), `docs/web-ui.md` ("every 5 seconds")
- Test: `tests/test_listener.py`, `tests/test_web.py`

**Why:** `on_response_complete` arms the 10 s limit for the next request as soon as the answer is in the socket's buffer. On a slow link the rest is cut off with it.

**Decisions:**
- *Listener:* `_drop` becomes two things. The timer calls `_time_up`: if `self.transport.get_write_buffer_size()` is above 0 and smaller than at the last look, or this is the first look with data in it, look again after `REQUEST_S`; otherwise abort. At most `SEND_S = 120` s since the answer was complete. The limit on connections (`MAX_CONNECTIONS`) still aborts at once, and prefers a waiting connection with an empty buffer.
- *gzip:* wrap only the `/api` answers: `GZipMiddleware(minimum_size=2048, compresslevel=4)` from starlette, inside `_Answers`, chosen by `_is_api(path)`. Static files keep their ETag and stay as they are, and MCP is not touched (it streams). If the ordering with `_Answers`' headers or `_while_connected` causes trouble that a few lines do not solve, leave gzip out and say so.
- *Page:* ask for the status every 15 s, and every 2 s for 30 s after a change or a refresh. `LOST_AFTER` is 2, so a lost connection shows after about 30 s. `connect()` gets `hurry()`, which sets the end of the quick time and polls; `app.js` calls it in the `useChange` callback when something was sent. The displayed age counts from the last status; check that it still advances between two answers (`set({})` runs only with a poll): if the age would stand still for 15 s, keep a plain 5 s timer that only calls `set({})` and asks nothing.

- [ ] **Step 1: failing tests**
  - `test_listener.py`: unit tests of the connection class with a fake transport whose buffer shrinks (kept, up to 120 s), stands still (aborted at the second look) or is empty (aborted after 10 s as now); eviction aborts at once with data in the buffer. One test over a real local socket with a small receive buffer and a slow reader for a 2 MB answer, `skipif` not Linux.
  - `test_web.py`: a large history answer with `Accept-Encoding: gzip` is compressed and equal after decompression; a small one and a static file are not; no header given: not compressed.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff. In the demo page check in the network view: 15 s between polls, 2 s after a change of an option, and ages that go on counting.
- [ ] **Step 5:** commit `fix: a slow connection gets the whole answer, and the page asks for the status every 15 s`

### Task 21: The status says what is wrong with the service

**Files:**
- Modify: `src/bluepowmon/control_api.py` (`status` 466, `_device_status` 481, `events` 585), `src/bluepowmon/service.py`, `src/bluepowmon/notify.py`, `src/bluepowmon/delivery.py`, `src/bluepowmon/monitor.py` (`Stages` 113, `status`), `src/bluepowmon/mcp_server.py` (`get_status` 95-102, `_INSTRUCTIONS`), `docs/mcp.md` (tools table)
- Test: `tests/test_control_api.py`, `tests/test_mcp_server.py`, `tests/test_service.py`

**Interfaces:**
- Consumes: `ServiceAlerts.active()`, `Keeper.last_backup`, `Store.in_memory`, `Runtime.clock.trusted`, `DeviceMonitor.failures` and `interval_s`, the recovery task's state (Tasks 10, 12-14, 18, 19).
- Produces: `status()["service"]`:
  ```python
  {"faults": [{"key": str, "tier": "urgent" | "warning", "message": str, "since": iso | None}],
   "delivery": {"waiting": int, "oldest_age_s": float | None, "last_failure": {"time", "reason"} | None},
   "dead_man": {"configured": bool, "last_ok": iso | None, "working": bool | None},
   "database": {"in_memory": bool, "last_backup": {"time", "good", "detail"} | None,
                "repaired": iso | None},
   "bluetooth": {"silent_s": float, "last_step": str | None},
   "clock_trusted": bool}
  ```
  and in each device's status `failures: int`, `poll_interval_s: float`, and for a battery `limits_fresh: bool`.

**Decisions:**
- `faults` is worked out in the service, so the page and an LLM show the same without rules of their own. Most urgent first, then oldest first. It holds:

| Fault | Tier | When |
|---|---|---|
| each active `ServiceAlerts` entry | its own | always |
| `internal_error` | urgent | a stage has failed `INTERNAL_ERROR_AFTER` times in a row: which stage, the last error, since when |
| `alerts_waiting` | warning | an alert (not INFO) has waited more than 10 minutes: how many, the last reason |
| `alerts_dropped` | warning | the server refused one for good in the last 24 h |
| `dead_man` | warning | configured, and the last ping that worked is more than 3 intervals ago |
| `clock` | warning | not trusted for more than 10 minutes: "The clock of the Pi is not set; times and calibration are affected" |

- Faults of a device stay in that device's `alerts`; they are not repeated here.
- `Stages` also keeps `since: dict[str, float]`, the time of the first failure in a row.
- *Reasons without secrets:* the dispatcher keeps `last_failure: tuple[float, str] | None` (wall time, reason). The reason is `HTTP 500` or the type of the exception ("ConnectTimeout"), never its text: that can hold the URL. The dead-man ping likewise.
- *Internal errors* can quote a driver. Do as `events()` does: until `_identity_known` holds for every device the text is "Internal error; see the service log", afterwards it goes through the same cleaning (`_clean`, `_driver_text`).
- `status()` never raises because one of these parts does: each is built on its own, and one that fails is a `faults` entry "status incomplete". It reads nothing from the disk except the outbox count, and takes no thread.
- MCP: the `get_status` text says that `service.faults` lists faults of the service itself and that they are to be mentioned to the user first.

- [ ] **Step 1: failing tests:** one per row of the table (raised and gone again); a healthy service has no faults; the order; `test_no_url_topic_or_address_is_in_the_status` with a failing send whose exception text has the URL; the internal error is hidden until identities are known; one broken part does not lose the rest; the MCP tool returns the block; JSON-clean for NaN and infinity.
- [ ] **Step 2:** run, expect failures.
- [ ] **Step 3:** implement; document every field in docs/mcp.md.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `feat: the status lists the faults of the service itself`

### Task 22: Faults are at the top of the Overview

**Files:**
- Modify: `src/bluepowmon/web_static/js/overview.js` (`Overview` 29, `Alerts` 45-57), `src/bluepowmon/web_static/app.css` only if needed, `src/bluepowmon/demo.py` (a switch to show a fault), `src/bluepowmon/cli.py` (`_arguments`), `docs/web-ui.md` ("What is on it", "Trying it without hardware")
- Test: `tests/test_cli.py`, `tests/test_web_static.py` (unchanged, must pass)

**Interfaces:**
- Consumes: `status.service.faults`: `[{key, tier, message, since}]`, most urgent first (Task 21). It can be missing for a moment after an update of the Pi, while an old answer is on screen: use `status.service?.faults ?? []`.

**Decisions:**
- One list. `Alerts` puts the faults and the alerts of the devices together, sorted by tier, faults first within a tier. A fault has the heading "Service:" where a device has its name, "since <local time>" at its end, and links to `#/events`. Same classes (`alerts`, `alert urgent`, `alert warning`), no new CSS if possible.
- `Alerts` is also used in `live.js:19` with only `devices`: the faults are a separate optional property, shown only on the Overview.
- While the connection is lost the old faults stay, as the alerts do: the banner above says from when the values are.
- A battery whose limits are unread, or a device that is silent, has an alert of its own already.
- `bluepowmon demo --fault` shows one urgent and one warning fault through `ServiceAlerts.set`, with made-up texts.
- About 4,900 bytes are left on the page; aim for under 600.

- [ ] **Step 1: failing test:** `demo --fault` is accepted and the status of that service has two faults.
- [ ] **Step 2:** run, expect a failure.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** full suite and ruff. In a browser at 375 px and at desktop width, light and dark: no fault (no empty list, no gap), faults only, faults with device alerts, a very long text. The list is read out as "Active alerts".
- [ ] **Step 5:** commit `feat: faults of the service are at the top of the overview`

### Task 23: Unit limits and installation guide

**Files:**
- Modify: `deploy/bluepowmon.service`, `tests/test_deploy.py`, `README.md` ("Install", "Upgrading", "Recommended extras"), `docs/bench-setup.md`, `docs/followups-core-service.md`, `docs/superpowers/specs/2026-12-20-bluepowmon-design.md` (a note at the top only)

**Decisions:**
- *Unit:* `MemoryMax=250M` and `OOMScoreAdjust=-500` in `[Service]`, each with a comment: a leak restarts this service instead of freezing the Pi, and when memory is short something else goes first. Add to the comment on `RestartPreventExitStatus` that 75 (in use) is retried on purpose. Test both values in `tests/test_deploy.py`.
- *bench-setup.md and README:*
  - 64-bit Raspberry Pi OS Lite on the Zero 2 W: ready-made packages exist for all dependencies. The section for 32-bit in docs/mcp.md stays.
  - `uv sync --compile-bytecode` everywhere `uv sync` installs on the Pi: the service user cannot write to `/opt`, so without it every start compiles everything again. Keep the other options of each command as they are.
  - The dead-man URL and the hardware watchdog (section 8 there) become numbered install steps instead of extras.
  - Wi-Fi power saving off (`nmcli connection modify <name> 802-11-wireless.powersave 2`), with the reason: the page and MCP can be slow to reach or not reachable otherwise.
  - `hold_open = true` recommended for the Renogy BT-2 module, with what happens without: after some hours of a new connection for each poll the module can hang. It still advertises and accepts a connection but answers nothing. Restarting Bluetooth or the Pi does not help; only cutting the module's power does (unplug it and plug it in again). On one held connection it has run for more than a day without this. While it is held the phone app cannot connect: stop the service first. The default stays false.
  - "Replace a dead SD card": keep backups on another disk (`[backup] dir`, with the unit drop-in for `ReadWritePaths=`); a copy of `config.toml` kept elsewhere; new card with sections 2 to 7; then `sudo -u bluepowmon /opt/bluepowmon/.venv/bin/bluepowmon restore --config /etc/bluepowmon/config.toml --from <file>` with the service stopped; then start and check mode and options on the page.
- *Design spec:* two or three sentences under the title: the web page (2026-12-26-web-ui-design.md) and changing charger and battery settings (2026-12-26-mcp-server-design.md) have since been added, and this plan changed calibration, the discharge guard and storage; where they differ the later documents hold. Change nothing else in it.
- *followups-core-service.md:* remove the items marked CLOSED and those this plan settled (check each against the code), keep the open ones, and add: a 48-hour run with real writes on the Zero 2 W; what the battery's heater does with Charge MOS off; Wi-Fi and Bluetooth sharing one radio on the Zero 2 W; everything in this plan is untested on hardware, by name: releasing a leftover connection, switching the adapter off and on, the polkit rule, backup and restore times on the SD card, the hourly catch-up.
- No private details: nothing from `docs/bench-status.md` (it is git-ignored) beyond the behaviour described above.

- [ ] **Step 1: failing test:** `test_unit_limits_memory` in `tests/test_deploy.py` (`MemoryMax` is 250M, `OOMScoreAdjust` is -500).
- [ ] **Step 2:** run, expect a failure.
- [ ] **Step 3:** change the unit and the documents. Check every command and key you mention against the code: `uv run bluepowmon --help`, `config.example.toml`.
- [ ] **Step 4:** full suite and ruff.
- [ ] **Step 5:** commit `docs: installation on the Zero 2 W, replacing an SD card, and what is still untested`

### Task 24: Final verification

**Files:** none, except fixes for what is found.

- [ ] **Step 1:** `uv sync` and `uv lock --check`; `uv run ruff check`; `uv run pytest -q`: all pass. Note the counts.
- [ ] **Step 2:** `uv run bluepowmon demo --port 8770` in the background. `GET /api/status` has `service.faults` as an empty list and `first_reading` for each device; `GET /` answers 200. Look at Overview, Charts (24 h and All), Settings and Events in a browser without console errors. Change the mode of one battery and see it on the Overview within a few seconds. Then stop the process you started. Do the same start with `--fault`: two faults at the top.
- [ ] **Step 3:** with a temporary config and database and fakes (as `tests/test_end_to_end.py` does): change the mode, stop, start: the mode is kept. Make a backup, damage the file, start: the backup is used and the alert is in the events.
- [ ] **Step 4:** read `git diff main...HEAD` for the constraints: search for every place that can lead to `set_charge_mos(True)` and confirm that each passes the cold rule and `allow_writes`; search the diff for addresses, URLs and names that do not belong there.
- [ ] **Step 5:** report what was run and what it showed, and what remains untested on hardware. Commit only if something was fixed.
