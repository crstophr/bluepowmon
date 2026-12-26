# App capture plan: every command from both phone apps, in one session

Rewritten 2026-12-25. Replaces the first version of this checklist.

**Done on 2026-12-26.** Results are in part E; the frames and encodings are in [app-commands.md](app-commands.md). Left open: the items listed under part E.

**Goal:** know the read address, write frame, encoding and allowed range of every setting and action in the WattCycle and Renogy apps, so bluepowmon can be a complete read-write interface and the phone never has to be captured again.

**What went wrong last time:** the capture was read only after the session, when missing items could no longer be fixed. The top of the battery's Settings page was never captured, and settings that appear only in the charger's User mode were never opened.

**What is different now:**

1. **Read the apps' own code first** (part A). Both apps are on the phone and can be copied over USB. Their code should list the commands, including ones too risky to press.
2. **Decode during the session.** The phone stays on USB, so the log is pulled and checked after each section.
3. **A screen recording with visible touches** runs throughout, so each frame can be matched to a tap and a displayed value.
4. **A finish gate** (part E): the session is not over until every row is filled or has a written reason.

## Rules

- Change one setting at a time, by one step, wait 5 s, put it back, wait 5 s.
- Move protection limits in the **safer** direction only (lower maximum, higher minimum), as listed.
- Never press **Restore Factory Settings** or accept a **firmware update**, in either app. **Restart System** only as in B14.
- Do not turn Bluetooth off or on during the session: that starts a new log file, and old ones are overwritten.
- If a value will not go back, stop and say so before touching anything else.
- Captures, app files, recordings and serial numbers stay in the git-ignored `captures/`.

## A. Preparation

Owner:

- [x] Developer options: **USB debugging** on; connect the phone to the PC and accept the prompt.
- [x] Approve installing an app decompiler on the PC (jadx, from its GitHub releases). Claude gives the exact file and size before downloading.

Claude, before the session day:

- [x] Copy the installed apps from the phone with `adb shell pm path` and `adb pull`: `com.gz.wattcycle`, `com.renogy.dchome`, `com.renogy.smartrv.vision.aftersales`.
- [x] (2026-12-26, in [app-commands.md](app-commands.md); left: DP 50 and DP 70 byte offsets, current-limit scale, delay encoding) List from the code: every battery data point and charger register, read or write, with encoding, range and the screen that uses it. Look especially for Discharge MOS, Parallel Mode, protection limits, heater, alarm history, restart, factory restore, password (DP 121, 122), Lithium Activation, Total kWh, charging state and fault bits.
- [x] (both readable) If an app's code cannot be read (packed or compiled), note it. The session still works without it, but B14 and the actions nobody should press stay unknown.
- [x] Add anything found there to the tables below.
- [x] Write `spike/decode_capture.py`. Unlike `parse_snoop.py` it must rejoin split Bluetooth packets, handle long writes, map handles to UUIDs, and report truncated records. Output: each write with its time, address, value and reply, and every settings read that changed since the one before.
- [x] (2026-12-26: all found, each with its reply) Test it on `captures/run2`. It must find the Charge MOS off and on, Sleep Timeout 30, battery type 3 and 4, boost 14.1 and 14.2 V, and current limit 10 and 30 A writes.

At the bench, just before starting:

- [x] Owner: confirm the charger has no alternator or solar input and the NOCO is disconnected but within reach. Switch the inverter off. Turn off or move away other Bluetooth gadgets (watch, earbuds).
- [x] (stopped 11:44; `captures/session-20261226/baseline.txt`) Claude: stop `bluepowmon` on the Pi and take a baseline `snapshot --full`.
- [x] Phone, Developer options: **Bluetooth HCI snoop log** = Enabled (not filtered), **Force service discovery** = on (records the channel UUIDs), **Show taps** = on.
- [x] Phone: turn Bluetooth off and on **once**, so the log starts fresh.
- [x] (the phone's recorder tile would not appear; recorded from the PC with `adb shell screenrecord` instead, saved as `part1.mp4`) Phone: start the built-in screen recorder with touches shown.
- [x] **Trial run:** open the battery app, look at Overview for 10 s. Claude pulls the log (`adb bugreport`) and confirms full, untruncated frames. Do not continue until this passes.

## B. Battery app (WattCycle)

The expected values come from the 2026-12-19 screenshots. Temperatures may show in F.

| # | Item | Now | Do | Still unknown |
|---|---|---|---|---|
| B1 | Overview, Cells | | 30 s on each, scroll to the end | Any data point not yet seen |
| B2 | Notice | | Open every entry, scroll to the end | Where alarm history lives |
| B3 | Settings, top to bottom | | Scroll slowly once, change nothing | Full list; add rows for anything not below |
| B4 | Charge voltage | 14.6 V | one step down, back | Write frame |
| B5 | Charge current | 210 A | one step down, back | Write frame, DP 70 tail |
| B6 | Charge high temperature | 55 C / 131 F | one step down, back | Write frame |
| B7 | Charge low temperature | 0 C / 32 F | one step **up**, back | Write frame |
| B8 | Discharge cut-off voltage | 10.0 V | one step **up**, back | Write frame |
| B9 | Discharge current | 210 A | one step down, back | Write frame, DP 70 tail |
| B10 | Discharge high, then low temperature | 60 / -20 C | high one step down, back; low one step **up**, back | Write frames |
| B11 | Sleep Timeout | 30 min | Open the list and record every choice; 15, back to 30 | Allowed values (read back in DP 50, byte 32) |
| B12 | Parallel Mode | OFF | ON, OFF. It rewrites cell and pack over-voltage settings: compare DP 70 with the baseline straight after | Confirm OFF gives 3.65 / 3.35 V and 14.6 / 13.4 V |
| B13 | Charge MOS, then Discharge MOS | ON, ON | Charge OFF, ON; then Discharge OFF, wait 5 s, ON | Discharge frame and its status bit |
| B14 | Restart System | | Skip: the code shows the frame (DP 132) | |
| B15 | Pencil icon (rename) | Camper Battery | Rename, change back | Whether the name is stored in the battery |
| B16 | Any other menu or screen | | Open and look | Completeness |

- For every item with a separate recover value or delay, change that too and add a row.
- B13 cuts power to the inverter and the charger for a few seconds, which also restarts the charger's Bluetooth module. If the battery cannot be reached afterwards, connect the NOCO to wake it.
- [x] (all battery settings equal to the baseline afterwards) **Check B:** Claude pulls the log and fills in the results for B1 to B16. Repeat anything missing now. Leave the app, then Claude takes a snapshot and compares it with the baseline. A temperature may come back slightly different because of F to C rounding: look for that.

## C. Charger app (Renogy)

Use the DC Home app (`com.renogy.dchome`), as last time. The charge voltage is now 14.0 V, not 14.2 V.

| # | Item | Now | Do | Still unknown |
|---|---|---|---|---|
| C1 | Main screen | | 30 s, scroll to the end; tap each picture (engine, solar, batteries, charger) | Register behind Total kWh |
| C2 | "..." menu | | Open every item. **Refuse any firmware update. Do not press Clear History.** | Unseen screens |
| C3 | Max Charging Amps | 30 A | Record every choice; 10, back to 30 | Allowed values |
| C4 | Lithium Activation | ON | OFF, ON | Everything |
| C5 | Low Solar Current Shutdown | 7 A | 6, back to 7 | Write frame |
| C6 | Boost Volts in Lithium | 14.0 V | 13.9, back to 14.0; record the lowest and highest offered | Range |
| C7 | Battery Type | Lithium | Select each other type in turn, **User last** | Value of each type; what each one resets |
| C8 | In User: Boost, Float, Equalization Volts | record | each one step down, back | Write frames; ranges |
| C9 | In User: Boost Duration, Equalization Duration, Equalization Interval | record | each one step, back | Write frames; ranges |
| C10 | In User: Over Volts Protection, Low Volts Recover, Warning, Disconnect | record | each one step, back | Write frames; ranges |
| C11 | In User: anything else that became editable | record | one step, back | Completeness |
| C12 | Restore | | Battery Type = Lithium, then Boost Volts = **14.0 V** (Lithium resets it to 14.2 V), then check Lithium Activation is ON (type and voltage changes can flip it), 30 A, 7 A | |

- C7 to C11 are safe only because no charging source is connected.
- If the app stops connecting, the Bluetooth module has hung: unplug it from the charger, plug it back in, reopen the app and carry on.
- [x] (one difference, Equalization Duration: see part E) **Check C:** as Check B, for C1 to C12.

## D. Close

- [x] Stop the recording. Pull a last `adb bugreport`, the recording and any screenshots to `captures/`.
- [x] (only the charger's clock differs; `final.txt`) Claude: final `snapshot --full` compared with the baseline. Expected differences: the charger's clock and live values only. Anything else is reported, and put back only with the owner's yes.
- [ ] Phone: turn off Show taps, Force service discovery, the snoop log and USB debugging. (Owner; Show taps was still on at 13:36.)
- [x] (restarted 13:32) Claude: restart `bluepowmon`, confirm fresh readings from both devices, and note in `bench-status.md` that the held-open connection test restarted.

## E. Finish gate

One row for each setting or action, including any added during the session. The phone is not unplugged until every row has all columns filled, or a written reason why not.

Filled 2026-12-26. Every write below was seen with its reply and put back; the frames are in [app-commands.md](app-commands.md).

| # | Setting | Read address | Write | Encoding, values used | Restored |
|---|---|---|---|---|---|
| B4 | Charge voltage | DP 70 | DP 77 | V x 100; 14.5, 14.6 | yes |
| B5 | Charge current | DP 70 byte 67 (0.1 A) | DP 84 | whole amps + `0x4000`; 209, 210 | yes |
| B6 | Charge high temperature | DP 1 | DP 2 | C x 10 + 2730; 54.4, 55 | yes |
| B7 | Charge low temperature | DP 1 | DP 4 | same; 0.6, 0 | yes |
| B8 | Discharge cut-off | DP 70 | DP 80 | V x 100; 11, 10 | yes |
| B9 | Discharge current | DP 70 byte 76 (0.1 A) | DP 86 | whole amps + `0xC000`; 209, 210 | yes |
| B10 | Discharge high / low temperature | DP 1 | DP 6 / 8 | as B6; 59.4, 60 / -19.4, -20 | yes |
| B11 | Sleep Timeout | DP 50 byte 32 | DP 56 | minutes; 15, 30 | yes |
| B12 | Parallel Mode | DP 70 | DP 71, 72, 77 (OFF also 78) | fixed values, see app-commands | yes |
| B13 | Charge MOS / Discharge MOS | DP 141 byte 15 | DP 130 / 131 | 1 on, 0 off | yes |
| B14 | Restart System | | DP 132 | from the code, not pressed | |
| B15 | Rename | | none | no battery write: the app keeps the name | |
| C3 | Max Charging Amps | `E001` | `E001` | A x 100; 10, 30 | yes |
| C4 | Lithium Activation | `E01B` | `E01B` | 0, 1 | yes |
| C5 | Low Solar Current Shutdown | `E038` | `E038` | A x 100; 6, 7 (0 = off, from the Pi) | yes |
| C6 | Boost Volts | `E008` | `E008` | V x 10; 13.9, 14.0 | yes |
| C7 | Battery Type | `E004` | `E004` | 0 to 4, each selected | yes |
| C8 | Boost / Float / Equalization Volts (User) | `E008` / `E009` / `E007` | same | V x 10 | yes |
| C9 | Boost Duration / Equalization Duration / Interval (User) | `E012` / `E011` / `E013` | same | minutes, minutes, days | see below |
| C10 | Over Volts / Low Volts Recover, Warning, Disconnect (User) | `E005` / `E00B`, `E00C`, `E00D` | same | V x 10 | yes |

Not complete, with the reason:

- **Equalization Duration (`E011`)** was left at 120 min: the app's list offers no 0, and the charger refused 0 from the Pi while in Lithium. It read 0 again after the charger was powered off and on for the solar test, so the final snapshot matches the baseline.
- **Allowed ranges and choice lists** (Sleep Timeout choices, the lowest and highest Boost Volts offered, the Max Charging Amps choices) were not written down. They can be read from the screen recording `captures/session-20261226/part1.mp4`. The app's own ranges from its code are in app-commands.
- **Recover values and delays of the battery's limits** were not changed: the app's Settings page does not show them. Their data points are known from the code only.
- **Alarm history (B2), Total kWh against the app's screen (C1)** were not compared by eye.

## What this session cannot show

These need real conditions, not a phone capture. The app's code should supply the addresses, and the Pi can check them later by reading.

- Total kWh, charging state, input volts and amps, fault bits: need the bench supply. Done 2026-12-26 on the solar input without the app (results in the private bench notes): solar volts and amps matched the supply's settings, the charge current matched the battery's own reading, charging states 0, 2 and 4 were seen. No fault bit was set, so those stay unchecked.
- Heater state and heater limits: need a cold charge, unless the code names them.
- Restore Factory Settings: from the code only. It would not be tested.

## Afterwards

- [x] (2026-12-26; the full list is in app-commands.md, protocols.md points to it) Update `docs/protocols.md` with every row from part E (no serial numbers or addresses).
- [ ] Then plan the read-write feature from that list.
