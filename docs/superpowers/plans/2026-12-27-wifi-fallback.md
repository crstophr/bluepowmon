# Wi-Fi Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The Pi joins saved Wi-Fi networks, runs its own hotspot when none is in range, returns by itself, and all of it is set up from the page.

**Architecture:** A second service, `bluepowmon net run` (root, sandboxed), owns every NetworkManager call and the fallback logic, and answers JSON requests on a Unix socket. The main service gets a small socket client and `/api/wifi/...` routes; the page gets a Wi-Fi part. The main service gains no rights and no work in its poll loop.

**Tech Stack:** Python 3.11+, asyncio, `nmcli` (terse mode) for reading and activating, NetworkManager's D-Bus interface through `dbus-fast` (already installed with `bleak` on Linux) only for the calls that carry a password, Starlette routes, Preact + htm page without a build step, pytest.

**Spec:** `docs/superpowers/specs/2026-12-27-wifi-fallback-design.md`. Read it first; this plan does not repeat its reasons.

## Global Constraints

- No password in any response, log line, exception text, event, state file, or process argument. Password fields are write-only.
- The main service (`bluepowmon run`) imports nothing from `bluepowmon.net` except `net.client`, and `net.client` imports only the standard library.
- `bluepowmon.net` imports nothing from `bleak`, `store`, `service`, `web`, `mcp`, `uvicorn`.
- A wrong or unreadable `[wifi]` section never stops either service.
- Defaults, copied from the spec: `allow_changes = true`, `interface = ""`, `mode = "auto"`, `hotspot_name = ""` (hostname), `hotspot_after_s = 90`, `check_every_s = 120`, `switch_with_clients_min = 30`, `keep_within_s = 300`. Join timeout 90 s. Delay before a requested join or hotspot restart 3 s. Back-off after a failed join 300 s, doubling to 3600 s. Hotspot: open, or WPA2 with a password of 8 to 63 characters; 2.4 GHz; shared mode (`10.42.0.1`).
- Every timer uses a monotonic clock passed in, never wall time (the Pi has no clock battery).
- Tests run on Windows and Linux. Tests that need Unix sockets carry `@pytest.mark.skipif(sys.platform == "win32", ...)`.
- The page: no build step, no URL of another site, nothing device-specific (the existing `tests/test_web_static.py` rules apply to new files).
- Docs and messages in the plain style of the existing docs. Commit after each task; do not push.
- Work on a branch `wifi-fallback`, not on `main`.

## Review Focus

1. **Odd network names.** A colon, backslash, quote, leading space, emoji or 32 bytes in a name, and two profiles with the same name: listed, joined and removed correctly (by UUID). Tests in Task 2.
2. **NetworkManager slow, restarted or gone.** An `nmcli` call that hangs or fails must not end or freeze the Wi-Fi service; the state says "NetworkManager does not answer". Tests in Task 2 (timeout) and Task 4 (tick survives `NmError`).
3. **Killed while holding autoconnect.** After a crash with autoconnect held, the next start releases it before anything else. Test in Task 4; unit `ExecStopPost` in Task 7.
4. **Two requests at once.** A join during a join, removing the network on trial, a hotspot change during a join: the second is refused with a clear message, never interleaved. Tests in Task 5.
5. **Rubbish on the socket.** A line that is not JSON, not an object, longer than 64 KB, or an unknown `op`: one error answer, connection closed, service alive. Tests in Task 5.

## File Structure

```
src/bluepowmon/net/__init__.py     empty
src/bluepowmon/net/config.py       WifiConfig, load_wifi_config, option overrides
src/bluepowmon/net/nm.py           NetworkManager protocol, data types, Nmcli (real)
src/bluepowmon/net/fake.py         FakeNm: for tests and for `bluepowmon demo`
src/bluepowmon/net/fallback.py     Fallback: the rules, one tick at a time
src/bluepowmon/net/handler.py      Handler: one request dict in, one answer dict out
src/bluepowmon/net/server.py       the Unix socket, peer check, the run loop
src/bluepowmon/net/client.py       WifiClient for the main service (stdlib only)
src/bluepowmon/net/cli.py          net run | status | hotspot-password
src/bluepowmon/web_static/js/wifi.js
deploy/bluepowmon-net.service
docs/wifi.md
tests/test_net_*.py, tests/nmcli/*.txt (recorded output)
```

Modified: `config.py` (accept `[wifi]`), `cli.py` (the `net` command, the client for the web app, demo), `web.py` (routes), `control_api.py` (a note), `web_static/js/settings.js` and `app.css`, `config.example.toml`, `README.md`, `docs/bench-setup.md`, `docs/web-ui.md`, `tests/test_deploy.py`.

---

### Task 1: Record what the Pi's NetworkManager says

Needs the bench Pi (`ssh <user>@<pi>`). Read-only commands only; nothing on the Pi changes. Never pass `--show-secrets`.

**Files:**
- Create: `tests/nmcli/README.md`, `tests/nmcli/*.txt`

- [ ] **Step 1: Record.** Run each command on the Pi and save the output byte for byte under the name given. Replace MAC addresses with `AA:BB:CC:00:00:0N` and neighbours' network names with made-up ones (the repo will be public); keep the escaping exactly.

| File | Command |
|---|---|
| `version.txt` | `nmcli --version` |
| `device.txt` | `nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device` |
| `device_show.txt` | `nmcli -t -f GENERAL.STATE,GENERAL.CONNECTION,GENERAL.CON-UUID,IP4.ADDRESS,IP6.ADDRESS device show wlan0` |
| `connections.txt` | `nmcli -t -f UUID,TYPE,NAME,AUTOCONNECT,FILENAME connection show` |
| `connection_show.txt` | `nmcli -t -f connection.id,connection.uuid,connection.autoconnect,802-11-wireless.ssid,802-11-wireless.mode,802-11-wireless-security.key-mgmt connection show <uuid of HomeNet>` |
| `wifi_list.txt` | `nmcli -t -f IN-USE,SSID,SIGNAL,SECURITY device wifi list --rescan yes` |
| `radio.txt` | `nmcli -t -f WIFI-HW,WIFI radio` |
| `regdom.txt` | `iw reg get` |
| `stations.txt` | `iw dev wlan0 station dump` (empty when not a hotspot; record that) |
| `packages.txt` | `dpkg -l dnsmasq-base iw network-manager \| tail -n +6` |

- [ ] **Step 2: Add awkward names by hand.** Copy `wifi_list.txt` to `wifi_list_odd.txt` and add rows, escaped the way `nmcli -t` does (`\:` for a colon, `\\` for a backslash): `a:b`, `back\slash`, ` lead space`, `quote"s`, `caf\u00e9 \U0001F3D5`, a 32-byte name, an empty SSID (hidden), and the same SSID twice with different signal.
- [ ] **Step 3: Write `tests/nmcli/README.md`:** date, Pi model, OS, NetworkManager version, what was replaced.
- [ ] **Step 4: Commit** `test: recorded nmcli output of the bench Pi`.

---

### Task 2: NetworkManager behind one interface

**Files:**
- Create: `src/bluepowmon/net/__init__.py`, `src/bluepowmon/net/nm.py`, `src/bluepowmon/net/fake.py`
- Modify: `pyproject.toml` (add `"dbus-fast; sys_platform == 'linux'"` to dependencies; it is already installed through `bleak`)
- Test: `tests/test_net_nm.py`

**Interfaces — Produces:**

```python
# net/nm.py
class NmError(Exception): ...                # message never holds a password

@dataclass(frozen=True)
class Profile:  uuid: str; ssid: str; autoconnect: bool; secured: bool; system: bool
                # system: made from netplan (FILENAME under /run/NetworkManager or /etc/netplan)
@dataclass(frozen=True)
class Seen:     ssid: str; signal: int; secured: bool      # strongest row per ssid; hidden ones left out
@dataclass(frozen=True)
class Link:     state: str   # "connected" | "connecting" | "disconnected" | "hotspot" | "blocked" | "missing"
                uuid: str; ssid: str; addresses: tuple[str, ...]; signal: int | None

HOTSPOT_ID = "bluepowmon-hotspot"

class NetworkManager(Protocol):
    async def link(self) -> Link
    async def profiles(self) -> list[Profile]              # Wi-Fi client profiles, not the hotspot
    async def scan(self) -> list[Seen]
    async def add(self, ssid: str, password: str, autoconnect: bool) -> str   # uuid; "" = open network
    async def set_password(self, uuid: str, password: str) -> None
    async def set_autoconnect(self, uuid: str, on: bool) -> None
    async def remove(self, uuid: str) -> None
    async def activate(self, uuid: str, timeout_s: float) -> bool             # True = connected with an address
    async def hotspot_up(self, name: str) -> None                              # makes the profile if missing
    async def hotspot_down(self) -> None
    async def hotspot_secured(self) -> bool
    async def set_hotspot_password(self, password: str) -> None                # "" = open
    async def hotspot_clients(self) -> int
    async def hold_autoconnect(self, hold: bool) -> None                       # device-wide, Wi-Fi only
    async def country(self) -> str                                             # "" = not set
    async def hostname(self) -> str

def split_terse(line: str) -> list[str]        # undoes nmcli -t escaping
def parse_wifi_list(text: str) -> list[Seen]
def parse_connections(text: str) -> list[tuple[str, str, str, bool, str]]   # uuid, type, name, autoconnect, filename

class Nmcli:                                   # implements NetworkManager
    def __init__(self, interface: str = "", timeout_s: float = 30.0,
                 run: Callable[..., Awaitable[tuple[int, str, str]]] | None = None)
# net/fake.py
class FakeNm:                                  # implements NetworkManager, in memory
    visible: dict[str, int]                    # ssid -> signal; tests set this
    passwords: dict[str, str]                  # ssid -> the right password
    clients: int
    calls: list[tuple]                         # every call, passwords replaced by "***"
    fail: set[str]                             # method names that raise NmError
    held: bool
    scans_while_hotspot: bool = True
```

`Nmcli` runs `nmcli` through `run` (default: `asyncio.create_subprocess_exec` with `LC_ALL=C`), kills it after `timeout_s` and raises `NmError`. `add`, `set_password` and `set_hotspot_password` go over D-Bus (`org.freedesktop.NetworkManager.Settings.AddConnection`, `...Settings.Connection.Update`), imported inside the method, so a password is never a process argument. `interface=""` means the first device of type `wifi`. `hold_autoconnect` uses `nmcli device set <if> autoconnect no|yes`. `hotspot_up` creates `HOTSPOT_ID` with `802-11-wireless.mode ap`, `802-11-wireless.band bg`, `ipv4.method shared`, `ipv6.method disabled`, `connection.autoconnect no`. `hotspot_clients` counts `Station` lines of `iw dev <if> station dump`.

- [ ] **Step 1: Write the failing tests**

```python
REC = Path(__file__).parent / "nmcli"

def test_split_terse_undoes_escaping():
    assert split_terse(r"a\:b:c\\d:") == ["a:b", "c\\d", ""]

def test_odd_names_survive():
    seen = {s.ssid for s in parse_wifi_list((REC / "wifi_list_odd.txt").read_text("utf-8"))}
    assert {"a:b", "back\\slash", " lead space", 'quote"s', "caf\u00e9 \U0001F3D5"} <= seen
    assert "" not in seen                                   # hidden networks are left out

def test_same_name_twice_keeps_the_strongest(): ...         # one Seen, the higher signal

def test_recorded_connections_parse():
    rows = parse_connections((REC / "connections.txt").read_text("utf-8"))
    assert any(r[1] == "802-11-wireless" for r in rows)

async def test_a_hanging_nmcli_becomes_an_error():
    async def never(*a, **k): await asyncio.sleep(3600)
    with pytest.raises(NmError):
        await Nmcli(timeout_s=0.05, run=never).link()

async def test_password_is_never_an_argument():
    seen = []
    async def run(*args, **k): seen.append(args); return 0, "", ""
    nm = Nmcli(run=run)
    for call in (nm.add("x", "hunter2secret", True), nm.set_hotspot_password("hunter2secret")):
        with contextlib.suppress(Exception): await call    # D-Bus is absent in tests
    assert "hunter2secret" not in repr(seen)

async def test_fake_join_needs_the_right_password():        # FakeNm.activate: visible and right -> True
async def test_fake_hides_passwords_in_calls():             # "***" in FakeNm.calls
```

- [ ] **Step 2:** Run `uv run pytest tests/test_net_nm.py -v`. Expected: FAIL, `No module named 'bluepowmon.net'`.
- [ ] **Step 3:** Implement `nm.py` and `fake.py` to the interfaces above. `Link.state` is `"blocked"` when `radio.txt`'s form says the radio is off or `country()` is empty and the device is unavailable; `"missing"` when there is no Wi-Fi device.
- [ ] **Step 4:** Run the tests and `uv run ruff check`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: NetworkManager behind one interface, with a fake`.

---

### Task 3: `[wifi]` config and option overrides

**Files:**
- Create: `src/bluepowmon/net/config.py`
- Modify: `src/bluepowmon/config.py:122` (`_TOP_LEVEL` gains `"wifi"`; `load_config` does not read it), `config.example.toml`
- Test: `tests/test_net_config.py`, `tests/test_config.py`

**Interfaces — Produces:**

```python
MODES = ("auto", "hotspot", "off")

@dataclass(frozen=True)
class WifiConfig:
    allow_changes: bool = True
    interface: str = ""
    mode: str = "auto"
    hotspot_name: str = ""
    hotspot_after_s: int = 90           # 30..3600
    check_every_s: int = 120            # 30..3600
    switch_with_clients_min: int = 30   # 0..1440; 0 = never
    keep_within_s: int = 300            # 60..3600

FILE_ONLY = frozenset({"allow_changes", "interface"})

def load_wifi_config(path: str | Path) -> tuple[WifiConfig, str]
    # (config, problem). Any fault (unreadable file, bad TOML, [wifi] not a table, unknown key,
    # wrong type, out of range) -> (WifiConfig(allow_changes=False), "what is wrong"). Never raises.
def check_option(key: str, value: object) -> object      # raises ValueError with the reason
class Overrides:
    def __init__(self, path: Path)                        # JSON file; a damaged file counts as empty
    def apply(self, cfg: WifiConfig) -> WifiConfig        # file-only keys are never overridden
    def set(self, key: str, value: object) -> None        # check_option first; written through a temp file
```

`hotspot_name`: 1 to 32 bytes of UTF-8, or `""`.

- [ ] **Step 1: Write the failing tests**

```python
def test_defaults_when_there_is_no_section(tmp_path):
    cfg, problem = load_wifi_config(write(tmp_path, "db_path = 'x'\n"))
    assert cfg == WifiConfig() and cfg.allow_changes and problem == ""

@pytest.mark.parametrize("text", ["[wifi]\nmode = 'fast'\n", "[wifi]\nnope = 1\n",
                                  "[wifi]\ncheck_every_s = 5\n", "wifi = 3\n", "[wifi\n"])
def test_a_fault_gives_defaults_with_changes_off(tmp_path, text):
    cfg, problem = load_wifi_config(write(tmp_path, text))
    assert cfg == WifiConfig(allow_changes=False) and problem

def test_a_fault_elsewhere_does_not_matter(tmp_path):      # "[battery]\nnope = 1\n[wifi]\nmode='off'\n"
    cfg, problem = load_wifi_config(...); assert cfg.mode == "off" and problem == ""

def test_missing_file_is_a_fault_not_an_error(tmp_path): ...

def test_overrides_cannot_touch_file_only_keys(tmp_path):
    o = Overrides(tmp_path / "o.json")
    with pytest.raises(ValueError): o.set("allow_changes", True)
    o.set("mode", "hotspot")
    assert Overrides(tmp_path / "o.json").apply(WifiConfig()).mode == "hotspot"

# tests/test_config.py
def test_main_service_accepts_a_wifi_section_unchecked(tmp_path):
    load_config(write(tmp_path, VALID + "\n[wifi]\nnope = 1\n"))     # no ConfigError
```

- [ ] **Step 2:** Run both test files. Expected: FAIL.
- [ ] **Step 3:** Implement. Add the `[wifi]` section to `config.example.toml` with the spec's comment lines and the open-hotspot warning from the spec's Security section.
- [ ] **Step 4:** Run tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat: [wifi] config that cannot stop either service`.

---

### Task 4: The fallback rules

**Files:**
- Create: `src/bluepowmon/net/fallback.py`
- Test: `tests/test_net_fallback.py`

**Interfaces:**
- Consumes: `NetworkManager`, `FakeNm`, `WifiConfig`.
- Produces:

```python
TICK_S = 5; JOIN_TIMEOUT_S = 90; REQUEST_DELAY_S = 3; BACKOFF_S = 300; BACKOFF_MAX_S = 3600
NOT_JOINED = "could not join: password refused or signal too weak"
NOT_KEPT = "joined, but nobody confirmed"

class Busy(Exception): ...           # another join or hotspot restart is under way

class Fallback:
    def __init__(self, nm: NetworkManager, config: Callable[[], WifiConfig],
                 clock: Callable[[], float], state_path: Path)
    async def start(self) -> None    # releases a left-over autoconnect hold, reads kept uuids
    async def tick(self) -> None     # one step of the rules; never raises
    async def stop(self) -> None     # releases the hold; leaves the hotspot as it is
    def state(self) -> dict          # see below; no password
    def request_join(self, uuid: str, trial: bool) -> None      # acts REQUEST_DELAY_S later; Busy
    def request_hotspot_restart(self) -> None                    # same delay; Busy
    def keep(self) -> bool           # True if a trial was pending
    def forget(self, uuid: str) -> None   # back-off and kept-mark of a removed or changed network
    def kept(self, uuid: str) -> bool
```

`state()` keys: `phase` (`"joined" | "searching" | "hotspot" | "joining" | "trial" | "off" | "blocked" | "no_wifi" | "no_answer"`), `ssid`, `uuid`, `addresses`, `signal`, `hotspot_clients`, `in_range` (saved networks seen at the last scan while on the hotspot, by ssid), `trial_left_s`, `last_join` (`{"ssid", "ok", "reason"}` or `None`), `problem`.

`state_path` (JSON) holds: the uuids that were kept, `last_join`, and `held` (true while autoconnect is held). No password, no timer.

The rules, in the order `tick` applies them:

1. `mode == "off"`: release the hold, take our hotspot down if up, phase `off`. Nothing else.
2. `nm.link()` raises: phase `no_answer`, try again next tick. `missing` → `no_wifi`; `blocked` → `blocked`.
3. A requested join or hotspot restart whose delay has passed runs now (rule 7 or a down/up of the hotspot).
4. `mode == "hotspot"`: hold autoconnect, hotspot up. Done.
5. Link `connected`: phase `joined` (or `trial`, see 8); note the time. Hold released.
6. Link `disconnected`:
   - Every `check_every_s`: scan; pick the saved profile that is visible, has autoconnect on, is not backing off, strongest first; join it (rule 7).
   - Else, when Wi-Fi has had no connection for `hotspot_after_s` (counted from `start` at boot): hold autoconnect, hotspot up, phase `hotspot`.
   Link `hotspot`: every `check_every_s` scan (if `nm.scan` raises while the hotspot is up and `hotspot_clients() == 0`: hotspot down, scan, hotspot up). A candidate as above is joined when `hotspot_clients() == 0`, or when it has been a candidate at every check for `switch_with_clients_min` minutes and that option is not 0.
7. A join: remember where we are (hotspot, or the uuid we are on), hold autoconnect, hotspot down, `nm.activate(uuid, JOIN_TIMEOUT_S)`. Success: back-off of that uuid cleared, `last_join` ok. Failure: `last_join` with `NOT_JOINED`; back-off doubled from `BACKOFF_S` to at most `BACKOFF_MAX_S`; go back to where we were (hotspot up, or activate the previous uuid; if that fails too, rule 6 takes over).
8. Trial (`request_join(uuid, trial=True)` succeeded): phase `trial` for `keep_within_s`. `keep()` → `set_autoconnect(uuid, True)`, uuid marked kept, phase `joined`. Time up → `set_autoconnect(uuid, False)`, `last_join` with `NOT_KEPT`, go back to where we were.

- [ ] **Step 1: Write the failing tests.** A helper drives time: `rig = Rig(tmp_path)`, `await rig.run(seconds)` advances the fake clock in `TICK_S` steps calling `tick()`. `FakeNm.activate` takes no fake time. One test per line; the assertions are on `rig.fb.state()["phase"]` and `rig.nm.calls`.

```python
async def test_hotspot_comes_up_after_90_s_without_wifi():
    await rig.run(85); assert phase() == "searching"
    await rig.run(10); assert phase() == "hotspot" and rig.nm.held
async def test_boot_with_a_saved_network_in_range_joins_it_and_no_hotspot()
async def test_returns_to_a_saved_network_when_nobody_is_on_the_hotspot()      # within check_every_s
async def test_stays_on_the_hotspot_while_a_phone_is_connected()               # 29 min: still hotspot
async def test_leaves_anyway_after_30_minutes_in_range()                       # 31 min: joined
async def test_switch_with_clients_0_means_never()
async def test_a_failed_join_puts_the_hotspot_back_and_backs_off():
    # wrong password: activate called at t, not again before t+300, then not before +600 ... cap 3600
async def test_changing_the_password_clears_the_back_off()                     # forget(uuid) -> tried at next check
async def test_networks_with_autoconnect_off_are_never_joined_by_themselves()
async def test_a_blocked_profile_is_joined_by_explicit_activation()            # NM gave up; we call activate
async def test_trial_kept():        # request_join(trial=True); +3 s joining; keep() -> joined, autoconnect on
async def test_trial_not_kept_goes_back_and_turns_autoconnect_off():
    await rig.run(3 + 300 + 5); assert phase() == "hotspot"
    assert rig.fb.state()["last_join"]["reason"] == NOT_KEPT
async def test_join_of_a_kept_network_has_no_trial_and_keeps_autoconnect()
async def test_failed_requested_join_returns_to_the_previous_network()
async def test_second_request_during_a_join_is_busy():
    rig.fb.request_join(a, True)
    with pytest.raises(Busy): rig.fb.request_join(b, True)
async def test_mode_hotspot_never_joins()
async def test_mode_off_takes_the_hotspot_down_and_releases_the_hold()
async def test_blocked_radio_is_reported()                                      # phase "blocked", no hotspot call
async def test_tick_survives_network_manager_errors():
    rig.nm.fail = {"link", "scan", "hotspot_up"}; await rig.run(600); assert phase() == "no_answer"
async def test_start_releases_a_hold_left_by_a_crash():
    write_state(held=True); await rig.fb.start(); assert not rig.nm.held
async def test_scan_refused_while_hotspot_drops_it_only_with_no_clients()
async def test_state_file_has_no_timers_and_survives_damage()                  # garbage file -> start() works
async def test_a_clock_that_starts_at_any_value_changes_nothing()               # clock starting at 1e9
```

- [ ] **Step 2:** Run. Expected: FAIL, no module.
- [ ] **Step 3:** Implement `Fallback`. Every `nm` call inside `tick` is wrapped so that `NmError` ends this tick only.
- [ ] **Step 4:** Run tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat: the rules for joining, the hotspot and coming back`.

---

### Task 5: Requests, the socket and the commands

**Files:**
- Create: `src/bluepowmon/net/handler.py`, `net/server.py`, `net/client.py`, `net/cli.py`
- Modify: `src/bluepowmon/cli.py` (`net` command; it needs no `--config` check change: `net` takes `--config` like `run`)
- Test: `tests/test_net_handler.py`, `tests/test_net_server.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `Fallback`, `NetworkManager`, `WifiConfig`, `Overrides`.
- Produces:

```python
# net/handler.py
class Handler:
    def __init__(self, nm, fallback: Fallback, config: Callable[[], WifiConfig],
                 overrides: Overrides, problem: str)
    async def handle(self, request: object, local_root: bool) -> dict
```

Answers are `{"ok": True, ...}` or `{"ok": False, "code": "invalid" | "refused" | "busy" | "failed", "error": text}`. A change with `allow_changes` false and `local_root` false is `refused` with `"changes are switched off: wifi.allow_changes in the config file"`.

| `op` | Fields | Answer / effect |
|---|---|---|
| `state` | | `state` (from `Fallback.state()`), `networks` (list of `{uuid, ssid, autoconnect, secured, system, kept, in_range, signal, current}`), `hotspot` (`{name, secured}`), `options` (each key with `value`, `lo`, `hi` or `choices`, `file_only`), `allow_changes`, `country`, `hostname`, `problem` |
| `scan` | | `seen`: list of `{ssid, signal, secured, saved}` |
| `add` | `ssid`, `password` (`""` = open), `join` (bool) | Adds the profile. `join` true: autoconnect off, `request_join(uuid, trial=True)`. `join` false: autoconnect on, no trial. Answer `uuid`, `joining` |
| `change` | `uuid`, `password`? , `autoconnect`? | A new password: `forget(uuid)`, the network is no longer kept |
| `remove` | `uuid` | `refused` for the network on trial or being joined |
| `join` | `uuid` | trial unless `kept(uuid)` |
| `keep` | `via_wifi` (bool) | `refused` unless `via_wifi`; `refused` if no trial |
| `hotspot` | `name`?, `password`? (`""` = open) | Saved; if the hotspot is up, `request_hotspot_restart()` |
| `set_option` | `key`, `value` | `Overrides.set`; `invalid` with the reason |

Checks: `ssid` 1 to 32 bytes; a password is `""` or 8 to 63 characters; unknown `op`, missing or wrong-typed fields → `invalid`. `Busy` → `busy`. `NmError` → `failed` with its message. No answer and no log line ever holds a password (log the op and the ssid only).

```python
# net/server.py
SOCKET = "/run/bluepowmon-net/control.sock";  MAX_LINE = 65536
async def run(config_path: str, state_dir: Path, socket_path: str = SOCKET,
              nm: NetworkManager | None = None, stop: asyncio.Event | None = None) -> int
# One JSON line in, one out, then close. Socket mode 0660, group "bluepowmon" if that group exists.
# local_root = the peer's uid is 0 (SO_PEERCRED). Ticks Fallback every TICK_S. sd_notify READY=1 and
# WATCHDOG=1 each tick if NOTIFY_SOCKET is set. Logs once at start if the hotspot is open.
# Returns 0 on stop; 78 if nmcli is not installed ("NetworkManager is needed").

# net/client.py   (standard library only)
class WifiUnavailable(Exception): ...
class WifiClient:
    def __init__(self, socket_path: str = SOCKET, timeout_s: float = 10.0)
    async def request(self, op: str, **fields: object) -> dict      # WifiUnavailable if no service answers
# scan can take longer: the caller passes nothing; the client allows 30 s for op == "scan".

# net/cli.py
def add_parser(commands) -> None      # `net` with: run | status | hotspot-password [--remove]
def main(args) -> int
```

`net status` prints the state as lines. `net hotspot-password` asks twice with `getpass`, sends `hotspot`; `--remove` sends `""`. Both go through the socket; as root they pass `allow_changes`.

- [ ] **Step 1: Write the failing tests**

```python
# test_net_handler.py — Handler over FakeNm and a real Fallback, no socket
async def test_state_has_no_password_anywhere():
    await h.handle({"op": "add", "ssid": "Camp", "password": "hunter2secret", "join": False}, False)
    await h.handle({"op": "hotspot", "password": "hunter2secret"}, False)
    assert "hunter2secret" not in json.dumps(await h.handle({"op": "state"}, False))
    assert "hunter2secret" not in caplog.text
    assert "hunter2secret" not in "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
async def test_changes_refused_when_switched_off_but_reads_work()
async def test_root_on_the_pi_passes_the_switch()                 # local_root=True
async def test_keep_needs_wifi():       # via_wifi False -> refused, trial still pending
async def test_add_and_join_starts_a_trial();  async def test_add_without_join_has_autoconnect_on()
async def test_join_of_kept_network_is_no_trial()
async def test_remove_of_the_network_on_trial_is_refused()
async def test_hotspot_change_during_a_join_is_busy()
async def test_password_of_7_or_64_characters_is_invalid();  async def test_ssid_of_33_bytes_is_invalid()
@pytest.mark.parametrize("bad", [None, 3, [], {}, {"op": "nope"}, {"op": "join"}, {"op": "join", "uuid": 5}])
async def test_bad_requests_are_invalid_not_errors(bad)
async def test_two_profiles_with_one_name_are_told_apart_by_uuid()
async def test_set_option_is_checked_and_shown_in_state()
async def test_config_problem_is_in_state()

# test_net_server.py — skipped on Windows
async def test_round_trip_over_the_socket()
@pytest.mark.parametrize("line", [b"not json\n", b"[1]\n", b"x" * 70000 + b"\n", b""])
async def test_rubbish_gets_one_error_and_the_service_lives(line)
async def test_client_says_unavailable_when_nothing_listens()     # also runs on Windows: no such path
async def test_socket_mode_is_0660()

# test_cli.py
def test_net_run_without_nmcli_exits_78(monkeypatch)
def test_main_service_modules_do_not_import_net():                # ast walk: only bluepowmon.net.client
def test_net_client_imports_only_the_standard_library()
def test_net_imports_no_bluetooth_database_or_web()               # ast walk over src/bluepowmon/net
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement the four modules and the `net` command.
- [ ] **Step 4:** Run the whole suite and ruff. Expected: PASS.
- [ ] **Step 5: Commit** `feat: the Wi-Fi service, its socket and its commands`.

---

### Task 6: Routes in the main service

**Files:**
- Modify: `src/bluepowmon/web.py` (`_routes`, `build_app`), `src/bluepowmon/cli.py` (`_load_web`, demo), `src/bluepowmon/control_api.py` (a note), `src/bluepowmon/demo.py`
- Test: `tests/test_web.py`, `tests/test_control_api.py`

**Interfaces:**
- Consumes: `WifiClient.request`, `WifiUnavailable`; for the demo `Handler`, `FakeNm`, `Fallback`.
- Produces:

```python
# web.py
class Wifi(Protocol):
    async def request(self, op: str, **fields: object) -> dict
def build_app(api: ControlApi, wifi: Wifi | None = None) -> Starlette    # None: WifiClient()
# control_api.py
def note(self, key: str, text: str) -> None     # ControlApi: an INFO note of the service, as at line ~1006
# demo.py
class DemoWifi:                                  # Wifi over Handler + FakeNm, ticking with the demo
```

| Route | Does |
|---|---|
| `GET /api/wifi` | `state`. `WifiUnavailable` → 200 `{"available": false}`; else the answer plus `"available": true` |
| `POST /api/wifi/scan` | `scan` |
| `POST /api/wifi/networks` | `add` |
| `POST /api/wifi/networks/{uuid}` | `change` |
| `POST /api/wifi/networks/{uuid}/remove` | `remove` |
| `POST /api/wifi/networks/{uuid}/join` | `join` |
| `POST /api/wifi/keep` | `keep` with `via_wifi` = the caller's address is not one that belongs to another interface: true when `request.client.host` is in the same /24 (IPv4) as one of the state's Wi-Fi `addresses` |
| `POST /api/wifi/hotspot` | `hotspot` |
| `POST /api/wifi/options` | `set_option` |

Answer codes: `ok` → 200; `invalid` → 400; `refused` → 403; `busy` → 409; `failed` → 502; `WifiUnavailable` on a POST → 503. The body is `{"error": text}` like other API errors. After a successful change the route calls `api.note("wifi_changed", ...)` with what was done and the network name, never a password. These routes sit behind the same guard and token as the rest of `/api`, and POSTs need `application/json` (the existing `route` helper).

- [ ] **Step 1: Write the failing tests** (a `StubWifi` records requests and returns set answers)

```python
async def test_wifi_state_passes_through_and_says_available()
async def test_no_wifi_service_is_not_an_error():
    assert await api(client_without, "GET", "/api/wifi") == {"available": False}
async def test_codes(code, status)          # invalid 400, refused 403, busy 409, failed 502
async def test_post_without_service_is_503()
async def test_keep_from_the_wifi_subnet_counts_and_from_elsewhere_does_not():
    # state addresses ["192.168.50.7/24"]; client 192.168.50.20 -> via_wifi True; 10.0.0.5 -> False
async def test_a_change_leaves_a_note_without_the_password():
    await api(client, "POST", "/api/wifi/networks", json={"ssid": "Camp", "password": "hunter2secret", "join": False}, headers=JSON)
    events = await api(client, "GET", "/api/events?device=")
    assert any("Camp" in e["text"] for e in events) and "hunter2secret" not in json.dumps(events)
async def test_wifi_routes_need_the_token_when_one_is_set()
async def test_a_slow_wifi_service_does_not_delay_status()       # StubWifi sleeps; /api/status answers at once
async def test_demo_has_a_wifi_part()                            # GET /api/wifi in the demo app: available, networks
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. `_load_web` passes no client (default); the demo passes `DemoWifi` with two saved networks, one in range, hotspot open.
- [ ] **Step 4:** Run the whole suite. Expected: PASS.
- [ ] **Step 5: Commit** `feat: Wi-Fi routes for the page`.

---

### Task 7: The unit file

**Files:**
- Create: `deploy/bluepowmon-net.service`
- Test: `tests/test_deploy.py`

```ini
[Unit]
Description=bluepowmon Wi-Fi fallback
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
Type=notify
ExecStart=/opt/bluepowmon/.venv/bin/bluepowmon net run --config /etc/bluepowmon/config.toml
ExecStopPost=-/usr/bin/nmcli device set wlan0 autoconnect yes
WatchdogSec=120
Restart=always
RestartPreventExitStatus=78
RestartSec=10
RuntimeDirectory=bluepowmon-net
RuntimeDirectoryMode=0750
StateDirectory=bluepowmon-net
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

The runtime directory must let the `bluepowmon` user reach the socket: the service sets the directory's group to `bluepowmon` at start if that group exists (Task 5's `run`). `ExecStopPost` names `wlan0`; when `interface` is set to something else the service's own `stop()` has already released the hold, and the docs say to edit this line.

- [ ] **Step 1: Tests:** `test_net_unit_is_sandboxed`, `test_net_unit_does_not_restart_on_exit_78`, `test_net_unit_releases_autoconnect_when_stopped`, `test_net_unit_runs_as_root_and_main_unit_does_not` (no `User=` in the new unit; `User=bluepowmon` still in the old), `test_main_unit_is_unchanged_by_wifi` (no `bluepowmon-net` in `deploy/bluepowmon.service`).
- [ ] **Step 2:** Run: FAIL. **Step 3:** Add the file. **Step 4:** Run: PASS.
- [ ] **Step 5: Commit** `feat: unit for the Wi-Fi service`.

---

### Task 8: The Wi-Fi part of the page

**Files:**
- Create: `src/bluepowmon/web_static/js/wifi.js`
- Modify: `src/bluepowmon/web_static/js/settings.js` (a `<${Wifi} />` card after "The service"), `app.css`
- Test: `tests/test_web_static.py` (the existing rules cover the new file; add the size check if the budget moves), by hand in `bluepowmon demo`

**Interfaces — Consumes:** the routes of Task 6; `request` from `api.js`; `Buttons` from `change.js`.

What it shows, top to bottom (wording is the builder's; the content is fixed by the spec's sketch):

- **Not available** (`available: false`): one line, and `sudo systemctl enable --now bluepowmon-net`. Nothing else.
- **Warning** on top while `hotspot.secured` is false and no token is remembered: "The Pi's own network is open: anyone nearby can join it and use this page. Set a password below."
- **Keep banner** while `state.phase == "trial"`: "Keep this network?", the seconds left, a Keep button (`POST /api/wifi/keep`). A refusal (not over Wi-Fi) is shown as text.
- **State line** per phase: joined (name, signal, addresses, `<hostname>.local`), hotspot (name, clients, "X is in range" + Switch now → join), searching, joining, off, blocked (how to set the country), no_wifi, no_answer. `last_join` with `ok` false is shown once under it.
- **Saved networks:** name, in range or not seen, joins by itself or not, "managed by the system" for `system` if a change is refused; Join, Change (password, joins-by-itself switch), Remove.
- **Add a network:** Scan fills a list; or a typed name; password (type `password`, `autocomplete="off"`); Save, Save and join.
- **Hotspot:** name; "Open" or "Password set"; Set / Change / Remove password.
- **Options:** built from `options` (number with `lo`/`hi`, or choices); `file_only` ones shown as text; country shown only.
- With `allow_changes` false: every control disabled, and the line "Changes are switched off: `allow_changes` under `[wifi]` in the config file".

Confirm before sending (a sheet in the style of `change.js`, with Cancel and a named button), with these texts' meaning:

- Join / Save and join: the Pi leaves its current network for up to 90 s; the page will be at `http://<hostname>.local:<port>/` on that network; unless Keep is pressed within `keep_within_s` it comes back.
- Remove or Change of the `current` network, hotspot name or password change while phase is `hotspot`, mode `off` while phase is `hotspot`: this page will lose its connection; what to join afterwards.

Poll `GET /api/wifi` every 5 s while the part is visible, like status. A password input is cleared after sending and never put in `localStorage`.

- [ ] **Step 1:** Run `uv run pytest tests/test_web_static.py`: PASS before the change (baseline).
- [ ] **Step 2:** Implement `wifi.js`, the card in `settings.js`, the styles.
- [ ] **Step 3:** Run `uv run pytest tests/test_web_static.py tests/test_web.py`. Expected: PASS, the page still under its size limit.
- [ ] **Step 4:** Run `uv run bluepowmon demo`, open the page in the Browser pane at phone and laptop width, and go through: state line, add (wrong then right password in the demo), join → trial → Keep, trial left to run out, hotspot password set and removed, an option change, the open-hotspot warning. No console errors.
- [ ] **Step 5: Commit** `feat: Wi-Fi part of the page`.

---

### Task 9: Docs

**Files:**
- Create: `docs/wifi.md`
- Modify: `README.md`, `docs/bench-setup.md`, `docs/web-ui.md:113`, `docs/superpowers/specs/2026-12-26-web-ui-design.md:111` (one line: done in the Wi-Fi design)

`docs/wifi.md` covers: what it does in six lines; install (`sudo apt install -y network-manager dnsmasq-base iw` adjusted to `tests/nmcli/packages.txt`, copy the unit, `systemctl enable --now bluepowmon-net`, the `ExecStopPost` line for another interface); the open hotspot and how to close it (page, `sudo bluepowmon net hotspot-password`, or a token), in the same words as the `allow_writes` warning; the page part; joining and Keep, with the campground case; the options table with defaults and ranges; `allow_changes`; phone notes (Android and iOS ask whether to stay on a network without internet: stay; use `http://10.42.0.1:8765/` on the hotspot); Wi-Fi country with `sudo raspi-config`; what is not supported (the spec's non-goals); the Realtek USB adapter note.

- [ ] **Step 1:** Write the docs. **Step 2:** `uv run pytest` (doc tests such as `test_the_libraries_are_the_ones_in_the_readme` still pass).
- [ ] **Step 3: Commit** `docs: Wi-Fi fallback`.

---

### Task 10: On the hardware, with the owner

Not for an unattended worker. Each step changes the Pi's network and needs the owner present and saying yes. Ethernet cable in the bench Pi first, and SSH over the cable's address, so a mistake does not cut it off.

- [ ] **Step 1:** Install the branch and the unit on the bench Pi. `bluepowmon net status` answers; the page's Wi-Fi part shows `HomeNet`.
- [ ] **Step 2: Netplan profile.** Turn "joins by itself" off and on for `HomeNet` from the page, reboot between, check it held. If not: mark `system` profiles as not changeable (handler `refused`, page text) and add the test.
- [ ] **Step 3: Hotspot.** Set mode `hotspot` from the page. Does a phone join the open hotspot and open `http://10.42.0.1:8765/`? With a password? If phones cannot join: set `802-11-wireless-security.pmf disable` on the hotspot profile, test again, keep what works. On the Realtek adapter a failure is noted in `docs/wifi.md`, not fixed.
- [ ] **Step 4: Scan while hotspot.** Does `in_range` fill while a phone is connected? If the scan fails, check the drop-and-scan path runs only with no clients.
- [ ] **Step 5: The six cases of the spec's Testing section,** in order (out of range can be done by renaming the saved profile's network or switching the router's Wi-Fi off). Record each result in `docs/bench-status.md`.
- [ ] **Step 6: Kill test.** `sudo systemctl kill -s KILL bluepowmon-net` while on the hotspot; after restart, autoconnect is released and the rules carry on.
- [ ] **Step 7:** The main service's polls in `journalctl -u bluepowmon` show no gap during steps 3 to 6.
- [ ] **Step 8:** Steps 3 to 7 again on the Pi Zero 2 W when there is one, plus the power draw with the hotspot up. Until then `docs/wifi.md` says the hotspot is untested on the target board.
