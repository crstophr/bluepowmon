// Events: alerts, notes and changes in one list, newest first.
import { html, useEffect, useRef, useState } from "../vendor/htm-preact.module.js";
import { events, moment, request, since } from "./api.js";
import { declared, RESULTS } from "./change.js";
import { fullTime, said } from "./format.js";
import { decoded, replaceHash } from "./hash.js";

const ALL_HOURS = 87840; // the limit of the service
const LIMITS = [50, 200, 500]; // of each kind; the last is the limit of the service
const EVERY_MS = 30000;
const ANNOUNCED = "setting_changed"; // an alert that repeats a row of the change log
const SERVICE = "service"; // what the change log calls the service; events have no device then

/** The screen. The hash is #/events/<device or service>, without one for all. */
export function Events({ catalogue, path: [name], askedAt }) {
  const names = [...catalogue.devices.map((d) => d.name), SERVICE];
  const target = names.find((n) => n === decoded(name ?? ""));
  return html`
    <label class="top filter">Show
      <select value=${target ?? ""} onChange=${(event) => replaceHash(
        `#/events/${encodeURIComponent(event.target.value)}`)}>
        <option value="">everything</option>
        ${names.map((n) => html`<option key=${n} value=${n}>${n}</option>`)}
      </select></label>
    <${List} key=${target} target=${target} catalogue=${catalogue} time=${askedAt} />`;
}

/** The Events part of a device. */
export function DeviceEvents({ device, catalogue, askedAt }) {
  return html`
    <${List} target=${device.name} catalogue=${catalogue} time=${askedAt} />
    <a class="back" href="#/events">Events of everything ›</a>`;
}

/** Both logs as far back as both of them go: {rows, more}. */
async function load(target, limit) {
  const [past, changes] = await Promise.all([
    events(target === SERVICE ? "" : target, ALL_HOURS, limit),
    request(`/api/changes?limit=${limit}`)]);
  const cut = [past, changes].filter((rows) => rows.length === limit).map((rows) => rows.at(-1).time);
  const from = cut.sort().at(-1) ?? "";
  const rows = [...past.filter((e) => e.key !== ANNOUNCED), ...changes.filter((c) => !target || c.target === target)];
  return { more: cut.length > 0,
    rows: rows.filter((r) => r.time >= from).sort((a, b) => (a.time < b.time) - (a.time > b.time)) };
}

function List({ target, catalogue, time }) {
  const [{ found, error }, setState] = useState({ found: null, error: null });
  const [size, setSize] = useState(0);
  const asked = useRef({});
  useEffect(() => { // runs with every status, so only while the page is visible
    const { of, at } = asked.current;
    if (of === size && (!at || since(at) < EVERY_MS)) return;
    const mine = asked.current = { of: size }; // no time while it is running
    load(target, LIMITS[size]).then((answer) => ({ found: { ...answer, size }, error: null }),
      (e) => ({ error: e.message })).then((next) => {
      if (mine !== asked.current) return;
      mine.at = moment();
      setState((s) => ({ ...s, ...next }));
    });
  }, [time, size]);
  const last = size === LIMITS.length - 1;
  return html`
    <section class="card">
      <div role="alert">${error && html`<p class="error">Could not be loaded: ${error}</p>`}</div>
      ${!found && !error && html`<p class="hint">Loading…</p>`}
      ${found && !found.rows.length && html`<p class="hint">Nothing yet.</p>`}
      <ul class="log">${found?.rows.map((row) => html`<${Row} row=${row} catalogue=${catalogue} />`)}</ul>
      ${found?.more && (last ? found.size === size && html`<p class="hint">Older ones are not shown.</p>`
        : html`<button type="button" onClick=${() => setSize(size + 1)}>Show more</button>`)}
    </section>`;
}

function Row({ row, catalogue }) {
  const change = row.target !== undefined;
  const where = (change ? row.target : row.device) || SERVICE;
  const text = change
    ? `${declared(catalogue, where, row.key).title}: ${said(row.old)} → ${said(row.new)}. `
      + `${RESULTS[row.result] ?? row.result}${row.detail && ` (${row.detail})`}`
    : row.message;
  return html`
    <li><small>${fullTime(Date.parse(row.time) / 1000)} · ${where}</small>
      <b class=${`tier ${change ? "" : row.tier}`}>${change ? "change" : row.tier}</b>
      <span>${text}</span></li>`;
}
