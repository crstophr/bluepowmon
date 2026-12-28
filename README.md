# bluepowmon

**A Raspberry Pi that watches your RV, van or camper battery over Bluetooth, shows it on your phone, and warns you before something goes wrong.**

bluepowmon is a small service for a Raspberry Pi, or any Linux board with Bluetooth LE. It reads a LiFePO4 battery (through its BMS) and a DC-DC charger with solar input over Bluetooth, keeps the history, serves its own dashboard and sends alerts to your phone. Today it knows the WattCycle 12 V battery and the Renogy DCC30S; [others need a driver](#supported-hardware). Everything runs on the Pi. It needs no cloud account, no Home Assistant and no MQTT broker, and the dashboard and history work without internet; only the alerts to your phone need it.

![The Overview on a laptop: a card for each battery with charge, voltage, current, power and the last 24 hours](docs/images/overview-desktop.png)

<p align="center">
  <img src="docs/images/overview-phone.png" width="30%" alt="The Overview on a phone">
  &nbsp;
  <img src="docs/images/battery-phone.png" width="30%" alt="One battery's own screen on a phone">
  &nbsp;
  <img src="docs/images/change-phone.png" width="30%" alt="A change is shown first and applied when you confirm it">
</p>

![History: any values of any devices on one chart, from one hour to all of it](docs/images/history-desktop.png)

## What you get

- **A dashboard on your phone or laptop.** Charge, voltage, current, power, cell voltages, temperatures and roughly how long until full or empty, with history charts from one hour to years. See [docs/web-ui.md](docs/web-ui.md).
- **Alerts on your phone**, through [ntfy](https://ntfy.sh): low charge, a protection or warning flag of the battery, cold that blocks charging for long or at a low charge, a device that went silent, and more. With a dead-man service that you set up, you also hear when the Pi itself has stopped.
- **Storage mode.** Aims to keep a battery at 50-60% charge while the camper is parked on shore power, by switching the battery's Charge MOS. Large loads and an occasional full charge take it higher. It never switches charging on while a cell is too cold. Off until you set `allow_writes = true` and choose the mode.
- **Settings of the battery and charger**, read from the page and, with `allow_writes = true`, changed there. A change is shown first and applied when you confirm it.
- **Any number of batteries and chargers**, each handled by a [driver](docs/adding-a-device.md) that you can add without touching the rest.
- **Reachable away from home.** An optional second service joins known Wi-Fi networks and makes the Pi's own hotspot when none is in range, so you can still open the page. It is new and needs NetworkManager. See [docs/wifi.md](docs/wifi.md).
- **Made to run unattended.** A systemd watchdog, and the Pi's hardware watchdog if you switch it on, a database that is checked, backed up and repaired by itself, recovery when Bluetooth gets stuck, and monitoring and alerts that go on when the database cannot be written.
- **Ask an LLM about your battery.** A built-in [MCP server](docs/mcp.md) lets an MCP client such as Claude Code read values and history, explain alerts and change settings in two steps, so that the client can ask you first.

## Supported hardware

| Device | Kind | Bluetooth | Read | Charge control | Change settings |
|---|---|---|---|---|---|
| WattCycle 12 V LiFePO4 battery (XDZN BMS) | Battery | built in | yes | yes (Charge MOS) | yes |
| Renogy DCC30S DC-DC charger with MPPT | Charger | BT-2 module | yes | no | yes |

It runs on a Linux board with Bluetooth LE and BlueZ. It is developed on a Raspberry Pi 2 with a USB Bluetooth adapter; the Raspberry Pi Zero 2 W is the board it is meant for, but it has not been tried on one yet.

**Have another battery, charger or solar controller?** [Request a device](https://github.com/crstophr/bluepowmon/issues/new?template=device_request.yml), or write a driver with [docs/adding-a-device.md](docs/adding-a-device.md). A driver can live in this repository or in a package of your own.

## Try it in two minutes, without hardware

With [uv](https://docs.astral.sh/uv/) installed, on Linux, macOS or Windows:

```
git clone https://github.com/crstophr/bluepowmon
cd bluepowmon
uv run bluepowmon demo
```

Then open `http://127.0.0.1:8765/`. The page shows made-up batteries and chargers, and you can try every screen and every change.

## Install on a Raspberry Pi

[docs/bench-setup.md](docs/bench-setup.md) has every command. In outline:

1. Flash Raspberry Pi OS Lite, 64-bit where the board supports it, and install `git`, `bluez` and `uv`. It needs Python 3.11 or later. A 32-bit Pi needs [one extra step](docs/mcp.md#installing-on-a-32-bit-pi).
2. Clone this repository into `/opt/bluepowmon`, run `uv sync` there, and create the service user `bluepowmon`.
3. Copy [config.example.toml](config.example.toml) to `/etc/bluepowmon/config.toml` and edit it:
   - the Bluetooth addresses of your battery and charger (`bluetoothctl scan on` shows them; close the phone apps first, as a device takes one connection at a time)
   - `hold_open = true` for a Renogy BT-2 module, which can hang without it
   - `ntfy_url` under `[notify]`, the [ntfy](https://ntfy.sh) topic that your phone subscribes to; without it no alerts are sent
   - a `token` under `[server]`: see [Safety and security](#safety-and-security)
4. Read the devices once with `bluepowmon snapshot`, and compare the values with the phone apps.
5. Install the systemd unit `deploy/bluepowmon.service`, start it, and open `http://<pi>:8765/`.

## Safety and security

This software can switch a battery's charging path on and off. It comes with no warranty; use it at your own risk.

- **It only reads until you say otherwise.** Writes to devices are off until you set `allow_writes = true` in the config. Until then the service logs what it would send.
- **It never switches charging on while a cell is too cold**, by the battery's own low-temperature limit, or while the temperature is unknown.
- **The page and MCP are on port 8765 without a password by default.** Anyone on the same network can then read your data and change options and, with `allow_writes = true`, change device settings and cut the battery's output. Set a `token` under `[server]` before the Pi goes on a network that others use, and never forward the port to the internet.
- **Some settings can switch off the battery's output**, and with it everything that the battery feeds, the Pi included.
- **Do not enable `allow_writes` for batteries wired in series.** One of them switching charging off stops the whole string, and the service does not coordinate them.
- **The Pi's own hotspot is open until you set a password.**

The full rules are in [docs/safety.md](docs/safety.md), and who can use the page in [docs/web-ui.md](docs/web-ui.md#who-can-use-it).

## Status

This is version 1.0. What has run where:

| | |
|---|---|
| **On real hardware** (a Raspberry Pi 2, the WattCycle battery and the Renogy charger, since December 2026) | Reading both devices every minute and recording every value. The web page, read only. Storage mode as a dry run: the service decides and logs, and sends nothing. |
| **On real hardware, by hand** | Charge MOS off and on, and several charger settings, written from our own code and read back. |
| **With simulated devices only** | Charge control by the service itself (`allow_writes = true`). Changes to settings through the page and MCP. The MCP server with an LLM. The Wi-Fi service. Recovery of stuck Bluetooth. Repair and restore of the database. |
| **Not tried yet** | A Raspberry Pi Zero 2 W. The page on a phone, and in Safari and Firefox. |

The tests, about 4,600 of them, use simulated devices and run on every change. If you run it on other hardware, please [tell us how it went](https://github.com/crstophr/bluepowmon/discussions).

## Documentation

| | |
|---|---|
| [Bench setup](docs/bench-setup.md) | The full install, step by step |
| [Configuration](docs/configuration.md) | The config file, several devices, how polling and alerts behave |
| [Running](docs/running.md) | The `check`, `snapshot` and `run` commands |
| [Web page](docs/web-ui.md) | The screens, who can use it, tokens |
| [Wi-Fi](docs/wifi.md) | Known networks and the Pi's own hotspot |
| [MCP](docs/mcp.md) | Connecting an LLM, tools, what can be changed |
| [Safety](docs/safety.md) | What the service writes, and the cold rule in full |
| [What is recorded](docs/database.md) | The database, summaries, backups, repair and restore |
| [Upgrading](docs/upgrading.md) | Upgrade, go back, and what changes with an upgrade |
| [Adding a device](docs/adding-a-device.md) | Writing a driver |
| [Protocols](docs/protocols.md) | The Bluetooth protocols of the supported devices |

## Planned

Not part of this release: Home Assistant support, MQTT, a Prometheus endpoint, more batteries and chargers, and a physical mode switch with a status panel. Say what you need in [Discussions](https://github.com/crstophr/bluepowmon/discussions).

A battery-backed clock module such as a DS3231 is worth adding to the Pi. Most Pi models have no clock of their own, so after a power cut with no network the timestamps are wrong until the time is set again.

## Development

```
uv sync
uv run pytest
```

Tests use fake drivers and never touch Bluetooth or the network. Bug reports and device requests go to [Issues](https://github.com/crstophr/bluepowmon/issues), questions to [Discussions](https://github.com/crstophr/bluepowmon/discussions).

## Licence

MIT. See [LICENSE](LICENSE).
