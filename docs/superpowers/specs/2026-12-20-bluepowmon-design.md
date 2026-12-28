# bluepowmon design

Since this was written, the web page (2026-12-26-web-ui-design.md) and changing charger and battery settings (2026-12-26-mcp-server-design.md) have been added, and the hardening plan (../plans/2026-12-27-hardening.md) changed calibration, the discharge guard and storage. Where they differ from this document, the later documents hold.

Date: 2026-12-20. Status: draft for owner approval. Licence: MIT.

Items marked **(owner)** were decided by the project owner. Items marked **(proposed)** are the
designer's calls and can be changed without discussion if the builder finds a reason.

## 1. Intent

A camper has a WattCycle 12 V 314 Ah self-heating LiFePO4 battery, a Renogy DCC30S DC-DC charger
(alternator and solar) with a BT-2 Bluetooth module, and a 60 A 120 V converter wired directly to the
battery through the panel. The owner wants a small Linux computer in the camper that:

1. watches the battery and charger over Bluetooth LE and tells the owner when anything is wrong or
   heading that way, and
2. keeps the battery at 50-60% charge while the camper is stored (better for cell life than sitting
   at 100% on shore power), and lets it charge fully for travel.

The owner is often not at the camper, and the camper is not always on a network that can reach the
owner's Home Assistant server. So the device must do its whole job alone and report outward when it can.

## 2. Goals, non-goals, anti-goals

**Goals**
- Works standalone: charge control, local alerting and data storage need no network. (owner)
- Storage mode holds 50-60% state of charge; travel mode charges fully; a physical switch selects. (owner)
- Alert on any problem or problematic trend, well before the battery's own cut-offs trip. (owner)
- Alerts take the most reliable path available. (owner)
- Readings reach Home Assistant for long-term history. (owner)
- Lowest reasonable power draw; target board is a Raspberry Pi Zero 2 W. (owner)
- Publishable as open source from the first commit. (owner)

**Non-goals (v1)**
- No control of Discharge MOS, battery restart, factory reset, or any BMS limit.
- No writes to Renogy settings. The driver reads only; the write registers are documented for later.
- No web UI. No support for other batteries or chargers beyond a clean driver boundary.
- No ESP32 port.

**Anti-goals**
- The battery left unable to charge because the monitor failed, hung or lost power.
- So many alerts that real ones get ignored.
- Device identities, credentials or phone captures in the repository.

## 3. Constraints and known facts

- Battery BLE: one connection at a time. While the phone app is connected the battery stops
  advertising and the monitor cannot connect.
- Battery reports state of charge, pack and cell voltages, current in 0.1 A steps, MOS / board / one
  cell temperature, capacity, cycle count, protection / warning / fault flags, and a status byte
  where bit 0x02 = charge MOS on and bit 0x04 = discharge MOS on. It does not report heater state.
- The converter charges the battery directly, so the battery's Charge MOS is the only point where the
  monitor can stop shore-power charging. Renogy settings only affect alternator and solar. (owner)
- Both places the camper is kept have Wi-Fi with internet, and it is normally on shore power while
  stored. (owner)
- Storage temperatures: below 0 C is normal, rarely below -12 C. The battery refuses charge below
  0 C and resumes at 2 C; it has an internal heater.
- Bench hardware now: Raspberry Pi 2 on Ethernet with a Panda PBU40 USB adapter (CSR8510, BT 4.0).
  Final hardware: Pi Zero 2 W (on-board BT 4.2 and Wi-Fi) when it is back in stock.
- Protocol details (frames, registers, tested commands) are in `docs/protocols.md`, to be written
  from the spike notes with identifiers removed.

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | One service on the Pi does polling, charge logic, storage, alerts and forwarding | Works alone; least memory and power; one thing to install. A crash stops everything, covered by a watchdog and an outside dead-man check. |
| B | Pi only relays Bluetooth; Home Assistant automations do the logic | Least code, but nothing controls charging or alerts when Home Assistant is unreachable. Breaks the standalone goal. |
| C | Collector, charge controller, alerter and forwarder as separate programs around a local message broker | Pieces fail independently, but more memory, setup and debugging for two devices, and harder for others to install. |

**Chosen: A (owner).** Device drivers are kept separate from the logic inside the one program, which
keeps most of C's flexibility.

Platform choices already made (owner): Linux, not a microcontroller; our own Renogy Modbus client
instead of the GPL-3 `renogy-bt`; depend on `wattcycle_ble` (MIT) and contribute the write commands
upstream after field time.

## 5. Architecture

One long-running Python (3.11+) asyncio service, run by systemd. (proposed: Python, bleak for BLE,
SQLite for storage, TOML config, `uv` for packaging.)

```
 drivers/wattcycle   drivers/renogy        hardware/panel (switch, lights, buzzer, mute)
        \                 /                          |
         poller  ---> readings ---> store (SQLite)   |
                         |                           |
                 +-------+--------+------------------+
                 |                |                  |
          charge controller    alert engine  --> notifiers: panel, ntfy, Home Assistant
                 |                |
          (writes Charge MOS)     +--> dead-man ping
                         |
                  forwarder --> Home Assistant (MQTT)
```

- **Drivers** expose "read a snapshot" and, for the battery only, "set Charge MOS on/off". They know
  nothing about modes or alerts. Each returns a plain typed reading.
- **Poller** connects, reads, and disconnects each cycle so the phone app can still get in between
  polls. (proposed: every 60 s; every 15 s while a charge-state change is being verified.)
- **Store** keeps every reading locally. (proposed: full detail 90 days, hourly summaries forever.)
- **Charge controller**, **alert engine**, **forwarder** each consume readings and are testable
  without Bluetooth by feeding them recorded or synthetic readings.

## 6. Charge control

**Mode switch** on a GPIO input with pull-up. Switch closed to ground = storage; open = travel. A
broken wire therefore reads as travel, which charges. (proposed wiring; fail-toward-charging is owner.)

**Travel mode:** Charge MOS on, always.

**Storage mode:**
- At or below 50%: want Charge MOS on. At or above 60%: want it off. In between: keep the current state.
- The controller tracks what it last **commanded** separately from what the battery **reports**.
  It writes only when the wanted state differs from the last confirmed command. Never re-send
  unchanged (the BMS may save the setting to permanent memory).
- If the battery reports charge off while "on" is commanded and a battery protection flag is active
  (too cold, over-voltage at full), that is the battery protecting itself: do not re-send, do not
  raise "write not confirmed". Re-check when the flag clears. (proposed)
- If the reported state differs from the command with no protection active, re-send at most 3 times
  (15 s apart), then raise the urgent alert and stop writing until the next mode or band change.
- Entering storage above 60%: Charge MOS off and wait. v1 cannot discharge the battery, and on shore
  power the converter carries the loads, so the level may stay high. See the "above band" warning.
- After turning charging on, expect charge current within 10 minutes. If none, raise the "charging
  wanted but not happening" warning (shore power lost, or battery too cold and heating).
- **Discharge guard:** if discharge exceeds 5 A for 30 s while Charge MOS is off, turn it on (current
  would otherwise flow through the transistors' internal diodes and heat the BMS). Return to normal
  storage logic once discharge has been under 1 A for 10 minutes.
- **Calibration charge (proposed, configurable, default every 120 days):** let the battery charge to
  full once so its charge reading does not drift, then resume the 50-60% band. It starts only when the
  cells are warm enough and the Pi's clock can be trusted.

**Cold rule (owner, overrides everything else in this section):** the Pi never sends "Charge MOS
on" while the cell temperature is below the battery's own charge low-temperature limit, or while the
cell temperature is unknown or older than 5 minutes. The limit is read from the battery's settings
(currently trips at 0 C, recovers at 2 C); the Pi blocks below the trip value and allows again at the
recover value. (owner: the Pi leaves charging alone if it is already on when it gets cold; the
battery's own protection does that, and the heater may need the charge path on.)
- Consequence: if the level reaches 50% during a cold spell with Charge MOS off, the Pi waits. A
  warning is raised when charging is wanted but cold-blocked for 24 hours, and again below 40%.
- Whether the heater can warm the battery with Charge MOS off is an open test (section 14). If it
  cannot, a stored battery only recharges once the weather brings it above the recover temperature.

**Fail toward charging (owner):** applies only when the cold rule allows it.
- Unknown mode, unreadable switch, or state of charge unavailable for 30 minutes: Charge MOS on.
- Clean service stop or shutdown: Charge MOS on before exit (skipped if the cold rule blocks it).
- Sudden death with charging off cannot be handled by the Pi. Mitigations: the dead-man alert, and
  the battery starting from at least 50%.

**Writes allowed:** only the two tested Charge MOS frames. The service refuses any other write.

## 7. Alerts

Tiers (owner): urgent, warning, info. Thresholds live in config; these are defaults (proposed).

**Urgent** (buzzer + red light, loud push, repeats until cleared)
- any protection trip or fault flag from the battery
- state of charge below 15%
- any cell below 3.0 V; any cell above 3.70 V, or above 3.65 V for 10 minutes
- cell temperature above 50 C; MOS temperature above 80 C
- cell temperature below -15 C (discharge cut-off is -20 C)
- no battery data for 2 hours
- Charge MOS write not confirmed after 3 attempts (no protection active)

**Warning** (slow red blink, normal push)
- any warning flag from the battery
- no battery data for 30 minutes
- state of charge below 25%
- cells more than 50 mV apart at rest
- temperature above 45 C, or rising faster than 1 C per minute
- charging wanted but no charge current for 10 minutes
- state of charge falling in storage faster than expected standing drain
- battery switched off its own charge or discharge path (not at our request)
- discharge guard triggered; MOS temperature above 60 C with Charge MOS off
- full capacity dropping over months
- Renogy: fault code present, controller temperature above 60 C, no data for 30 minutes
- Renogy and battery disagree on battery voltage by more than 0.3 V

**Info** (Home Assistant only)
- daily summary; mode changes; Charge MOS changes; each full charge; service start and stop

**Expected states that are not problems (proposed)**
- Charge low-temperature protection while the cell is below 2 C: info only. It is urgent only if it
  persists with the cell above 5 C.
- Over-voltage protection or a cell reaching 3.65 V at the end of a full charge (travel mode or a
  calibration charge): info only. Urgent if a cell exceeds 3.70 V or stays above 3.65 V for 10 minutes.
- "Charging wanted but no current" is raised once per episode, not repeated, and clears when current
  appears or charging is no longer wanted. With `shore_power_in_storage = false` in config it is
  info only and the calibration charge is skipped.
- No battery data: warning at 30 minutes (the phone app may be connected), urgent at 2 hours. Charging
  fails on at 30 minutes regardless.
- In storage, above 65% for 7 days: warning suggesting a manual discharge.

**Behaviour**
- Each alert has a raise condition, a clear condition with hysteresis, and a minimum hold time, so
  values hovering at a threshold do not flap.
- Urgent alerts repeat (proposed: every 30 minutes by push; buzzer in short bursts every minute).
- Alerts raised offline are queued and sent with their original time when a path returns.

**Delivery paths**
1. Panel: always, no network needed. (owner: buzzer and light)
2. ntfy push, direct from the Pi over the internet. (proposed)
3. Home Assistant via MQTT, as a second path.
4. Dead-man: the Pi pings an outside check service every 5 minutes; that service alerts when pings
   stop. (proposed: any URL-ping service, e.g. healthchecks.io; URL in config.)

## 8. Home Assistant

- MQTT with Home Assistant discovery, so sensors appear without manual setup. Reached over Tailscale
  when the Pi is not on the home network.
- Live values only over MQTT. Home Assistant stamps MQTT values with arrival time, so readings taken
  while offline cannot be replayed into its history this way.
- Gaps (proposed, phase 4): backfill hourly statistics through Home Assistant's statistics import;
  full-detail history always remains on the Pi and can be exported as CSV.

## 9. Panel hardware (proposed)

- Storage/travel toggle switch; red LED; green LED; piezo buzzer; momentary mute button. All on GPIO.
- Green: brief blink every few seconds when healthy. Dark panel = monitor dead.
- Mute: silences the buzzer for the current alerts; the light stays until they clear; a new urgent
  alert sounds again.
- Pin numbers in config. A "no panel" setting lets the service run on the bench without it.

## 10. Power and self-recovery

- Fed from the house battery through a fused 12 V to 5 V converter. (proposed)
- systemd restarts the service on exit; service feeds the systemd watchdog; the Pi's hardware
  watchdog reboots a hung system.
- Power tuning on the Zero 2 W: HDMI off, unused cores and peripherals off. Target under 0.5 W.
- Wi-Fi joins any configured network; the service treats the network as optional throughout.

## 11. Configuration and privacy

- One TOML file outside the repo (proposed: `/etc/bluepowmon/config.toml`): device addresses, mode
  thresholds, alert thresholds, GPIO pins, ntfy topic, MQTT address and credentials, dead-man URL.
- The repo ships `config.example.toml` with placeholders only.
- `.gitignore` excludes `captures/`, `vendor-ref/`, `spike/`, local databases and config.
- Docs use placeholder MAC addresses, names and serial numbers.
- README carries a plain warning: this software switches a battery's charging path; no warranty.

## 12. Testing

- Protocol unit tests built from the captured frames (build, CRC, parse) for both drivers.
- Charge controller and alert engine tested with synthetic reading sequences, including every
  fail-toward-charging case and threshold hysteresis.
- Fake drivers for running the whole service on a PC.
- Bench acceptance on the Pi 2: 48 hours with the phone app connecting in between, the Bluetooth
  adapter unplugged and replugged, and the network dropped and restored. A 314 Ah battery will not
  cross a 10% band on the bench in that time, so the storage band is exercised with a test band set
  around the current level (for example on at 60%, off at 61%) or a scheduled toggle a few times a day.
- Bench equipment (owner): the Renogy stays connected to the battery (its idle draw is below the
  battery's 0.1 A current resolution, so it reads 0.0 A); a NOCO 10 A charger with a lithium setting
  supplies charge current (about 3% per hour); a load may be improvised for discharge.
- Unattended Charge MOS writes during the bench test are assumed acceptable to the owner under the
  cold rule; confirm at approval.
- The bench Pi 2 exists (wired Ethernet, SSH) but must be re-provisioned: fresh OS, adapter fitted,
  placed within Bluetooth range of the battery and the BT-2.

## 13. Build order

1. Drivers and poller on the bench Pi 2, logging to SQLite. Read-only.
2. Charge controller with the mode input (a config value until the panel exists) and fail-safes.
3. Alert engine with ntfy and dead-man ping.
4. Home Assistant forwarding; then statistics backfill.
5. Panel hardware and GPIO.
6. Move to the Pi Zero 2 W, power tuning, install in the camper.

## 14. Open questions to settle by test (not blocking the plan)

- Does the Charge MOS setting survive a battery restart or a BMS sleep?
- Does the BMS turn Charge MOS back on by itself under discharge?
- Does status bit 0x02 drop when the BMS blocks charging itself (cold, full), or only on command?
- Does the heater run, and can the battery warm itself, with Charge MOS off? With it on and no charger?
- What does the 30-minute Sleep Timeout do to Bluetooth when the battery is idle?
- Does the NOCO charger (and the converter) resume by itself when Charge MOS goes off and later on?
- Standing drain of the battery plus Pi in storage, to set the "falling too fast" threshold.
- Renogy fault and charging-state register meanings with alternator or solar actually connected.

## 15. Left to the builder

Module layout, library choices beyond those named, database schema, MQTT topic names, exact retry
and timeout values, log format, and the systemd unit details.
