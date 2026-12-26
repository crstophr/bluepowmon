# bluepowmon

A small asyncio service for a Raspberry Pi that monitors camper batteries and chargers over Bluetooth LE. It sends alerts when something is wrong or heading that way and, when enabled, keeps a battery at 50-60% charge in storage by switching its Charge MOS.

## Safety

This software switches a battery's charging path on and off. It comes with no warranty; use it at your own risk.

- The only frames the service ever writes to the battery are the two Charge MOS frames (on and off). It writes nothing to the charger.
- Cold rule: the service never sends "Charge MOS on" while the cell temperature is below the battery's own charge low-temperature trip value (until it has risen to the recover value), or while the temperature is unknown or older than 5 minutes.
- Writes are off until you set `allow_writes = true` in the config. Until then the service only logs what it would send.

## Supported hardware

- WattCycle 12 V LiFePO4 battery with Bluetooth (the battery's BMS speaks the WattCycle BLE protocol).
- Renogy DCC30S DC-DC charger with a BT-2 Bluetooth module.

Each is handled by a driver, named by `driver` in its config section. Other batteries and chargers can be added without touching the rest of the program, in this repository or in a package of your own: see [docs/adding-a-device.md](docs/adding-a-device.md). The service runs any number of batteries and chargers at the same time.

It also needs:

- A Linux board with Bluetooth LE and BlueZ, for example a Raspberry Pi.

## Install

See [docs/bench-setup.md](docs/bench-setup.md). The systemd unit is in `deploy/bluepowmon.service`; it expects the install in `/opt/bluepowmon` and the config in `/etc/bluepowmon/config.toml`.

## Configuration

Copy [config.example.toml](config.example.toml) to `config.toml` and edit it. Every key is shown with its default. The keys in `[battery]` and `[charger]` depend on the driver chosen there.

More devices go in sections with names of their own, `[batteries.<name>]` and `[chargers.<name>]`. Each battery can have its own `control` settings, and each device its own `alerts` thresholds; what is not set there comes from `[control]` and `[alerts]`. The end of the example file shows how.

- Every device is polled on its own, so one that is away or hangs does not hold up the others. They share the Bluetooth adapter: at most `poll.max_parallel` devices (4) are talked to at a time. If your adapter handles fewer connections, lower it; with many devices on an adapter that handles more, raise it. More than two connections at once have not been tried on real hardware yet.
- Each battery is controlled by itself. Do not enable `allow_writes` for batteries wired in series: one of them switching charging off stops the whole string, and the service does not coordinate them.
- `hold_open` keeps a charger's connection open all the time, and those connections come on top of `max_parallel`. It is refused for chargers that share one Bluetooth module.
- With several devices of a kind, alerts start with the device's name.

The ntfy topic name is effectively a password: anyone who knows it can read your alerts. Keep it in the config file only, and make that file readable only by root and the service user. A bad config stops the service with exit status 78 and the unit does not restart it.

## Running

```
bluepowmon snapshot --config /etc/bluepowmon/config.toml
bluepowmon run --config /etc/bluepowmon/config.toml
```

`snapshot` reads every device once and prints the readings. It does not write anything. A battery accepts only one Bluetooth connection at a time, so `snapshot` fails while the service is running; stop the service first.

`snapshot --full` also prints every value and setting of each device, decoded where the meaning is known and as raw values otherwise: the battery's data points 1, 30, 50, 70 and 146 and the charger's settings blocks and live registers. It reads only; it writes nothing.

`run` is the service. Under systemd it is started by the unit above.

## What is recorded

Every poll, into the SQLite database, with the name of the device: every battery value and status bit, and all raw live registers of the charger. Once a day each device's settings are snapshotted into the `device_settings` table (battery data points 1, 30, 50, 70 and 146; the charger's setting blocks; the live data points 140 and 141 are kept raw with every poll instead). When a watched setting differs from the previous snapshot the service raises an INFO `settings_changed` note. Battery DP 50 (live values) and the charger's clock are stored but not compared. A failed settings read never blocks control or alerts. Serial numbers and firmware strings stay in the local database. See [docs/protocols.md](docs/protocols.md).

A database from before devices had names is converted when the service first opens it. Its readings then belong to the devices `battery` and `charger`. Back it up first, and have at least twice its size free on the disk: without that the conversion fails, nothing is lost, but the service does not start.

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
