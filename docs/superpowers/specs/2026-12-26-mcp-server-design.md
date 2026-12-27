# MCP server: design

2026-12-26. The owner picked how changes are confirmed (in chat), asked for MCP to be on by default with an optional token, and approved the rest of the outline. Choices marked **(builder)** were made while writing this.

## Why

The owner wants to connect LLMs to the Pi and talk to it: ask for values and history, have alerts explained, and change settings.

## Goals

- Everything the project can do is available as MCP tools: live values, history, alerts, device settings, service options.
- Device settings become writable: every setting both phone apps can change whose frame was captured on 2026-12-26, except those listed under "Not included".
- Any MCP client that speaks Streamable HTTP can connect.
- MCP can fail in any way without harming monitoring or charge control.

## Rules that must hold

1. **Two steps for every change.** `propose_change` writes nothing. It returns old value, new value, warnings and an id. `apply_change(id)` performs it, once, within 10 minutes. The tool texts tell the LLM to show the proposal and get the user's explicit yes in between. The Pi cannot prove the user was asked, so rules 2 to 5 do not depend on it.
2. **Device writes need `allow_writes = true`** in the config file: for a battery its own effective value (`[control]`, or its `[batteries.<name>.control]`), for a charger the one in `[control]`. MCP cannot change `allow_writes`, addresses, notification URLs or tokens, or the `[mcp]` and `[server]` sections.
3. **The cold rule always holds.** Charging is never switched on directly by MCP. It is an option (`charging` = auto, on, off) that the existing controller carries out, with its cold rule, retries and checks. The battery's own charge low-temperature trip cannot be set below 0 C.
4. **The Pi checks every value** against fixed ranges at proposal and again when applying.
5. **Every applied change is recorded** in the database and sent as a WARNING alert (so it reaches the phone if ntfy is set up).
6. **Never sent, no tool exists:** factory reset, calibration, passwords, restart, short-circuit settings, clear history, firmware.
7. **Private data stays on the Pi:** serial numbers, the battery's identity string, Bluetooth addresses, URLs and tokens are never returned. LLM providers would otherwise receive them. Text that can carry them by accident, such as Bluetooth error messages, is cleaned on its way out: device addresses, anything shaped like one, configured URLs and tokens.

## Several devices

The service runs any number of batteries and chargers, each with a unique name. Tools address a device by the name `get_status` lists; `service` is reserved for what belongs to no device. Each device has its own lock, readings, alerts and options, so an operation on one never blocks another, except for turns on the Bluetooth adapter.

## Approaches

1. **Inside the service (chosen).** The service owns the only Bluetooth connection to each device and may hold it open, so only it can read or write.
2. **Separate MCP process talking to the service over a local socket.** A crash could not touch the service, but it needs a second protocol and unit for the same result. Isolation inside the service (below) is enough.
3. **Separate MCP process reading the database.** Simple, but cannot change anything.

## Network and access

```toml
[mcp]
enabled = true

[server]
host = "0.0.0.0"
port = 8765
token = ""
allowed_hosts = ""
```

- Streamable HTTP at `http://<pi>:8765/mcp`, stateless, JSON replies. Official SDK `mcp` 2.4 or later, a normal dependency because MCP is on by default. 32-bit ARM wheels exist for its compiled parts, except `cffi`, which comes from piwheels or a compiler.
- `[server]` is the listener's own section because a planned web page will share it; `[mcp]` only switches MCP on or off (owner's decision). `host`, `port`, `token` or `allowed_hosts` under `[mcp]` is a config error that names `[server]`.
- A config without these sections gets these defaults, so an upgrade opens the port. The README says so.
- **Token empty: open to everyone who can reach the port.** The config file carries a warning at that key, and the service logs one at start. With a token, requests need `Authorization: Bearer <token>`, compared in constant time; otherwise 401. A token must be 16 or more printable ASCII characters without spaces, else config error.
- No TLS: the token crosses the network readable. For access from outside, use Tailscale or another VPN, never a forwarded port.
- **Web page protection (builder).** Without it, any web page opened on the home network could reach an open server through DNS rebinding. Requests are refused with 403 unless the Host header (and the Origin, if sent) is an IP address, `localhost`, a name without dots, a name ending in `.local`, `.lan`, `.home.arpa`, `.internal` or `.ts.net`, or listed in `allowed_hosts` (comma separated).

## Isolation from the service

- The HTTP server runs in the service's event loop. If the port is taken it logs an error and tries again every 60 s. If the library cannot be imported it logs an error and stays off. It never ends the process and installs no signal handlers.
- History queries run in a thread on their own read-only database connection.
- MCP device work takes the device's lock and a radio turn, as the polls do, so there is never more than one call per device. One operation is at most three driver calls (read, write, read back) plus a 3 s settling wait; the service's own stall limit grows by that; the systemd unit needs no change, because the service asks for more time while starting and stopping. A second operation for the same device is refused as busy.
- Once started, a write runs to its end, including its record, even if the client disconnects or the service is stopping; the stop limit counts that. An operation still waiting for its turn when the service stops is dropped. Alerts about changes are queued and sent by the delivery loop, so no client can hold up the polls through slow sends.
- After MCP switches the battery's output off, the alert that the battery did so "without being asked" stays quiet.

## Tools

| Tool | Does |
|---|---|
| `get_status` | Latest readings with their age, charging decision and reason, mode, active alerts, whether writes are allowed |
| `refresh` | Polls a device now, then returns the status |
| `get_history` | Values over a time range, averaged into at most 500 points, with min and max |
| `get_events` | Past alerts and notes |
| `get_device_settings` | All decoded settings of a device; for writable ones key, value, range and warning. From the last daily copy, or live on request |
| `get_options` | Service options with value, range, default and whether the config file or an override sets it |
| `propose_change` | Checks a change and returns the proposal |
| `apply_change` | Carries it out |
| `get_changes` | Log of applied changes |

The first six and `get_changes` are marked read-only; `apply_change` is marked destructive, so clients that ask before risky tools will ask.

## Device settings

A driver declares its writable settings and does the writing. The contract gains optional members, so other drivers keep working:

| Member | Purpose |
|---|---|
| `settings` | tuple of `Setting` (key, title, kind, unit, range, step, choices, warning, live) |
| `setting_values(raw, reading)` | present values by key |
| `check_setting(key, value, current)` | rules between settings; `ValueError` explains |
| `write_setting(key, value)` | write once; return after the device acknowledged |
| `private_settings` | keys of `read_settings` that hold identity (battery DP 146, charger `0x001F`); dropped before anything is decoded |

**Applying:** record the attempt durably first, because cutting the output can also cut the Pi's power; read the present values (one driver call: `read` for live settings, `read_settings` for the others); stop if the value is no longer the one in the proposal; check again; write once, never repeated; wait 3 s; read back. The result is judged by the read-back: `confirmed`, `not_changed`, or `unverified` if it could not be read. Other settings that moved are listed (the charger moves several with the boost voltage). The read-back is stored as a settings snapshot, so the daily check does not report the change again.

### Battery (WattCycle)

| Key | Range, step | Written to | Read from |
|---|---|---|---|
| `charge_voltage_limit` | 13.8 to 14.6 V, 0.1 | DP 77, V x 100 | DP 70 bytes 30-31 |
| `charge_current_limit` | 10 to 210 A, 1 | DP 84, amps + `0x4000` | DP 70 word at 66, low 14 bits, 0.1 A |
| `discharge_current_limit` | 10 to 210 A, 1; not below the present discharge current, which must be known from a reading at most 3 minutes old | DP 86, amps + `0xC000` | DP 70 word at 75, low 14 bits, 0.1 A |
| `discharge_cutoff_voltage` | 10.0 to 12.0 V, 0.1; below its recover value | DP 80, V x 100 | DP 70 bytes 45-46 |
| `charge_high_temp` | 40 to 55 C, 1 | DP 2, C x 10 + 2730 | DP 1 item 0 |
| `charge_low_temp` | 0 to 10 C, 1; at or below its recover value and at most 10 C under it | DP 4 | DP 1 item 1 |
| `discharge_high_temp` | 45 to 60 C, 1 | DP 6 | DP 1 item 2 |
| `discharge_low_temp` | -20 to 5 C, 1; at or below its recover value | DP 8 | DP 1 item 3 |
| `sleep_timeout` | 5 to 60 min, 1 | DP 56 | DP 50 word at 31 |
| `parallel_mode` | on, off | fixed values below | DP 70: on or off only if every value of that set matches, else unknown |
| `discharge` | on, off | DP 131, one byte | status register (live) |

The high temperature limits must stay above their recover values. Ranges **(builder)** end at the battery's factory value on the dangerous side: MCP can make protection stricter, never looser. Parallel Mode on writes DP 71 = 3650, 72 = 3540, 77 = 1460; off writes 71 = 3650, 72 = 3350, 77 = 1460, 78 = 1340, in that order, stopping at the first failure. Its warning says it also resets the charge voltage limit to 14.6 V. `discharge` off warns that it cuts power to everything on the battery, including the charger and possibly this Pi, after which only the phone app can restore it. `discharge_current_limit`, `discharge_cutoff_voltage` and both discharge temperature limits warn that reaching them cuts that same power. When the latest reading (at most 3 minutes old) is already past a proposed limit, the proposal says that charging or discharging can stop at once; without such a reading it says that this is not known.

After a change to `charge_low_temp` the service reads the cold limits again at the next poll, which follows at once.

### Charger (Renogy)

| Key | Range, step | Register, scale | Only in type |
|---|---|---|---|
| `max_charging_current` | 10 to 30 A, 10 | `E001` x100 | any |
| `battery_type` | lithium, user | `E004` 4, 0 | any |
| `over_voltage_protection` | 14.0 to 16.0 V, 0.1 | `E005` x10 | user |
| `equalization_voltage` | 12.0 to 14.6 V, 0.1 | `E007` x10 | user |
| `boost_voltage` | 12.0 to 14.6 V, 0.1 | `E008` x10 | lithium, user |
| `float_voltage` | 12.0 to 14.6 V, 0.1 | `E009` x10 | user |
| `low_voltage_recover` | 10.0 to 13.5 V, 0.1 | `E00B` x10 | user |
| `low_voltage_warning` | 10.0 to 13.5 V, 0.1 | `E00C` x10 | user |
| `low_voltage_disconnect` | 10.0 to 13.5 V, 0.1 | `E00D` x10 | user |
| `equalization_duration` | 10 to 180 min, 10 | `E011` | user |
| `boost_duration` | 10 to 180 min, 10 | `E012` | user |
| `equalization_interval` | 1 to 30 days, 1 | `E013` | user |
| `lithium_activation` | on, off | `E01B` 1, 0 | lithium |
| `low_solar_cutoff` | 0 to 10 A, 1 (0 = off) | `E038` x100 | any |

Order kept in user type: over-voltage above equalization, equalization at or above boost, boost at or above float, recover above warning above disconnect. Function 06; the charger echoes the frame; an exception reply is a rejection. The charger itself may hold other types (1 flooded, 2 sealed, 3 gel): shown, not selectable. The warning on `user` says it loads presets, including 14.8 V equalization, above this battery's 14.6 V limit.

## Service options

Changeable while running, by target:

| Target | Options |
|---|---|
| `service` | `poll_interval_s`, `urgent_repeat_s` |
| a battery | `alert.<name>` for its thresholds; if its driver can switch charging also `mode`, `charging`, `low_soc`, `high_soc`, `calibration_days`, `calibration_max_hours`, `shore_power_in_storage` |
| a charger | `alert.<name>` for its thresholds |

A device's options and its own settings share the target name, so a driver may not declare a setting whose key is an option's **(builder)**. The same checks as for the config file apply to the result, and an alert limit that would cross its own clear value is refused, because the alert would raise and clear over and over.

- The service cannot write its config file, so changes are kept in the database as overrides, on top of the config file, and survive restarts. A null value removes the override. Active overrides are logged at start. They are checked together first, so a pair that is only valid together survives; if that fails, the ones that break the checks are ignored with a warning. An active `charging` is applied before the controller's first decision.
- `charging` exists only as an override. `off` stops charging in either mode until changed, or until the charge falls to `low_soc` or 20%, whichever is higher, when it returns to `auto` with a WARNING note, so a forgotten "off" cannot drain the battery. The return takes effect even if the database cannot be written. The discharge guard still works, and stopping the service still switches charging back on if the battery is warm enough. `on` charges in storage mode as in travel mode. It is refused while `allow_writes` is false, because it would do nothing.
- Safety timing (discharge guard, temperature age, write retries), `keep_days` and `db_path` stay in the config file only.

## Database

New tables: `events` (every alert and note with its device, pruned with the readings) and `changes` (time, target, key, old, new, result, detail; written as `started` before a device write and completed afterwards; kept for good). A row still `started` when the service starts was cut off: it is marked `unverified` and announced once.

A change's `detail` holds the value read back and every other setting that moved.

## Text from and to clients

Anyone who reaches the port can send text, so texts over 100 characters are refused before any work, request bodies are limited to 64 KB, and texts that leave are cut at 1500 characters. Redaction patterns take linear time. Until a device's private settings have been read once, its error texts are replaced by a general message, because they could hold a serial number that is not known yet. Settings whose meaning is unknown are left out.

What clients can cause is limited too, because every change is an alert and a row that is kept for good:

- At most 10 changes are applied in 10 minutes, all targets together. The refusal says when to try again and does not use up the proposal. An apply that sent or changed nothing does not count.
- Pending alerts are sent urgent first, then warnings, then info, oldest first within each; the events of one alert keep their order.
- `refresh` answers from a reading younger than 10 s, and a live read of settings is reused for 10 s, unless something was written since. `propose_change` and `apply_change` always read.
- Alert limits set as overrides are capped: times at 7 days, others at -1000 to 1000; `urgent_repeat_s` at 1 day. The config file is not.

## Not included

- Lead-acid battery types, the charger's clock, system voltage, and the battery settings known only from the app's code: never captured, or unsafe for a lithium battery.
- OAuth, TLS, a public address. Claude's web and phone apps connect from Anthropic's servers and need a public HTTPS address, so they cannot use this directly; Claude Code and other local clients can.
- Installing it on the Pi: a separate step with the owner.
