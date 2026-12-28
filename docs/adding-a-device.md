# Adding a battery or charger

Support for a device is one class, its driver. The service, controller, alerts, database and command line use only what the driver provides, so a new device needs no change to them.

[tests/example_drivers.py](../tests/example_drivers.py) is a complete small example of each kind: a battery with its own config keys that can only be read, and a charger with a watched setting. The full contract is in [src/bluepowmon/drivers/__init__.py](../src/bluepowmon/drivers/__init__.py).

## Steps

1. Find out how the device talks: record the frames, and write down what each value means. [protocols.md](protocols.md) shows the level of detail that helped here.
2. Write `src/bluepowmon/drivers/<name>.py` with a class based on `BatteryDriver` or `ChargerDriver`.
3. Register it: add one line to `BUILT_IN` in `src/bluepowmon/drivers/registry.py`.
4. Test it with recorded replies, as `tests/test_wattcycle.py` and `tests/test_renogy.py` do. `tests/test_drivers.py` checks every registered driver against the contract by itself.
5. Name it in `config.toml` and try `bluepowmon snapshot --full`, which only reads.
6. Add the driver name and its keys to `config.example.toml`, and the device to the README.

To keep a driver in a package of your own, skip step 3 and declare an entry point. Install the package in the same environment as bluepowmon:

```toml
[project.entry-points."bluepowmon.battery_drivers"]
mybattery = "my_package:MyBattery"
```

`uv sync` removes packages that are not part of bluepowmon, so after an update use `uv sync --inexact` or install the driver package again. Without it the service stops with a config error.

Chargers use the group `bluepowmon.charger_drivers`. A built-in name cannot be replaced. A driver runs with everything the service may do, so install only ones you trust.

## Required

- `from_config(cfg, find)` builds the driver. It must not connect.
- `read()` returns a `BatteryReading` or `ChargerReading`.

Rules for both:

- Find the device with `await find(address)`, never with a scan of your own: BlueZ allows one scan at a time, and other devices may be using it. Let the `DeviceNotFound` that it raises pass (it is a `DriverError`): the service then ends a connection that was left over from a crash.
- Raise `DriverError` when anything goes wrong, and nothing else. Check length and checksum before using a reply. No reading is better than a wrong one.
- There is one driver object per device, and its calls never overlap, apart from the cleanup of a cancelled one. Drivers of different devices do run at the same time, so keep state on the object, not in the module or class.
- One call has 45 seconds at most, including finding the device. After that it is cancelled and the next call may start while its cleanup still runs. A cancelled call must stop and never send anything later, so no `asyncio.shield` and no threads that carry on.
- `current` is positive into the battery.
- Use `None` for a temperature that is missing or implausible, `()` for cell voltages the battery does not report, and 0.0 for a charger input that does not exist.
- Put anything else worth recording into `details`. It must be JSON-serialisable.
- Translate the battery's protection flags to the names listed at the top of [readings.py](../src/bluepowmon/readings.py). The controller acts on them.

## Config keys of its own

Subclass `DeviceConfig` and name it in `config_type`:

```python
@dataclass(frozen=True, kw_only=True)
class MyConfig(DeviceConfig):
    capacity_ah: float      # no default: required
    pin: str = ""

    def validate(self) -> None:
        if not self.capacity_ah > 0:
            raise ValueError(f"capacity_ah: must be above 0, got {self.capacity_ah}")
```

The keys go directly in the device's section, such as `[battery]` or `[batteries.trailer]`. The names `control`, `alerts` and `battery` are taken by the service. If several devices can sit behind one address, return what tells them apart from the `unit` property; if the driver stays connected between calls, return `True` from `keeps_connection`. Unknown keys and wrong types are rejected for you. Spaces around `address` are removed, but its format is not checked, because it may be anything your driver connects to. For a Bluetooth LE device, call `check_ble_address(self.address)` from `bluepowmon.drivers` in `validate`. Keys can be text, whole numbers, decimals or true/false.

## Optional

| Provide | To get |
|---|---|
| `read_settings` | A daily copy of the device's settings in the database |
| `watched_settings` | A note when one of those settings changes |
| `comparable_setting` | A clock or counter inside a setting ignored in that comparison |
| `describe_settings`, `describe_live` | Readable names in `snapshot --full` |
| `alert_defaults` | Alert thresholds that suit the device. The defaults suit a 12 V LiFePO4 battery. Set a threshold and its `_clear` value together. A charger may set only the `charger_` and `voltage_mismatch` names, a battery none of those. The user's `[alerts]` section still wins |
| `alert_rules` | An optional alert rule, such as `balancing`, which is inferred from how WattCycle's board warms up |
| `settings`, `setting_values`, `write_setting` | Settings that can be changed on the [web page](web-ui.md) or through [MCP](mcp.md): see below |
| `check_setting` | Rules between those settings, such as one voltage having to stay above another |
| `private_settings` | Settings that hold a serial number or other identity kept out of what MCP returns. Name every one: the service cannot recognise them itself |
| `close` | A connection held open between reads, ended cleanly at shutdown |

## Fields

`fields` is a tuple of `Field`, one for each value worth charting or showing. History and the web page work from it, so neither needs to know your device. It is optional: without it the device still works, but has no fields.

```python
fields = (
    Field("soc", "State of charge", "%", "Charge", ("column", "soc"), overview=True),
    Field("voltage", "Voltage", "V", "Charge", ("column", "voltage")),
    Field("current", "Current", "A", "Charge", ("column", "current"), signed=True),
    Field("power", "Power", "W", "Charge", ("product", "voltage", "current"), signed=True),
    Field("yield_today", "Yield today", "Wh", "Today", ("json", "details", "$.yield_today_wh")),
)
```

A `Field` has a key (`a-z`, `0-9` and `_`, unique in the driver), a title, a unit (`""` for none), a group (the heading it appears under) and a source. `stepped=True` marks an on/off or state value, which is never averaged across a change; `states=((0, "Off"), (2, "Boost"))` names its values, as far as you know them, and the page shows an unnamed one as "code 3". Give an on/off field `((0, "off"), (1, "on"))`. `overview=True` puts it on the Overview card. `signed=True` is for a value that can go both ways, such as a battery's current and power (positive is into the battery): the page then shows "+" above zero.

A stepped field that is a set of flags has `bits` in place of `states`: `bits=((0x01, "cell over-voltage"), (0x02, "cell under-voltage"))`, one mask of a single bit (below 2³¹) and a name for each flag you know. The page shows the names of those that are set, "none" if there are none, and flags without a name as "unknown 0x28". Charts draw the number.

`raw=True` marks a value kept for diagnosis only, because its meaning is not known or another field already says it. The Live view lists these at the bottom, folded away; they can be charted like the others.

The source says where a stored reading holds the value. Readings are stored in the `battery` or `charger` table ([store.py](../src/bluepowmon/store.py)), with a column for each attribute of the reading type:

| Source | Value |
|---|---|
| `("column", name)` | a column |
| `("json", column, path)` | an item of a JSON column, such as `cell_voltages`, `registers` or `details`. The path is `$` followed by `.name`, `."two words"` or `[2]`, and may not hold `'` |
| `("json_min", column)`, `("json_max", column)`, `("json_spread", column)` | the lowest item of a JSON array, the highest, and the difference |
| `("product", key_a, key_b)` | two other fields multiplied, neither of them a product or words |
| `("words", key_high, key_low)` | two other fields that are the high and low 16-bit words of one number: high x 65536 + low. Declare the two words as `raw`; neither may be a product or words |

The value shown is the stored one times `scale` (1 unless given), for a number stored in another unit: `Field(..., "V", ..., ("json", "registers", "$[10]"), scale=0.1)`. It must be finite and not 0, and a product, words or stepped field has none. Whatever reads a source applies it, to the fields a product or words are made of too. Do not declare anything that holds a serial number or other identity. A driver with a bad field is refused when it is loaded.

The service keeps hourly summaries of every numeric field. If you change the key, source, scale or `stepped` of a field, or add or remove one, all summaries of the device are made again from the stored readings, in the background. Those of readings that `keep_days` has removed stay as they are, except that a removed field loses its summaries.

## The web page

The [web page](web-ui.md) is built from what the driver declares (its fields and settings), so a new device needs no change to its JavaScript. What it makes of the declarations:

- On a battery's Overview card, the first `overview` field with unit `%` is shown large, and the sign of the first `overview` field with unit `A` says whether it is charging or discharging.
- Numeric fields of one group and unit whose keys differ only in a number at the end (`cell_1`, `cell_2`) are shown as bars with their spread.
- A value with unit `C` is shown in Fahrenheit if the user chooses that.

## A battery whose charging can be switched

By default a battery is only monitored: nothing is ever written to it, storage mode cannot hold the charge band, `allow_writes = true` is rejected, and alerts that compare the charging state with what was wanted stay quiet. A discharge path that switches off still raises one.

To let the service control charging, set `controls_charge = True` and provide both:

- `read_cold_limits()`: the battery's **own** charge low-temperature trip and recover values. The rule against charging a cold battery depends on them. The service refuses implausible values, and sends nothing until it has had good ones. It saves them: if they cannot be read after a restart, it goes on with the saved ones, but then switches charging on only at 10 C or warmer. While the battery answers with refused values, the service switches charging neither on nor off, also after a restart, until it has read good ones. So return what the battery reports, or pass it through `check_cold_limits`, and raise a plain `DriverError` only when there was no usable answer.
- `set_charge_mos(on)`: switch the charging path. Return only after the battery has acknowledged. Raise `WriteRejected` if it answered with a refusal, `DriverError` otherwise.

**`cell_temp_c` must be the lowest plausible cell sensor**, not the first one or an average. The rule against cold charging looks at nothing else, so any other choice can allow charging with a cold cell. Report `None` if no sensor is plausible; the service then does not switch charging on.

**Refuse a reading that cannot be true**, such as a state of charge above 100% or a cell at 0 V: raise `DriverError` instead of returning it. The state of charge and the cell voltages decide when charging is switched.

Prove the exact frames by hand on the real battery first, and run with `allow_writes = false` until the log shows sensible decisions.

## Settings that can be changed

A driver can declare settings that the web page and MCP clients may change, after `allow_writes = true`. A battery driver needs `controls_charge = True` for this too, because without it `allow_writes` is always false for the battery.

- `settings`: a tuple of `Setting` ([settings.py](../src/bluepowmon/settings.py)), each with a key, a title, a kind (`number`, `choice` or `switch`), and for numbers the unit, range and step. `help` is a sentence on what it does, shown under the title and given to MCP clients. The service refuses values outside the range. End the range where the device's own protection would become weaker. Add a `warning` if the change can do harm; it is shown with the proposal. Set `dangerous=True` if that harm is serious, such as cutting the power: the web page then asks for a second confirmation, for the values that the `warning` is shown for (all of them, or only `warning_value`). Without a `warning` it does nothing. With `limit` the service warns when the present measurement is already past the new value.
- `setting_values(raw, reading)`: the present values by key, from what `read_settings` returned. Leave out what is missing or odd, and do not raise. A setting marked `live=True` is taken from the reading instead.
- `check_setting(key, value, current)`: raise `ValueError` with a reason the user can understand. Optional.
- `not_applicable(key, current)`: why a setting cannot be changed at present whatever the value, for example because it belongs to another battery type; the web page greys it with this text. `check_setting` must refuse the same. Optional.
- `write_setting(key, value)`: send once, and return only after the device has acknowledged. Raise `WriteRejected` for a refusal, `DriverError` otherwise. Do not repeat a write. The service reads back and compares by itself.

A battery driver must use these two keys if it declares such a setting, because the service acts on them by name:

- `charge_low_temp` for the battery's own charge low-temperature limit, the trip value that `read_cold_limits()` returns. When it is changed, the service forgets the limits it knows and reads them again. Under another key it would go on with the old limit for up to a day, and could switch charging on in the cold.
- `discharge` for the switch of the discharge path, a `switch` with `live=True`. When it is switched off on request, the service does not raise the urgent alert that the battery switched off without being asked. Under another key you would get that alert.

A key may not be the name of an option of the service, such as `mode` or `charging`, or begin with `alert.`. The driver is then refused.

Declare only settings whose exact frames you have recorded, with the device's answer. The two built-in drivers do the same.

## Limits

- When you replace a battery or charger with another, give the new one a new name (`[batteries.<name>]`). Under the old name its readings would be compared with the old device's, for example as a drop in capacity.
- Batteries are controlled one by one. Nothing coordinates batteries in series or a parallel bank.
- Devices that send their readings in Bluetooth advertisements, without a connection (such as Victron Instant Readout), do not fit yet: `find` returns the device, not its advertisement. That needs an addition to `drivers/scan.py`.
- An alert rule of a new kind still has to be written in `alerts.py`, listed in `OPTIONAL_RULES`, and named by the driver in `alert_rules`.
