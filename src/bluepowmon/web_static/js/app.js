// The frame around the screens: navigation, the token, and whether the Pi answers.
import {
  html, render, useEffect, useErrorBoundary, useRef, useState,
} from "../vendor/htm-preact.module.js";
import { connect } from "./api.js";
import { declared, Sheet, useChange } from "./change.js";
import { Devices } from "./device.js";
import { Events } from "./events.js";
import { localTime } from "./format.js";
import { History } from "./history.js";
import { Alerts, Overview } from "./overview.js";
import { Settings } from "./settings.js";
import { remember } from "./storage.js";
import { KeepBanner, useWifi } from "./wifi.js";

// Every screen registers here: its hash is #/<id>, and what follows the id in the hash
// is its `path`. A screen gets that and the state of connect() in api.js, in which
// catalogue and status are there, refresh(device) from there, forget() for the token, and
// `change`: what useChange() gives, with `version`, which grows when `own` settings of a
// device or an `option` may have changed. `wide`: in the menu of a wide window only.
const SCREENS = [
  { id: "overview", title: "Overview", view: Overview, icon: "M4 13h6V4H4zM14 9h6V4h-6zM4 20h6v-3H4zM14 20h6v-7h-6z" },
  { id: "devices", title: "Devices", view: Devices, icon: "M3 7h16v10H3zM22 10v4M7 10v4M11 10v4" },
  { id: "history", title: "History", view: History, icon: "M3 3v18h18M7 15l4-5 4 3 5-7" },
  { id: "events", title: "Events", view: Events, wide: true, icon: "M6 17V11a6 6 0 0 1 12 0v6l2 1H4zM10 21h4" },
  { id: "settings", title: "Settings", view: Settings, icon: "M4 7h9M19 7h1M4 17h1M11 17h9M13 7a3 3 0 1 0 6 0 3 3 0 1 0-6 0M5 17a3 3 0 1 0 6 0 3 3 0 1 0-6 0" },
];

function route() {
  const [id, ...path] = location.hash.replace(/^#\/?/, "").split("/");
  return { screen: SCREENS.find((s) => s.id === id) ?? SCREENS[0], path };
}

function App() {
  const [state, setState] = useState(null);
  const [{ screen, path }, setRoute] = useState(route);
  const connection = useRef(null);
  const [version, setVersion] = useState({ own: 0, option: 0 });
  const change = useChange(async (target, key, sent) => {
    const { own } = declared(state.catalogue, target, key);
    const kind = own ? "own" : "option";
    const changed = () => setVersion((v) => ({ ...v, [kind]: v[kind] + 1 }));
    changed();
    if (!sent) return;
    connection.current.hurry();
    if (!own) return;
    try {
      await connection.current.refresh(target);
    } catch { /* its age shows that there is no new reading */ }
    changed(); // some settings are in the reading
  });
  const forget = () => {
    remember("token");
    connection.current.hurry(); // refused, if the Pi wants one
  };
  useEffect(() => {
    connection.current = connect(setState);
    addEventListener("hashchange", () => {
      setRoute(route());
      scrollTo(0, 0);
    });
    addEventListener("hashreplaced", () => setRoute(route())); // replaceHash in hash.js
  }, []);
  // not while a token is missing: its refusals would say the wrong thing about it
  const wifi = useWifi(Boolean(state?.status) && !state.token, screen.id === "settings");
  useEffect(() => { document.title = `${screen.title} · bluepowmon`; }, [screen]);
  if (state?.token) {
    return html`<${Token} refused=${state.token === "refused"}
      use=${(text) => connection.current.useToken(text)} />`;
  }
  return html`
    <${Menu} current=${screen} version=${state?.catalogue?.version} />
    <main>
      <div role="status">${state?.lost && html`<${Lost} state=${state} />`}</div>
      <${KeepBanner} wifi=${wifi} settings=${screen.id === "settings"} />
      <h1>${screen.title}</h1>
      ${state?.missing && html`
        <${Alerts} faults=${state.status.service?.faults}
          devices=${Object.entries(state.status.devices).map(([name, now]) => ({ name, now }))} />
        <p class="notice">The list of the devices could not be loaded: ${state.missing}</p>`}
      ${state?.status && state.catalogue
        ? html`<${Screen} key=${screen.id + state.catalogue.run_id} view=${screen.view} path=${path} ...${state}
            change=${{ ...change, version }} forget=${forget} wifi=${wifi}
            refresh=${(name) => connection.current.refresh(name)} />`
        : !state?.missing && html`<p class="notice">Loading…</p>`}
    </main>
    <div>${change.state?.shown && state?.catalogue && html`
      <${Sheet} change=${change} catalogue=${state.catalogue} />`}</div>`;
}

function Menu({ current, version }) {
  return html`
    <nav aria-label="Screens">
      <b class="brand">bluepowmon</b>
      ${SCREENS.map((s) => html`
        <a key=${s.id} href=${`#/${s.id}`} class=${s.wide ? "wide" : ""}
          aria-current=${s === current ? "page" : undefined}>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d=${s.icon} /></svg>${s.title}
        </a>`)}
      ${version && html`<small class="version">version ${version}</small>`}
    </nav>`;
}

function Lost({ state }) {
  return html`
    <p class="lost"><strong>${state.answered ? "The Pi answers with an error." : "No connection to the Pi."}</strong> ${state.lost}. Trying again.
      ${state.status && ` The values below are from ${localTime(state.askedAt.wall)}.`}</p>`;
}

/** A fault in one screen leaves the menu usable. Its key above makes it new after a restart
 *  of the service, as what it has loaded may be out of date. */
function Screen({ view, ...state }) {
  const [error] = useErrorBoundary((e) => console.error(e));
  return error
    ? html`<p class="notice">This screen failed.</p>`
    : html`<${view} ...${state} />`;
}

function Token({ refused, use }) {
  const field = useRef(null);
  const submit = (event) => {
    event.preventDefault();
    use(field.current.value.trim());
  };
  return html`
    <form class="token card" onSubmit=${submit}>
      <h1>bluepowmon</h1>
      <p>This Pi asks for a token: the one under [server] in its config file. This browser
        will remember it.</p>
      <label for="token">Token</label>
      <input id="token" ref=${field} type="password" autocomplete="current-password" required
        aria-invalid=${refused} aria-describedby="token-error" />
      <p id="token-error" class="error" role="alert">
        ${refused && "That token was not accepted."}</p>
      <button type="submit">Connect</button>
    </form>`;
}

const root = document.getElementById("app");
root.replaceChildren();
render(html`<${App} />`, root);
