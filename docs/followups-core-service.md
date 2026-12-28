# Core service: deferred follow-ups (from SDD reviews, 2026-12-20)

Minor findings deferred during Tasks 1-8 reviews; the final review triaged them as safe to leave until after Task 9 unless noted.

- Parked (minor, T2): implausible sensor dropped from min (spec: battery has one cell sensor, so mostly moot).
- Task 3: minor (deferred): late notification; shared _Rx buffer across requests — late chunk could land in next request's buffer (CRC check would reject it).
- Task 5: minor (deferred): typing of _mode/reading narrowing.
- Task 6: minor (deferred): callable tier fixed at raise; alerts.py is long (~980 lines).
- Task 8: minor (deferred, flag for final review): dry-run still emits charge_*_sent / write_failed INFO notes (brief: "without raising alerts"); restart test can't distinguish restore vs no restore; Focus 1 only tested from cold start.

## Plan
The full review of 2026-12-20 turned these items and its own findings into a plan: docs/superpowers/plans/2026-12-20-bluepowmon-review-fixes.md. Phase A (Tasks 1-6) comes before Task 9 step 5; Phase B before the camper install. Items it does not take up are listed at its end and stay here.

## Open from the bench and the reviews
- Real 0x86 error frame passes CRC (else rejected writes fall back to undelivered retry every 15 s).
- Open: the top-of-charge spread was about 240 mV (one cell at the 3.65 V limit while another was at 3.40 V). The battery does balance, passively, without setting any flag; the INFO `balancing` alert now shows when (see protocols.md 1.5a). Watch the spread over the next few full charges; if it stays near 200 mV or more, take the logs to WattCycle.
- Open: when Charge MOS comes back on after a full-charge cutoff. On 2026-12-21 it was back on between 17:23 and 18:11 (logger gap), almost 8 hours after the 10:32 cutoff, with the highest cell still at about 3.42 V, not the 3.35 V cell over-voltage recover value. Balancing stopped at the same time. See the private bench notes (`docs/bench-status.md`, not in the repo).
- An abandoned (timed-out) driver call whose disconnect is still hung can overlap the next call's connect on the same adapter (drivers build a new client per call, no lock): watch for this on the Pi.
- The cold-protection escalation timer (`_cold_warm_since` in alerts.py) counts time across missed polls, so after a gap it can escalate slightly early (errs toward alerting).
- Open (full-capture bench): battery DP 70 bytes from offset 60 (current limit flag fields, possibly heater thresholds) and the three bytes `0a 64 00` after each item are not decoded.
- Open from the final reviews (2026-12-28):
  - Cold rule: if the battery's limits are changed twice with another app between two reads by the service while the battery is latched, ON can go out between the present trip and recover values (never below trip). Comparing the coldest reading with the new recover value instead of the new trip value would close part of it, at the cost of more holds.
  - The rule "no reboot within 2 hours of hearing a device" is not carried over a restart of the service.
  - A lasting silence sends 48 urgent messages a day for each battery. A battery last read with Charge MOS off is never asked less often.
  - If the backup folder is away (a stick that is not plugged in), a missing database still looks like a first start. The fault for a lost saved mode ends when another option is saved and the service restarts.
  - Only the first failing stage of the service is reported. MCP or the page being off is only in the log. Some messages name full file paths.
  - `GET /api/wifi` has no limit on requests in progress. `keep` takes no lock, so in `_resume_trial` it can land during an await and autoconnect is switched off again although `keep` answered ok. A page loaded while the Wi-Fi service is briefly down asks again after 5 minutes, which can miss the Keep banner.
  - No JavaScript tests: the page is checked by hand in the demo.
  - There is no `import` command. Old readings were put into the Pi's database once with a script that uses `Store.add_battery` and `Store.add_charger`.
  - Design: keep the mode, options, cold latch and limits in one small file that is written atomically, with the database as history only. All four reviewers found the present two places to be the cause of most remaining edge cases.

## Hardware tests still to do

Nothing in the hardening plan (docs/superpowers/plans/2026-12-27-hardening.md) has been tried on hardware.

- A 48-hour run with real writes on the Zero 2 W.
- What the battery's heater does with Charge MOS off.
- Wi-Fi and Bluetooth sharing one radio on the Zero 2 W, and what the adapter power cycles do to Wi-Fi.
- Releasing a connection left over after the service was killed, and switching the adapter off and on. The D-Bus calls behind both (`GetManagedObjects`, `Device1.Disconnect`, `Properties.Set`) from inside the sandboxed unit, with the system bus policy.
- The polkit rule, with `recovery_command` and `reboot_command` run from the sandboxed unit.
- A BlueZ that hangs inside a read: a read that times out counts as "heard", so it never leads to a reboot of the Pi.
- A real power-pull test of the durable writes and of the folder sync.
- The SQLite version of the Pi's system.
- Backup and restore times on the SD card, and the worst time of a synced write while a 1 GB backup runs.
- How long the hourly catch-up, the removal of old readings and the long charts take on the Pi.
- The clock the Pi has at boot (no real-time clock): whether the system restores a saved time at boot (fake-hwclock).
- The page: what gzip costs on the Pi, and how it behaves over a slow real radio link.
- The adapter after it was switched off and on, and after `bluetooth.service` was restarted, with the service running on in the same process: scan, connect, and a charger with `hold_open`.
- More than one connection while a scan runs.
- The limit of 10 s for a connect with a weak signal, and the copied connect.
- How often BlueZ reports the same neighbour again during a long scan: what was heard counts for 5 minutes.
- A call that timed out and whose disconnect still runs when the next connect begins.
- SIGTERM with a stuck adapter: how long stopping takes, the requests for more time, and "charge on" for the warm batteries. Also during a reboot that the service has started.
- The upgrade itself, with the real database and config, and going back.
- The charge for a low cell, the discharge guard and the cold hold on a real battery.
- ntfy and the dead-man service for real, with Wi-Fi off for some hours.
- The lock file (`snapshot` while the service runs), `restore` as root, and a backup stick that is unplugged.
- How long the largest history request takes on a Pi Zero 2 W, and whether it holds up the service.
- The memory limit: that the memory controller can be switched on, and what the service uses on the Pi, also during a backup.
