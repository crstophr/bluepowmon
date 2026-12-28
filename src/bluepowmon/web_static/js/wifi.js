// The Wi-Fi card of the Settings tab, over /api/wifi. A change that can cut the page off is
// asked about first. A password is sent once, cleared from its field, and kept nowhere.
import { html, useEffect, useRef, useState } from "../vendor/htm-preact.module.js";
import { moment, request, since } from "./api.js";
import { Buttons } from "./change.js";
import { NumberForm } from "./settings.js";

const POLL_MS = 5000;
const SLOW_POLL_MS = 15000; // for the Keep banner, when the card is not shown
const ABSENT_POLL_MS = 300000; // likewise, if there has been no Wi-Fi service at all
const POLL_TIMEOUT_MS = 12000; // the service is given 10 s to answer
const SCAN_TIMEOUT_MS = 40000; // a scan can take 30 s
const MOVED_MS = 20000; // by then a change of network has begun
const READ_MS = 800; // a question is on screen this long before it can be answered yes

// The options, but for the name of the hotspot: [title, unit]
const OPTIONS = {
  allow_changes: ["Changes from the page"],
  interface: ["Wi-Fi device"],
  mode: ["Mode"],
  hotspot_after_s: ["Start the hotspot after this long without Wi-Fi", "s"],
  check_every_s: ["Look for saved networks every", "s"],
  switch_with_clients_min: ["Leave the hotspot with devices connected after (0 = never)", "min"],
  keep_within_s: ["Time to confirm a new network", "s"],
};
const MODES = { auto: "auto", hotspot: "hotspot only", off: "off" };
const SLOW = "The Wi-Fi service did not answer in time";
const MANAGED = "This network is managed by the system and cannot be changed here.";
const IN_RANGE = "Saved. It is in range, so the Pi will not join it automatically "
  + "until you press Join and then Keep.";

const pageAt = (host) => `${location.protocol}//${host}:${location.port || 80}/`;

/** Where the page is when the Pi is on another network. */
const address = ({ hostname }) => pageAt(`${hostname}.local`);

/** Where the page is on the hotspot: not every phone finds the name of the Pi there. */
const hotspotAddress = () => pageAt("10.42.0.1");

/**
 * The one poll of /api/wifi, for the card and the Keep banner. `on`: ask at all;
 * `fast`: the card is shown. Gives {data, lost, setLost, refresh, gone}: `data` is
 * {found, at}, the last answer; `lost` why the last poll had none; refresh() polls at
 * once; gone() takes the service for absent until the next poll.
 */
export function useWifi(on, fast) {
  const [data, setData] = useState(null);
  const [lost, setLost] = useState(null);
  const [version, setVersion] = useState(0); // grows to poll at once
  // once there, it is asked for as before: after a restart it can have a network on trial
  const seen = useRef(false);

  useEffect(() => {
    if (!on) return undefined;
    const abort = new AbortController();
    let timer, busy = false, available = true;
    const poll = async () => {
      clearTimeout(timer);
      if (busy || document.visibilityState !== "visible") return;
      busy = true;
      const at = moment();
      try {
        const found = await request("/api/wifi",
          { timeout: POLL_TIMEOUT_MS, signal: abort.signal });
        if (abort.signal.aborted) return;
        available = found.available;
        seen.current ||= available;
        if (found.slow) setLost(SLOW); // what was shown last is still the best there is
        else {
          setData({ found, at });
          setLost(null);
        }
      } catch (error) {
        if (abort.signal.aborted) return;
        setLost(error.message);
      }
      busy = false;
      timer = setTimeout(poll, fast ? (available ? POLL_MS : SLOW_POLL_MS)
        : available || seen.current ? SLOW_POLL_MS : ABSENT_POLL_MS);
    };
    document.addEventListener("visibilitychange", poll);
    poll();
    return () => {
      abort.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [on, fast, version]);

  return {
    data, lost, setLost,
    refresh: () => setVersion((v) => v + 1),
    gone: () => setData({ found: { available: false }, at: moment() }),
  };
}

/** While a network is on trial, on every screen: the page is opened anew at its address.
 *  `settings`: the Settings screen is shown. On the others the state is asked for less often,
 *  and the banner goes when the time is up. */
export function KeepBanner({ wifi: { data, refresh }, settings }) {
  return data?.found.state?.phase === "trial"
    ? html`<${Keep} data=${data} refresh=${refresh} settings=${settings} />` : null;
}

function Keep({ data: { found, at }, refresh, settings }) {
  const [sending, setSending] = useState(false);
  const [error, setError] = useState(null);
  const [, setSecond] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setSecond((n) => n + 1), 1000);
    return () => clearInterval(timer);
  }, []);
  const keep = async () => {
    setSending(true);
    setError(null);
    try {
      await request("/api/wifi/keep", { method: "POST" });
    } catch (failed) {
      setError(failed.message);
    }
    setSending(false);
    refresh();
  };
  const left = Math.max(0, Math.round(found.state.trial_left_s - since(at) / 1000));
  if (left === 0 && !settings) return null;
  return html`
    <div class="alert warning keep">
      <strong>Keep ${found.state.ssid || "this network"}?</strong>
      <span>${left} s left, then the Pi goes back.</span>
      <button type="button" class="go" disabled=${!found.allow_changes || sending}
        onClick=${keep}>Keep</button>
      <div role="alert">${error && html`<p class="error">${error}</p>`}</div>
    </div>`;
}

export function Wifi({ wifi }) {
  const { data, lost, setLost } = wifi;
  // {where, text, bad, asked}: about the last request; `asked`: a join, not yet done
  const [said, setSaid] = useState(null);
  const [sending, setSending] = useState(false);
  const [question, setQuestion] = useState(null); // what Confirm shows
  const [moving, setMoving] = useState(null); // {at, to}: the Pi was asked to go to `to`
  const found = data?.found;

  useEffect(() => {
    const joining = found?.state?.phase === "joining";
    setMoving((m) => (m && since(m.at) > MOVED_MS && !joining ? null : m));
    setSaid((s) => {
      if (!s?.asked || !found?.state) return s;
      if (joining) return { ...s, asked: { ...s.asked, began: true } };
      const { at, last, began } = s.asked;
      const over = began || lastJoin(found) !== last || since(at) > MOVED_MS;
      return over ? null : s;
    });
  }, [data]);

  /** Sends a change; the answer, or undefined. What is said of it is shown at `where`.
   *  `ok`: that, if it worked, or a function of the answer that gives it.
   *  `to`: {name, url}, the network to look for the page on, if this can cut it off.
   *  `join`: what is said of it holds until the join is over.
   *  `system`: where to say that the network it was about belongs to the system. */
  async function act(where, path, body, { to, join, system, ok = "Saved.", timeout } = {}) {
    setSaid(null);
    setSending(true);
    const mine = to && { at: moment(), to };
    const asked = join && { at: moment(), last: lastJoin(found) };
    let before = null; // the notice of an earlier request, which may still be on its way
    if (mine) {
      setMoving((m) => {
        before = m;
        return mine;
      });
    }
    let answer, gone = false;
    try {
      answer = await request(`/api/wifi/${path}`, { method: "POST", body, timeout });
      setSaid({ where, text: typeof ok === "function" ? ok(answer) : ok, asked });
    } catch (error) {
      if (to && error.status === 0) setLost(error.message); // as expected
      else {
        if (mine) setMoving((m) => (m === mine ? before : m));
        const theirs = system && (error.status === 502 || error.status === 403);
        setSaid(theirs
          ? { where: system, bad: true, text: `${MANAGED} ${error.message}` }
          : { where, bad: true, text: error.message });
      }
      gone = error.status === 503;
      if (gone) wifi.gone();
    }
    setSending(false);
    if (!gone) wifi.refresh(); // else the next poll says when it is back
    return answer;
  }

  if (!found) {
    return card(html`<p class="hint">${lost ? `${lost}. Trying again.` : "Loading…"}</p>`);
  }
  if (!found.available) {
    return card(html`
      <p>Wi-Fi setup is not available: the Wi-Fi service is not running. Start it on the Pi with</p>
      <p><code>sudo systemctl enable --now bluepowmon-net</code></p>`);
  }

  const { state, networks, hotspot, options, allow_changes: allowed, problem } = found;
  const ui = {
    act, said, sending, found,
    joining: state.phase === "joining",
    ask: (asked, run) => (asked ? setQuestion({ ...asked, run }) : run()),
    join: (network, where) => ui.ask(joinQuestion(found, network), () => act(
      where, `networks/${network.uuid}/join`, {},
      { ...joinTo(found, network.ssid), ok: joinAsked(found, network.ssid) })),
  };

  return card(html`
    ${!hotspot.secured && html`
      <p class="alert warning">The Pi's own network is open: anyone nearby can join it and use
        this page. Set a password below. What is typed on this page over an open network can be
        read by others nearby.</p>`}
    ${lost && html`
      <div class="alert info" role="alert">${moving
        ? html`<div><p><strong>${moving.to.name}</strong> · ${moving.to.url}</p>
            <p>The Pi is changing networks. Join the network named above and open the page
              again.</p></div>`
        : `${lost}. What is below is from before.`}</div>`}
    ${!allowed && html`
      <p class="alert info"><span>Changes are switched off: <code>allow_changes</code>${" "}
        under <code>[wifi]</code> in the config file</span></p>`}
    <${Now} ui=${ui} />
    ${[problem, state.problem].filter(Boolean).map((text) => html`
      <p key=${text} class="error">${text}</p>`)}
    <fieldset disabled=${!allowed || sending}>
      <h3>Saved networks</h3>
      <${Said} at="net" said=${said} />
      <ul class="settings">${networks.map((n) => html`
        <${Network} key=${n.uuid} network=${n} ui=${ui} />`)}</ul>
      ${networks.length === 0 && html`<p class="hint">None yet.</p>`}
      <${Add} ui=${ui} />
      <${Hotspot} ui=${ui} />
      <h3>Options</h3>
      <ul class="settings">
        ${Object.entries(options).filter(([key]) => key !== "hotspot_name").map(([key, o]) => html`
          <${Option} key=${key} name=${key} option=${o} ui=${ui} />`)}
        <li><div class="top"><span>Wi-Fi country</span><b>${found.country || "not set"}</b></div></li>
      </ul>
    </fieldset>
    ${question && html`<${Confirm} ...${question} close=${() => setQuestion(null)} />`}`);
}

function card(content) {
  return html`<section class="card wifi"><h2>Wi-Fi</h2>${content}</section>`;
}

function Said({ at, said }) {
  const mine = said?.where === at && said.text ? said : null;
  return html`<div role="alert">${mine && html`
    <p class=${mine.bad ? "error" : "hint"}>${mine.text}</p>`}</div>`;
}

/** What Wi-Fi is doing. */
function Now({ ui }) {
  const { state, networks, hotspot, hostname, country } = ui.found;
  const { phase, ssid, signal, hotspot_clients: clients, last_join: last } = state;
  const ips = state.addresses.map((a) => a.split("/")[0]).join(", ");
  const inRange = phase === "hotspot"
    ? state.in_range.map((name) => networks.find((n) => n.ssid === name)).filter(Boolean) : [];
  const lines = {
    joined: () => html`Connected to <strong>${ssid}</strong>`,
    trial: () => html`Connected to <strong>${ssid}</strong>, not kept yet`,
    hotspot: () => html`Hotspot <strong>${ssid || hotspot.name}</strong> is on${clients === null
      ? "" : `, ${clients} ${clients === 1 ? "device" : "devices"} connected`}`,
    searching: () => "Not connected. Looking for a saved network.",
    joining: () => `Joining ${ssid || "a network"}…`,
    off: () => `The mode is off: Wi-Fi is left alone.${ssid ? ` It is on ${ssid}.` : ""}`,
    blocked: () => html`Wi-Fi is blocked${!country && ": no country is set"}. On the Pi, run${" "}
      <code>sudo raspi-config</code> and set the WLAN country (under Localisation Options).`,
    no_wifi: () => "The Pi has no Wi-Fi device.",
    no_answer: () => "NetworkManager does not answer.",
  };
  return html`
    <div class="now">
      <p>${lines[phase]?.() ?? phase}</p>
      ${ips && html`
        <p class="hint">${signal !== null && `signal ${signal}% · `}${ips} · ${hostname}.local</p>`}
      ${inRange.map((n) => html`
        <div key=${n.uuid} class="top"><span><strong>${n.ssid}</strong> is in range</span>
          <button type="button" disabled=${!ui.found.allow_changes || ui.sending}
            onClick=${() => ui.join(n, "now")}>Switch now</button></div>`)}
      <${Said} at="now" said=${ui.said} />
      ${last && !last.ok && html`
        <p class="error">Last try${last.ssid && ` at ${last.ssid}`}: ${last.reason}</p>`}
    </div>`;
}

/** The last result of a join, to be compared with a later one. */
function lastJoin(found) {
  return JSON.stringify(found.state.last_join);
}

/** For act(): the page goes with the Pi to this network. */
function joinTo(found, ssid) {
  return { join: true, to: { name: ssid, url: address(found) } };
}

/** For act(): the page is on the hotspot afterwards. */
function toHotspot(name) {
  return { name, url: hotspotAddress() };
}

function joinAsked(found, ssid) {
  return `Asked to join ${ssid}. The page will be at ${address(found)}`;
}

/** The question before the Pi leaves where it is. `network`: a saved one, or {ssid}. */
function joinQuestion(found, { ssid, kept, autoconnect }) {
  const within = found.options.keep_within_s.value;
  const back = found.state.phase === "hotspot" ? ` to its hotspot ${found.hotspot.name}` : "";
  return {
    title: `Join ${ssid}?`,
    label: "Join",
    texts: [
      "The Pi leaves its current network for up to 90 s, and this page may lose its connection.",
      `On ${ssid} the page will be at ${address(found)}`,
      kept || autoconnect
        ? `If the join fails, the Pi comes back${back}.`
        : `Open it there and press Keep at the top of the page. Unless that is done within ${within} s, the Pi comes back${back}.`,
    ],
  };
}

function Network({ network, ui }) {
  const { uuid, ssid, autoconnect, secured, in_range: near, signal, current } = network;
  const [open, setOpen] = useState(false);
  const [password, setPassword] = useState("");
  const where = `net:${uuid}`;
  const { hotspot, options } = ui.found;
  const off = options.mode.value === "off"
    && "The mode is off, so the Pi will not start its own network. It may take a cable or a keyboard to reach it.";
  const remove = () => ui.ask(current && {
    title: `Remove ${ssid}?`,
    label: "Remove",
    texts: [
      "The Pi is on this network now, and this page will lose its connection.",
      off || `Unless another saved network is in range, the Pi starts its own network ${hotspot.name} after about ${options.hotspot_after_s.value} s. Join that one and open ${hotspotAddress()}`,
    ],
  }, async () => {
    // the row goes with the network, so what is said of it is under the heading
    await ui.act("net", `networks/${uuid}/remove`, {},
      { to: current && !off && toHotspot(hotspot.name), system: network.system && where, ok: `Removed ${ssid}.` });
  });
  const change = (event) => {
    event.preventDefault();
    if (!password) return;
    ui.ask(current && {
      title: `Change the password of ${ssid}?`,
      label: "Change password",
      texts: [
        "The Pi is on this network now. With a wrong password, this page will lose its connection.",
        off || `The Pi then starts its own network ${hotspot.name}. Join that one and open ${hotspotAddress()}`,
      ],
    }, () => {
      setPassword("");
      return ui.act(where, `networks/${uuid}`, { password },
        { system: network.system && where });
    });
  };
  const facts = [
    current ? "connected" : near ? "in range" : "not seen",
    near && signal !== null && `signal ${signal}%`,
    !secured && "open",
    autoconnect ? "joins automatically" : "does not join automatically",
  ].filter(Boolean).join(" · ");
  return html`
    <li>
      <div class="top"><span><strong>${ssid}</strong><br /><small>${facts}</small></span>
        <div class="buttons">
          ${!current && html`
            <button type="button" disabled=${ui.joining} onClick=${() => ui.join(network, where)}>Join</button>`}
          <button type="button" aria-expanded=${open} onClick=${() => {
            setOpen(!open);
            setPassword("");
          }}>Change</button>
          <button type="button" onClick=${remove}>Remove</button>
        </div></div>
      ${open && html`
        <form class="entry" onSubmit=${change}>
          <${Password} label=${`New password of ${ssid}`} value=${password} set=${setPassword} />
          <button type="submit">Set password</button>
        </form>
        <div class="top"><span>Joins automatically</span>
          <${Buttons} label=${`${ssid} joins automatically`} choices=${[[false, "off"], [true, "on"]]}
            value=${autoconnect}
            choose=${(on) => ui.act(where, `networks/${uuid}`, { autoconnect: on },
              { system: network.system && where })} /></div>`}
      <${Said} at=${where} said=${ui.said} />
    </li>`;
}

function Password({ label, value, set }) {
  return html`
    <input type="password" autocomplete="new-password" aria-label=${label} placeholder=${label}
      value=${value} onInput=${(event) => set(event.target.value)} />`;
}

function Add({ ui }) {
  const [open, setOpen] = useState(false);
  const [seen, setSeen] = useState(null);
  const [scanning, setScanning] = useState(false);
  const [ssid, setSsid] = useState("");
  const [password, setPassword] = useState("");
  if (!open) {
    return html`<button type="button" onClick=${() => setOpen(true)}>Add a network</button>`;
  }
  const scan = async () => {
    setScanning(true);
    const answer = await ui.act("add", "scan", {}, { ok: "", timeout: SCAN_TIMEOUT_MS });
    setScanning(false);
    if (answer) setSeen(answer.seen);
  };
  const add = (join) => {
    if (!ssid) return;
    const question = join && { ...joinQuestion(ui.found, { ssid }), label: "Save and join" };
    ui.ask(question, async () => {
      setPassword("");
      const answer = await ui.act("add", "networks", { ssid, password, join },
        join ? { ...joinTo(ui.found, ssid), ok: joinAsked(ui.found, ssid) }
          : { ok: (saved) => (saved.in_range ? IN_RANGE : `Saved ${ssid}.`) });
      if (answer) setSsid("");
    });
  };
  return html`
    <h3>Add a network</h3>
    <button type="button" onClick=${scan}>${scanning ? "Scanning…" : "Scan"}</button>
    ${seen && seen.length === 0 && html`<p class="hint">No network was seen.</p>`}
    <ul class="seen">${seen?.map((n) => html`
      <li key=${n.ssid}><button type="button" aria-pressed=${n.ssid === ssid}
        onClick=${() => setSsid(n.ssid)}><span>${n.ssid}</span>
        <small>${n.signal}%${n.secured ? "" : " · open"}${n.saved ? " · saved" : ""}</small>
      </button></li>`)}</ul>
    <form class="entry" onSubmit=${(event) => {
      event.preventDefault();
      add(false);
    }}>
      <input aria-label="Network name" placeholder="Network name" autocomplete="off"
        autocapitalize="none" spellcheck="false" value=${ssid}
        onInput=${(event) => setSsid(event.target.value)} />
      <${Password} label="Password (empty if open)" value=${password} set=${setPassword} />
      <button type="submit">Save</button>
      <button type="button" disabled=${ui.joining} onClick=${() => add(true)}>Save and join</button>
    </form>
    <${Said} at="add" said=${ui.said} />`;
}

function Hotspot({ ui }) {
  const { hotspot: { name, secured }, state } = ui.found;
  const [draft, setDraft] = useState(null);
  const [password, setPassword] = useState("");
  const send = (body, label, after) => ui.ask(state.phase === "hotspot" && {
    title: `${label}?`,
    label,
    texts: [
      "This page will lose its connection: the hotspot restarts.",
      `${after} Then open ${hotspotAddress()}`,
    ],
  }, async () => {
    setPassword("");
    const answer = await ui.act("hotspot", "hotspot", body,
      { to: state.phase === "hotspot" && toHotspot((body.name ?? name) || ui.found.hostname) });
    if (answer) setDraft(null);
  });
  const rename = (event) => {
    event.preventDefault();
    if (draft === null || draft === name) return;
    send({ name: draft }, "Change the name",
      `Join ${draft || "the network named like the Pi"} again.`);
  };
  const protect = (event) => {
    event.preventDefault();
    if (password) {
      send({ password }, "Set the password", `Join ${name} again, with the new password.`);
    }
  };
  return html`
    <h3>Hotspot</h3>
    <fieldset disabled=${ui.joining}>
      <p class="hint">The network the Pi makes when no saved one is in range. ${secured
        ? "Password set." : "Open: anyone nearby can join it and use this page."}</p>
      <form class="entry" onSubmit=${rename}>
        <input aria-label="Name of the hotspot" autocomplete="off" autocapitalize="none"
          spellcheck="false" value=${draft ?? name}
          onInput=${(event) => setDraft(event.target.value)} />
        <button type="submit">Change name</button>
      </form>
      <form class="entry" onSubmit=${protect}>
        <${Password} label="Hotspot password, 8 to 63 characters" value=${password}
          set=${setPassword} />
        <button type="submit">${secured ? "Change password" : "Set password"}</button>
        ${secured && html`
          <button type="button" onClick=${() => send({ password: "" }, "Remove the password",
            `Join ${name} again, without a password.`)}>Remove password</button>`}
      </form>
      <${Said} at="hotspot" said=${ui.said} />
    </fieldset>`;
}

function Option({ name, option, ui }) {
  const [title, unit = ""] = OPTIONS[name] ?? [name];
  const { value, file_only: fixed, choices, lo, hi } = option;
  const where = `option:${name}`;
  // what has to be asked before this mode is set, and where the page is to be found then
  const cut = (next) => {
    const { state, hotspot } = ui.found;
    if (name !== "mode") return {};
    if (next === "off" && state.phase === "hotspot") {
      return { to: { name: "the Pi's network", url: address(ui.found) }, question: {
        title: "Switch the mode to off?",
        label: "Switch off",
        texts: [
          "This page will lose its connection: the hotspot goes off and the Pi leaves Wi-Fi alone.",
          `Join a network the Pi connects to automatically and open ${address(ui.found)}. If there is none, it takes a cable or a keyboard to reach the Pi.`,
        ],
      } };
    }
    if (next === "hotspot" && (state.phase === "joined" || state.phase === "trial")) {
      return { to: toHotspot(hotspot.name), question: {
        title: "Switch to the hotspot only?",
        label: "Hotspot only",
        texts: [
          "This page will lose its connection: the Pi will leave its network and make its own.",
          `Join ${hotspot.name} and open ${hotspotAddress()}`,
        ],
      } };
    }
    return {};
  };
  const set = (next) => {
    const { to, question } = cut(next);
    ui.ask(question, () => ui.act(where, "options", { key: name, value: next }, { to }));
  };
  const shown = typeof value === "boolean" ? (value ? "on" : "off") : value === "" ? "automatic" : value;
  return html`
    <li>
      <div class="top"><span>${title}</span>
        ${choices && !fixed ? html`
          <${Buttons} label=${title} choices=${choices.map((c) => [c, MODES[c] ?? c])} value=${value}
            choose=${set} />`
          : html`<b>${shown} ${unit}</b>`}</div>
      ${fixed && html`<p class="hint">Set in the config file</p>`}
      ${!fixed && lo !== undefined && html`
        <${NumberForm} setting=${{ title, unit, value, min: lo, max: hi }} ask=${set} />`}
      <${Said} at=${where} said=${ui.said} />
    </li>`;
}

/** A question before something is sent: Cancel, or the button named `label`. */
function Confirm({ title, texts, label, run, close }) {
  const dialog = useRef(null);
  const [ready, setReady] = useState(false);
  useEffect(() => {
    const shown = dialog.current;
    shown.showModal();
    const timer = setTimeout(() => setReady(true), READ_MS);
    return () => {
      clearTimeout(timer);
      shown.close();
    };
  }, []);
  const yes = (event) => {
    if (event.detail > 1) return; // the second tap of a double tap
    close();
    run();
  };
  return html`
    <dialog ref=${dialog} aria-labelledby="wifi-question"
      onClose=${(event) => event.target.isConnected && close()}>
      <h2 id="wifi-question">${title}</h2>
      ${texts.map((text) => html`<p key=${text}>${text}</p>`)}
      <div class="actions">
        <button type="button" onClick=${() => dialog.current.close()}>Cancel</button>
        <button type="button" class="go" disabled=${!ready} onClick=${yes}>${label}</button>
      </div>
    </dialog>`;
}
