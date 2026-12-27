# Commands found in the phone apps' code

Read on 2026-12-26 from the installed apps: WattCycle 26.1.0 (`WattBleProtocolHandler`) and Renogy DC Home 1.10.87 (`BleDcSettingActivity`). The decompiled code is in the git-ignored `captures/apk/`.

**Status:** "code" means the app contains it, not that this unit accepts it. "Captured" means the app was seen sending it on 2026-12-26, the device acknowledged it, and the old value was written back. Decoded logs of that session are in the git-ignored `captures/session-20261226/`.

With `allow_writes`, the service can write some of these settings on request through MCP or the web page (propose, then apply): only captured ones, and often in a narrower range than the app's. [mcp.md](mcp.md#device-settings) lists them. Battery types 1 to 3, the charger's clock and everything marked "code" are not among them.

## 1. Battery

Write frame: `1e 00 01 06`, data point (2 bytes), payload length (2 bytes), payload, CRC-16/Modbus (high byte first), `0d`. The frames built this way matched every frame captured on 2026-12-26. The acknowledgement is `7e 00 01 06`, the data point, `00 00`, CRC, `0d`: the same for any value, so always read back. The app sends most writes twice; one is enough.

Payload encodings (all big-endian, 2 bytes unless noted):

| Code | Encoding |
|---|---|
| T | C x 10 + 2730 |
| V2 / V3 | volts x 100 / volts x 1000 |
| Ic / Id | whole amps with flag `0x4000` (charge) / `0xC000` (discharge) in the top two bits: 210 A is `40 d2` / `c0 d2`. DP 70 reads the same limits back in 0.1 A |
| N | plain number |
| B | one byte |
| D | delay: 1 or 2 bytes and x1 or x10, depending on flags the app reads from DP 30 and DP 70. Do not write until captured |

### Used by the app's Settings page

| Setting | DP | Encoding | Status |
|---|---|---|---|
| Charge voltage (pack over-voltage) | 77 | V2 | captured: 14.5 V, back to 14.6 V |
| Charge current | 84 | Ic | captured: 209 A, back to 210 A |
| Charge high / low temperature | 2 / 4 | T | captured: 54.4 C back to 55 C; 0.6 C back to 0 C (the app steps 1 F) |
| Discharge cut-off (pack under-voltage) | 80 | V2 | captured: 11 V, back to 10 V |
| Discharge current | 86 | Id | captured: 209 A, back to 210 A |
| Discharge high / low temperature | 6 / 8 | T | captured: 59.4 C back to 60 C; -19.4 C back to -20 C |
| Active balance stop voltage | 511 | V3 | code; may not be shown on this model |
| Sleep Timeout | 56 | N, minutes | captured: 15, back to 30 |
| Charge MOS | 130 | B, 1 on, 0 off | captured, in use |
| Discharge MOS | 131 | B, 1 on, 0 off | captured: off, back on |
| Restart System | 132 | B, 1 | code, not pressed |
| Rename (pencil icon) | none | | no battery write seen: the name is kept by the app |
| Restore Factory Settings | 133 | B, 1 | code. **Never send** |

Discharge MOS, as captured (they equal the frames built from the code). DP 141 byte 15 reads `06` with both switches on, `04` with charge off and `02` with discharge off:

```
Discharge MOS off: 1e 00 01 06 00 83 00 01 00 e2 b3 0d
Discharge MOS on:  1e 00 01 06 00 83 00 01 01 22 72 0d
Reply to both:     7e 00 01 06 00 83 00 00 9a be 0d
```

Built from the code, never sent:

```
Restart System:    1e 00 01 06 00 84 00 01 01 56 73 0d
```

### Parallel Mode is not a switch

On a 4-cell battery the app writes ordinary protection settings, and shows Parallel Mode as ON when cell over-voltage is 3.65 V and its recovery is 3.54 V.

| | DP 71 cell over-voltage | DP 72 recovery | DP 77 pack over-voltage | DP 78 recovery |
|---|---|---|---|---|
| ON | 3.65 | 3.54 | 14.6 | not written |
| OFF | 3.65 | 3.35 | 14.6 | 13.4 |

OFF writes fixed values, not the previous ones. They equal this battery's present values. Captured 2026-12-26: ON sent DP 71, 72 and 77; OFF sent 71, 72, 77 and 78, with the values in the table, and the battery's settings matched the baseline afterwards. DP 70 byte 7 is the low byte of the cell over-voltage recovery. DP 30 is not Parallel Mode.

### In the code, not on the Settings page

| Group | Data points |
|---|---|
| Temperature recovery | 3 charge high, 5 charge low, 7 discharge high, 9 discharge low (T) |
| MOS temperature | 10 trip, 11 recovery (T) |
| Board temperature | 12 / 13 high trip / recovery, 14 / 15 low trip / recovery (T) |
| Temperature warnings | 16 charge high, 18 discharge high, 21 board high (T) |
| Cell voltage | 71 / 72 / 73 over trip / recovery / delay, 74 / 75 / 76 under (V3, D) |
| Pack voltage | 78 / 79 over recovery / delay, 81 / 82 under recovery / delay (V2, D) |
| Cell voltage difference | 83 (V3) |
| Current | 85 charge delay, 87 discharge 1 delay, 88 / 89 discharge 2 trip / delay |
| Warnings | 701 / 702 cell over / under (V3), 703 / 704 pack over / under, 705 / 706 charge / discharge current |
| Second cell over-voltage | 707 trip, 708 time (x10) |
| Balance | 54 start voltage, 55 start difference (V3); 509 mode, 510 start difference, 512 current |
| Heater | 516 mode (B), 517 on temperature, 518 off temperature (T) |
| Fan | 519 mode (B), 520 on, 521 off (T) |
| Sleep and shutdown | 523 voltage (V3), 524 time (N), 525 shutdown voltage (V3) |
| Capacity | 51 design capacity (Ah x 10), 52 state of charge (N), 53 cell base voltage, 513 / 514 full-charge cut-off voltage / current, 515 low-capacity alarm (N), 522 SOC mode |
| Calibration, **do not write** | 57, 501 to 507, 508 cell count, 134 reset current |
| Short circuit, precharge, **do not write** | 526 to 531 |
| Identity, password, **do not write** | 33 unique code, 120 to 122 password |
| Ports | 151 / 152 UART, 157 / 158 RS485, 163 / 164 CAN: read / write |
| Alarm history | 10000 (`0x2710`): fault records, read by record number |

- **Heater:** the app's DP 50 decoder has heater mode, on and off temperature. This unit's DP 50 reply is 43 bytes, so it may not include them. No heater running state appears in the app's decoders.
- **DP 70:** the decoder names the undecoded tail: voltage difference, charge current 1 and 2, discharge current 1 and 2, delays, then warnings. Matched so far on this unit: the charge current limit's low byte is byte 67 and the discharge limit's is byte 76 (0.1 A). The delays are still unmatched: do not write them.

## 2. Charger

All settings are function 06 single-register writes to device `0x60`; the charger echoes the frame. Voltages are x10. Ranges are the app's, not proven charger limits. A refused write comes back as a Modbus exception (`60 86 04` plus CRC).

| Setting | Register | Value | App's range or choices | Editable in |
|---|---|---|---|---|
| Max Charging Amps | `E001` | A x 100 | 10, 20, 30 | always |
| System voltage | `E003` | `0C00` 12 V, `1800` 24 V, `FF00` auto | hidden on this model | do not write |
| Battery Type | `E004` | 0 User, 1 Flooded, 2 Sealed/AGM, 3 Gel, 4 Lithium | | always |
| Over Volts Protection | `E005` | V x 10 | 9.0 to 17.0 | User |
| Equalization Volts | `E007` | V x 10 | 9.0 to 17.0 | User |
| Boost Volts | `E008` | V x 10 | Lithium 12.0 to 15.0, User 9.0 to 17.0 | Lithium, User |
| Float Volts | `E009` | V x 10 | 9.0 to 17.0 | User |
| Low Volts Recover | `E00B` | V x 10 | 9.0 to 17.0 | User |
| Low Volts Warning | `E00C` | V x 10 | 9.0 to 17.0 | User |
| Low Volts Disconnect | `E00D` | V x 10 | 9.0 to 17.0 | User |
| Equalization Duration | `E011` | minutes | list, steps of 10 | User |
| Boost Duration | `E012` | minutes | list, steps of 10 | User |
| Equalization Interval | `E013` | days | list, steps of 1 | User |
| Lithium Activation | `E01B` | 1 on, 0 off. Can change by itself after a battery type or voltage write | | Lithium |
| Low Solar Current Shutdown | `E038` | A x 100 | 0 to 10 A | always |
| Clock | `E022` to `E027` | function 10 | set by the app itself | |

Status: every row above except `E003` was captured on 2026-12-26 with its echo, one step away and back (battery types 0 to 4 each selected). The app also enforces an order: Equalization at or above Boost, Boost at or above Float, Recover above Warning above Disconnect.

Found in that session:

- **Battery type presets.** Selecting a type loads that type's preset voltages and durations. A read about 1 s after the write can still show the previous type's values: wait before reading back. Lithium kept its own 14.0 V Boost when re-selected (in the 2026-12-20 capture it reset to 14.2 V).
- **Boost in Lithium moves other registers with it:** `E005`, `E007`, `E009` and `E00A`.
- **Lithium Activation** reads 0 in the other types and 1 again in Lithium.
- **Equalization Duration cannot be written in Lithium.** After the User-mode step it stayed at 120 min (it was 0). Writing 0 from the Pi in Lithium was refused (`60 86 04 12 7d`). It read 0 again after the charger was next powered off and on.
- **Clock:** the app sets it by itself on every connection, function 10 to the broadcast address `ff`; the reply is `ff 10 e0 22 00 06 c2 1f`.
- **Written from the Pi the same day, each echoed and read back:** `E001` 10 A and 30 A, `E038` 0 A (off) and 7 A. Scripts: `spike/set_max_current.py`, `spike/set_solar_cutoff.py`.

`E021` and `E028` (alternator start and stop voltage) are shown only on other models.

**Clear History** (function `79`, `79 00 00 00 01`) erases the charger's stored history. Do not press it.

### Live fields identified

| Register | Content |
|---|---|
| `0113` | Energy today, kWh x 1000 |
| `011C`, `011D` | **Total kWh**, 32-bit, x 1000: the main screen's figure |
| `0120` | Charging state: 0 not charging, 2 MPPT only, 3 equalization, 4 boost, 5 float, 6 output limited, 8 alternator only, 9 reverse charging, 10 hybrid |
| `0121`, `0122` | Fault bits |

| `0121` bit | Fault | `0122` bit | Fault |
|---|---|---|---|
| 1 | Starter battery low voltage | 0 | Battery over-discharge |
| 2 | Starter battery over-current | 1 | Battery over-voltage |
| 5 | Over-current | 2 | Battery under-voltage warning |
| 8 | Over-voltage | 3 | Battery reversed |
| 9 | Starter battery reversed | 6 | Battery over-temperature |
| 10 | BMS over-voltage | 7 | Solar overload |
| 11 | Low temperature | 8 | Fan alarm |
| | | 9 | Solar over-voltage |
| | | 10, 11 | Load over-current, short circuit |
| | | 12 | Solar reversed |

The fault bits come from the code and have not been seen set. Checked on 2026-12-26 with a bench supply on the solar input:

- `0120` read 2 while charging, 4 briefly, and 0 when stopped.
- `0113` and `011D` both rose to 29 (Wh) after about ten minutes at 150 to 215 W, which fits. Not compared with the app's screen.
- Other live registers, matched by arithmetic only: `0109` solar power in W (volts x amps), `0124` charge power in W, `010D` highest charge current today (x 0.01 A), `010F` highest power today (W), `0125` reads 3 while charging and 0 otherwise.
- History, read by the app: `F800` onward (12 registers per day) and `0116` (4 registers, a summary).
