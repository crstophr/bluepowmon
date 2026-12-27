// The first screen: active alerts, and a card for every battery with its chargers.
import { html, useEffect, useRef, useState } from "../vendor/htm-preact.module.js";
import { freshness, history } from "./api.js";
import { age, estimate, fieldParts, parts, show, sign } from "./format.js";

const TIERS = ["urgent", "warning", "info"];
const LINE_HOURS = 24;
const LINE_POINTS = 96;
const LINE_EVERY_MS = 300000;
const LINE_RETRY_MS = 30000;

export function Overview(state) {
  const { catalogue, status, askedAt } = state;
  const devices = catalogue.devices.filter((d) => d.name in status.devices)
    .map((d) => ({ ...d, now: status.devices[d.name], ...freshness(state, d.name) }));
  const batteries = devices.filter((d) => d.kind === "battery");
  const chargers = devices.filter((d) => d.kind !== "battery");
  const linked = (battery) => chargers.filter((c) => c.battery === battery.name);
  const others = chargers.filter((c) => !batteries.some((b) => b.name === c.battery));
  return html`
    <${Alerts} devices=${devices} />
    <div class="cards">
      ${batteries.map((b) => html`
        <${Battery} key=${b.name} device=${b} chargers=${linked(b)} time=${askedAt} />`)}
      ${others.map((c) => html`
        <article key=${c.name} class=${c.old ? "card old" : "card"}>
          <${Heading} device=${c} />
          <${Facts} device=${c} fields=${c.fields.filter((f) => f.overview)} />
        </article>`)}
    </div>`;
}

function Alerts({ devices }) {
  const rank = (alert) => (TIERS.indexOf(alert.tier) + TIERS.length) % TIERS.length;
  const alerts = devices.flatMap((d) => d.now.alerts.map((a) => ({ ...a, device: d.name })))
    .sort((a, b) => rank(a) - rank(b));
  return alerts.length > 0 && html`
    <ul class="alerts" aria-label="Active alerts">
      ${alerts.map((a) => html`
        <li key=${`${a.device} ${a.key}`} class=${`alert ${TIERS[rank(a)]}`}>
          <strong>${a.tier}</strong><span><b>${a.device}:</b> ${a.message}</span>
        </li>`)}
    </ul>`;
}

function Battery({ device, chargers, time }) {
  const shown = device.fields.filter((f) => f.overview);
  const main = shown.find((f) => f.unit === "%");
  const level = main && device.now.values[main.key];
  const flow = shown.find((f) => f.unit === "A");
  const amps = flow && device.now.values[flow.key];
  const direction = typeof amps === "number" ? sign(amps, flow.unit) : null;
  const state = direction === null ? null : ["Discharging", "Resting", "Charging"][direction + 1];
  const line = [state, !device.old && estimate(device.now.estimate)].filter(Boolean).join(" · ");
  return html`
    <article class=${`card${device.old ? " old" : ""}${direction < 0 ? " out" : ""}`}>
      <${Heading} device=${device} />
      ${main && html`
        <p class="level" aria-label=${`${main.title}: ${show(level, main.unit)}`}>
          ${parts(level, main.unit)[0]}<small>${parts(level, main.unit)[1]}</small>
        </p>
        <div class="bar"><i style=${{ width: `${Math.min(100, Math.max(0, level ?? 0))}%` }} /></div>`}
      ${line && html`<p class="state">${line}</p>`}
      <${Facts} device=${device} fields=${shown.filter((f) => f !== main)} />
      ${main && html`<${DayLine} device=${device.name} field=${main} time=${time} />`}
      <${Mode} device=${device} />
      ${chargers.map((c) => html`
        <section key=${c.name} class=${c.old ? "linked old" : "linked"}>
          <${Heading} device=${c} level="h3" />
          <${Facts} device=${c} fields=${c.fields.filter((f) => f.overview)} />
        </section>`)}
    </article>`;
}

function Heading({ device, level = "h2" }) {
  const note = device.stale && device.age !== null ? ", old reading" : "";
  return html`
    <header><${level}>${device.name}</${level}><span>${age(device.age)}${note}</span></header>`;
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

/** Only shown as yet. */
function Mode({ device }) {
  const option = device.options.find((o) => o.key === "mode");
  return device.controllable && option && html`
    <div class="mode" role="group" aria-label=${`${option.title} of ${device.name}`}>
      <span>${option.title}</span>
      ${option.choices.map((choice) => html`
        <button key=${choice} type="button" disabled aria-pressed=${choice === device.now.mode}>
          ${choice}
        </button>`)}
    </div>`;
}

function DayLine({ device, field, time }) {
  const [found, setFound] = useState(null);
  const [failed, setFailed] = useState(false);
  const due = useRef(0);
  useEffect(() => { // runs with every status, so only while the page is visible
    if (Date.now() < due.current) return;
    due.current = Infinity; // while this one is running
    history(device, [field.key], LINE_HOURS, LINE_POINTS).then((answer) => {
      setFound(answer);
      due.current = Date.now() + LINE_EVERY_MS;
    }).catch(() => {
      setFailed(true);
      due.current = Date.now() + LINE_RETRY_MS;
    });
  }, [time]);
  const points = (found?.points ?? []).filter((p) => typeof p[field.key]?.avg === "number")
    .map((p) => ({ t: Date.parse(p.time), ...p[field.key] }));
  if (!points.length) {
    const text = failed ? "Last 24 h: could not be loaded" : "Last 24 h: loading…";
    return html`<p class="day">${found ? "No readings in the last 24 h" : text}</p>`;
  }
  const lowest = Math.min(...points.map((p) => p.min));
  const highest = Math.max(...points.map((p) => p.max));
  const text = `Last 24 h: ${parts(lowest, field.unit)[0]} to ${show(highest, field.unit)}`;
  const start = Date.parse(found.start), length = Date.parse(found.end) - start;
  const x = (t) => (100 * (t - start) / length).toFixed(2);
  const y = (v) => (38 - 36 * v / 100).toFixed(2); // 0 to 100 %, clear of the edges
  const gap = 2500 * found.bucket_s;
  const runs = [];
  points.forEach(({ t, avg }, i) => {
    if (!i || t - points[i - 1].t > gap) runs.push([]);
    runs.at(-1).push([x(t), y(avg)]);
  });
  const path = (run) => `M${run.map((p) => p.join(" ")).join("L")}h.01`;
  return html`
    <figure class="day">
      <svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img"
        aria-label=${`${field.title}. ${text}`}>
        ${runs.map((run) => html`
          <path class="area" d=${`${path(run)}V40H${run[0][0]}Z`} /><path d=${path(run)} />`)}
      </svg>
      <figcaption>${text}</figcaption>
    </figure>`;
}
