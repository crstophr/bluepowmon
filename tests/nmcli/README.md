# Recorded output of NetworkManager

Recorded 2026-12-27 on the bench Pi: Raspberry Pi 2 Model B Rev 1.1, Raspbian GNU/Linux 13 (trixie),
32-bit, NetworkManager 1.52.1, Realtek RTL8821CU USB Wi-Fi adapter as `wlan0`, connected to `HomeNet`.
The commands are in the plan (`docs/superpowers/plans/2026-12-27-wifi-fallback.md`, Task 1). All were
read-only; none used `--show-secrets`.

What was learned while recording:

- `nmcli device wifi list --rescan yes` returns only the network in use for a normal user. The
  full list here was recorded with `sudo`.
- `iw` is in `/usr/sbin`, which is not in a normal user's `PATH`.
- `iw dev wlan0 station dump` lists the access point while the Pi is a client (`stations.txt`).
  In hotspot mode it lists the connected devices; that has not been recorded yet.
- The Wi-Fi profile made when the Pi was set up is a plain NetworkManager file
  (`/etc/NetworkManager/system-connections/HomeNet.nmconnection`); only Ethernet came from netplan.

Replaced by hand: MAC addresses (`AA:BB:CC:00:00:01`), IP addresses, the UUIDs of the
connections, the name of the Pi's own network (`HomeNet`) and those of the neighbours'
networks (`Neighbour-N`). The escaping is as nmcli wrote it.

`wifi_list_odd.txt` is `wifi_list.txt` plus rows written by hand, escaped the way `nmcli -t`
does (`\:` for a colon, `\\` for a backslash): a colon, a backslash, a leading space, a quote,
non-ASCII, a 32-byte name, a hidden network (empty name), one name twice, and an open network.
