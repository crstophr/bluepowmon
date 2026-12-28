# Wi-Fi

A second service keeps the Pi reachable over Wi-Fi, so that the [web page](web-ui.md) can be opened at home and on the road.

- With a saved network in range, the Pi joins it.
- With none in range, the Pi makes its own network, the hotspot.
- When a saved network comes back, the Pi returns to it by itself.
- Networks, the hotspot and the options are set up on the page, under Settings.
- A new network that you join from the page is dropped again unless you confirm that you can still reach the Pi.
- It works while the main `bluepowmon` service is stopped. The page itself needs the main service.

The hotspot is open, without a password, until you set one. Read [Who can use it](#who-can-use-it) first.

## Status

The tests run against a made-up NetworkManager. **Not yet run on a Pi:**

- the hotspot itself
- the return to a saved network
- Bluetooth polling while the hotspot is up

**With a network cable or a modem on the Pi, the hotspot shares that connection.** While it is open, strangers nearby can use the internet through it and reach the devices on that network. Set a hotspot password before you leave a cable in: see [Who can use it](#who-can-use-it).

Also not tried: whether changing or removing a network that Raspberry Pi Imager made survives a reboot. If the system refuses a change to such a network, the page says that the system manages it.

The target board is the Pi Zero 2 W. The Realtek RTL8821CU USB adapter of the Pi 2 used for bench tests may not work as a hotspot.

## Install

You need a Raspberry Pi with Wi-Fi, and bluepowmon installed as in [bench-setup.md](bench-setup.md). The service uses NetworkManager, which Raspberry Pi OS has used since Bookworm. If you reach the Pi over Wi-Fi only, have a keyboard or a network cable ready the first time.

Install the packages and the unit:

```
sudo apt install -y network-manager dnsmasq-base iw
sudo cp /opt/bluepowmon/deploy/bluepowmon-net.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bluepowmon-net
journalctl -u bluepowmon-net -f
```

**Another interface than `wlan0`:** if you set `interface` under `[wifi]`, also change `wlan0` in the `ExecStopPost` line of `/etc/systemd/system/bluepowmon-net.service`, then run `sudo systemctl daemon-reload`.

**Wi-Fi country:** without one the radio is blocked, and neither joining nor the hotspot works. Set it with `sudo raspi-config`, under Localisation Options, WLAN Country. The page shows the country and cannot set it.

**Upgrading** from a version without this feature, in this order:

1. Upgrade bluepowmon itself, following all the steps under [Upgrading](../README.md#upgrading) in the README. They stop the main service, run `uv sync` (needed, because the `bluepowmon` command itself changed) and start it again. Without that new start, the page has no Wi-Fi part.
2. Install the packages and the unit as above.

## Who can use it

**The hotspot is open by default. With an open hotspot and no token, everyone within Wi-Fi range can join it and do everything the page does.** They can read your data, change options and Wi-Fi, and with `allow_writes = true` change battery and charger settings and cut the battery's output. The confirmation on the page does not protect against this, because another program can leave it out.

**So set a hotspot password first**, of 8 to 63 characters, before you use the page on the hotspot. Do it over SSH, from a network you trust or over a cable:

```
sudo /opt/bluepowmon/.venv/bin/bluepowmon net hotspot-password
```

You can also set it on the page, under Settings, Wi-Fi, Hotspot. Do that from a network you trust, not on the open hotspot.

**A token alone is not enough.** The page is plain HTTP, without encryption. On an open hotspot anyone in range can read what your browser sends: the token, the password of a Wi-Fi network that you add, and the new hotspot password as you set it. Whoever has read the token can use the page. With a hotspot password, the radio link is encrypted. A `token` under `[server]` is still useful on top of that, against others on your own network: see [who can use the page](web-ui.md#who-can-use-it).

**The hotspot shares the Pi's other connections.** If a network cable or a mobile modem is attached, everyone on the hotspot can use its internet connection and reach the devices on that network, such as your router or a file server. They can also reach SSH on the Pi, with or without a cable. The token does not change that. Set a hotspot password before you leave a cable in.

**Changes are allowed by default** (`allow_changes = true`). With that and no token, anyone on the same network can move the Pi to another network or change the hotspot password. They can also set the mode to `off` and remove the saved networks. The Pi then has no Wi-Fi at all, and stays offline until you reach it over a network cable or with a keyboard: see [Options](#options) for the way back. To switch changes off once Wi-Fi is set up, set `allow_changes = false` under `[wifi]` in the config file. Add the `[wifi]` section only if the file does not have it yet: a second one is a TOML error. Then restart the Wi-Fi service:

```
sudo systemctl restart bluepowmon-net
```

The page then shows everything and changes nothing. The `hotspot-password` command still works.

## Opening the page

| The Pi is | Address |
|---|---|
| on its hotspot | `http://10.42.0.1:8765/` |
| on a network | `http://<hostname>.local:8765/`, or its IP address |

The hotspot is named like the Pi's hostname unless you give it another name. It is a 2.4 GHz network.

Android and iOS notice that the hotspot has no internet and ask whether to stay on it. Stay, or the phone uses mobile data and the page does not open.

## On the page

The Wi-Fi part is under Settings.

| Part | Does |
|---|---|
| At the top | What Wi-Fi is doing, the signal and addresses, why the last join failed, and "Switch now" for a saved network in range while the hotspot is on |
| Saved networks | Every Wi-Fi network saved on the Pi, also those made when it was set up. **Join**, **Change** (password, "Joins automatically") and **Remove** |
| Add a network | **Scan** or type the name, then **Save** or **Save and join** |
| Hotspot | Its name and password |
| Options | See [Options](#options), and the Wi-Fi country |

A password is never sent back to the page. To add your home network before you get there, use **Save**. If the network is in range at that moment, the Pi saves it but does not join it by itself, because it would then join without the [time limit](#joining-a-new-network) that protects you. Press **Join** and then **Keep**. The page asks before a change that can cut it off. Each change made on the page is listed under Events, without passwords.

At most 10 changes to networks, the hotspot and options can be made on the page in 10 minutes. This limit is separate from the one for [battery and charger changes](mcp.md#how-a-change-is-made), and **Join** and **Keep** do not count. At most 3 Wi-Fi requests can be in progress at once, and more are refused as busy. **Keep** is never refused for either reason. The `hotspot-password` command has no limit.

## How it behaves

**Without a network.** When there has been no connection for 90 seconds (`hotspot_after_s`), also after a start, the hotspot comes up. A network cable makes no difference: this is about Wi-Fi only. A hotspot that cannot start is tried again once a minute.

**Returning.** While the hotspot is up, the Pi scans for saved networks every 2 minutes (`check_every_s`). It leaves the hotspot for a saved network that joins by itself:

- at once, if no device is connected to the hotspot
- with devices connected, only after the network has been seen at every scan for 30 minutes (`switch_with_clients_min`, 0 = never). "Switch now" does it at once.

Some adapters cannot scan while they are a hotspot. The hotspot is then taken down for the scan, but only while no device is connected.

**A join that fails.** A network that is not connected with an address within 90 seconds has failed, and the Pi goes back to where it was. A wrong password and a weak signal give the same message. A join counts as good only after the connection has held for `hotspot_after_s`. A network that fails or keeps dropping is tried less and less often by itself: after 5 minutes, then doubling up to 1 hour. After a failed join, the next look is a full `check_every_s` later, so the hotspot stays up in between.

**When you stop the Wi-Fi service,** a hotspot that is up stays up, and nothing returns the Pi to a saved network. Start the service again:

```
sudo systemctl start bluepowmon-net
```

Or take the hotspot down. NetworkManager then joins a saved network by itself, if one is in range. If you are connected over the hotspot, this cuts you off:

```
sudo nmcli connection down bluepowmon-hotspot
```

## Joining a new network

The Pi has one radio, so to try a network it must leave the one it is on, and your phone with it.

1. Press **Save and join**. The page says where it will be afterwards.
2. The Pi waits 3 seconds, then joins. If that fails, it goes back, and the page shows why.
3. Join your phone to the same network and open `http://<hostname>.local:8765/`.
4. Press **Keep** within 5 minutes (`keep_within_s`). The question is at the top of every screen of the page. The network then joins by itself from now on.

Without **Keep**, the Pi goes back to where it was. The network stays saved, but does not join by itself, and the page says "joined, but nobody confirmed".

This is for the campground case: Wi-Fi with a sign-in page, or that keeps devices apart. The join works, but you cannot reach the Pi. Without the time limit it would stay there.

- Keep counts only if you opened the page at the Pi's Wi-Fi address, from a device in the same IPv4 network, also a wired computer there. The page opened over a cable on the Pi, a VPN or a different subnet does not count. With a cable in the Pi, `<hostname>.local` can lead to the cable: use the Pi's Wi-Fi address then.
- Only a network added with **Save and join** is on trial, and one that was never kept and has "Joins automatically" off, such as one that was in range when you pressed **Save**. **Join** on a network that joins by itself has no trial. Neither has a network whose password you change while it joins by itself.
- If the Wi-Fi service restarts during a trial, the time to confirm starts again.

## Options

In the config file they are under `[wifi]`. All but `allow_changes` and `interface` can also be changed on the page. A change made on the page is stored in `/var/lib/bluepowmon-net` and wins over the file.

| Key | Default | Values | Means |
|---|---|---|---|
| `allow_changes` | `true` | true, false | Networks, the hotspot and options can be changed on the page. File only |
| `interface` | `""` | a device name | The Wi-Fi device, `""` = the first one. File only |
| `mode` | `"auto"` | auto, hotspot, off | `auto` = saved networks, else the hotspot. `hotspot` = always the hotspot, never join. `off` = no hotspot, leave Wi-Fi alone |
| `hotspot_name` | `""` | up to 32 bytes | `""` = the hostname |
| `hotspot_after_s` | 90 | 30 to 3600 s | Time without Wi-Fi before the hotspot starts. Also how long a connection must hold to count |
| `check_every_s` | 120 | 30 to 3600 s | Time between looks for saved networks |
| `switch_with_clients_min` | 30 | 0 to 1440 min | How long a network is seen before the Pi leaves a hotspot that devices are on. 0 = never |
| `keep_within_s` | 300 | 60 to 3600 s | Time to press Keep |

The hotspot password is not in the config file. It is set on the page or with the command. To make the hotspot open again, remove it on the page or run:

```
sudo /opt/bluepowmon/.venv/bin/bluepowmon net hotspot-password --remove
```

The config file must be valid TOML as a whole. A wrong key or value in `[wifi]` cannot stop the main service: the Wi-Fi service runs on its defaults with changes off, and says so in its log and on the page. A syntax error anywhere in the file stops the main service, as before.

To drop all options changed on the page and go back to the file, for example after switching the mode to `off`:

```
sudo rm /var/lib/bluepowmon-net/options.json
sudo systemctl restart bluepowmon-net
```

## On the command line

The command is not on sudo's path, so give the full path. Neither command needs `--config`.

```
sudo /opt/bluepowmon/.venv/bin/bluepowmon net status
sudo /opt/bluepowmon/.venv/bin/bluepowmon net hotspot-password
```

`net status` prints what Wi-Fi is doing and the saved networks. The log is in `journalctl -u bluepowmon-net`.

## Not supported

- Enterprise Wi-Fi (user name and password, 802.1X)
- Networks with a sign-in page
- Hidden networks
- Setting a static address or DNS on the page. Networks added there use DHCP, and networks already saved keep their settings
- Ethernet, mobile modems, Bluetooth tethering, VPN
- Systems without NetworkManager
- Wi-Fi setup through [MCP](mcp.md)

**WPA3 only:** such a network is added correctly if it is in range at that moment. One saved while out of range is stored as WPA2 and may not join. Add it when it is in range.
