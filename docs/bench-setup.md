# Bench setup

How to put bluepowmon on a Raspberry Pi for the first bench run. The bench run is the acceptance test described in section 12 of the design spec (`docs/superpowers/specs/2026-12-20-bluepowmon-design.md`). The commands assume a Debian-based Raspberry Pi OS and a user with `sudo`. A Raspberry Pi 2 was set up this way with an earlier version; not every step has been tried again on hardware for this version of the software.

Keep `allow_writes = false` in the config for the first runs. With it false the service logs what it would send and writes nothing to any device.

## In short

In short, and none of it tried on hardware for this version:

1. On a Zero 2 W use 64-bit Raspberry Pi OS Lite: ready-made packages exist for all dependencies.
2. Switch Wi-Fi power saving off (`sudo nmcli connection modify <name> 802-11-wireless.powersave 2`, then reboot), or the page and MCP can be slow to reach or not reachable.
3. Switch the memory controller on, or the unit's memory limit does nothing: [section 2](#2-operating-system).
4. Install with `uv sync --no-dev --compile-bytecode --python /usr/bin/python3` and then `.venv/bin/python -m compileall -q src`, which makes each start faster ([why](#3-install-the-software)), write the config and install the unit. For a Renogy BT-2 module set `hold_open = true`: [why](#5-config).
5. Set up the hardware watchdog and a dead-man ping (`deadman_url`): [section 8](#8-hardware-watchdog-and-dead-man-ping).
6. Optionally, let the service restart Bluetooth or the Pi when Bluetooth is stuck. `recover` under `[bluetooth]` is on by default and switches the adapter off and on; `recovery_command` and `reboot_command` need the polkit rule `deploy/50-bluepowmon.rules` in `/etc/polkit-1/rules.d/`: [section 9](#9-bluetooth-that-gets-stuck).

What goes wrong with the service itself, such as a failed backup or a dead-man ping that does not get through, is listed at the top of the page's Overview, and in `get_status` under [`service.faults`](mcp.md#faults-of-the-service).

The database is checked and backed up every week, and `bluepowmon restore` puts a backup back: see [What is recorded](database.md). To be ready for a dead card, keep the backups on another disk and a copy of the config elsewhere: [Replace a dead SD card](#11-replace-a-dead-sd-card).

## 1. Hardware

- A Raspberry Pi. A Pi 2 has no Bluetooth, so fit a USB Bluetooth LE adapter that BlueZ supports (Bluetooth 4.0 or later). A Pi with on-board Bluetooth LE does not need one.
- Ethernet or Wi-Fi, so you can reach the Pi over SSH.
- Place the Pi within Bluetooth range of the battery and of the charger's BT-2 module.
- Close the phone apps for both devices before testing. The battery accepts one connection at a time and stops advertising while an app is connected.

## 2. Operating system

1. Flash Raspberry Pi OS Lite with Raspberry Pi Imager: the 64-bit image on boards that support it, such as the Zero 2 W (ready-made packages exist for all dependencies), the 32-bit image on a Pi 2.
2. In the Imager's settings, set a hostname, create a user, add your SSH public key (or set a password), and enable SSH. Configure Wi-Fi there if the Pi uses it.
3. Boot, connect over SSH, then update:

```
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git bluez
```

4. Check that BlueZ sees the adapter and is running:

```
systemctl status bluetooth
bluetoothctl list
```

5. If the Pi uses Wi-Fi, switch Wi-Fi power saving off. With it on, the web page and MCP can be slow to reach, or not reachable. `nmcli connection show` lists the connection names. It applies from the next time the connection comes up, so reboot.

```
sudo nmcli connection modify <name> 802-11-wireless.powersave 2
sudo reboot
```

6. Switch the memory controller on. The unit limits the service to 250 MB (`MemoryMax`) and keeps its memory out of swap (`MemorySwapMax=0`; `MemoryMax` alone does not count swap, which Raspberry Pi OS has on by default), so that a leak ends and restarts the service at the limit instead of freezing the Pi or wearing the card. The Raspberry Pi kernel starts with the memory controller off, and then systemd ignores both without a word. The same goes for the 100 MB of the [Wi-Fi service](wifi.md). Look first:

```
cat /sys/fs/cgroup/cgroup.controllers
```

If `memory` is not listed, add `cgroup_enable=memory` at the end of the one line in `/boot/firmware/cmdline.txt` (`/boot/cmdline.txt` on older releases). The file must stay a single line. Reboot and look again. Neither limit has been tried on a Pi with this service.

## 3. Install the software

Install `uv` (see https://docs.astral.sh/uv/ for the current method), then clone and sync:

```
sudo mkdir -p /opt/bluepowmon
sudo chown "$USER" /opt/bluepowmon
git clone https://github.com/crstophr/bluepowmon /opt/bluepowmon
cd /opt/bluepowmon
uv sync --no-dev --compile-bytecode --python /usr/bin/python3
.venv/bin/python -m compileall -q src
```

`--compile-bytecode` compiles the installed packages now. bluepowmon's own files, which stay in `/opt/bluepowmon/src`, are not covered by it; the last line compiles them. The service user cannot write to `/opt`, so what is not compiled here is compiled again at every start. Run both lines after every update of the code, as the user who owns `/opt/bluepowmon` (without `sudo`, or the next update of these files can fail). The service user must be able to read all of `/opt/bluepowmon`, or the service cannot start. With the usual umask, 022, everyone can. If yours is stricter, run `umask 022` before the commands above, or `chmod -R go+rX /opt/bluepowmon` after them. Not tried on the Pi yet.

The unit runs `/opt/bluepowmon/.venv/bin/bluepowmon`, so the install must be in `/opt/bluepowmon` with the virtual environment inside it, and the interpreter the virtual environment points at must be readable by the `bluepowmon` user and not under `/home` (the unit sets `ProtectHome=yes`). The system Python (`/usr/bin/python3`) meets both; the project needs 3.11 or later, so check `python3 --version` first. If the system Python is older, install one under `/opt/bluepowmon` instead of the default location in your home directory, and sync against it:

```
cd /opt/bluepowmon
export UV_PYTHON_INSTALL_DIR=/opt/bluepowmon/python
uv python install 3.11
uv sync --no-dev --compile-bytecode --python 3.11
.venv/bin/python -m compileall -q src
```

`--no-dev` leaves out the test and lint tools. On a 32-bit Pi 2 install `cffi` first, as described in [mcp.md](mcp.md#installing-on-a-32-bit-pi). If another dependency does not have a wheel for the platform, note it under Results.

## 4. Service user

```
sudo useradd --system --home-dir /var/lib/bluepowmon --shell /usr/sbin/nologin bluepowmon
sudo usermod -aG bluetooth bluepowmon
```

The unit also sets `SupplementaryGroups=bluetooth`, which gives the service access to BlueZ over D-Bus. The user needs read access to `/opt/bluepowmon`; the clone above is readable by everyone by default. The service stores its database in `/var/lib/bluepowmon`, which systemd creates (`StateDirectory=bluepowmon`).

## 5. Config

```
sudo mkdir -p /etc/bluepowmon
sudo cp /opt/bluepowmon/config.example.toml /etc/bluepowmon/config.toml
sudo chown root:bluepowmon /etc/bluepowmon/config.toml
sudo chmod 640 /etc/bluepowmon/config.toml
sudo nano /etc/bluepowmon/config.toml
```

Set the battery and charger addresses. The file may hold the ntfy topic and the access tokens, so it must be readable only by root and the service user (mode 640 as above). Leave `allow_writes = false`. Find the addresses with `bluetoothctl scan on` while the phone apps are closed.

The service opens port 8765 for MCP and the web page, without a password by default. Set `token` under `[server]` now, or `enabled = false` under both `[mcp]` and `[web]`. The example file explains both, and [mcp.md](mcp.md) has the details.

For a Renogy BT-2 module, `hold_open = true` under `[charger]` (or the charger's own section) is recommended. With the default, `false`, which makes a new connection for each poll, the module can hang after some hours. It then still advertises and accepts a connection but answers nothing. Restarting Bluetooth or the Pi does not help; only cutting the module's power does (unplug it and plug it in again). On one held connection it has run for more than a day without this. While the connection is held the phone app cannot connect: stop the service first. It is refused for chargers that share one module.

A config error stops the service with exit status 78, and the unit does not restart it. Read the journal for the reason. After every change of the config, check it before you restart the service; this changes nothing and can be done while the service runs:

```
sudo -u bluepowmon /opt/bluepowmon/.venv/bin/bluepowmon check --config /etc/bluepowmon/config.toml
```

## 6. First check, service stopped

Before enabling the unit, read both devices once from the command line. Run it as the service user so that it has the same permissions as the unit:

```
sudo -u bluepowmon /opt/bluepowmon/.venv/bin/bluepowmon snapshot --config /etc/bluepowmon/config.toml
```

`snapshot` reads the battery and the charger once, prints the readings and writes nothing. Compare them with the two phone apps: state of charge, voltage, temperatures, and the charger's battery voltage should match within rounding. If the service is running it stops with `error: bluepowmon is already running with this database` and exit status 75, because the battery takes one connection at a time. Stop the service first: `sudo systemctl stop bluepowmon`. Before the unit has run for the first time, `/var/lib/bluepowmon` does not exist and a warning says that it goes on without a lock; that is harmless here.

## 7. Install the unit

```
sudo cp /opt/bluepowmon/deploy/bluepowmon.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bluepowmon
journalctl -u bluepowmon -f
```

The unit is `Type=notify` with a watchdog (`WatchdogSec=510`). The service reports ready once every device has been polled, and pings the watchdog every 30 s while polling works. A device that does not answer, and so is asked less often, does not stop the pings. `TimeoutStartSec=390` and `TimeoutStopSec=600` limit starting and stopping; the service asks for more time while it is making progress. The timings are checked in `tests/test_deploy.py`.

## 8. Hardware watchdog and dead-man ping

Both are part of the installation.

1. So that the Pi reboots if the whole system hangs, edit `/etc/systemd/system.conf`, set

   ```
   RuntimeWatchdogSec=30
   ```

   and reboot (or run `sudo systemctl daemon-reexec`). Confirm with `systemctl show -p RuntimeWatchdogUSec`. The Pi's watchdog hardware is built in and needs no extra package.

2. So that you hear of it when the Pi or the service is gone, make a check with a dead-man service (one that alerts you when pings stop) and set its ping URL in the config:

   ```toml
   [notify]
   deadman_url = "<ping URL>"
   ```

   Restart the service. It pings every `deadman_interval_s` (300 s) while every device is being polled, so set the check's period and grace time to suit that. When an alert cannot be delivered for `deadman_fail_after_s`, the ping goes to the URL with `deadman_fail_suffix` (`/fail`) added. `get_status` shows under `service.dead_man` whether pings get through, and after some intervals without one the page shows a fault.

## 9. Bluetooth that gets stuck

Not tried on hardware yet: everything in this section has been tested with a simulated adapter and simulated commands only.

When no device has given a reading for 15 minutes, and Bluetooth may be to blame, the service switches Bluetooth off and on. This needs no setup. The two further steps are off until you set them in the config:

```toml
[bluetooth]
recovery_command = ["systemctl", "restart", "bluetooth"]
reboot_command = ["systemctl", "reboot"]
```

The first runs 30 minutes after the last reading. The second has its turn after 45, but is left out if any Bluetooth device was heard in the last 2 hours, and a reading counts too. So after a last reading the Pi is restarted in the second round, about 2 hours and 15 minutes later, at the earliest. After 45 minutes it can only be restarted if nothing has been heard since the service started. If nothing helps, it all starts again after 1, 2 and 4 hours, then every 6 hours. The service saves where it is in this, so restarting it does not bring the next step forward; a restart of the Pi begins anew, and so do readings that have lasted for 6 hours. If Bluetooth sticks again before that, the next step follows after 15 minutes without a reading: if switching off and on helped for a while only, the next is `recovery_command`. After the last step of a round the pause is then an hour, not more each time. As a reading counts as heard, `reboot_command` stays left out as long as the other steps bring readings back at least every 2 hours. After a restart of the service the Pi is restarted 45 minutes later at the earliest. A command may take 60 s. `recover = false` turns all of it off.

The signs that Bluetooth is to blame must last: 3 polls of a device in a row, and over 15 minutes if the device was just missing before while others were heard. When the devices turn out to be out of range, the round ends, and the next one keeps the pause above.

The alert `bluetooth_recovery` is sent at the first step, as urgent at the second, and then once a day at most, whatever `urgent_repeat_s` says. When the service has restarted the Pi and that did not help, the alert is sent once more, as urgent at the first step. If only the service is restarted while this goes on, the alert is shown again after a few polls, as urgent as it was, without a new message before the day has passed. If you restart the Pi, it begins anew with the warning. When readings are back, the alert is lowered to a warning that says so. It ends when they have lasted for 6 hours; until then, Bluetooth that sticks again is the same problem and gives no new pair of messages. After that it is told as a new one. When the devices turn out to be away it is lowered to a warning that says so; it becomes urgent again only when the signs that Bluetooth is to blame last again.

The unit has `NoNewPrivileges=yes`, so `sudo` cannot work. `systemctl` asks systemd over D-Bus instead, and a polkit rule must allow that for the user `bluepowmon`. Without the rule the command fails, nothing else happens, and the alert, the log and `get_status` (`bluetooth.last.error`) say that the rule is probably missing.

1. Check that polkit is there and reads rules in JavaScript: `pkaction --version` must be 0.106 or later. An older one (0.105, for example in Debian 11) ignores the file.
2. Install the rule:

   ```
   sudo apt install -y polkitd
   sudo install -m 644 -o root -g root /opt/bluepowmon/deploy/50-bluepowmon.rules /etc/polkit-1/rules.d/
   ```

   polkit reads it by itself. This is the whole file:

   ```js
   // Lets the service bluepowmon restart Bluetooth and the Pi, and nothing else.
   // Goes to /etc/polkit-1/rules.d/; see "Bluetooth that gets stuck" in docs/bench-setup.md.
   polkit.addRule(function(action, subject) {
       if (subject.user != "bluepowmon") {
           return polkit.Result.NOT_HANDLED;
       }
       if (action.id == "org.freedesktop.systemd1.manage-units" &&
           action.lookup("unit") == "bluetooth.service" &&
           action.lookup("verb") == "restart") {
           return polkit.Result.YES;
       }
       // only for reboot_command: leave this part out if you do not use that
       if (action.id == "org.freedesktop.login1.reboot" ||
           action.id == "org.freedesktop.login1.reboot-multiple-sessions") {
           return polkit.Result.YES;
       }
       return polkit.Result.NOT_HANDLED;
   });
   ```

   It allows two things: a restart of `bluetooth.service`, and a reboot. Leave the second part out if you do not set `reboot_command`. Anything that runs as the user `bluepowmon` can then do these two things.
3. Try it as the service user. The first line restarts Bluetooth, which breaks every connection for a moment; the second must be refused:

   ```
   sudo -u bluepowmon systemctl --no-ask-password restart bluetooth
   sudo -u bluepowmon systemctl --no-ask-password restart ssh
   ```

4. Set the commands in the config and restart the service.

What to know:

- A reboot stops the control of charging for a minute or two. Before it, the service switches charging on for each battery that is warm enough and can be reached; when Bluetooth is stuck, none can. The Pi is restarted only when it has been up for 6 hours, and 12, then 24 hours after reboots that did not help. The number is written to the database first; if that is not possible, for example because the database cannot be opened, the reboot is left out.
- The Pi is not restarted if a scan heard any Bluetooth device, yours or not, in the last 2 hours. That is not remembered over a restart of the service. The first two steps do not depend on it. So a Pi whose Bluetooth hears others but cannot connect is not restarted by itself. It still gets the first two steps, and the alert still reports it: restart it by hand then.
- If the service was killed while Bluetooth was off, or Bluetooth cannot be switched on again, the service switches it on when it starts, and tries again every minute until it works. So Bluetooth that you switch off by hand is switched on at the next start of the service, unless `recover = false`.
- No step begins while a device is being talked to, or while the service is stopping. Open connections are ended first.
- After a restart of the service `bluetooth` the adapter must be switched on by itself: `bluetoothctl show` must say `Powered: yes`. BlueZ does that by default from 5.65 on; with an older one set `AutoEnable=true` in `/etc/bluetooth/main.conf`.
- Wi-Fi and Bluetooth share one radio on many Pi boards. Whether the steps disturb Wi-Fi, or the hotspot of the [Wi-Fi service](wifi.md), has not been tried.

## 10. Checks for the first bench session

Open items, not yet done:

- Sandboxing and BlueZ. The unit sets `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes` and `NoNewPrivileges=yes`. Confirm that the service still reaches BlueZ over D-Bus and completes a poll under these settings. If it does not, remove only the `ProtectSystem=strict` line (the least likely to be needed for safety), reload, and record here why.
- Connections left over. While the service is connected to a device, kill it (`sudo systemctl kill -s KILL bluepowmon`), check with `bluetoothctl devices Connected` whether the device is still connected, and confirm that the service finds it again after its restart. Its journal says `connections left over that were ended` if it had to end one. This uses D-Bus calls that have been tested with a simulated bus only.
- Bluetooth that gets stuck. Switch it off by hand (`bluetoothctl power off`) while the service runs: after 15 minutes it must be on again, with readings, and the alert `bluetooth_recovery` must have come, and clear after 6 hours of readings. Then set both commands and see that each works from the service, not only from the shell.
- Current sign. The battery driver multiplies the library's current by `CURRENT_SIGN` (1). Confirm that charging current reads positive and discharge negative, by watching a snapshot while a charger runs and while a load is on. If the sign is reversed, change the constant and its tests.
- Charger live fields. The charge current, alternator, solar, charging state and fault fields of the charger are unverified (see `docs/protocols.md`). Check them with the charger connected to a source.
- Dry run. Run the service with `allow_writes = false` for a day and read the journal for the commands it says it would send.
- Writes. Only after the checks above, and with the cold rule in mind, set `allow_writes = true` for the supervised part of the 48-hour run. This also allows changes to device settings through MCP and the web page (propose, then apply), so set a token first.
- MCP. Not yet tried on the Pi or with real devices. Connect a client, compare `get_status` with the phone apps, then change one harmless setting, such as the battery's charge current limit from 210 to 209 A, and change it back.

The acceptance run itself (48 hours, phone app connecting in between, adapter unplugged and replugged, network dropped and restored, and a test charge band set close to the current charge level) is described in the design spec.

## 11. Replace a dead SD card

The card holds the database, the config and the backups that are made by default. Prepare while it still works:

- Keep the backups on another disk. Set `dir` under `[backup]` to a directory there that the user `bluepowmon` can write to, and allow the unit to write it with a drop-in (`sudo systemctl edit bluepowmon`):

  ```toml
  [backup]
  dir = "/mnt/usb"
  ```

  ```
  [Service]
  ReadWritePaths=-/mnt/usb
  ```

  Restart the service. The "-" lets the service start when the path is missing.
- Keep a note, off the card, of the line in `/etc/fstab` that mounts the backup disk. Give it the option `nofail`, so that the Pi also starts without the disk.
- Keep a copy of `/etc/bluepowmon/config.toml` somewhere else. It holds tokens, so keep it safe.

On a new card:

**Do not start the service before the backup disk is mounted, and better not before the backup is restored.** If it finds no database but backups in its folder, it puts the newest good one in place by itself. If it finds no backups either, it makes a new database: it then controls charging by the config file instead of your saved mode and options, and after an hour it puts a backup of the nearly empty database in the folder, which is then the newest one there. The old backups stay, and `bluepowmon restore` without `--from` still prefers them while the new database has less than a tenth of their readings, but look at what it says it took.

1. Go through sections 2 to 6, with your copy of the config in section 5.
2. Do only the first part of section 7: copy the unit, then reload. Leave out `enable --now`. Add the drop-in again.

   ```
   sudo cp /opt/bluepowmon/deploy/bluepowmon.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl edit bluepowmon
   ```

3. Put your `fstab` line back, make the mount point, which a new card does not have, and mount the backup disk. Check that it is mounted, or later copies go to the card, and that the new user `bluepowmon`, which may have another user number than the old one, can read and write the folder:

   ```
   sudo mkdir -p /mnt/usb
   sudo mount /mnt/usb
   findmnt /mnt/usb
   sudo -u bluepowmon sh -c 'ls -l /mnt/usb && test -w /mnt/usb && echo writable'
   ```

   If it cannot, on a Linux file system such as ext4 use `sudo chown -R bluepowmon:bluepowmon <folder>`; on FAT set the owner in the mount options.
4. Make the database directory, which systemd would only make at the first start of the service, and restore the newest backup, or another one. `<file>` is the full path of a `bluepowmon-YYYYMMDD-HHMMSS.db`:

   ```
   sudo install -d -o bluepowmon -g bluepowmon -m 755 /var/lib/bluepowmon
   sudo -u bluepowmon /opt/bluepowmon/.venv/bin/bluepowmon restore --config /etc/bluepowmon/config.toml --from <file>
   ```

   Go on only when it says that the database is now that backup.
5. Start the service:

   ```
   sudo systemctl enable --now bluepowmon
   journalctl -u bluepowmon -f
   ```

6. Do section 8, section 9 if you had set up its commands, and section 12 if you used the Wi-Fi service: its networks, options and hotspot password were on the old card.
7. Check the mode and the other options of each battery on the web page: they are those of the backup. Charging is not switched on until each battery has been seen warm enough.

None of this has been tried on a Pi.

## 12. Wi-Fi service (optional)

A second unit keeps the Pi reachable over Wi-Fi. Read [wifi.md](wifi.md) first: its hotspot is open until you set a password, and it has not yet run on a Pi. For the first tries, have a network cable in, so that a mistake does not cut you off. But while the hotspot is open, anyone nearby can use the internet connection of that cable and reach the devices on its network, and SSH on the Pi. So set the hotspot password right after the start, as below, and do not leave the cable in without one. It uses the service user's group from step 4.

```
sudo apt install -y network-manager dnsmasq-base iw
sudo cp /opt/bluepowmon/deploy/bluepowmon-net.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bluepowmon-net
journalctl -u bluepowmon-net -f
```

Then set a hotspot password, before the hotspot comes up for the first time (after 90 seconds without Wi-Fi). A token (step 5) does not replace it: on an open hotspot others can read the token.

```
sudo /opt/bluepowmon/.venv/bin/bluepowmon net hotspot-password
```

## Results

To be filled in after the bench run.
