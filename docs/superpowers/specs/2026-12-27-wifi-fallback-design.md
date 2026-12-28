# Wi-Fi fallback and Wi-Fi setup from the page: design

2026-12-27. The owner asked for the Pi to join known Wi-Fi networks and to make its own network when none is in range, said that networks and the related options must be set from the Pi's page because the project is to be shared with others, and chose a second service for it. Everything marked **(builder)** is a choice made while writing this, not something the owner decided.

## Why

On the road there is no home Wi-Fi, so the page and MCP cannot be reached. The owner wants to open the page from a phone anywhere near the camper. Other people who install the project should be able to set up Wi-Fi without SSH and without knowing NetworkManager.

## Goals

- With a saved network in range, the Pi is on it. With none in range, the Pi runs its own hotspot and the page is reachable on it. The hotspot is open (no password) until a password is set.
- When a saved network comes back, the Pi returns to it without anyone doing anything.
- From the page: see the Wi-Fi state, scan, add, change, join and remove networks, set the hotspot name and password, and set the options.
- A mistake made from the page (wrong password, a network on which the Pi cannot be reached) does not lock anyone out: the Pi goes back to where it was.
- The fallback works while the main `bluepowmon` service is stopped, crashed or being upgraded.

## Non-goals

- Enterprise Wi-Fi (802.1X), networks with a sign-in page (captive portal), hidden networks.
- Static addresses, DNS and other IP settings for networks added from the page: they use DHCP. Profiles that already exist (the bench Pi's static address on `HomeNet`) keep their IP settings untouched.
- Ethernet, Bluetooth tethering, mobile modems, VPN.
- A captive portal on the hotspot that opens the page by itself.
- Setting the Wi-Fi country from the page.
- Wi-Fi tools in MCP **(builder)**: passwords would end up in chat transcripts. The page only.
- Systems without NetworkManager. There the Wi-Fi service ends with a clear message and the page says Wi-Fi setup is not available.

## Anti-goals

- Any effect on monitoring and charge control. The main service gets no new rights, no new dependency, and no work in its poll loop. If the Wi-Fi service is absent or broken, the main service runs exactly as now.
- A Wi-Fi password that can be read back: not in a response, a log line, an event, the change list, or the service's own state files.
- A fixed default hotspot password shared by every install.
- A hotspot that keeps knocking a working setup over: a saved network with a wrong password must not take the hotspot down every two minutes.

## Approaches

1. **Everything in the bluepowmon service.** One unit to install. But the process that guards the battery would need rights over the network and would do network work, and with it down there is no fallback.
2. **A second service from the same package for the fallback and all NetworkManager work; the page in the main service gets a Wi-Fi section (chosen by the owner).** The way back in does not depend on the main service. One more unit to install.
3. **An existing tool (comitup, RaspAP, AccessPopup).** Least code. But a second setup page with its own look and rules, behaviour we cannot tune, and one more thing for others to install and trust.

## The parts

```
phone ── page ── bluepowmon (user bluepowmon, as now)
                     │  Unix socket /run/bluepowmon-net/control.sock
                 bluepowmon-net (root, sandboxed) ── nmcli ── NetworkManager
```

### `bluepowmon-net`, the Wi-Fi service

- Started as `bluepowmon net run` from the same package and virtual environment; its own unit `deploy/bluepowmon-net.service`, enabled separately. It imports nothing that needs Bluetooth, the database or the web libraries.
- Runs as root with the same kind of sandbox as the main unit (`ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `NoNewPrivileges`) **(builder)**. Root because NetworkManager then needs no extra permission rules; a dedicated user with a polkit rule is the alternative if the builder finds it as reliable.
- Talks to NetworkManager through `nmcli` in terse mode (`-t`, with its `\:` escaping handled) **(builder)**: no new dependency, and the output can be recorded and replayed in tests. All NetworkManager knowledge sits behind one small interface so that a fake can stand in.
- Saved networks and the hotspot are NetworkManager profiles. Passwords are stored only there (root-only files), and are never put on a command line, where other users of the Pi could see them in the process list. The service's own state (option overrides, the result of the last join) is in `/var/lib/bluepowmon-net` and holds no password.
- It lists and manages every saved Wi-Fi profile on the Pi, also those made by the Raspberry Pi Imager, not only its own. Profiles are shown by network name and identified by UUID. On Trixie the Imager's profiles come from netplan (`netplan-wlan0-<name>`, made again at each boot), so the hardware test checks that change, remove and autoconnect-off on such a profile survive a reboot; if they cannot, the page says the profile is managed by the system and cannot be changed here.
- It answers requests on a Unix socket, `/run/bluepowmon-net/control.sock`, group `bluepowmon`, mode 0660. One JSON line in, one JSON line out **(builder)**. Requests: state, scan, saved networks, add, change, remove, join, keep, set hotspot, options, set option.
- It enforces `allow_changes` itself (see Config). The main service only passes requests on, so a bug in the page cannot get around the switch.
- `bluepowmon net status` prints the state; `sudo bluepowmon net hotspot-password` asks for a hotspot password on the terminal (empty = open). These work without the page, and the second also with `allow_changes` false: that switch is about the page, and whoever has root on the Pi can change the network anyway.

### What it does by itself

Three modes, an option: `auto` (default), `hotspot` (always the hotspot, never join), `off` (leave NetworkManager alone).

In `auto`:

- **Joining.** NetworkManager's own autoconnect is not enough: after a failed handshake (also with a correct password, on a weak signal or while the router restarts) it stops trying that profile until something activates it by hand. So whenever Wi-Fi has no connection, with the hotspot up or not, the service scans every `check_every_s` and activates a saved network it sees.
- **One owner of the radio.** While the hotspot is up, during a join or a scan with the hotspot down, and always in `hotspot` mode, NetworkManager must not pick a profile by itself. The service switches autoconnect off for the Wi-Fi device (or the profiles) for that time and puts it back when it stops, also after a crash (checked at start, and in the unit's stop step). How is the builder's.
- **Hotspot on.** When Wi-Fi has had no connection for `hotspot_after_s` (default 90, also after boot) , the service brings up the hotspot. An Ethernet cable makes no difference: this is about Wi-Fi only.
- **Looking for saved networks.** While the hotspot is up, every `check_every_s` (default 120) it scans. If a saved network with autoconnect on is seen, it takes the hotspot down and joins it, when either no device is connected to the hotspot, or the network has been seen at every check for `switch_with_clients_min` minutes (default 30; 0 = never). The second rule is there because alerts need the internet and a phone left on the hotspot must not hold the Pi there for ever. The page also shows "HomeNet is in range" with a Switch now button.
- **A join that fails** (not connected with an address within 90 s; NetworkManager's own DHCP wait is 45 s) puts the hotspot back. The reason is reported as "could not join: password refused or signal too weak", because NetworkManager cannot tell the two apart. That network is then not tried again for 5 minutes, doubling up to 1 hour, until a join succeeds or its password is changed.
- **Connection lost** while on a network: back to the start, so after `hotspot_after_s` the hotspot comes up.

The hotspot profile: open by default (the owner's decision), or WPA2 once a password of 8 to 63 characters is set; 2.4 GHz, NetworkManager's shared mode, so the Pi is `10.42.0.1` and hands out addresses. Default name: the Pi's hostname. The profile has autoconnect off; only this service brings it up, so the two never race.

If the radio is blocked (no Wi-Fi country set), neither joining nor the hotspot works; the state says so and the page shows how to set the country.

To be found out on the hardware **(builder)**: whether phones can join the hotspot with NetworkManager's default setting for protected management frames (try with it disabled if not); and whether the radio scans while it is a hotspot. The Zero 2 W's is expected to. If an adapter refuses, the service takes the hotspot down for one scan, only while no device is connected.

### Joining from the page, and keeping

The Pi has one radio. To try a network it must leave the hotspot (or the network it is on), which cuts off the phone that asked. So:

1. The page says what is about to happen and at which address the Pi will be afterwards (`http://<hostname>.local:8765/`).
2. The service answers the request, waits 3 s, then tries the join.
3. **Failed:** it goes back to where it was (hotspot or previous network). The page, once reconnected, shows why.
4. **Joined:** a network that is new, or whose password was just changed, is **on trial** for `keep_within_s` (default 300). The page, reached over the new network, shows "Keep this network?" with a Keep button. Keep ends the trial and turns autoconnect on for it. Keep counts only when the request came in over Wi-Fi (the main service passes the caller's address on; one that arrived by Ethernet proves nothing).
5. **Not kept in time:** the service goes back to where it was and leaves the network saved with autoconnect off, with the note "joined, but nobody confirmed". This covers campground Wi-Fi that isolates devices from each other or wants a sign-in: the join works but the Pi cannot be reached, and without this the Pi would stay there, unreachable.

A network that was kept before gets no trial: Join and Switch now either work or go back, and never change its autoconnect.

A network added while it is out of range is saved with autoconnect on and no trial. This is how a home network is entered in advance.

### Other changes that can cut the page off

- Removing or changing the network the page is being used over: a warning first.
- Hotspot name or password changed while a device is on the hotspot: the service answers, waits 3 s, then restarts the hotspot. The page says beforehand that the phone must join again.
- Mode `off`: the hotspot goes down and NetworkManager's autoconnect is put back. A warning first if the page is being used over the hotspot.

### The page

A Wi-Fi part under Settings **(builder: its place)**, built like the rest (Preact, no build step), also on a phone.

```
Wi-Fi
  Connected to  HomeNet   signal 71%   192.0.2.31   camperpi.local
  [ or: Hotspot "camperpi" is on, 1 device connected. HomeNet is in range.  (Switch now) ]

Saved networks
  HomeNet            in range   joins by itself   (Join) (Change) (Remove)
  Storage-yard    not seen   joins by itself   (Change) (Remove)
  (Add a network)  → list from a scan, or type the name; password; Save / Save and join

Hotspot
  Name  camperpi     Password  set   (Change) (Remove)
  [ or: Open: anyone nearby can join it and use this page.  (Set password) ]

Options
  Mode  auto / hotspot only / off
  Start the hotspot after          90 s without Wi-Fi
  Look for saved networks every    120 s
  Leave the hotspot with devices connected after   30 min
  Time to confirm a new network    300 s
  Wi-Fi country   US   (shown only)
```

- With `allow_changes` false everything is shown and nothing can be changed; the page says which line in the config file turns it on.
- With the Wi-Fi service not running, the part shows only that, and how to start it.
- Password fields are write-only. A saved password is never sent to the page.
- `bluepowmon demo` shows the part with made-up networks, so it can be seen without a Pi.

### Main service side

- A small client module for the socket and routes under `/api/wifi/...` in `web.py`, behind the same `Guard` and token as the rest of `/api`. The routes do not go through propose/apply: a proposal would have to hold the password, and the old → new sheet does not fit. The page has its own confirm step for join, remove and hotspot changes.
- Each change made from the page is written to the events list as a note (which network, what was done, never a password) **(builder)**.
- The main unit file does not change, apart from what the socket needs if the sandbox turns out to block it. Socket calls have a short timeout and run outside the poll loop.

### Config

Both services read `/etc/bluepowmon/config.toml`. New section:

```toml
[wifi]
# true = networks, the hotspot and these options can be changed from the page.
# Anyone who can reach the page can then move the Pi to another network.
# Set to false once Wi-Fi is set up if you do not want that.
allow_changes = true
interface = ""        # "" = the first Wi-Fi device
mode = "auto"
hotspot_name = ""     # "" = the hostname
hotspot_after_s = 90
check_every_s = 120
switch_with_clients_min = 30
keep_within_s = 300
```

- **A mistake in the file must not take both services down.** The Wi-Fi service reads only `[wifi]`. If that section is wrong, or the file cannot be read at all, it runs on the defaults, but with changes off, and says so in its log and its state. The main service accepts a `[wifi]` section and does not check what is in it, so a typo there cannot stop monitoring.
- `allow_changes` and `interface` are file-only. The others can be changed from the page; such a change is kept by the Wi-Fi service as an override over the file, the way `options.py` does for the main service.
- The hotspot password is not in the file. There is none until one is set from the page or with `bluepowmon net hotspot-password`; removing it makes the hotspot open again.
- **Wi-Fi country** is shown from what the system reports, with a line on how to set it (`sudo raspi-config`). It cannot be set from the page: on Raspberry Pi OS that means editing the kernel command line on the boot partition, which the sandbox rightly forbids.

### First set-up (decided by the owner: on by default)

- `allow_changes` is true when the file does not say otherwise, so Wi-Fi can be set up from the page straight after install. The example config carries the warning and shows how to switch it off.
- The hotspot needs no set-up: it is open until someone sets a password. So a fresh install has the fallback working and everything else can be done from the page.

## Security

- The hotspot is open by default (the owner's decision, for an easy start). With an open hotspot and no token, anyone within Wi-Fi range of the camper can join, read the data, change options and Wi-Fi, and with `allow_writes = true` change device settings and cut the battery's output. The page shows this as a warning on the Wi-Fi part while both are so, the service logs it at start, and the docs and example config say it next to `allow_writes`. Setting a hotspot password (8 to 63 characters) or a token closes it.
- `allow_changes` is on by default (the owner's decision, so that others can set up Wi-Fi without SSH). With it on and no token, anyone on the same network can move the Pi to another network or change the hotspot password. The example config and the docs say so in the same words as for `allow_writes`.
- The host rules need no change: `10.42.0.1` is an address and `<hostname>.local` is a local name.

## Testing

- pytest, no hardware: the fallback logic against a fake NetworkManager and a fake clock (every rule under "What it does by itself" and "Joining from the page"); `nmcli` parsing against output recorded on a real Pi, with awkward names (colons, quotes, spaces, non-ASCII); the socket requests; `allow_changes` enforced in the Wi-Fi service; no password in any response, log line, state file or event; the web routes against a fake Wi-Fi service, and with none running; the new unit file, in `tests/test_deploy.py`.
- The tests must run on Windows too (the owner develops there). Socket tests that need Unix sockets are skipped there and run in CI.
- On hardware, with the owner, before calling it done. The Zero 2 W is the target; on the bench Pi 2 the Realtek USB adapter may not work as a hotspot, and that is noted, not fixed.
  1. Out of range of every saved network: hotspot within about two minutes, page opens on a phone.
  2. Saved network back: the Pi returns to it.
  3. Wrong password from the page: back on the hotspot, reason shown. Then the right password: joined, although NetworkManager had given up on the profile.
  4. A good network joined and not kept: back on the hotspot after the time.
  5. Battery and charger polls keep working while the hotspot is up (the Zero 2 W's Wi-Fi and Bluetooth share one radio).
  6. Power draw with the hotspot up, measured: a hotspot keeps the radio awake, and low draw matters to the owner.
- The bench Pi is reached over Wi-Fi. Hardware tests on it are done with the Ethernet cable in, so a mistake does not cut it off.

## Docs

`docs/wifi.md` (what it does, install, the page, phone notes such as Android asking whether to stay on a network without internet); install steps in `docs/bench-setup.md`; `config.example.toml`; README; and the "separate, later piece of work" lines in `docs/web-ui.md` and the web UI design.

## Left to the builder

The socket message shapes; route names; module and file layout; how the state is kept; how connected hotspot devices are counted (`iw` station list or the address leases); the exact `nmcli` calls; channel choice; wording and look of the page; which packages the install step must name (`dnsmasq-base`, `iw`) after checking a fresh Raspberry Pi OS Lite.

## Decided by the owner

1. Known networks first, own hotspot when none is in range, back by itself when one returns.
2. Networks and the related options are set and updated from the Pi's page, because the project will be shared.
3. A second service does the fallback (approach 2).
4. Changes from the page are allowed by default. Design approved 2026-12-27.
5. The hotspot is open by default; a password is an option set from the page.
