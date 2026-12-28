# Control through an LLM (MCP)

bluepowmon contains an MCP server. MCP is the protocol that lets an LLM program such as Claude Code use tools. Through it you can ask about your batteries and chargers in plain language, and change their settings.

It is on by default, on port 8765, without a password. Read [Security](#security) before you put the Pi on a network that other people use.

**Tested so far:** with simulated devices, and with messages recorded from the phone apps. It has not yet changed a setting on a real battery or charger, and it has not yet run on the Pi. Keep the phone apps at hand, and start with a harmless change, such as the battery's charge current limit from 210 to 209 A.

## What it can do

- Show the latest values, active alerts, and why charging is on or off at the moment.
- Show history, past alerts and the settings of each device.
- Change how the service works: storage or travel mode, the charge band, alert limits, the time between polls.
- Change settings of the batteries and chargers themselves, but only with `allow_writes = true` in the config file.

It cannot reset a device to factory settings, restart or calibrate it, change passwords or short-circuit settings, clear the charger's history or update firmware. There are no tools for these. It also cannot change `allow_writes`, device addresses, where alerts are sent, or its own network settings. Of the notification settings it can change only `urgent_repeat_s`, the time between repeats of an urgent alert.

## Connecting

The address is `http://<pi>:8765/mcp`, where `<pi>` is the Pi's IP address or its name in your network, such as `raspberrypi.local`. The computer must be on the same network as the Pi, or connected to it by a VPN such as Tailscale.

### Claude Code

Without a token:

```
claude mcp add --scope user --transport http bluepowmon http://<pi>:8765/mcp
```

With a token:

```
claude mcp add --scope user --transport http bluepowmon http://<pi>:8765/mcp --header "Authorization: Bearer <token>"
```

`--scope user` makes it available in every folder. Without it, only the folder you run the command in has it. The token is saved in Claude Code's own config file on that computer.

`claude mcp list` shows whether the connection works, and so does `/mcp` inside Claude Code. To change the address or token, run `claude mcp remove bluepowmon` and add it again.

### Other programs

Any MCP client that runs on your own computer and supports "Streamable HTTP" should work. Give it the address above. If you set a token, also give it the header `Authorization` with the value `Bearer <token>`.

### Claude's web and phone apps

These cannot connect. Their custom connectors are contacted from Anthropic's servers, not from your device, so they need a public HTTPS address. The same goes for custom connectors in Claude Desktop. Do not forward the port to make this work: see [Security](#security).

## How a change is made

Every change takes two steps.

1. The LLM proposes the change. The service checks it and returns the old value, the new value and any warnings. Nothing has changed yet.
2. The LLM shows you this and asks. After your yes it applies the change.

A proposal works once, for 10 minutes. For example:

> **You:** Lower the charger's boost voltage to 14.0 V.
>
> **LLM:** This would change the boost voltage of `charger` from 14.2 V to 14.0 V. Warning: with battery type lithium the charger moves other voltages along with it: over voltage protection, equalization, float and boost return. Shall I do it?
>
> **You:** Yes.
>
> **LLM:** Done. The charger now reads 14.0 V. Float voltage, equalization voltage and over voltage protection moved from 14.2 V to 14.0 V with it.

The service tells the LLM to ask you, but it cannot check that it did. If your client can ask for permission before it uses a tool, leave that on for `apply_change`.

When a device setting is applied, the service reads the present value first and stops if it is no longer the one in the proposal. It writes once, waits 3 seconds and reads the value back:

| Result | Meaning |
|---|---|
| `confirmed` | The device reads back the new value |
| `not_changed` | The device reads back another value, given as `actual` |
| `unverified` | The change was sent, but the value could not be read back or is not clear. Look in the phone app |
| `refused` | Nothing was sent. The reason is given |

A changed option gives `applied`.

At most 10 changes can be applied in 10 minutes, for all devices and options together. After that the service refuses and says when to try again. The proposal is not used up by this, but it still expires. A change that was refused before anything was sent does not count.

Each applied change is written to the [change log](#change-log) and sent as a warning, so it reaches your phone if you have set up ntfy. Urgent alerts are sent before these.

## Tools

You do not need to know these to use the server.

| Tool | Does |
|---|---|
| `get_status` | Latest values and their age, the charging decision and its reason, mode, active alerts, whether device settings may be changed. An alert that [keeps coming back](../README.md#configuration) stays active until it has been away for 6 hours; its message says so, and "cleared for now" while its cause is away, or "present again" until that has lasted long enough to count. Also what is [wrong with the service itself](#faults-of-the-service), which an LLM is asked to mention first, and whether the database can be used |
| `refresh` | Reads one device now, then returns the status. Can take a minute or more. A reading less than 10 s old is not repeated |
| `get_history` | Values over a time range as at most 500 points, each with average, lowest and highest. See [Resolution of the history](#resolution-of-the-history) |
| `get_events` | Past alerts and notes. They are kept for `keep_days`. The returns of an alert that keeps coming back are not in it, except those of an urgent one that were sent |
| `get_device_settings` | The settings of one device, from the last daily copy or read now. What was read less than 10 s ago is not read again, also for a proposal |
| `get_options` | The options of the service, their values, and where each value comes from |
| `propose_change` | Step 1 of a change |
| `apply_change` | Step 2 of a change |
| `get_changes` | The change log |

## Resolution of the history

`get_history` divides the range into `max_points` points of the same length (200 if not given, 500 at most); `bucket_s` in the answer is that length in seconds. Points without data are left out.

| A point covers | Made from |
|---|---|
| Less than an hour, for example 24 hours or 7 days with 200 points | Every reading |
| An hour or more, for example 30 days or a year with 200 points | The [hourly summaries](../README.md#what-is-recorded), and the readings of the hours that are not summarised yet, so the newest are there. An hour counts as a whole for the point in which it begins |
| Any length, from before the oldest reading that is left or the time up to which readings have been removed (`keep_days`) | The hourly summaries, so there is at most one point an hour. A reading that a wrong clock has dated before that is not used by itself |

The lowest and highest are those of the readings in both cases. Summaries made by a version that did not keep them of every value lack most values, and some averages are null. `n` is the number of readings, about.

If more than 31 days of the range have no summaries yet, for example in the hours after an update, only the last 31 days of the range are read from the readings. Older data of which only the summaries of `keep_days` are left appears a few minutes after the update. `not_summarised` then says which time is left out (`from`, `to`); otherwise it is null. Readings in that time that have not been removed can still be had by asking for a range of 31 days or less, with `end_hours_ago`. If `summaries_failing` in `get_status` is not null for the device, the summaries cannot be made at present, so waiting alone may not help.

## Device settings

These need `allow_writes = true`. For a battery the value in its own `control` section counts, or else the one in `[control]`. For chargers only the one in `[control]` counts.

`allow_writes` is the same switch that allows charge control. If it is already `true`, the settings below can be changed as soon as MCP or the web page is on.

The service checks every value, both when it is proposed and when it is applied. Values outside the range are refused.

### WattCycle battery

The ranges end at the factory value on the dangerous side, so protection can be made stricter but not looser.

| Key | Range | Notes |
|---|---|---|
| `charge_voltage_limit` | 13.8 to 14.6 V, steps of 0.1 | |
| `charge_current_limit` | 10 to 210 A | |
| `discharge_current_limit` | 10 to 210 A | **Can cut the power.** Not below the present discharge current |
| `discharge_cutoff_voltage` | 10.0 to 12.0 V, steps of 0.1 | **Can cut the power.** Must be below its recover value |
| `charge_high_temp` | 40 to 55 C | Must be above its recover value |
| `charge_low_temp` | 0 to 10 C | Must be at or below its recover value, and at most 10 C under it |
| `discharge_high_temp` | 45 to 60 C | **Can cut the power.** Must be above its recover value |
| `discharge_low_temp` | -20 to 5 C | **Can cut the power.** Must be at or below its recover value |
| `sleep_timeout` | 5 to 60 min | |
| `parallel_mode` | on, off | Writes several protection voltages, and resets the charge voltage limit to 14.6 V |
| `discharge` | on, off | **Off cuts the power** |

A recover value is the one at which the battery switches on again after a limit has stopped it. Recover values cannot be changed here.

**Cutting the power** means that everything on the battery goes dark, including the charger and possibly the Pi. After `discharge` off only the phone app can switch it on again. The same may be true after the current limit has tripped. After a voltage or temperature limit has tripped, the power returns at the recover value. If the Pi loses its power, the LLM never gets an answer.

If the latest measurement is already past a new limit, the proposal says that charging or discharging can stop at once. If there is no measurement from the last 3 minutes, it says that this is not known.

There is no setting that switches charging. Use the option `charging` below. The service carries it out and keeps its cold rule: a battery that is too cold is not charged.

### Renogy charger

Some settings can be changed only while the charger is set to a certain battery type.

| Key | Range | Battery type |
|---|---|---|
| `max_charging_current` | 10, 20 or 30 A | any |
| `battery_type` | lithium, user | any |
| `boost_voltage` | 12.0 to 14.6 V, steps of 0.1 | lithium, user |
| `lithium_activation` | on, off | lithium |
| `low_solar_cutoff` | 0 to 10 A, 0 = off | any |
| `over_voltage_protection` | 14.0 to 16.0 V, steps of 0.1 | user |
| `equalization_voltage` | 12.0 to 14.6 V, steps of 0.1 | user |
| `float_voltage` | 12.0 to 14.6 V, steps of 0.1 | user |
| `low_voltage_recover` | 10.0 to 13.5 V, steps of 0.1 | user |
| `low_voltage_warning` | 10.0 to 13.5 V, steps of 0.1 | user |
| `low_voltage_disconnect` | 10.0 to 13.5 V, steps of 0.1 | user |
| `equalization_duration` | 10 to 180 min, steps of 10 | user |
| `boost_duration` | 10 to 180 min, steps of 10 | user |
| `equalization_interval` | 1 to 30 days | user |

- **Battery type `user` loads the charger's own presets, including 14.8 V equalization. That is above the battery's limit of 14.6 V.** Check the voltages right after the change.
- With type lithium, a new boost voltage moves other voltages with it. The result lists what moved.
- With type user, these must stay in order: over voltage protection above equalization, equalization at or above boost, boost at or above float; and recover above warning above disconnect.

## Options

Options belong to bluepowmon, not to a device. They do not need `allow_writes`, except for `charging`.

| Belongs to | Option | Values |
|---|---|---|
| `service` | `poll_interval_s` | 5 to 110 s |
| `service` | `urgent_repeat_s` | 60 to 86400 s (1 day) |
| each battery | `mode` | storage, travel |
| each battery | `charging` | auto, on, off |
| each battery | `low_soc`, `high_soc` | 0 to 100 %, low below high |
| each battery | `calibration_days` | 0 or more, 0 = never. Default 120 |
| each battery | `calibration_max_hours` | 0 or more, 0 = no limit. Time too cold to charge does not count |
| each battery | `shore_power_in_storage` | on, off |
| each battery and charger | `alert.<name>` | A limit for one of its alerts, such as `alert.soc_low` |

The battery options other than alert limits exist only if its driver can switch charging. The WattCycle driver can. [config.example.toml](../config.example.toml) explains those that are also in the config file.

Each alert limit has a title that begins with the name of its alert, such as "Low state of charge (warning): raise below", and a range that fits what it is about, so that an alert cannot be switched off this way:

| Alert limit | Range |
|---|---|
| state of charge | 0 to 100 % |
| cell voltage | 2 to 4.5 V |
| difference between voltages | 0 to 2 V |
| current | 0 to 100 A |
| temperature | -40 to 120 C |
| rise in temperature | 0 to 20 C/min |
| difference between temperatures | 0 to 50 C |
| `alert.capacity_drop` and its clear value | 0 to 1, a share of the best capacity seen |
| time: `alert.battery_silent` and the like, and names that end in `_s` | at most 604800 s (7 days) |

The config file accepts other values.

An alert limit that would cross its own clear value is refused, because the alert would come and go all the time. The message says which of the two to change first.

### The `charging` option

- `auto` follows the mode. This is the normal value.
- `on` charges in storage mode as in travel mode.
- `off` stops charging in either mode. A forgotten `off` ends by itself: when the charge falls to `low_soc` or 20%, whichever is higher, or a cell is low (`low_cell_v`), the option returns to `auto` and you get a warning. If a load draws a lot of current, charging can come on before that (`discharge_guard_a`). It then stays on until a charger has been charging the battery for a while (10 minutes at first, up to 80 if this happens again within hours, but 10 when the charge is already well above `high_soc`), or until the large loads have been off for `discharge_guard_linger_s` (6 hours). With a charger there, loads can win over the storage band, and it does not take many: after the charger has ended this twice well above `high_soc`, the second way is the only one left, so each further large load allows charging, up to full, for `discharge_guard_linger_s`. In a simulation one load of 3 minutes every 5 hours, with a 30 A charger, filled a 300 Ah battery. The alert `guard_above_band` warns about it, and stays until the guard has been off for `discharge_guard_linger_s` or the mode changes. This has not been tried on a real battery yet. Stopping the service also switches charging back on if the battery is warm enough.

The state of charge is a count that drifts over months. So if a cell stays below `low_cell_v`, or the battery reports over-discharge protection, charging is allowed whatever the state of charge says in storage mode, and in either mode if `charging` is `off`. You get a warning. It stays allowed until the battery is full or you change the mode, and until then `off` returns to `auto` at the next poll. This charge has no time limit of its own. If the cell is still low at full, or low again soon after, the battery probably has a bad cell: you get a second warning, and the next such charge is a day later unless the cell recovers or you change the mode. The battery is still never charged while it is too cold. This has not been tried on a real battery yet.

It needs `allow_writes = true`.

### Options and the config file

The service never writes to your config file. A changed option is stored in the database as an override. It wins over the config file. It is written to the SD card at once, so it is still there after a restart, a reboot or a power cut.

This decides which `mode` applies:

- The mode last set on the web page or through MCP.
- The mode in the config file, if none was set or the override was removed, if the database is new or cannot be opened, or if the saved options cannot be read, are damaged or have gone.

If the mode is not known, the service charges as in travel mode.

If the saved options cannot be read when the service starts, the config file applies and you get a warning (`options_unread`), which is also a [fault of the service](#faults-of-the-service). They are not lost. The first option you change after that is saved together with them, and they apply again after the next restart. If they still cannot be read at that moment, the change is refused. Until each of them is in force, you can also set an option to the value that it has already, or remove an override that is not in force: that is then saved and applies. The warning ends without a restart when each saved option that was not in force has been set or removed.

If they can be read but make no sense, or have gone from a database in which options were set before, the config file applies in their place, and you get the same warning and fault. It names the batteries whose saved mode is lost. Set the mode of each, also if it is right: that ends the fault, and so does a restart after another option was changed. Check the other options too: only a lost mode is told by name. Without a battery that has a mode only a restart ends it.

If the database cannot be opened at all, the config file applies too, and you get the urgent alert `database_unavailable`. `get_status` then says so under `database`. You can still change options: the change is kept in memory and in a small file beside the database, so a restart does not lose it. If that file cannot be written either, the proposal says so, and you get the warning `state_not_kept`: the change may not survive a restart. If the next start cannot read the file, you get the warning `kept_options_unread`, and the options are those saved before; it ends when the mode of each battery is set, which then also works for the mode in force, or with a restart. Changing another option does not end it, and without a battery that has a mode only a restart does. When the database is back, the saved options apply again without a restart, except those changed meanwhile, which are saved. See [What is recorded](../README.md#what-is-recorded).

In `get_status`, `first_reading` of a device is the time at which its history begins, or null. `summaries_failing` is null, or tells since when (`since`) and why (`error`) its hourly summaries cannot be made. Until they can, its old readings are kept, whatever `keep_days` says.

`get_status` also has `backup`: when the last good backup of the database was made, and, if the last try failed, when and why. `restored` is null, or tells of the last time that the database was replaced: when (`at`), the time of the backup that took its place (`backup`, null if there was none or the name of its file does not tell), whether a backup took its place at all (`from_backup`: false for an empty database, null if an older version did it and did not save that), where the old file is (`kept`, null if the file was missing), and whether the saved mode and options come from a backup (`saved_options`), the newest good one, which need not be that one. `backup` is null if backups are off and nothing was replaced. While a damaged database is being replaced, `database` says so; see [What is recorded](../README.md#what-is-recorded).

`get_status` also has `bluetooth`, or null where the service has no adapter to look after. `state` is `ok`; `silent` if no device has given a reading for 15 minutes and Bluetooth may be to blame (`reason`), though it can take some more polls until that is certain enough to do something; or `away` if other Bluetooth devices are heard and only yours are missing. `steps` are those that can be tried, `count` how many were done since the service started, and `last` the last one: when (`at`), which (`step`), why (`reason`), what went wrong (`error`, null if nothing) and whether a reading has come since (`readings_back`). See [Bluetooth that gets stuck](bench-setup.md#9-bluetooth-that-gets-stuck).

Each device in `get_status` also has `failures`, how many polls in a row have given no reading. `miss` and `last_error` say why the last one gave none, and are null if it did. `miss` is one of four fixed texts: the device was not heard, though others were; no device at all is heard; scans fail; or a device is found but gives no reading. `last_error` is what the driver says, such as "implausible reading: cell 1 at 1.400 V". Until the serial number of the device is known, it only refers to the service log, because an error can contain one. There is also `poll_interval_s`, how often it is asked at present: a device that does not answer is asked less often. A battery has `limits_fresh`: true if its cold limits have been read from it since the service started, are not in doubt and are not older than about a day. It is false for a battery whose charging cannot be switched, because its limits are not read. It is only information; whether charging may be switched on is decided by stricter rules. `mode_unsure` is true for a battery whose mode in force may not be the one last set: because that may have been lost (`kept_options_unread`), because it could not be read (`options_unread`, `database_unavailable`), because it came from the file beside a database that cannot be opened now and may know a newer one, or because it changed without a request when the database opened (`mode_changed_back`). It ends when the mode is set, also to the one in force, and in the second and third case also when the saved mode applies again. A restart ends it too, unless its cause is still there, and also the warnings `kept_options_unread` and `mode_changed_back`, without a message that they have ended.

So if you edit a value in the config file and nothing happens, an override may be in the way. `get_options` shows the source of each value, and the service lists all overrides in its log when it starts. To go back to the config file, ask the LLM to remove the override. This is a change like any other, with a proposal and your yes.

If you edit the config file so that an override no longer fits, the service ignores the override and logs a warning.

### Faults of the service

`service` in `get_status` gathers what is known about the service itself. `service.faults` is what is wrong with it, most urgent first, then the oldest first. The list is empty if all is well. Each fault has `key`, `tier` (`urgent` or `warning`), `message`, a sentence to be shown as it is, and `since`, or null if that is not known. Faults of a device are not repeated here: they are in the `alerts` of that device.

| `key` | Means |
|---|---|
| any key in `alerts` beside the devices, such as `database_unavailable` or `backup_failed` | That alert about the service is active. It is in both places, and is one problem, not two |
| `clock_jumped` | An alert as above: in the last 24 hours the clock of the Pi has jumped ahead by more than a day. That is normal if the Pi was off for so long and got the time from the network more than 5 minutes after the start. If it is wrong now, readings get a wrong time, and old ones are removed too early |
| `internal_error` | A step of the service has failed three times in a row. The message names the step and the last error; the one sent to your phone has only the kind of error. Until the serial number of every device is known, it only refers to the service log, because an error can contain one |
| `alerts_waiting` | An alert has waited for more than 10 minutes to be sent |
| `alerts_dropped` | In the last 24 hours the server for alerts refused one for good, for example because the token is wrong |
| `dead_man` | No dead-man ping has got through for more than three intervals (`deadman_interval_s`, rounded up to a multiple of `poll.interval_s`, because the service looks only that often whether one is due) |
| `clock` | The clock of the Pi has not been trusted for more than 10 minutes. After a start or a jump this normally takes 5 |
| `summaries_failing` | The hourly summaries of the devices named cannot be made. Why is in `summaries_failing` of the device. Until that works its old readings are not removed, whatever `keep_days` says |
| `database_replacing` | The database is damaged and is being replaced, so what is recorded is only in memory. If that fails or takes more than an hour, the alert `database_unavailable` takes the place of this |
| `database_repaired` | In the last 7 days the database was replaced by a backup, also by `bluepowmon restore`, or by an empty one. Readings may be missing |
| `options_unread` | The saved options could not be read, so the mode and options in force may not be the saved ones. It ends when they have been read, when each saved option that is not in force has been set, also to the value in force, or removed, or after a restart that can read them. Or the saved mode is damaged or gone: then it ends when the mode of each battery that the message names has been set, also to the one in force |
| `status_incomplete` | A part of the status could not be made. The message says what it is about, and it is null or empty below. A device whose state could not be made is missing from `devices` |

The other fields of `service`:

| Field | Is |
|---|---|
| `delivery.waiting` | How many alerts wait to be sent, in the database or in memory. Notes that are not sent to the phone do not count |
| `delivery.oldest_age_s` | For how many seconds the oldest of them has waited, or null. The time before a restart counts once the clock is trusted |
| `delivery.last_failure` | When (`time`) and why (`reason`) sending last failed since the service started, or null. It stays when sending works again. The reason is an HTTP status or the kind of error, never its text, which can contain the URL |
| `dead_man.configured` | Whether `deadman_url` is set |
| `dead_man.last_ok` | When a ping last got through since the service started, or null |
| `dead_man.working` | False if the last ping failed or there has been none for too long. Null if none is configured or none has been sent yet |
| `database.in_memory` | True while the database cannot be used and what is recorded is only in memory. `database` beside the devices then says what that means |
| `database.last_backup` | The last try to make a backup: `time`, whether it was `good`, and in `detail` why not. Null if there is none or backups are off. From the same source as `backup` |
| `database.repaired` | When the database was last replaced, or null. The same as `backup.restored.at` |
| `bluetooth.silent_s` | Seconds since any device last answered. If none has since the service started, it counts from the start, or from an earlier run if the silence began there. The same as in `bluetooth` beside the devices; `service.bluetooth` is null too where there is no adapter to look after |
| `bluetooth.last_step` | The last step taken to get Bluetooth going again since the service started, or null |
| `clock_trusted` | Whether the clock of the Pi can be trusted at present |

This has been tried only with made-up devices and servers, not on a Pi.

## Change log

`get_changes` lists the changes made through MCP or the web page: time, device, setting, old and new value, result, and what was read back. The log is kept for good.

A device change is written to the log before anything is sent, because the change could cut the Pi's power. If the service ended before the result was known, the entry says `started`. At its next start the service changes that to `unverified` and sends a warning, so that you can look in the phone app.

## Security

**Without a token, everyone who can reach the port can use every tool.** That includes any phone, laptop or other device on the same Wi-Fi. They can read your data and change the options, including the charge band and the alert limits. With `allow_writes = true` they can also change battery and charger settings, and cut the battery's output.

They can also be a nuisance on purpose: lock you out of changes by using up the 10 that are allowed in 10 minutes, flood your phone with the messages about them, wear out the card and keep the processor busy.

The names of your Wi-Fi networks reach the LLM too. MCP cannot change Wi-Fi, but each Wi-Fi change made on the web page is an event with the name of the network in it, and `get_events` returns those. Passwords are never in them.

**The confirmation in chat does not protect against this.** It is up to the program that connects. Another program can propose and apply without asking anyone.

To set a token:

1. Make one: `openssl rand -hex 32`
2. Put it in the config file:

   ```toml
   [server]
   token = "<token>"
   ```

3. Restart the service: `sudo systemctl restart bluepowmon`
4. Add the token to your client, as shown under [Connecting](#connecting).

A token has at least 16 characters, without spaces. Keep the config file readable only by root and the service user, as in [bench-setup.md](bench-setup.md#5-config).

- **Never forward the port to the internet**, with or without a token. The connection is not encrypted, so the token can be read on the way. To reach the Pi from elsewhere, use Tailscale or another VPN.
- To let only programs on the Pi itself connect, set `host = "127.0.0.1"` under `[server]`.
- Web pages you visit cannot read or change anything here. Requests are refused unless they use an IP address or a local name (without dots, or ending in `.local`, `.lan`, `.home.arpa`, `.internal` or `.ts.net`). Add other names to `allowed_hosts`. Requests that the browser marks as sent by another site are refused too. Browsers do that only over https or on the same computer, so without a token a page that knows the Pi's address can still make it read a device, but does not get the answer.
- Serial numbers, Bluetooth addresses, notification URLs and tokens are left out of the answers. Everything else the tools return goes to your LLM provider if you use a hosted LLM.

## Turning it off

```toml
[mcp]
enabled = false
```

Restart the service. The port stays open for the web page unless `[web]` also has `enabled = false`. Overrides made earlier stay in force, so remove them first if you do not want them.

## Installing on a 32-bit Pi

MCP needs a package called `cffi`, and PyPI has no ready-made version of it for 32-bit Raspberry Pi OS. The normal install then tries to compile it. The same goes for `dbus-fast`, which Bluetooth needs; if that fails, install the compiler as below. You can take `cffi` from piwheels instead, before `uv sync`:

```
cd /opt/bluepowmon
grep -A 1 'name = "cffi"' uv.lock
uv venv --python /usr/bin/python3
uv pip install --index-url https://www.piwheels.org/simple --no-deps --only-binary cffi "cffi==<version>"
uv sync --no-dev --compile-bytecode --python /usr/bin/python3
.venv/bin/python -m compileall -q src
```

Use the version that the second line prints. Leave out `uv venv` if `/opt/bluepowmon/.venv` already exists. `uv sync` keeps a `cffi` of the right version. Adding piwheels to the `uv sync` command itself does not help, because the lock file names PyPI.

piwheels has `cffi` for the system Python of Raspberry Pi OS Bookworm (3.11) and Trixie (3.13). If that does not work, install a compiler and run `uv sync` again:

```
sudo apt install -y build-essential python3-dev libffi-dev
```

None of this has been tried on a 32-bit Pi yet.

## Troubleshooting

See what the service says with `journalctl -u bluepowmon`. Lines about the connection contain `network interface`, lines about MCP alone contain `MCP`, lines about failed requests to a device contain `control API`.

| Problem | Cause and remedy |
|---|---|
| Cannot connect | Look for `Network interface: listening on` in the log. If it is there, check the address and that both are on the same network |
| `cannot listen on` in the log | Another program uses the port. The service tries again every 60 s. Stop the other program, or set another `port` under `[server]` |
| `its libraries cannot be loaded` in the log | The install is incomplete. Run `uv sync` again, then restart the service. Monitoring goes on without what the line names |
| 401 | The token is missing or wrong. Check the header for `Bearer`, one space, then the token |
| 403 | The name in the address is not accepted. Use the IP address, or add the name to `allowed_hosts` under `[server]` |
| The service stops with status 78 after you edited the config | The config has an error, and the log names the key. `token`, `host`, `port` and `allowed_hosts` belong under `[server]`, not `[mcp]` |
| `is busy with another operation` | Another request is using this device. Wait for it to end |
| `busy with other history requests` | Eight history requests are running or waiting, from all clients together. Try again in a moment |
| `others wait for a new reading of it already` | Three requests wait for a reading of this device. Try again in a moment, or use the latest status |
| `was not free within 60 s` | The device was being polled, or others were using Bluetooth. Try again |
| `at most 10 changes can be made in 10 minutes` | Wait for the time given in the message. If you did not make these changes, look at the change log and set a token |
| `allow_writes is false` | Device settings are locked. Only you can change that, in the config file |
| `unknown or already used change_id` | A proposal works once and is lost when the service restarts. Ask for a new one |
| A device gives no new reading | It is out of range or off, or the phone app is connected to it |
