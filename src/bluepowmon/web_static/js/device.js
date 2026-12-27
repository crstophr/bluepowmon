// The Devices tab: the list of devices, and the frame around the parts of one device.
import { html } from "../vendor/htm-preact.module.js";
import { deviceLink, devicesNow, Heading } from "./overview.js";
import { Live } from "./live.js";

const Later = () => html`<p class="notice">This part is coming in a later step.</p>`;

// The parts of a device: the hash is #/devices/<name>/<id>, and what follows is the
// part's `path`. In Charts that is the key of the field to show.
const PARTS = [
  { id: "live", title: "Live", view: Live },
  { id: "charts", title: "Charts", view: Later },
  { id: "settings", title: "Settings", view: Later },
  { id: "events", title: "Events", view: Later },
];

function decoded(text) {
  try {
    return decodeURIComponent(text);
  } catch {
    return text; // a hash typed by hand
  }
}

export function Devices({ path: [name, part, ...path], ...state }) {
  if (!name) return html`<${List} ...${devicesNow(state)} />`;
  const device = devicesNow(state).devices.find((d) => d.name === decoded(name));
  const shown = PARTS.find((p) => p.id === part) ?? PARTS[0];
  return html`
    <a class="back" href="#/devices">‹ All devices</a>
    ${device
      ? html`<${Device} key=${device.name} device=${device} part=${shown} path=${path}
          refresh=${state.refresh} />`
      : html`<p class="notice">There is no such device.</p>`}`;
}

function List({ batteries, others }) {
  return html`
    <div class="cards">
      ${batteries.map((b) => html`
        <article key=${b.name} class=${b.old ? "card old" : "card"}>
          <${Entry} device=${b} />
          ${b.chargers.map((c) => html`
            <section key=${c.name} class=${c.old ? "linked old" : "linked"}>
              <${Entry} device=${c} level="h3" />
            </section>`)}
        </article>`)}
      ${others.map((c) => html`
        <article key=${c.name} class=${c.old ? "card old" : "card"}>
          <${Entry} device=${c} />
        </article>`)}
    </div>`;
}

function Entry({ device, level }) {
  const alerts = device.now.alerts.length;
  return html`
    <${Heading} device=${device} level=${level} link />
    <p class="about">${device.kind}, driver ${device.driver}
      ${alerts > 0 && ` · ${alerts} active ${alerts === 1 ? "alert" : "alerts"}`}</p>`;
}

function Device({ device, part, path, refresh }) {
  return html`
    <div class=${device.old ? "card old" : "card"}>
      <${Heading} device=${device} />
      <p class="about">${device.kind}, driver ${device.driver}</p>
    </div>
    <div class="parts" role="navigation" aria-label=${`Parts of ${device.name}`}>
      ${PARTS.map((p) => html`
        <a key=${p.id} href=${deviceLink(device.name, p.id)}
          aria-current=${p === part ? "page" : undefined}>${p.title}</a>`)}
    </div>
    <${part.view} device=${device} path=${path} refresh=${refresh} />`;
}
