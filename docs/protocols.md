# Device protocols

What bluepowmon knows about the two devices it talks to, and where that knowledge comes from. It was worked out by reading from a PC, by decoding the phone apps' Bluetooth traffic (the fullest capture is 2026-12-26), by reading the apps' code, and by sending a few frames from a PC and the bench Pi. Nothing here comes from vendor documentation, so treat it as observations on one battery and one charger, not as a specification.

Addresses in this document are placeholders: `AA:BB:CC:DD:EE:01` for the battery and `AA:BB:CC:DD:EE:02` for the charger. Names and serial numbers are left out.

## What the service writes

On its own, the service writes exactly two frames, to the battery: Charge MOS off and Charge MOS on (section 1.4). When asked through MCP or the web page, in two steps (propose, then apply), and `allow_writes` is true, it also writes the battery and charger settings listed in [mcp.md](mcp.md#device-settings). Their frames are built as captured from the phone apps. Sending them from the service has been tested with simulated devices only. Every other write in this document (clock set, firmware update, restart, factory reset and so on) is recorded for reference and is not implemented. The complete list of settings, with captured frames, is in [app-commands.md](app-commands.md).

Three charger registers have been written from the bench Pi with one-off scripts in `spike/`, each echoed and read back: the boost voltage (`0xE008`, 2026-12-25), and for a test on 2026-12-26 the charge current limit (`0xE001`) and the low solar current shutdown (`0xE038`), both put back.

Facts marked "unverified" have not been confirmed against the real device.

## 1. WattCycle battery

### 1.1 Connection

- BLE GATT service `0000fff0-0000-1000-8000-00805f9b34fb`. Write characteristic `0000fff2-...` (write without response), notify characteristic `0000fff1-...`, authentication characteristic `0000fffa-...` (same base UUID).
- Advertised names start with `WT` or `XDZN` (the `wattcycle_ble` library's prefix list). The name of the one battery tested was the same as its serial number, so treat the name as an identifier.
- No pairing. To authenticate, enable notifications on the notify characteristic, then write the ASCII bytes `HiLink` to the authentication characteristic. The phone app does this in that order.
- The battery accepts one connection at a time and stops advertising while a phone app is connected. The service cannot connect while the app is open.
- The service connects, does its work and disconnects on every call.
- Handles seen in the 2026-12-26 phone capture: notify `fff1` at `0x0010`, write `fff2` at `0x0014`. The driver uses the UUIDs.

### 1.2 Frame format

All multi-byte fields are big-endian.

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | Head. `0x1E` is what this battery's firmware uses for commands. `0x7E` is the head of other firmware (the library tries it first). A reply to a write was seen with head `0x7E` (see 1.4). The driver accepts either head on replies. |
| 1 | 1 | Version, `0x00` (old protocol) |
| 2 | 1 | Device address, `0x01` |
| 3 | 1 | Function: `0x03` read, `0x06` write |
| 4 | 2 | Data point (DP) number |
| 6 | 2 | Payload length N (for a read request this field is the register count, `0x0000`) |
| 8 | N | Payload |
| 8+N | 2 | CRC-16/Modbus over bytes 0 to 7+N, in the byte order used by the `wattcycle_ble` library |
| 10+N | 1 | Tail `0x0D` |

The shortest frame is 11 bytes. The driver rejects a reply unless the head, tail, CRC, function byte, data point and declared length all agree.

This battery answers only the old protocol. Reads using the newer 7-byte information block get no reply, so state of health, cumulative amp-hours, time remaining and balance current are not available.

Read requests used by the service:

- DP 140 (`0x8C`) analog quantity, DP 141 (`0x8D`) warning information: built by the library with head `0x1E`.
- DP 1 (charge and discharge temperature limits): `1e 00 01 03 00 01 00 00 9a d4 0d`.

### 1.3 Data points

Read-only data points the service uses:

| DP | Content | Notes |
|---|---|---|
| 140 (`0x8C`) | Analog quantity | State of charge, pack voltage, current, cell voltages, MOS, board and cell temperatures, remaining, full and design capacity, cycle count. Decoded by the library. |
| 141 (`0x8D`) | Warning information | Protection, warning and fault flags, balancing flags, status registers. |
| 1 | Temperature limits | Five items of six 16-bit values each (see below). |

Observed in DP 140 on the unit tested: four cells, one cell temperature sensor, a design capacity of 314 Ah. Current is reported in 0.1 A steps, so a very small standing load reads 0.0 A. Current is positive into the battery: confirmed on the bench on 2026-12-20 with a 10 A charger on the terminals (+4.6 A, then +9.5 A), so `CURRENT_SIGN = 1` is correct. Heater state does not appear in DP 140 or 141, and the phone app does not poll any other data point for it.

DP 1 layout. Each item is six 16-bit values: value, slider maximum, slider minimum, recover value, recover maximum, recover minimum. Temperatures are deci-Kelvin, so degrees C = (raw - 2730) / 10. The items, in order:

| Item | Observed trip | Observed recover |
|---|---|---|
| 0 Charge high temperature | 55 C | 50 C |
| 1 Charge low temperature | 0 C | 2 C |
| 2 Discharge high temperature | 60 C | 55 C |
| 3 Discharge low temperature | -20 C | -15 C |
| 4 MOS high temperature | 95 C | 90 C |

Item 4 is the MOS high temperature; the decoder labels it so. The service reads item 1 as the cold limit for its cold rule, and refuses values outside a plausible range (trip -30 to 10 C, recover between the trip value and 10 C above it).

Other data points seen, not used by the service:

- DP 70: voltage protection settings. Four items with a stride of 15 bytes: six big-endian uint16 (value, maximum, minimum, recover, recover maximum, recover minimum) then three bytes `0a 64 00` (meaning not confirmed). Observed: item 0 cell over-voltage 3.650 V trip and 3.350 V recover (mV), item 1 cell under-voltage 2.500 V and 2.950 V (mV), item 2 pack over-voltage 14.60 V and 13.40 V (x0.01 V), item 3 pack under-voltage 10.00 V and 11.80 V (x0.01 V). Bytes from offset 60 are not decoded and are printed as raw hex. They contain 2100 (`0x0834`) and `0x4834` (2100 with a `0x4000` flag), matching the app's 210.0 A charge current limit (x0.1 A). Matched in the 2026-12-26 capture: byte 67 is the low byte of the charge current limit and byte 76 of the discharge current limit, both in 0.1 A, although the app writes them in whole amps; byte 7 is the low byte of the cell over-voltage recovery. They may also include the heater thresholds (unverified).
- DP 50: cell characteristics, 43 bytes: begins with `02`, then `0x0C44` (314.0 Ah, 0.1 Ah units), mV values 3200, 3500, 2800, 3400, 3900 and 3200, and two `0x001E` (30) values. Byte 32 (counting from 0) is the low byte of the Sleep Timeout in minutes: in the 2026-12-20 capture it went 30, 15, 30 right after those writes. The rest is not decoded. It changed by one byte within an hour, so it carries live values: it is stored with the other settings but not watched for changes. The app polls it.
- DP 30: two bytes, `00 01`. Collection-board information (number of boards). Not Parallel Mode, which is a set of protection writes (see [app-commands.md](app-commands.md)).
- DP 146 (`0x92`): product information. It holds the firmware string the app shows and the serial number, so the service stores it in the local database only and never in the repo. Read by the app once or twice.
- Write data points: 130 charge MOS, 131 **discharge MOS**, 132 restart, 133 restore factory settings, 134 reset current, 121 and 122 password. Corrected 2026-12-26 from the phone app's code; earlier notes had 131 as restart. Captured the same day, each with its acknowledgement and then put back: 2, 4, 6, 8 (temperature limits), 56, 71, 72, 77, 78, 80, 84, 86, 130 and 131. Full list and frames in [app-commands.md](app-commands.md).
- A temperature limit is written as degrees C x 10 + 2730, like the values read in DP 1. The app steps them by 1 F.

### 1.4 Status bits and the Charge MOS frames

The third status register in DP 141 carries the MOS state:

| Bit | Mask | Meaning |
|---|---|---|
| 1 | `0x02` | Charge MOS on |
| 2 | `0x04` | Discharge MOS on |

Both on reads `0x06`. Turning Charge MOS off in the phone app changed it to `0x04`; turning it back on restored `0x06`. This confirms the charge bit. The discharge bit was confirmed on 2026-12-26: turning Discharge MOS off in the app changed the register to `0x02`, and back on restored `0x06`. Turning Charge MOS off set no protection or warning flag, left the battery mode unchanged, and Bluetooth kept working. The byte after this register (reserved in the library) read `0x29` in both states.

The bits of the other status and warning registers have their names from the `wattcycle_ble` library. Besides those, 0 is the normal value of the state of each cell, sensor, current and voltage; a cell's state read 2 once, while that cell had the over-voltage warning. The battery mode read 1 while charging and 0 at rest. Other values are not known.

The two frames the service writes on its own, both with function `0x06`, DP 130 (`0x82`), payload length 1, payload `0x00` (off) or `0x01` (on):

```
Charge MOS off: 1e 00 01 06 00 82 00 01 00 1e b2 0d
Charge MOS on:  1e 00 01 06 00 82 00 01 01 de 73 0d
```

Acknowledgement for both, with head `0x7E` and an empty payload:

```
7e 00 01 06 00 82 00 00 5a ef 0d
```

Observed behaviour, from the phone app and from a PC sending the same frames to the write characteristic without response:

- After the off frame, status register 3 changed from 6 to 4 in under 2 seconds and stayed there. The discharge MOS stayed on.
- After the on frame, it changed back from 4 to 6 immediately.
- One send is enough. The phone app sends each write twice about 0.4 s apart; the second is not needed.
- The acknowledgement is the same for on and off, so it does not say which state was applied. The service confirms by reading DP 141 afterwards.
- The discharge MOS has its own data point, 131. Captured 2026-12-26 (frames in [app-commands.md](app-commands.md)). The service switches it only on request through MCP or the web page (propose, then apply), and only with `allow_writes`. Switching it off cuts power to everything on the battery, including the charger and its Bluetooth module.

The service never re-sends a command that has been acknowledged.

### 1.5 Sleep Timeout

The app has a Sleep Timeout setting (30 minutes on the unit tested). It is written to DP `0x38` (56), payload length 2, the value in minutes, big-endian:

```
15 min: 1e 00 01 06 00 38 00 02 00 0f aa f7 0d
30 min: 1e 00 01 06 00 38 00 02 00 1e a6 37 0d
```

What the timeout does to Bluetooth when the battery is idle is not established. A passive watch of the advertisements was started to find out; no result is recorded here. The service writes this setting only on request through MCP or the web page (propose, then apply), and only with `allow_writes`.

### 1.5a Full charge (bench, 2026-12-21)

Charged at about 9.6 A from a 10 A lithium charger on the terminals. The battery's capacity count reached its 314 Ah ceiling about two hours before the cells were full; it then held 99% while charge continued. The cell voltages stayed near 3.37 V until the last hour, then rose and spread apart: one cell reached 3.60 V (cell warning `cell_overcharge`, battery warning register 1 = 1, that cell's state = 2) and three minutes later 3.645 V, when the battery switched Charge MOS off (status register 3: 6 -> 4, status register 1: 0 -> 1, protection `cell_overcharge`), current went to 0, battery mode went 1 -> 0, and the state of charge went to 100% with the count reset to 313.9 Ah. The warning cleared about four minutes later as the cell relaxed; the protection and Charge MOS off remained. No balancing flag was set at any point, with a top-of-charge spread of about 240 mV. Battery mode reads 1 while charging and 0 at rest.

The battery does balance, but never reports it: the per-cell balance flags stayed clear and the library's balance current is empty on this model. The only sign is the circuit board temperature against the MOS temperature. The board ran 0.5 C above the MOS at rest and 2.6 to 3.0 C above while charging at 9.5 A. It began warming the minute the highest cell was above 3.40 V with the spread at 30 mV or more (WattCycle's stated balancing condition), reached 6.6 C above and stayed there at rest after the cutoff. The service raises an INFO `balancing` alert on that signature (board 4 C or more above the MOS, a cell at 3.40 V or more, spread 30 mV or more, for 2 minutes) and clears it when the board is within 3 C or either voltage condition ends, so the raised and cleared events give the balancing time per charge.

### 1.6 Heater

The unit tested is a self-heating model. The manual does not say when the heater runs and no heater state is reported. On similar batteries the heater only runs while a charger is supplying current. This is unverified for this unit. The first cold charge is the chance to observe it, by watching current and cell temperature.

## 2. Renogy DCC30S through a BT-2 module

### 2.1 Connection

The BT-2 module carries plain Modbus RTU frames over BLE.

| Role | UUID | Handle seen in the capture |
|---|---|---|
| Write (write without response) | `0000ffd1-0000-1000-8000-00805f9b34fb` | `0x0025` |
| Notify | `0000fff1-0000-1000-8000-00805f9b34fb` | `0x0036` |

The driver uses the UUIDs. The handles come from a phone capture and can differ between devices; the code does not use them. The 2026-12-26 capture recorded the service discovery and confirms the pairing of these UUIDs and handles.

The Modbus device address is `0x60` (96). The address `0xFF` (broadcast) was used by the app to set the clock. Replies arrive as notifications and may be split across several of them; the driver collects bytes until the expected length (or a 5-byte exception frame) is complete.

### 2.2 Frames

Function 03, read holding registers, request: device address, `0x03`, register (2 bytes), count (2 bytes), CRC-16/Modbus (low byte first). Reply: device address, `0x03`, byte count (2 x count), the registers (16-bit big-endian), CRC. An exception reply has bit 7 set in the function byte. The driver sends function 03 only and rejects a reply unless the CRC, device address, function, byte count and length all match.

### 2.3 Registers

Read by the service:

| Register | Count | Content |
|---|---|---|
| `0x000C` | 8 | Model string, ASCII (`RBC30D1S-G5` on the unit tested). Read once per process for live readings, and again with the daily settings snapshot. |
| `0x0101` | 37 (`0x25`) | Live readings |

The live block, by index within the 37 registers (registers 34 to 36 answer with 0 when nothing is charging). The service stores all 37 raw values every poll:

| Index | Content | Status |
|---|---|---|
| 0 | Battery voltage, x0.1 V | Confirmed (13.2 V against the app) |
| 1 | Charge current | x0.01 A. Checked 2026-12-26 while charging from a bench supply: 9.95 A and 10.95 A against the battery's own 9.5 A and 10.7 A. |
| 2 | Temperatures: high byte controller, low byte battery, in C | Confirmed (24 and 25 C; the app labels the high byte "DC-DC MPPT Temperature" and the low byte "Auxiliary Battery Temperature"). The sign handling (bit 7 = sign) is in the driver; the observations do not mention it. |
| 3, 4 | Alternator voltage (x0.1 V), current (x0.01 A) | Driver's assumption. Unverified: all fields read 0 with no input connected. |
| 6, 7 | Solar voltage (x0.1 V), current (x0.01 A) | Checked 2026-12-26 against a bench supply's settings: 22.0 V and 24.1 V open, 7.92 to 7.99 A at its 8 A limit, 9.99 A at its 10 A limit. |
| 8 | Solar power, W | Matches index 6 x index 7 (2026-12-26). Not in the driver. |
| 12, 14 | Highest charge current today (x0.01 A), highest power today (W) | Matched by value only (2026-12-26). Not in the driver. |
| 18 | Energy today, Wh | From the app's code; read 29 after about ten minutes of charging. |
| 27, 28 | Total energy, 32-bit, Wh | From the app's code; the low word read 29 at the same time. The driver has them as one value, high word x 65536 + low word. |
| 10, 11 | Minimum and maximum battery voltage today, x0.1 V | Confirmed on the bench (12.6 V and 13.2 V). Stored and printed by `snapshot --full`; not used for control. |
| 20 | Working days | Confirmed on the bench (2). Stored and printed; not used. |
| 31 (low byte) | Charging state | Seen 2026-12-26: 0 not charging, 2 MPPT, 4 boost. Other values from the app's code are in [app-commands.md](app-commands.md). |
| 32, 33 | Fault bits | From the app's code, which also names them ([app-commands.md](app-commands.md)). Never seen set. |
| 35 | Charge power, W | Matches index 0 x index 1 (2026-12-26). Not in the driver. |
| 36 | 3 while charging, 0 otherwise | Meaning not known. |

The app also reads `0x0014` (2 registers, software version), `0x001F` (9 registers, serial number), `0xE001` (47 registers, settings), `0xE003` (27, inside the `0xE001` block) and `0xE034` (5); the service reads these in its daily settings snapshot (section 2.4). The app's live read was sometimes 34 registers and sometimes 37; the 37-register read answers on the unit tested.

### 2.4 Settings block (read once a day by the service)

`0xE001` onward holds the settings. Index = register - `0xE001`. Compared on the bench on 2026-12-20 with the phone app:

| Register | Raw | App label | Decoded |
|---|---|---|---|
| `0xE001` | 3000 | Max Charging Amps | 30 A (x0.01) |
| `0xE002` | 200 | not shown | battery capacity, 200 Ah |
| `0xE003` | `0x0C0C` | not shown | system voltage, 12 V / 12 V (assumed) |
| `0xE004` | 4 | Battery Type | Lithium |
| `0xE005` | 158 | Over Volts Protection | 15.8 V |
| `0xE006` | 154 | not shown | charge limit, 15.4 V (assumed) |
| `0xE007` | 142 | Equalization Volts | 14.2 V (the app showed 14.4 V before the settings change) |
| `0xE008` | 142 | Boost Volts | 14.2 V |
| `0xE009` | 142 | Float Volts | 14.2 V |
| `0xE00A` | 133 | not shown | boost return, 13.3 V (assumed) |
| `0xE00B` | 126 | Low Volts Recover | 12.6 V |
| `0xE00C` | 120 | Low Volts Warning | 12.0 V |
| `0xE00D` | 111 | Low Volts Disconnect | 11.1 V |
| `0xE00E` | 106 | not shown | discharge limit, 10.6 V (assumed) |
| `0xE010` | 5 | not shown | over-discharge delay, 5 s (assumed) |
| `0xE011` | 0 | Equalization Duration | 0 min |
| `0xE012` | 120 | Boost Duration | 120 min |
| `0xE013` | 28 | Equalization Interval | 28 days (it was 0 before the firmware update, 2.6) |
| `0xE022` to `0xE027` | year, month, day, hour, minute, second | not shown | the charger's clock; it matched UTC when read |
| `0xE038` | 700 | Low Solar Current Shutdown | 7 A (x0.01), in the `0xE034` block |

All voltages x0.1 V unless noted. The clock changes every second, so the service leaves registers `0xE022` to `0xE027` out when it compares a new settings read with the last one. The other registers of the block are stored raw and printed by `snapshot --full` (decoded where listed above).

What the service reads, all with function 03 and only blocks the phone app also read: `0x000C` (8), `0x0014` (2), `0x001F` (9, the serial number: local database only), `0xE001` (47) and `0xE034` (5). `0xE003` (27) lies inside the `0xE001` block, so it is not read separately.

Located from the app's code on 2026-12-26 ([app-commands.md](app-commands.md)): "Lithium Activation" is `0xE01B` (1 on, 0 off) and "Total kWh Generated" is `0x011C` and `0x011D` (32-bit, x0.001 kWh). Lithium Activation was captured on 2026-12-26 (written 0 and 1, echoed). The total was checked only for a plausible value while charging, not against the app's screen.

`0xE01B` can change by itself. In the 2026-12-20 capture (before the charger's firmware update) it read 0 after the battery type went from Gel back to Lithium, and 1 again after the boost voltage was written. Read it back after any battery type or voltage write. On 2026-12-26 (firmware 1.2.3) it read 0 in every other battery type and 1 again in Lithium.

### 2.5 Setting writes

The service writes to the charger only on request through MCP or the web page (propose, then apply) and only with `allow_writes`, with function 06, and never sets its clock. The phone app used function 06 (write single register; the device echoes the frame) and one function 16 (`0x10`):

| Setting | Register | Frame (device address `0x60`) |
|---|---|---|
| Battery type | `0xE004` | `60 06 e0 04 00 03 b7 bb` (value 3); back to lithium `60 06 e0 04 00 04 f6 79` (value 4) |
| Lithium charge (boost) voltage | `0xE008` | `60 06 e0 08 00 8d f7 dc` (14.1 V), `60 06 e0 08 00 8e b7 dd` (14.2 V) |
| Charge current limit | `0xE001` | `60 06 e0 01 03 e8 e7 05` (10 A), `60 06 e0 01 0b b8 e0 f9` (30 A) |
| Clock | `0xE022` | `ff 10 e0 22 00 06 0c`, then year, month, day, hour, minute and second as 16-bit values, then CRC |

Changing the lithium boost voltage made the device move float, over-voltage and boost-return with it. Re-selecting the lithium battery type reset the charge voltage to 14.2 V (it had been 14.4 V). The charge current limit and battery type were restored at the end of the capture.

The 2026-12-26 capture adds a frame for every other setting the app can change (see [app-commands.md](app-commands.md)) and these observations:

- Re-selecting Lithium kept the 14.0 V boost voltage this time.
- Selecting a battery type loads that type's presets. A read about 1 s after the write can still show the previous type's values.
- A refused write is answered with a Modbus exception: writing 0 to `0xE011` in Lithium returned `60 86 04 12 7d`.
- `0xE038` accepts 0, which switches the low solar current shutdown off.
- The app sets the clock at every connection.

### 2.5a Charging from a bench supply on the solar input (2026-12-26)

With a CC/CV bench supply on the solar input and nothing on the alternator input, the charger stopped and restarted about every 45 s: 30 to 40 s of charging, 8 to 10 s at zero, then an 8 s ramp. No fault bit was set. It happened at 20, 22 and 24 V with the supply at an 8 A limit, with the low solar current shutdown at 7 A and at 0, and once with the charger limited to 10 A and the supply below its limit. One 95 s run at 24 V and a 10 A limit (about 15.5 A into the battery) did not stop.

The likely cause is the supply, not the charger's design. While running, the charger raises the input voltage step by step towards the supply's set voltage, where a CC/CV supply's current falls away sharply, and the pause is about the manual's start condition (solar at 15 V or more for 10 s). Renogy's manual for this model describes no cut-off for weak solar when solar is the only source. Not explained: the stop in the run where the supply was below its limit, and a 5 s "boost" state before four of the five stops. Check on a real panel before drawing any conclusion. Readings: `captures/session-20261226/solar_watch*.txt`.

### 2.6 Firmware update (noted as observed, not implemented)

A firmware update ran during the capture, driven by the phone app. The sequence seen: a frame to the broadcast address (`ff 41 00 00 00 00`), then a text console on the same link (a prompt of the form `pylon_debug>` with `info` and `updata` commands), then an XMODEM transfer of 447 blocks of 128 bytes, taking about a minute and a half. The software version register went from `00 01 02 00` to `00 01 02 03` (1.2.0 to 1.2.3). The charger answered normally afterwards. One settings register (`0xE013`, the equalization interval) went from 0 to `0x1C` (28 days) after the update. Nothing in this project sends any of this, and doing so could brick the charger.

## 3. What the service records

Every poll: every battery value and status bit (the `battery` table, with the full set of decoded values in its `details` column) and all 37 raw live registers of the charger (the `registers` column of the `charger` table).

Once a day (and an hour after a failed attempt): a settings snapshot of each device into `device_settings` (`ts`, `device`, `address`, `raw` hex; the address is the data point for the battery and the start register for the charger). The battery rows are DP 1, 30, 50, 70 and 146 (DP 140 and 141 are kept raw in the `details` column every poll); the charger rows are the five blocks in 2.4. Rows are kept and never pruned (about ten a day). A failed settings read never blocks control or alerts. When a watched setting differs from the previous snapshot the service raises an INFO `settings_changed` note. Watched: battery DP 1 and 70, charger `0x000C`, `0x0014`, `0xE001` (without its clock) and `0xE034`. Battery DP 50 is stored but not watched.

Recording only reads: battery function `0x03` and charger Modbus function 03, and only data points and registers the phone apps were seen reading. Serial numbers and identity strings go into the local database and the owner's terminal only.

## 4. Where the original observations and the code differ

- The original observations describe the Renogy channels by attribute handle, the driver by UUID. The 2026-12-26 capture shows both together and they agree.
- The driver decodes registers 3, 4, 6, 7, 31 and 32 of the live block. The solar fields (6, 7), the charge current (1) and the charging state (31) were checked while charging on 2026-12-26. The alternator fields (3, 4) and the fault bits are still the driver's assumptions.
- The driver treats bit 7 of each temperature byte as a sign; the observations do not cover this.
- The observations say the discharge MOS bit is "to confirm" in one place, and later confirm the charge bit only. The 2026-12-26 capture confirms the discharge bit too (section 1.4).
