# Several batteries and chargers: design

2026-12-26. The owner asked for several batteries and chargers at once, and for the system to "scale up and parallelize reasonably well". Built without a review round, so the choices below are the builder's.

## Goals

- Any number of batteries and chargers, each with its own config, alerts, history and, for batteries, charge control.
- A device that is away, hung or broken does not hold up the others.
- Existing config files and databases keep working, with their history.
- The cold rule and `allow_writes` hold for every battery separately.

## Not included

- Coordinating batteries that are wired together (series strings, parallel banks).
- More than one Bluetooth adapter, or devices spread over several Pis.

## Approaches

1. **One loop per device in one process (chosen).** The work is waiting for radios, not computing, so asyncio is enough. One process can share the scan (BlueZ allows one per program), the connection limit, the database and the alert outbox.
2. **One service per device.** Simple isolation, but the programs would compete for the adapter without knowing of each other, and each would need its own config, unit and dead-man ping.
3. **One loop that polls all devices in turn.** Least code, but the time per round grows with each device, and one that is away delays all the rest.

## Design

- `monitor.py`: a `DeviceMonitor` per device holds everything about it: driver, last reading, alert engine, settings copy and, for a battery, the controller. Each runs its own loop.
- `radio.py`: every poll takes a turn on the adapter. At most `poll.max_parallel` devices are talked to at a time (default 4), first come first served. Devices with the same address, such as chargers behind one module, never overlap.
- `delivery.py`: monitors only queue alerts. One separate loop sends them, so a slow network delays no poll.
- `service.py`: builds the monitors, runs the loops, and handles pruning, the dead-man ping, systemd and shutdown.
- **Config:** `[batteries.<name>]` and `[chargers.<name>]`, with `[battery]` and `[charger]` as the devices of those names. `[control]` and `[alerts]` are defaults that a device can override. A charger names the battery it charges, so that their voltages can be compared.
- **Database:** the reading tables have a `device` column in their primary key. Old tables are converted in one transaction, and the previous version can still add and read `battery` and `charger` readings, though it can no longer reduce old ones to hourly summaries.
- **systemd:** a heartbeat replaces the ping after each poll. It stops when a polling loop or the delivery loop is stuck or has ended. While starting and stopping it asks for more time, so the unit does not depend on the number of devices.
- **Shutdown:** the batteries come first, after at most the calls already in progress, up to `max_parallel` at a time. Chargers, alerts and connections follow.

## Scale

A poll that takes 5 s leaves room for about 48 devices a minute over 4 connections. The tests run 20 devices on simulated time. When there are more than fit, polls come later than `interval_s`; none are skipped or overlap. On real hardware only two connections at once have been tried.
