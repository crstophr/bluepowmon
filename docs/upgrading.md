# Upgrading

How to move an installed bluepowmon to a newer version, what changes with it, and how to go back.

1. Stop the service and back up its database, the config and the unit:

   ```
   sudo systemctl stop bluepowmon
   old=/var/lib/bluepowmon.backup-$(date +%Y%m%d-%H%M)
   sudo cp -a /var/lib/bluepowmon "$old"
   sudo cp -a /etc/bluepowmon/config.toml /etc/systemd/system/bluepowmon.service "$old"/
   ls -d /var/lib/bluepowmon.backup*
   ```

   The last line lists all such folders. The one with the present time is that of this upgrade. Older ones are from earlier upgrades and have an older database: do not take one of those by mistake when you go back.

2. Get the new code and its packages. Upgrade to a whole release, not to single commits: the backups need the restore code and the safety file beside the database, and they come together. Use the same `uv sync` options as when you installed it. A 32-bit Pi needs [an extra step](mcp.md#installing-on-a-32-bit-pi) first.

   ```
   cd /opt/bluepowmon
   git pull
   uv sync --no-dev --compile-bytecode --python /usr/bin/python3
   .venv/bin/python -m compileall -q src
   sudo cp deploy/bluepowmon.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```

3. Coming from a version without the web page or MCP? Set a token, or close the port, **before** you start the service: see [Web page](#the-web-page-and-mcp-after-an-upgrade).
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

6. If you use the [Wi-Fi service](wifi.md), copy its unit again and restart it. If you had changed `wlan0` in the unit, [change it again](wifi.md#install) before the `daemon-reload`.

   ```
   sudo cp /opt/bluepowmon/deploy/bluepowmon-net.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl restart bluepowmon-net
   ```

Coming from a version without the Wi-Fi service? It stays off until you [install and enable its unit](wifi.md#install); nothing in the config switches it on. The `uv sync` above is needed in any case, because the `bluepowmon` command itself changed.

An install from before these steps were written does not have them yet: see the memory controller and Wi-Fi power saving in [section 2](bench-setup.md#2-operating-system) of the bench setup, and `hold_open` in [section 5](bench-setup.md#5-config).

To go back, stop the service and restore all of it: the old code, then `uv sync` and the line after it again, the database, the old config and the old unit. The old code refuses `[bluetooth]`, `[backup]` and the new keys in `[control]` (`low_cell_v`, `discharge_guard_linger_s`) and stops with exit status 78, so a config with those does not work with it. A version from before the Wi-Fi service also refuses `[wifi]` and has no `net` command: if you go back to one, first stop that service with `sudo systemctl disable --now bluepowmon-net`, and [take its hotspot down](wifi.md#how-it-behaves) if it is up. `<time>` is that of the folder of this upgrade:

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

## The web page and MCP after an upgrade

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

## What is on after an upgrade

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

## Alert limits that are ignored now

Alert limits that were changed on the web page or through MCP have [narrower ranges](mcp.md#options) now. A saved one outside its range is ignored after the upgrade: the value in the config file applies, or the default. The only sign is a line `saved option ignored` in the log at the start. Look for it, and set such a limit again. Limits in the config file are not affected.

## Configs that are refused now

- An address that is no Bluetooth address or UUID, also one without separators, such as `AABBCCDDEE01`. That of a device with `enabled = false` is not checked.
- The same device twice, once written with `:` and once with `-`.
- `ntfy_url` or `deadman_url` without `http://` or `https://`, with a space in the host name, or with a port that is no number.
- `deadman_url` with a `#`, or with a `?` while `deadman_fail_suffix` is not empty. It is `/fail` if the config does not set it.
- `db_path` that is not a full path, for example one that starts with `~`, or that is a directory.
- Times of alerts below 0.

What is in `[wifi]` is not checked by this service or by `check`: a wrong key or value there never stops the monitoring. The Wi-Fi service then runs on its defaults, with changes from the page off, and says why in its log and on the page.
