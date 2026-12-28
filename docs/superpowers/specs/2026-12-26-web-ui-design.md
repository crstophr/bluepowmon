# Web UI: design

2026-12-26. The owner asked for the UI, said what it is for, chose the hotspot fallback, said the four mocked-up screens look good, and approved this design with the three decisions at the end. Everything marked **(builder)** is a choice made while writing this, not something the owner decided.

## Why

The owner wants a second way in, next to the phone apps, the alerts and MCP: open a page from a phone or laptop, mostly while camping, to see how things are doing, look at history, and adjust a setting. It is not meant to do more than the rest of the project does.

## Goals

- One page, served by the Pi, that works on a phone and on a laptop.
- Any number of batteries and chargers. A device added in the config file shows up without UI changes; a new driver gets its values, charts and settings form from what the driver declares.
- Everything the service captures can be seen live and charted over time.
- Every setting MCP can change can be changed here, under the same rules.
- Works with no internet: nothing is fetched from outside the Pi.

## Non-goals

- Doing anything MCP cannot. The two are faces on one control layer.
- Adding, removing or renaming devices, `allow_writes`, addresses, notification URLs, tokens: these stay in the config file.
- An installable phone app, offline viewing while disconnected from the Pi, push notifications from the page (ntfy does that).
- TLS, user accounts, a public address.

## Anti-goals

- A second path to the devices. The page must never reach a driver except through `ControlApi`, so the cold rule, value ranges, `allow_writes`, the per-device locks and the change log cannot be bypassed.
- Anything that can harm monitoring or charge control: a slow chart query, a hung browser or a crash in the web code must not delay a poll.
- A build step. Nobody needs Node to run or change it, on the Pi or elsewhere.
- Noticeable load on a Pi Zero 2 W or the bench Pi 2 while nobody has the page open.

## Depends on

- Branch `mcp-server` through its plan's Task 8 (`docs/superpowers/plans/2026-12-26-mcp-server.md`): `ControlApi`, `Guard`, the uvicorn listener, `Setting`, propose/apply, `history.py`, events and changes. That plan's Task 6a also merges branch `multi-device` (named devices).
- Do not start building until that is merged. Until then the names below (`ControlApi.status`, `Guard`, `McpConfig`) are taken from that plan and may shift; follow what was merged.

## Approaches

**Where it runs**

1. **Inside the service, on the listener the MCP work adds (chosen).** Static files and a JSON interface next to `/mcp`, same port, same guard. Nothing new to install or supervise.
2. **The page speaks MCP to `/mcp`.** Least server code, but the tools are shaped and worded for LLMs; chart data would be clumsy and tool wording changes would break the page.
3. **A separate web process.** Only the service holds the Bluetooth connections, so it could show history but neither read live nor write.

**What the page is made of**

1. **Hand-written, no build step, small libraries kept in the repo (chosen).** Plain ES modules. Preact with htm for the screens and uPlot for charts, all MIT, well under 100 KB together **(builder: the libraries; swap for equivalents if a current version no longer works without a build)**.
2. **A built app (React or Svelte plus a bundler).** Needs Node for anyone changing it, and built files committed or built in CI. Too much for four screens.
3. **Pages rendered on the Pi (templates plus htmx).** Charts need JavaScript anyway, and the Pi works for every tap.

The owner left these choices to the builder; both picks are mine.

## What the owner sees

Mockup: `.superpowers/brainstorm/1717-1798327341/content/screens.html` (not committed; layout only, colours not final).

- **Overview.** One card per battery: charge %, volts, amps (signed, charging positive), watts in or out, cell temperature, age of the reading, a 24 h charge line, a one-line state, and its mode (mode is per battery since the multi-device work). Chargers linked to a battery sit inside its card with state and input watts per source; unlinked chargers get their own card. Active alerts on top.
- **Mode switch (owner).** Each controllable battery's card carries a storage / travel switch. Using it goes through the same confirm step as any other change.
- **What the mockup showed beyond that (builder).** Watts are in: volts times amps, as a computed field (see History of everything), so they can be charted too. Balancing is shown through the existing `balancing` alert, not a new value. Service uptime is shown if status already carries it. "Full in about 7 h" and "about 3 days left" are in, see the owner's decisions below.
- **Device.** Four parts: Live (every decoded value, grouped; cells as bars with spread; switch states; protection flags; small charts that open full size), Charts, Settings, Events.
- **History.** Any values from any devices on one chart; ranges 1 h, 6 h, 24 h, 7 d, 30 d, all; drag to read a point, zoom re-queries at finer grain. Line is the average, a band shows min to max. Alerts are marks on the time axis.
- **Settings.** Device settings from the driver's `settings`, then the device's options (mode, charging, charge thresholds, alert thresholds), then service options. A setting that does not apply now (wrong battery type) is shown greyed with the reason. With `allow_writes` false, device settings are read-only and say why.
- **Events.** Alerts, notes and applied changes, newest first, filter by device.
- Phone: bottom tab bar (Overview, Devices, History, Settings). Laptop: the same in a left menu plus Events, cards in a grid. One layout that reflows, not two code paths.
- Dark and light follow the device **(builder)**. Temperatures can be shown in C or F, chosen in the page and remembered in the browser; the API stays in C **(builder)**. Times are shown in the browser's local time.

### Changing something

One change at a time, as the owner saw in the mockup:

1. Pick a value within the declared range, step or choices. The page calls propose.
2. A sheet shows old → new and every warning from the proposal. Buttons: Cancel, and one named for what happens ("Write to charger", "Save option").
3. Apply. The sheet shows the result from the read-back (`confirmed`, `not_changed`, `unverified`, `refused`), the detail text, and other settings that moved.

Warnings for the dangerous ones (battery `discharge` off, `discharge_current_limit`, charger `user` type) need a second, explicit tick before the apply button works **(builder)**.

## Server side

- New module (for example `web.py`) builds an ASGI app with the JSON routes and static files. The listener serves `/mcp` and the web app from one port under one `Guard`. The module with the listener stops being MCP-only; how the two apps are mounted is the builder's.
- Routes are thin calls into `ControlApi`. No route touches `Service`, `Store` or a driver itself. `ApiError` becomes a 4xx with its message; anything else is logged and answered as 500 without detail.
- Suggested routes (names are the builder's): status; refresh a device; history; events; device settings; options; propose; apply; changes; and a catalogue of devices with their kinds, links, fields and settings declarations.
- **Guard and the token.** A browser cannot send a bearer token when it first loads a page. So the static files are served without the token (they are the same files as in the public repo); `/api/*` and `/mcp` require it when one is set. Host and Origin checks apply to everything. With a token set, the page shows a field for it, keeps it in the browser's local storage, and sends it as `Authorization: Bearer`. No cookies, so another site cannot make the browser act with the owner's rights.
- **Config.** `[web] enabled = true`; the network settings are in `[server]`, see the owner's decisions below.
- **Private data.** Unchanged: results come from `ControlApi`, so serial numbers, addresses, URLs, tokens and raw frames never reach the page either.
- **Live values.** The page asks for status every 5 s while it is visible and stops when hidden **(builder)**. Status is answered from memory, with no database or Bluetooth work. A "read now" button calls refresh for one device.
- **Static files** live inside the package (`src/bluepowmon/web/static` or similar), are included in the wheel, and are served with cache headers tied to the package version. Library files are committed with their licence texts. Budget: the whole page under 200 KB before compression; the Wi-Fi part raised it to 230 KB on 2026-12-27.
- The systemd limits must be rechecked if any web route can add driver calls beyond what MCP already counts (refresh, propose, apply are the same operations).

## History of everything

`history.py` today offers eleven battery fields and eight charger fields. The owner asked for charts of everything, so:

- A driver declares its **fields**: key, title, unit, group, and where the value is found in a stored reading (a column, an item of `cell_voltages`, a key of `details` or `registers`, or a product of two of those, for watts). The battery driver declares each cell voltage and every numeric detail; the charger driver every numeric live register. Switch states and flags are fields too, charted as steps.
- `history.py` accepts any declared field of the device's driver, not a fixed list. MCP's `get_history` gains the same fields for free.
- The catalogue route hands the declarations to the page, which builds the Live groups and the chart picker from them. Nothing in the JavaScript names a WattCycle or Renogy value.
- Values that exist only in the per-reading rows (not in the hourly tables) are averaged from those rows. With `keep_days = 0`, as on the owner's Pi, that is the full history; where rows were pruned, the chart shows what is left and says so.
- Risk: "all" for a JSON-held value scans every row. It runs in the history thread on its own read-only connection, so polls are not delayed, but it may take seconds on the Pi. Measure early, not at the end **(builder)**: the Pi polls every 60 s and keeps about 1 GB a year, so the plan's first history task builds a made-up database of one year for two batteries and a charger and times the "all" query on the PC. It also includes a small timing script the owner runs once on the bench Pi against the real database (read-only), because the Pi 2 is far slower. If "all" for a JSON-held value takes more than about 5 s there, a cache or wider hourly tables become a task of their own, with a migration and a change to `Store.prune`.

## Testing

- pytest: every route against a real `Service` with the fake drivers, including two batteries and a charger; token and host rules for static files versus `/api`; nothing private in any response; a failing web import or a taken port leaves the service running.
- The field declarations of both real drivers are checked against recorded readings in the tests, so a declared field that is never present fails.
- The page itself: a way to run the service with fake devices for a look by hand (`drivers/fake.py` exists). Automated browser tests are the builder's call; if added, they must not need Node for normal development.
- Before calling it done: opened on a real phone and a laptop against the bench Pi, one option change and, with the owner's yes, one device setting change.

## Left to the builder

Route names and JSON shapes; file layout; the exact libraries and versions; chart details (colours, axes when units differ); the look beyond the mockup's layout; how the Events list is reached on a phone; the wording of the page.

## Not included

- **Hotspot fallback.** The owner wants the Pi to join known Wi-Fi and, when none is in range, offer its own network so the page is reachable on the road. That is Pi network setup, independent of this page, and gets its own design. The host rules already allow reaching the Pi by address or `.local` name. Done in [the Wi-Fi design](2026-12-27-wifi-fallback-design.md).
- Installing this on the Pi: a separate step with the owner.

## Decided by the owner (2026-12-26)

1. Devices are added and removed only in the config file, not in the page.
2. The shared network settings move from `[mcp]` to `[server]` (host, port, token, allowed hosts); `[mcp] enabled` and `[web] enabled` switch the two on and off, and the listener runs if either is on. The rename is done on the `mcp-server` branch before it merges (config, guard messages, start-up warning, example config, README, tests). If that branch merges first, the rename becomes the first task of this plan.
3. Time estimates are in: time to full while charging, time left while discharging. Worked out in `ControlApi` from the recent average current and the remaining and full capacity, part of status, so MCP reports the same figure. Shown as rough ("about 7 h"), and not shown when the current is near zero or the reading is old. The averaging window and cut-offs are the builder's.
