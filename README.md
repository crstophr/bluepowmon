# bluepowmon

A small asyncio service for a Raspberry Pi that monitors camper batteries and chargers over Bluetooth LE. It sends alerts when something is wrong or heading that way and, when enabled, keeps a battery at 50-60% charge in storage by switching its Charge MOS. You can read the values and change settings from a [web page](#web-page) on your phone or laptop, and an LLM can do the same through its [MCP server](#control-through-an-llm-mcp). A second service can keep the Pi [reachable over Wi-Fi](#wi-fi).

## Safety

This software switches a battery's charging path on and off. It comes with no warranty; use it at your own risk.

- On its own, the service writes only two commands: Charge MOS on and off, to a battery. It writes nothing to a charger on its own.
- Other battery and charger settings are written only when you ask for it on the [web page](docs/web-ui.md) or a client asks through [MCP](docs/mcp.md). Some of them can cut the battery's output. Factory reset, calibration, passwords and firmware are never written.
- Cold rule: the service never sends "Charge MOS on" while the cell temperature is below the battery's own charge low-temperature trip value (until it has risen to the recover value), or while the temperature is unknown or older than 5 minutes. The age is checked before the Bluetooth connection for the command, which can take up to 45 s, so the command can reach the battery up to 345 s after the reading. It reads that value from the battery at the start, once a day, and again before switching charging on if it is more than an hour old. While it cannot be read, the last known value stays in use, also after a restart, but charging is then switched on only at 10 C or warmer. An alert reports this after 30 minutes. If the battery does answer but with a value that cannot be right, charging is not switched on at all until it reports a plausible one, and not off either, because that could not be undone. That also holds after a restart. An alert says so at once. A cell that was too cold is remembered across restarts too, also while the limits were not known. If the service is cut off, for example by a power cut, less than an hour after such a cell has recovered, or if what was saved about it or about the limits is damaged, charging is not switched on until the cell has been seen at or above the recover value (again). The same holds if nothing is saved about a battery: at its very first start, after its section in the config file got another name, or after a backup from before it was put back. This has been tested with simulated batteries only.
- Writes to devices are off until you set `allow_writes = true` in the config. Until then the service only logs what it would send, and refuses changes to device settings. The switch covers charge control and changes through the web page and MCP.
- If the battery switches charging back on after "Charge MOS off" 3 times in a row, you get the warning `charge_off_reversed`, and the command is sent less and less often: after 10 minutes, then twice as long each time, up to 6 hours. The battery may then charge above the storage band.

## Supported hardware

- WattCycle 12 V LiFePO4 battery with Bluetooth (the battery's BMS speaks the WattCycle BLE protocol).
- Renogy DCC30S DC-DC charger with a BT-2 Bluetooth module.

Each is handled by a driver, named by `driver` in its config section. Other batteries and chargers can be added without touching the rest of the program, in this repository or in a package of your own: see [docs/adding-a-device.md](docs/adding-a-device.md). The service runs any number of batteries and chargers at the same time.

It also needs:

- A Linux board with Bluetooth LE and BlueZ, for example a Raspberry Pi.

## Install

Follow [docs/bench-setup.md](docs/bench-setup.md). The systemd unit is in `deploy/bluepowmon.service`; it expects the install in `/opt/bluepowmon` and the config in `/etc/bluepowmon/config.toml`. The unit of the optional [Wi-Fi service](#wi-fi) is `deploy/bluepowmon-net.service`. In short, and none of it tried on hardware for this version:

1. On a Zero 2 W use 64-bit Raspberry Pi OS Lite: ready-made packages exist for all dependencies.
2. Switch Wi-Fi power saving off (`sudo nmcli connection modify <name> 802-11-wireless.powersave 2`, then reboot), or the page and MCP can be slow to reach or not reachable.
3. Switch the memory controller on, or the unit's memory limit does nothing: [section 2](docs/bench-setup.md#2-operating-system).
4. Install with `uv sync --no-dev --compile-bytecode --python /usr/bin/python3` and then `.venv/bin/python -m compileall -q src`, which makes each start faster ([why](docs/bench-setup.md#3-install-the-software)), write the config and install the unit. For a Renogy BT-2 module set `hold_open = true`: [why](docs/bench-setup.md#5-config).
5. Set up the hardware watchdog and a dead-man ping (`deadman_url`): [section 8](docs/bench-setup.md#8-hardware-watchdog-and-dead-man-ping).
6. Optionally, let the service restart Bluetooth or the Pi when Bluetooth is stuck. `recover` under `[bluetooth]` is on by default and switches the adapter off and on; `recovery_command` and `reboot_command` need the polkit rule `deploy/50-bluepowmon.rules` in `/etc/polkit-1/rules.d/`: [section 9](docs/bench-setup.md#9-bluetooth-that-gets-stuck).

What goes wrong with the service itself, such as a failed backup or a dead-man ping that does not get through, is listed at the top of the page's Overview, and in `get_status` under [`service.faults`](docs/mcp.md#faults-of-the-service).

The database is checked and backed up every week, and `bluepowmon restore` puts a backup back: see [What is recorded](#what-is-recorded). To be ready for a dead card, keep the backups on another disk and a copy of the config elsewhere: [Replace a dead SD card](docs/bench-setup.md#11-replace-a-dead-sd-card).

## Upgrading

1. Stop the service and back up its database, the config and the unit:

   ```
   sudo systemctl stop bluepowmon
   old=/var/lib/bluepowmon.backup-$(date +%Y%m%d-%H%M)
   sudo cp -a /var/lib/bluepowmon "$old"
   sudo cp -a /etc/bluepowmon/config.toml /etc/systemd/system/bluepowmon.service "$old"/
   ls -d /var/lib/bluepowmon.backup*
   ```

   The last line lists all such folders. The one with the present time is that of this upgrade. Older ones are from earlier upgrades and have an older database: do not take one of those by mistake when you go back.

2. Get the new code and its packages. Upgrade to a whole release, not to single commits: the backups need the restore code and the safety file beside the database, and they come together. Use the same `uv sync` options as when you installed it. A 32-bit Pi needs [an extra step](docs/mcp.md#installing-on-a-32-bit-pi) first.

   ```
   cd /opt/bluepowmon
   git pull
   uv sync --no-dev --compile-bytecode --python /usr/bin/python3
   .venv/bin/python -m compileall -q src
   sudo cp deploy/bluepowmon.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```

3. Coming from a version without the web page or MCP? Set a token, or close the port, **before** you start the service: see [Web page](#web-page).
4. Check that the new version accepts your config. Do this before every start after an upgrade or a change of the config, as a config that is refused stops the service for good:

   ```
   sudo -u bluepowmon /opt/bluepowmon/.venv/bin/bluepowmon check --config /etc/bluepowmon/config.toml
   ```

   Some configs that worked before are refused now: see [the list](#configs-that-are-refused-now).

5. Start it and look at the log:

   ```
   sudo systemctl start bluepowmon
   journalctl -u bluepowmon -f
   ```

   The first start converts the old database, which needs at least twice its size free on the disk and can take a while. Do not switch the Pi off meanwhile.

6. If you use the [Wi-Fi service](docs/wifi.md), copy its unit again and restart it. If you had changed `wlan0` in the unit, [change it again](docs/wifi.md#install) before the `daemon-reload`.

   ```
   sudo cp /opt/bluepowmon/deploy/bluepowmon-net.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl restart bluepowmon-net
   ```

Coming from a version without the Wi-Fi service? It stays off until you [install and enable its unit](docs/wifi.md#install); nothing in the config switches it on. The `uv sync` above is needed in any case, because the `bluepowmon` command itself changed.

An install from before these steps were written does not have them yet: see the memory controller and Wi-Fi power saving in [section 2](docs/bench-setup.md#2-operating-system) of the bench setup, and `hold_open` in [section 5](docs/bench-setup.md#5-config).

To go back, stop the service and restore all of it: the old code, then `uv sync` and the line after it again, the database, the old config and the old unit. The old code refuses `[bluetooth]`, `[backup]` and the new keys in `[control]` (`low_cell_v`, `discharge_guard_linger_s`) and stops with exit status 78, so a config with those does not work with it. A version from before the Wi-Fi service also refuses `[wifi]` and has no `net` command: if you go back to one, first stop that service with `sudo systemctl disable --now bluepowmon-net`, and [take its hotspot down](docs/wifi.md#how-it-behaves) if it is up. `<time>` is that of the folder of this upgrade:

```
old=/var/lib/bluepowmon.backup-<time>
sudo mv /var/lib/bluepowmon /var/lib/bluepowmon.new
sudo cp -a "$old" /var/lib/bluepowmon
sudo mv /var/lib/bluepowmon/config.toml /etc/bluepowmon/config.toml
sudo mv /var/lib/bluepowmon/bluepowmon.service /etc/systemd/system/bluepowmon.service
sudo systemctl daemon-reload
sudo systemctl start bluepowmon
```

What was recorded or changed since the upgrade is then only in `/var/lib/bluepowmon.new`. Delete these folders when you no longer need them. None of this has been tried on a Pi yet.

### What is on after an upgrade

These are on without a line in your config:

- `recover = true` under `[bluetooth]`: when no device gives a reading and Bluetooth may be stuck, the service switches the adapter off and on. It also switches on Bluetooth that you turned off by hand. `recover = false` ends both.
- `low_cell_v = 3.10` under `[control]`: if a cell stays below that, a battery in storage mode is charged until it is full, and the option charging returns from "off" to "auto". 0 turns this off, except when the battery itself reports over-discharge protection.
- `discharge_guard_linger_s = 21600`: after a large load, charging can stay allowed for 6 hours, also above the storage band.
- `[backup]`: a copy of the database every 7 days, on the same card, and the last 2 are kept. `every_days = 0` turns it off. If the database file is missing and there are backups, the newest one takes its place, with its mode and options. To start with an empty database, move the backups away as well.
- An alert that is raised for the third time within 6 hours counts as one alert until it has stayed away for 6 hours.
- If the battery switches charging back on after each "off", you get the warning `charge_off_reversed`, and "off" is sent less and less often.
- If the saved mode is damaged or gone, the mode in the config file applies, and that is a fault until you set the mode.

`calibration_days` is 120 by default now, no longer 30. But a config that was copied from the old example file has `calibration_days = 30` in it, and keeps 30 unless you change it.

As before: `keep_days` is 90, the mode is travel, `allow_writes` is false. `recovery_command` and `reboot_command` are empty, so nothing restarts the Bluetooth service or the Pi.

### Alert limits that are ignored now

Alert limits that were changed on the web page or through MCP have [narrower ranges](docs/mcp.md#options) now. A saved one outside its range is ignored after the upgrade: the value in the config file applies, or the default. The only sign is a line `saved option ignored` in the log at the start. Look for it, and set such a limit again. Limits in the config file are not affected.

### Configs that are refused now

- An address that is no Bluetooth address or UUID, also one without separators, such as `AABBCCDDEE01`. That of a device with `enabled = false` is not checked.
- The same device twice, once written with `:` and once with `-`.
- `ntfy_url` or `deadman_url` without `http://` or `https://`, with a space in the host name, or with a port that is no number.
- `deadman_url` with a `#`, or with a `?` while `deadman_fail_suffix` is not empty. It is `/fail` if the config does not set it.
- `db_path` that is not a full path, for example one that starts with `~`, or that is a directory.
- Times of alerts below 0.

What is in `[wifi]` is not checked by this service or by `check`: a wrong key or value there never stops the monitoring. The Wi-Fi service then runs on its defaults, with changes from the page off, and says why in its log and on the page.

## Configuration

Copy [config.example.toml](config.example.toml) to `config.toml` and edit it. Every key is shown with its default. The keys in `[battery]` and `[charger]` depend on the driver chosen there.

More devices go in sections with names of their own, `[batteries.<name>]` and `[chargers.<name>]`. Each battery can have its own `control` settings, and each device its own `alerts` thresholds; what is not set there comes from `[control]` and `[alerts]`. The end of the example file shows how.

If you give a battery's section another name, the mode and the other options set on the web page or through MCP do not move with it: those of the config file apply, and only the log says so. Check the mode after the restart.

- Every device is polled on its own, so one that is away or hangs does not hold up the others, unless as many as `poll.max_parallel` do. They share the Bluetooth adapter: at most `poll.max_parallel` devices (4) are talked to at a time. With `max_parallel = 1` each one that is away or hangs makes the others wait, for up to 45 s or longer each time it is asked. If your adapter handles fewer connections, lower it; with many devices on an adapter that handles more, raise it. More than two connections at once have not been tried on real hardware yet.
- A device that does not answer is asked less often. After 5 polls in a row without a reading the time between polls doubles with each further failure, up to 15 minutes. The first answer ends that, and "Read now" on the page asks at once. A device that was out of range is also asked again as soon as it is heard while the service looks for another one; otherwise it can take up to 15 minutes until its return is noticed. The silence alerts still come on time, also if the service restarts meanwhile: it saves since when a device is silent, once this has lasted for 3 minutes. That does not count across a restart of the Pi. A battery is asked as often as ever while its charging is off or a command is not confirmed yet, and until its first reading after a start, but for no longer than 6 hours: then one that has never been read is asked less often too. As soon as it is found it is read and controlled in the same poll.
- The BT-2 module of a Renogy charger sometimes hangs: it can be connected to, but does not answer. Only switching its power off and on helps, not the service. A phone app that is still connected to a device keeps the service out too; close it.
- If the service was killed, Bluetooth can still be connected to a device, which then cannot be found. The service ends such connections when it starts and when a device is not found. It cannot tell whose they are: a connection that another program on the same Pi holds to a device in your config is ended too. This has been tested with a simulated adapter only, not on a Pi.
- When no device has given a reading for 15 minutes and Bluetooth on the Pi may be stuck, the service switches it off and on, and on request also runs a command to restart the Bluetooth service, then one to restart the Pi. If that does not help it is repeated less and less often, in the end every 6 hours. These pauses go on when the service is restarted, and end with a restart of the Pi or when readings have lasted for 6 hours. If Bluetooth sticks again before that, it is the same problem: the next step follows, but after a whole round no sooner than an hour after its last step. One device that reads is enough for nothing to be done. The signs that Bluetooth is stuck must last: one failed connection is not enough. If other Bluetooth devices are heard and only yours are missing, they are out of range or off, and nothing is done either. What was heard counts for 5 minutes: with many devices, where the only other Bluetooth device nearby is heard every 20 minutes or less often, Bluetooth can be switched off and on, and `recovery_command` run, although nothing is wrong with it; the Pi is not restarted then. The Pi is not restarted if any Bluetooth device, yours or not, was heard in the last 2 hours; a reading counts too. It is restarted only when it has been up for 6 hours; 12, then 24 hours after restarts that did not help. So a Pi that hears devices but cannot connect to one is not restarted by itself; the alert still tells you. Where no Bluetooth device at all is heard, the service cannot tell the two apart, so it also happens when the devices are far away. You get the alert `bluetooth_recovery` at the first step, as urgent at the second, and then once a day at most, whatever `urgent_repeat_s` says. When the service has restarted the Pi and that did not help, it is sent once more, as urgent at once. If only the service is restarted while this goes on, the alert is shown again after a few polls, as urgent as it was, and no further message is sent before the day has passed. If you restart the Pi, it begins anew with the warning. When readings are back, the alert stays, as a warning that says so, and ends when they have lasted for 6 hours. Only after that is the next time that Bluetooth gets stuck told as a new problem, without waiting for the day to pass. If the devices turn out to be away it is lowered to a warning that says so, and one failed connection does not raise it again. Every step is in the events. Bluetooth that is off is switched on when the service starts, and if that fails it is tried again every minute. This acts on the Pi only, never on a device, so it does not depend on `allow_writes`; turn it off with `recover = false` under `[bluetooth]`. See [Bluetooth that gets stuck](docs/bench-setup.md#9-bluetooth-that-gets-stuck). Not tried on a Pi yet.
- Each battery is controlled by itself. Do not enable `allow_writes` for batteries wired in series: one of them switching charging off stops the whole string, and the service does not coordinate them.
- `hold_open` keeps a charger's connection open all the time, and those connections come on top of `max_parallel`. It is refused for chargers that share one Bluetooth module.
- With several devices of a kind, the messages that are sent start with the device's name.
- An alert that keeps coming back does not fill your phone. When the same alert is raised for the third time within 6 hours, that message says so, and it is the last one: the alert then counts as one that is still active, on the page and in MCP too, until its cause has stayed away for 6 hours, or there has been no data to judge it by for a day after it went away. Then you get one message that it cleared, or that it ended without data. In between, an urgent alert is still sent when it comes back, at most once per `urgent_repeat_s`, and repeats while its cause is present. If its cause is there at the first reading after a restart, it is sent at once, unless it is known to have been sent within the last hour. So a cause that stays present is sent at most once an hour while the service restarts over and over, besides the usual repeats within a run. An alert that clears and comes back after a restart is sent each time. After a reboot of the Pi it is always sent again, so a Pi that keeps rebooting sends one message per reboot. A new protection or warning flag, or a rise to a higher level, is still sent. This has been tested with simulated batteries only.

The ntfy topic name is effectively a password: anyone who knows it can read your alerts. Keep it and the server token in the config file only, and make that file readable only by root and the service user. Give `ntfy_url` and `deadman_url` as `https://` addresses: the service warns when one is not. It does not write them to its log. A bad config stops the service with exit status 78 and the unit does not restart it.

## Web page

The service serves a page at `http://<pi>:8765/` with the latest values and alerts, history charts, and the settings, for a phone or a laptop. A change is shown first and applied when you confirm it. Devices and `allow_writes` are set in the config file only. See [docs/web-ui.md](docs/web-ui.md); `uv run bluepowmon demo` shows the page with made-up devices, without any hardware.

**After an upgrade the page is served on the port that is already there, unless the config has `[web] enabled = false`. `[mcp] enabled = false` alone no longer closes the port.**

The page and MCP are on by default, **on port 8765 without a password**, also if your config file does not mention them. Anyone who can reach that port, including any device on the same Wi-Fi, can then read your data and change options. If your config has `allow_writes = true`, they can also change battery and charger settings and cut the battery's output. The confirmation on the page or in chat does not stop them.

So do one of these when you [upgrade](#upgrading), before you start the new version:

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

The page has been tried with made-up devices on a PC, not yet with real devices, on the Pi or on a phone.

## Wi-Fi

A second service, enabled separately, joins saved networks, makes the Pi's own network (a hotspot) when none is in range, and returns by itself. Networks and the hotspot are set up on the web page. **The hotspot is open until you set a password: anyone within Wi-Fi range can then join it and, without a token, do everything the page does. A token does not replace the password, because it can be read on an open network.** Not yet tried on the Pi. See [docs/wifi.md](docs/wifi.md).

## Control through an LLM (MCP)

The service contains an MCP server, so that an LLM program such as Claude Code can read values and history, explain alerts and, after your yes, change settings.

It is on by default, on the same port as the web page. Set a token or close the port as described under [Web page](#web-page).

It has been tested with simulated devices and recorded messages, not yet with real devices or on the Pi. How to connect, what can be changed and what to watch out for: [docs/mcp.md](docs/mcp.md).

## Running

```
bluepowmon check --config /etc/bluepowmon/config.toml
bluepowmon snapshot --config /etc/bluepowmon/config.toml
bluepowmon run --config /etc/bluepowmon/config.toml
```

`check` only says whether `run` would accept the config: exit status 0 if so, otherwise 78 with the same message as `run`. It does not use Bluetooth, the database, its lock or the network, so it can be used while the service is running.

`snapshot` reads every device once and prints the readings. It writes nothing to the devices or the database. A battery accepts only one Bluetooth connection at a time, so only one `snapshot` or `run` can use a database at a time: while the service is running, `snapshot` says so and ends with exit status 75, and so does `run` during a `snapshot`. Stop the service first (`sudo systemctl stop bluepowmon`) and start it again afterwards. If the service is started during a `snapshot`, systemd tries again every 10 s until the `snapshot` has ended.

The lock is on the file `bluepowmon.db.lock` beside the database. The file stays there and does no harm: the lock itself ends with the process, also after a crash. This has not been tried on the Pi yet.

`snapshot --full` also prints every value and setting of each device, decoded where the meaning is known and as raw values otherwise: the battery's data points 1, 30, 50, 70 and 146 and the charger's settings blocks and live registers. It reads only; it writes nothing.

`run` is the service. Under systemd it is started by the unit above.

## What is recorded

Every poll, into the SQLite database, with the name of the device: every battery value and status bit, and all raw live registers of the charger. Once a day each device's settings are snapshotted into the `device_settings` table (battery data points 1, 30, 50, 70 and 146; the charger's setting blocks; the live data points 140 and 141 are kept raw with every poll instead). When a watched setting differs from the previous snapshot the service raises an INFO `settings_changed` note. Battery DP 50 (live values) and the charger's clock are stored but not compared. A failed settings read never blocks control or alerts. Serial numbers stay in the local database. Alerts and notes are recorded too, and every change made through the web page or MCP.

Besides the readings the database keeps an hourly summary of every value (average, lowest, highest), whatever `keep_days` says. Charts and `get_history` are made from them where a point covers an hour or more, so a chart of a year does not read every reading; the newest hours always come from the readings. An hour is summarised a few minutes after it has ended, once the clock of the Pi can be trusted. After an update from a version without them, or when a driver declares other values, the summaries of all stored readings are made in the background, with pauses so that they take at most a fifth of one processor core. For a year of readings that takes some hours (not measured on a Pi); it goes on after a restart, and old readings are not removed before they are summarised. Until then a long chart shows what is summarised and the readings of its last 31 days, and says which time is left out. If the summaries of a device cannot be made, its readings are therefore kept without limit; the log says so when it begins, and the status under `summaries_failing`.

Readings older than `keep_days` are removed a day at a time, with 5 minutes between two days, so that a large removal does not hold up the control of charging. If you lower `keep_days` after a year from 0 to 90, that takes about a day; it goes on after a restart. Nothing is removed until the clock can be trusted, that is for the first 5 minutes after a start or a jump of the clock. A clock that is wrong but steady cannot be told: while it is far ahead, up to a day of readings of each device goes every 5 minutes, and only their hourly summaries stay. But each device always keeps the last `keep_days` days that have readings, so one that has not been read for a long time keeps its old ones. If the clock jumps ahead by more than a day while the service runs, you get the warning `clock_jumped`, for a day: check then whether the time is right. It is normal on a Pi without a clock module that was off for more than a day and gets the time from the network only more than 5 minutes after the start; the new time is then the right one. If it was wrong and has been set right, nothing more is removed until the readings are `keep_days` old by the right time. The database file does not get smaller, but the space is used again, and the backups are compact. This has not been tried on a Pi.

The Pi has no clock of its own, so readings can be stored with a wrong time after a start. If a reading with an earlier time arrives for an hour that is summarised already, that hour is summarised again, with two exceptions. A reading taken before the clock can be trusted (for the first 5 minutes after a start or a jump of the clock) does not change the summary of such an hour. And the summary of an hour of which readings have been removed (`keep_days`) stays as it is, so a reading that is dated in such an hour is not in it. Both are stored as usual.

See [docs/protocols.md](docs/protocols.md).

A database from before devices had names is converted when the service first opens it. Its readings then belong to the devices `battery` and `charger`. Back it up first, and have at least twice its size free on the disk: without that the conversion fails. A database of a year took about 20 s to convert on a PC, and takes longer on a Pi (not measured). The devices are not read meanwhile. The service asks systemd for more time, for up to an hour. Nothing is lost if the conversion fails, and the service runs without the database, as follows. It tries the conversion again only after a restart. If the disk fails during it, there are 3 tries before that.

If the database cannot be opened, for example because the card is read-only or full, the service still runs: it reads the devices, controls charging and sends alerts. You get the urgent alert `database_unavailable`. Readings are then only in memory, those of the last 24 hours, and `get_history` and the charts are not available. This is about a database that cannot be opened. If the disk fills up while it is open, new readings are not kept in memory: they are lost until there is space again, and `get_status` shows the fault `internal_error` with "database or disk is full". The saved mode and options cannot be read, so those of the config file apply. You can still change options. Because a saved cold state cannot be read either, charging is not switched on until the battery has been seen at or above its recover temperature.

Every 10 minutes the service tries the database again. When it opens, the readings, alerts and changes kept in memory are added to it, the saved mode and options apply again except those you changed meanwhile, and the alert ends. When the service is stopped, it tries once more; if that does not work, the readings since then are lost, as they are in a power cut.

As long as the database cannot be written, the service keeps a small file beside it, `bluepowmon.db.safety`. It holds the mode and the other options, and it is written to the disk when this begins and when an option changes, not with every poll. Every 10 minutes the service looks whether the database has everything and takes a write; then it removes the file. If the service or the Pi ends before that, the next start finds the file, and then:

- Charging is not switched on until each battery has been seen at or above its recover temperature, whatever the database or the file says: a cell may have been cold meanwhile. That includes a battery that is not in the config file at that start and comes back later. The cold limits must also be read from the battery again first. This holds as well if the file cannot be read.
- The mode and the options in the file win over those in the database, which are older. If the file cannot be read, those in the database apply, and you get the warning `kept_options_unread`: check the options, and set the mode of each battery, also if it is right already. That ends the warning, or a restart does. Changing another option does not end it. Without a battery whose charging can be controlled, only a restart ends it. It is also in the log and in `get_status`.

If the file is not needed any more but cannot be removed, you get the warning `kept_file_not_removed`, and it is tried again every 10 minutes. Each start is then careful as above, but the options in the file are not used again: the database knows that it has them, and the service empties the file if it can write it. One case is left: if the file can be neither removed nor emptied, and a later start cannot open the database, that start uses the old mode and options from the file until the database opens. Then those in the database apply again, except what you changed meanwhile. If that changes the mode of a battery, you get the warning `mode_changed_back`, until you set its mode, also to the one in force, or until the service restarts; no message says that a restart has ended it. In two cases the old ones can stay and be saved: if the database is found damaged at that moment and is replaced, and if a start without the database followed by one with it happens twice while the file is still there. So delete the file yourself when you get this warning, and check the mode after such a start.

If the file cannot be written either, you get the warning `state_not_kept`. It ends when the file can be written, or as soon as the database has everything. An older file still makes the next start careful, but a mode or option changed since then may be lost. The one bad case is when there is no file at all: the database cannot be written, the file cannot be created, and then the service or the Pi ends. What this run knew about a cold cell is then lost, and also that the battery's cold limits were refused because they made no sense. If the next start can open the database, it goes by the last state saved there. If that is from before the cold cell, and says that no cell was cold, it can switch charging on between the trip and the recover temperature; below the trip temperature it still does not. If it cannot open the database, or finds it damaged or missing, it waits for the recover temperature as always. None of this has been tried on a Pi yet.

Every 7 days the service makes a backup: a copy of the whole database, named `bluepowmon-YYYYMMDD-HHMMSS.db` (UTC), in the directory `backups` beside it. The first one is made an hour after the start. The database is checked before, and the copy after it has been written to the disk; only a copy that passes gets its name, and only then are older ones removed, so that 2 are left. By default the copies are on the same SD card. That helps against a damaged file, not against a dead card: a USB stick or another disk is better. The directory, the days and the number of copies are in `[backup]` in the config file, where you also find what a directory outside `/var/lib/bluepowmon` needs. A database removes only backups on its own list: those that it made, and the one that it was restored from. Any others in the directory, such as those from before a new, empty database was made, or from before a restore, do not count towards the 2 and stay until you delete them yourself; `bluepowmon restore` lists all that are there.

If a backup fails, for example because there is not enough space, you get the warning `backup_failed`, and it is tried again after a day, also if the service restarts meanwhile. While that goes on, the warning is sent at most once a day. A backup during which the service or the Pi ended, for example because the power gave way, counts as failed too. If the database itself fails the check, no backup is made of it, the earlier ones stay, and the service replaces it, as follows. While the clock is not to be trusted, or the database cannot be opened, no backup is made. `get_status` shows the last good backup and the last failure under `backup`. How long a backup takes on a Pi, and whether it slows the service down, has not been tried yet.

If the database is damaged, the service goes on in memory, as above, and looks at the file a second time, from the card and more thoroughly. An error in reading the card is not damage: then the file stays. If it is damaged, a backup that passes its check takes its place, while polling and control go on: the newest one on the database's own list (see above). If that list cannot be read, or none of those is good, it is the newest of all, but not one that has had less than a tenth of the readings of another good one: that is probably of a new, empty database that was made after the real one was lost. The message says when a newer one was left out. Backups that are newer than the one used are not on the list of the database afterwards, so they stay until you delete them. Without a good backup a new, empty database does. You get one urgent message, `database_repaired`. It says which backup was used, how many days of readings are missing, and where the damaged file is: beside the database, as `bluepowmon.db.corrupt-<time>`. What to know about it:

- The check is about the structure of the file. A restored backup is sound in structure; that does not prove that every value in it is right.
- The readings between the backup and the damage are missing. Those taken during the repair are added. The mode, the other options, the list of changes and alerts not sent yet are kept as far as they can be read. If the service had to start with a damaged database and cannot read the options, those of the config file apply at first, then those of the newest good backup, also if the readings come from an older one. The message and the log then say which mode that is, and `get_status` (`backup.restored`) says that the options come from a backup.
- What the running service knows about a cold cell wins over the backup. If it had to start with a damaged database, or with none, charging is not switched on until the battery has been seen at or above its recover temperature. This is written into the new database before that takes its place, so it also holds after a power cut in between. It includes the first start with a new database.
- The new file is made completely, as `bluepowmon.db.partial`, before the damaged one is touched. That needs 1.2 times the size of the backup and another 200 MB. Without the space, or if anything else fails, the service stays in memory with the alert `database_unavailable` and tries again. You get that alert too if a repair takes more than an hour. If the Pi ended during a repair, it waits an hour after the start before it tries again.
- After 3 repairs within 24 hours it stays in memory with that alert until a day has passed: the card is probably failing.
- An empty file, or one without the tables of this program, counts as damaged. So does a file that is missing while there is any backup in the directory: it was lost, and the newest good backup takes its place, with its mode and options. The message then says that the file was missing. Only without a file and without any backup does the service make a new, empty database and say nothing: that is a first start.
- If the directory for the backups was only away, for example a stick that was not plugged in, a missing file looks like a first start: the mode is then that of the config file. Put a backup back with the command below. If the directory is there but cannot be read, no new database is made and you get the alert `database_unavailable`.
- Damaged files are only deleted when less than 500 MB are free, or less than the next backup or repair needs: the oldest first, only as many as that takes, and never the newest. If deleting them would not make enough space, they all stay.
- If the database is missing and there is a `.corrupt-` or `.before-restore-` file, the service takes that for a repair that was cut off, and restores a backup. To begin with an empty database, stop the service and move the database, those files, `bluepowmon.db.safety` and the backups away.

To put a backup in place yourself:

```bash
sudo systemctl stop bluepowmon
sudo /opt/bluepowmon/.venv/bin/bluepowmon restore --config /etc/bluepowmon/config.toml
sudo systemctl start bluepowmon
```

This takes the newest good backup, but one with less than a tenth of the readings of another good one only if there is no better one. It does not go by the list of the present database. It says which it took and why, lists the others with the number of their readings, and tells the mode and the options that the backup brings back, and the mode of any newer backup that it left out; `--from FILE` takes another one. The files that were there are kept as `bluepowmon.db.before-restore-<time>`; the service never deletes these. The mode and the options are then those of the backup, which can be old: check the mode after the start. And `bluepowmon.db.safety` is removed. The command ends with 0 when it is done, 1 if there is no good backup or it failed, and 75 while the service is running. None of this has been tried on a Pi yet.

The unit's time limits do not depend on the number of devices: while starting and stopping, the service asks systemd for more time as long as it is making progress.

## Recommended extras

A battery-backed clock module such as a DS3231. A Pi has no clock of its own, so after a power cut with no network the timestamps are wrong until the time is set again.

Home Assistant, a mode switch and status panel are planned but not part of this release.

## Development

```
uv sync
uv run pytest
```

Tests use fake drivers and never touch Bluetooth or the network.

## Licence

MIT. See [LICENSE](LICENSE).
