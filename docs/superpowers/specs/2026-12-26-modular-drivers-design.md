# Modular device drivers: design

2026-12-26. The owner asked for this to be worked out and built without a review round, so every choice below is the builder's call.

## Why

The owner wants other people, or us later, to be able to add a battery or charge controller cleanly, each with its own config and settings. This change prepares for that. It adds no new device.

Before this change, support for one device was spread over the config loader, the command line, the service, the settings decoder and the alert rules.

## Goals

- Adding a device means writing one driver file and its tests, plus one line in the registry. Nothing in the service, controller, alerts, store or command line changes.
- A driver can also live in its own Python package, so nobody has to fork this repository.
- Each driver declares its own config keys, checked as strictly as today.
- Existing config files and databases keep working unchanged.
- The cold rule holds whatever driver is used.

## Not included

- Several batteries or several chargers at once (added later the same day: [multi-device design](2026-12-26-multi-device-design.md)). The controller, alerts and tables assume one of each. Running two would need device names in the config, a device column in the tables and one controller per battery.
- Writing device settings. That feature is designed separately; its device-specific half will belong in the drivers.
- Drivers for new hardware.

## Approaches

1. **Driver classes behind a registry (chosen).** A base class per kind of device; the config names the driver. Device knowledge lives on the driver. New protocols need code, which they need anyway.
2. **Data files describing registers.** Attractive for Modbus chargers, but WattCycle is not Modbus, and replies, checksums and flags differ by vendor. A driver author can still build a Modbus helper later, from the second Modbus device.
3. **A general plugin and event system** with arbitrary device kinds. Far more machinery than one battery and one charger need.

## Design

**Contract** (`drivers/__init__.py`). `BatteryDriver` and `ChargerDriver` are abstract base classes. A driver must supply `from_config` and `read`. Everything else has a default:

| Member | Purpose | Default |
|---|---|---|
| `config_type` | dataclass of the driver's own config keys, with `validate()` | address and enabled only |
| `read_settings` | daily settings snapshot, `{number: bytes}` | nothing |
| `watched_settings`, `comparable_setting` | which changes raise a note, and what to ignore | none |
| `describe_settings`, `describe_live` | rows for `snapshot --full` | raw hex |
| `alert_defaults` | alert thresholds that suit this device | none |
| `alert_rules` | optional alert rules that make sense for it | none |
| `close` | end a held connection | nothing |
| `controls_charge` (battery) | can switch charging; then `read_cold_limits` and `set_charge_mos` are required | false |

**Registry** (`drivers/registry.py`). Finds a driver by name: first the built-in list, then the entry-point groups `bluepowmon.battery_drivers` and `bluepowmon.charger_drivers`. Only the driver named in the config is imported. A class that does not meet the contract is refused at start-up as a config error.

**Config.** `driver = "..."` in `[battery]` and `[charger]`, next to that driver's own keys. Left out, it means `wattcycle` and `renogy`, so existing files still load. An unknown driver or key stops the service with status 78.

**Safety.** A battery driver that cannot switch charging never gets a controller, and `allow_writes = true` with it is a config error. The plausibility check on cold limits moves from the WattCycle driver to the service, so a faulty driver cannot switch the cold rule off.

**Flags.** The controller and alerts recognise protection flags by name. Those names become the documented common vocabulary (`readings.py`); a driver translates its own to them.

**Storage.** One new nullable column, `charger.details`, gives chargers that are not register-based somewhere to put extra values, as the battery table already has.
