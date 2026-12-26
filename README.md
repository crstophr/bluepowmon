# bluepowmon

A small asyncio service for a Raspberry Pi that monitors a camper battery and DC-DC charger over Bluetooth LE. It sends alerts when something is wrong or heading that way and, when enabled, keeps the battery at 50-60% charge in storage by switching the battery's Charge MOS.

## Safety

This software switches a battery's charging path on and off. It comes with no warranty; use it at your own risk.

- The only frames the service ever writes to the battery are the two Charge MOS frames (on and off). It writes nothing to the charger.
- Cold rule: the service never sends "Charge MOS on" while the cell temperature is below the battery's own charge low-temperature trip value (until it has risen to the recover value), or while the temperature is unknown or older than 5 minutes.
- Writes are off until you set `allow_writes = true` in the config. Until then the service only logs what it would send.

## Supported hardware

- WattCycle 12 V LiFePO4 battery with Bluetooth (the battery's BMS speaks the WattCycle BLE protocol).
- Renogy DCC30S DC-DC charger with a BT-2 Bluetooth module.

Each is handled by a driver, named by `driver` in its config section. Other batteries and chargers can be added without touching the rest of the program, in this repository or in a package of your own: see [docs/adding-a-device.md](docs/adding-a-device.md). The service runs one battery and at most one charger.

It also needs:

- A Linux board with Bluetooth LE and BlueZ, for example a Raspberry Pi.

## Install

See [docs/bench-setup.md](docs/bench-setup.md). The systemd unit is in `deploy/bluepowmon.service`; it expects the install in `/opt/bluepowmon` and the config in `/etc/bluepowmon/config.toml`.

## Configuration

Copy [config.example.toml](config.example.toml) to `config.toml` and edit it. Every key is shown with its default. The keys in `[battery]` and `[charger]` depend on the driver chosen there.

The ntfy topic name is effectively a password: anyone who knows it can read your alerts. Keep it in the config file only, and make that file readable only by root and the service user. A bad config stops the service with exit status 78 and the unit does not restart it.

## Running

```
bluepowmon snapshot --config /etc/bluepowmon/config.toml
bluepowmon run --config /etc/bluepowmon/config.toml
```

`snapshot` reads the battery and charger once and prints the readings. It does not write anything. The battery accepts only one Bluetooth connection at a time, so `snapshot` fails while the service is running; stop the service first.

`snapshot --full` also prints every value and setting of each device, decoded where the meaning is known and as raw values otherwise: the battery's data points 1, 30, 50, 70 and 146 and the charger's settings blocks and live registers. It reads only; it writes nothing.

`run` is the service. Under systemd it is started by the unit above.

## What is recorded

Every poll, into the SQLite database: every battery value and status bit, and all raw live registers of the charger. Once a day each device's settings are snapshotted into the `device_settings` table (battery data points 1, 30, 50, 70 and 146; the charger's setting blocks; the live data points 140 and 141 are kept raw with every poll instead). When a watched setting differs from the previous snapshot the service raises an INFO `settings_changed` note. Battery DP 50 (live values) and the charger's clock are stored but not compared. A failed settings read never blocks control or alerts. Serial numbers and firmware strings stay in the local database. See [docs/protocols.md](docs/protocols.md).

The unit's timings (`WatchdogSec=510`, `TimeoutStartSec=390`, `TimeoutStopSec=600`) cover the worst-case battery poll and shutdown; `tests/test_deploy.py` checks them.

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
