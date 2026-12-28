# The web page

bluepowmon serves a web page that works on a phone and on a laptop. It shows the latest values and alerts, charts the history, and changes settings. Everything it needs comes from the Pi, so it works without internet.

It is on by default, on port 8765, without a password. Read [Who can use it](#who-can-use-it) before you put the Pi on a network that other people use.

It runs on a Raspberry Pi 2 with a real battery and charger, read only. **Not yet tried** on a real phone, in Safari or Firefox, or for changes to a real device: see [Not tested yet](#not-tested-yet).

## Set a password or close the port

The page and MCP are on by default, **on port 8765 without a password**, also if your config file does not mention them. Anyone who can reach that port, including any device on the same Wi-Fi, can then read your data and change options. If your config has `allow_writes = true`, they can also change battery and charger settings and cut the battery's output. The confirmation on the page or in chat does not stop them.

So do one of these when you [upgrade](upgrading.md), before you start the new version:

- Set a password. Make one with `openssl rand -hex 32` and add it to the config:

  ```toml
  [server]
  token = "<token>"
  ```

- Or close the port, by turning off both:

  ```toml
  [mcp]
  enabled = false

  [web]
  enabled = false
  ```

Then restart the service. Never forward the port to the internet; from outside your network, use a VPN such as Tailscale.

## Opening it

The address is `http://<pi>:8765/`, where `<pi>` is the Pi's IP address or its name in your network, such as `raspberrypi.local`. Your phone or laptop must be on the same network as the Pi, or connected to it by a VPN. With the [Wi-Fi service](wifi.md), the Pi makes its own network when it knows none in range, and the page is then at `http://10.42.0.1:8765/`.

If a token is set, the page asks for it: it is the `token` under `[server]` in the config file.

## What is on it

| Screen | Shows |
|---|---|
| Overview | What is wrong with the service itself ("Service:") and the active alerts of the devices in one list, the most urgent first, and a card for each battery with its chargers (a charger linked to no battery has its own): charge, voltage, current, power, temperature, a line of the last 24 hours, roughly how long until full or empty, and the storage or travel switch |
| Devices | For each device: **Live** (every value it captures), **Charts**, **Settings** and **Events** |
| History | Up to 8 values of any devices on one chart, over 1 h to all of it. Drag or pinch to zoom |
| Events | Alerts, notes and changes, newest first. On a narrow screen it is not in the menu: tap an alert, or open a device's Events and follow "All events" |
| Settings | Options of the service, [Wi-Fi](wifi.md), a link to the settings of each device, the unit for temperatures and the remembered token |

An alert that [keeps coming back](configuration.md) stays among the active alerts until it has been away for 6 hours. Its text says so, and "cleared for now" while its cause is away, or "present again" until that has lasted long enough to count. Its later returns are not in Events, except those of an urgent one that were sent.

The [faults of the service](mcp.md#faults-of-the-service), such as a failed backup or alerts that cannot be sent, are on the Overview, not on the screen of a device. While there is no connection, the list stays as it was last received.

The page asks for the latest state every 15 seconds while it is visible, and every 2 seconds for half a minute after a change or "Read now". If two requests in a row fail, it says that there is no connection, or that the Pi answers with an error, so that can take about half a minute. If a device gives no reading twice in a row, its heading says why. Under the mode, the Overview says why it is not carried out at present, for example because the cells are too cold or `allow_writes` is false. "Read now", at the top of a device, reads that device over Bluetooth, which can take a minute or more. It does not read again if the reading is less than 10 seconds old and nothing has been written to the device since.

A chart of about three weeks or more (on a phone: about two) is drawn from the [hourly summaries](database.md), apart from the newest hours; a shorter one from the readings. Up to the time at which readings were last removed (`keep_days`) it is drawn from the summaries only, so a short range there has one point an hour, and a reading that a wrong clock has dated before that is not a point of its own. Summaries from before the version that keeps them of every value lack most values, so some lines begin later than others.

After an update from a version without these summaries they are made in the background, which can take hours. Until a time is summarised, a long chart leaves it out, except for its last 31 days, and a note below the chart says from when to when. If the summaries of a device cannot be made, the note says that instead.

The same happens after any change to the fields that a driver declares: the summaries of all its fields are made again, so until that is done long charts leave out all but their last 31 days, also for fields that did not change.

If a chart cannot be loaded, the page tries again after 1, 2, 4, 8 and then every 15 minutes, or at once with "Try again".

## Changing something

Every change to a device or an option of the service takes two steps. Wi-Fi changes work differently: see [wifi.md](wifi.md#on-the-page).

1. Choose the new value. The service checks it and shows the old value, the new one and any warnings. Nothing has changed yet.
2. Press **Write to** *device* (for a setting of the device) or **Save option**. The button works only after the proposal has been on screen for 0.8 seconds, so that a double tap does not apply what you have not read.

The changes that can do serious harm also need a tick at "I understand": switching a WattCycle battery's `discharge` off, its `discharge_current_limit`, and setting a Renogy charger's `battery_type` to `user`. Other settings can also cut the power; they show a warning and need no tick.

A proposal works once, for 10 minutes, and is lost when the service restarts. At most 10 changes can be applied in 10 minutes, counting those made through MCP too.

For a device setting the service reads the present value first, writes once, and reads it back. This can take a minute or more. Closing the page does not stop it, and the result is in Events. The results are the same as for [MCP](mcp.md#how-a-change-is-made). Each applied change is logged and sent as a warning, so it reaches your phone if you have set up ntfy.

What can be changed, and the ranges, are the same as for MCP: see [device settings](mcp.md#device-settings) and [options](mcp.md#options). Device settings and the `charging` option need `allow_writes`. An option changed on the page is stored as an override of the config file; "Back to the config file value" removes it. A changed option, such as the mode, stays in force after a restart, a reboot or a power cut; see [options and the config file](mcp.md#options-and-the-config-file).

## Only in the config file

The page cannot:

- add, remove or rename devices, or change their addresses
- change `allow_writes`
- change where alerts are sent, or the settings under `[server]`, such as the port and token
- switch itself or MCP on or off

## Who can use it

**Without a token, everyone who can reach the port can do everything the page does.** That includes any device on the same Wi-Fi: they can read your data and change options, and with `allow_writes = true` change battery and charger settings and cut the battery's output. The confirmation on the page does not protect against this, because another program can leave it out. They can also lock you out of changes by using up the 10 that are allowed in 10 minutes, flood your phone with the messages about them, wear out the card and keep the processor busy.

The [Wi-Fi service](wifi.md#who-can-use-it) adds to this: its hotspot is open by default, and whoever can use the page can also change Wi-Fi. On an open hotspot others nearby can read the token as your browser sends it, so set a hotspot password too.

To set a token, see [Set a password or close the port](#set-a-password-or-close-the-port).

| | Without a token | With a token |
|---|---|---|
| The page's own files (they hold no data about your devices) | open | open |
| Reading and changing through the page (`/api`) | open | needs the token |
| MCP (`/mcp`) | open | needs the token |

In all cases, requests are refused unless the address is an IP address or a local name (without dots, or ending in `.local`, `.lan`, `.home.arpa`, `.internal` or `.ts.net`), so that web pages you visit cannot read or change anything through it. Those that the browser marks as sent by another site are refused under `/api` and `/mcp` too; see [MCP security](mcp.md#security) for what is left. Add other names to `allowed_hosts` under `[server]`.

The browser remembers the token in its local storage. "Forget token" under Settings removes it from that browser. To lock out a browser you no longer have, change the token in the config and restart the service.

**Never forward the port to the internet**, with or without a token. The connection is not encrypted. To reach the Pi from outside your network, use a VPN such as Tailscale.

## Turning it off

```toml
[web]
enabled = false
```

Restart the service. The port stays open for MCP unless `[mcp]` also has `enabled = false`.

## Trying it without hardware

```
uv run bluepowmon demo
```

Then open `http://127.0.0.1:8765/`. The demo has two made-up batteries (`house`, `trailer`), two chargers (`dc-dc`, `roof`) and a week of made-up history, in a database that is deleted when you stop it. It never touches Bluetooth, takes no config file, has no token and listens only on the computer it runs on. Changes reach the made-up devices only.

| Option | Does |
|---|---|
| `--port <port>` | Listen on another port |
| `--offline <device>` | That device stops answering after 30 seconds |
| `--proposal-ttl <seconds>` | How long a proposed change can be applied |
| `--fault` | Shows two made-up faults of the service itself, one urgent and one a warning |
| `--read-only <battery>` | The settings in that battery itself cannot be changed. The options of the service on the same screen still can, except `charging` |

## Not tested yet

The page has been tried against made-up devices on a PC and, read only, on a Raspberry Pi 2 with a real battery and charger, opened from a PC. With 5 days of readings the Pi answered in 0.07 s for the page, 0.27 s for the status and 0.43 s for a chart of 24 hours. Still to be checked:

- a change to a setting of a real device
- the Pi after months of readings: how long an "All" chart takes (`scripts/time_history.py`; on a PC a year of one value of one battery takes about 10 ms)
- a real phone, including touch and pinch zoom
- Safari and Firefox
- keyboard and screen reader use
- stopping the service by signal on Linux
- the `not_changed` and `unverified` results on the confirm sheet, and a write that takes tens of seconds

## Wi-Fi

A second service joins saved networks, makes the Pi's own network when none is in range, and adds a Wi-Fi part under Settings: see [wifi.md](wifi.md). Without it, that part only says how to start it.
