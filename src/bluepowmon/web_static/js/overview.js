// The first screen: faults and alerts, and a card for every battery with its chargers.
import { html } from "../vendor/htm-preact.module.js";
import { freshness, history } from "./api.js";
import { Buttons } from "./change.js";
import { age, estimate, fieldParts, fullTime, parts, show, sign } from "./format.js";
import { deviceLink } from "./hash.js";
import { paths, pointsOf, useLines } from "./spark.js";

const TIERS = ["urgent", "warning", "info"];
const LINE_HOURS = 24;
const LINE_POINTS = 96;

/** The devices with their latest state, going by the state of connect(): `batteries`
 *  each with its linked `chargers`, and the `others`. `devices` is all of them. */
export function devicesNow(state) {
  const { catalogue, status } = state;
  const devices = catalogue.devices.filter((d) => d.name in status.devices)
    .map((d) => ({ ...d, now: status.devices[d.name], ...freshness(state, d.name) }));
  const batteries = devices.filter((d) => d.kind === "battery");
  const chargers = devices.filter((d) => d.kind !== "battery");
  return {
    devices,
    batteries: batteries.map((b) => ({
      ...b, chargers: chargers.filter((c) => c.battery === b.name) })),
    others: chargers.filter((c) => !batteries.some((b) => b.name === c.battery)),
  };
}

export function Overview(state) {
  const { devices, batteries, others } = devicesNow(state);
  const one = batteries.length + others.length === 1;
  return html`
    <${Alerts} devices=${devices} faults=${state.status.service?.faults} />
    <div class=${one ? "cards one" : "cards"}>
      ${batteries.map((b) => html`
        <${Battery} key=${b.name} device=${b} chargers=${b.chargers} time=${state.askedAt}
          change=${state.change} />`)}
      ${others.map((c) => html`
        <article key=${c.name} class=${c.old ? "card old" : "card"}>
          <${Heading} device=${c} link />
          <${Facts} device=${c} fields=${c.fields.filter((f) => f.overview)} />
        </article>`)}
    </div>`;
}

/** Those of the devices, and the `faults` of the service. With one device only, its name
 *  is left out. */
export function Alerts({ devices, faults = [] }) {
  const rank = (alert) => (TIERS.indexOf(alert.tier) + TIERS.length) % TIERS.length;
  const alerts = [...faults,
    ...devices.flatMap((d) => (d.now.alerts ?? []).map((a) => ({ ...a, device: d.name })))]
    .sort((a, b) => rank(a) - rank(b));
  return alerts.length > 0 && html`
    <ul class="alerts" aria-label="Active alerts">
      ${alerts.map((a) => html`
        <li key=${`${a.device} ${a.key}`}>
          <a class=${`alert ${TIERS[rank(a)]}`} href=${`#/events/${encodeURIComponent(a.device ?? "")}`}>
            <strong>${a.tier}</strong><span>${(devices.length > 1 || !a.device)
              && html`<b>${a.device ?? "Service"}:</b> `}${a.message}${
              !a.device && a.since && ` · since ${fullTime(Date.parse(a.since) / 1000)}`}</span></a>
        </li>`)}
    </ul>`;
}

function Battery({ device, chargers, time, change }) {
  const shown = device.fields.filter((f) => f.overview);
  const main = shown.find((f) => f.unit === "%");
  const level = main && device.now.values[main.key];
  const flow = shown.find((f) => f.unit === "A");
  const amps = flow && device.now.values[flow.key];
  const direction = typeof amps === "number" ? sign(amps, flow.unit) : null;
  const state = direction === null ? null : ["Discharging", "Resting", "Charging"][direction + 1];
  const line = [state, !device.old && estimate(device.now.estimate)].filter(Boolean).join(" · ");
  return html`
    <article class=${`card${device.old ? " old" : ""}${direction < 0 ? " out" : ""}${
      chargers.length ? " pair" : ""}`}>
      <div class="part">
        <${Heading} device=${device} link />
        ${main && html`
          <p class="level" aria-label=${`${main.title}: ${show(level, main.unit)}`}>
            ${parts(level, main.unit)[0]}<small>${parts(level, main.unit)[1]}</small>
          </p>
          <div class="bar"><i style=${{ width: `${Math.min(100, Math.max(0, level ?? 0))}%` }} /></div>`}
        ${line && html`<p class="state">${line}</p>`}
        <${Facts} device=${device} fields=${shown.filter((f) => f !== main)} />
        ${main && html`<${DayLine} device=${device.name} field=${main} time=${time} />`}
        <${Mode} device=${device} change=${change} />
      </div>
      ${chargers.length > 0 && html`<div>${chargers.map((c) => html`
        <section key=${c.name} class=${c.old ? "linked old" : "linked"}>
          <${Heading} device=${c} level="h3" link />
          <${Facts} device=${c} fields=${c.fields.filter((f) => f.overview)} />
        </section>`)}</div>`}
    </article>`;
}

/** `link`: the whole card or section it is in opens the device. One poll without a reading
 *  is nothing to tell. */
export function Heading({ device, level = "h2", link }) {
  const { failures, miss, last_error } = device.now;
  const note = device.stale && device.age !== null ? ", old reading" : "";
  return html`
    <header>
      <${level}>${link
        ? html`<a class="open" href=${deviceLink(device.name, "live")}>${device.name}</a>`
        : device.name}</${level}><span>${age(device.age)}${note}</span>
    </header>
    ${failures > 1 && (miss || last_error) && html`
      <p class="about">Last try: ${[miss, last_error].filter(Boolean).join(": ")}</p>`}`;
}

function Facts({ device, fields }) {
  return html`
    <dl class="facts">
      ${fields.map((f) => {
        const [text, unit] = fieldParts(f, device.now.values[f.key]);
        return html`<div key=${f.key}><dt>${f.title}</dt><dd>${text} <small>${unit}</small></dd></div>`;
      })}
    </dl>`;
}

/** Shows the old mode until the change has been confirmed and made. If it is unsure,
 *  setting the present one says that it is right. Below it, why it is not carried out. */
function Mode({ device, change }) {
  const { allow_writes, decision } = device.now;
  const held = decision && (!allow_writes || decision.cold_blocked || decision.write_failed
    || decision.write_undelivered);
  const option = device.options.find((o) => o.key === "mode");
  return device.controllable && option && html`
    <div class="mode">
      <span role="status">${change.waiting(device.name, option.key) ? "Checking…" : option.title}</span>
      <${Buttons} label=${`${option.title} of ${device.name}`} value=${device.now.mode}
        choices=${option.choices.map((c) => [c, c])} again=${device.now.mode_unsure}
        choose=${(mode) => change.ask(device.name, option.key, mode)} />
    </div>
    ${held && html`<p class="about">${decision.reason}</p>`}`;
}

function DayLine({ device, field, time }) {
  const { found, failed } = useLines(
    () => history(device, [field.key], LINE_HOURS, LINE_POINTS), time);
  const points = pointsOf(found, field.key);
  if (!points.length) {
    const text = failed ? "Last 24 h: could not be loaded" : "Last 24 h: loading…";
    return html`<p class="day">${found ? "No readings in the last 24 h" : text}</p>`;
  }
  const lowest = Math.min(...points.map((p) => p.min));
  const highest = Math.max(...points.map((p) => p.max));
  const text = `Last 24 h: ${parts(lowest, field.unit)[0]} to ${show(highest, field.unit)}`;
  const y = (v) => 38 - 36 * v / 100; // 0 to 100 %, clear of the edges
  return html`
    <figure class="day">
      <svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img"
        aria-label=${`${field.title}. ${text}`}>
        ${paths(found, points, y).map(({ d, from }) => html`
          <path class="area" d=${`${d}V40H${from}Z`} /><path d=${d} />`)}
      </svg>
      <figcaption>${text}</figcaption>
    </figure>`;
}
