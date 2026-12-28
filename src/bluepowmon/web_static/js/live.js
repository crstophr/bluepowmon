// The Live part of a device: every value of its last reading, by group.
import { html } from "../vendor/htm-preact.module.js";
import { history } from "./api.js";
import { difference, fieldParts } from "./format.js";
import { deviceLink } from "./hash.js";
import { Alerts } from "./overview.js";
import { Spark, useLines } from "./spark.js";

const LINE_HOURS = 6;
const LINE_POINTS = 48;
const MAX_FIELDS = 50; // in one history request; the limit of the service
// differences between values side by side that are small are drawn small: what the bars
// cover at least, by unit
const BARS_COVER = { V: 0.05, C: 5, A: 1, W: 10, "%": 5 };
const MARKED_PART = 5; // less apart than a fifth of that, and none is called the highest

export function Live({ device, askedAt }) {
  const { fields, now } = device, { mode, decision } = now;
  const lines = useLines(() => linesOf(device), askedAt);
  const valued = fields.filter((f) => (now.values[f.key] ?? null) !== null);
  const groups = [...grouped(valued.filter((f) => !f.raw), (f) => f.group)];
  const raw = valued.filter((f) => f.raw);
  return html`
    <${Alerts} devices=${[device]} />
    <div class=${device.old ? "live old" : "live"}>
      ${device.controllable && html`
        <dl class="card now">
          <div><dt>Mode</dt><dd>${mode}</dd></div>
          ${decision && html`<div><dt>Controller</dt><dd>${decision.reason}</dd></div>`}
        </dl>`}
      ${!fields.length && html`<p class="notice">This driver declares no values.</p>`}
      ${fields.length > 0 && !valued.length && html`<p class="notice">No values yet.</p>`}
      ${groups.length > 0 && html`
        <p class="hint">${lines.failed
          ? `The small charts of the last ${LINE_HOURS} h could not be ${lines.found ? "updated" : "loaded"}.`
          : `Small charts: the last ${LINE_HOURS} h. Each has its own scale, so compare shapes, not heights.`}</p>
        <div class="groups">
          ${groups.map(([title, shown]) => html`
            <${Group} key=${title} title=${title} fields=${shown} device=${device}
              lines=${lines.found ?? []} />`)}
        </div>`}
      ${raw.length > 0 && html`
        <details class="card raw">
          <summary>Raw data: ${raw.length} ${raw.length === 1 ? "value" : "values"} kept for diagnosis</summary>
          <dl class="states">
            ${raw.map((f) => html`
              <div key=${f.key}><dt><a href=${deviceLink(device.name, "charts", f.key)}>${f.title}</a></dt>
                <dd>${fieldParts(f, now.values[f.key]).join(" ").trim()}</dd></div>`)}
          </dl>
        </details>`}
    </div>`;
}

/** The history behind the small charts, as a list of answers. */
function linesOf({ name, fields }) {
  const barred = new Set(series(fields).flat());
  const keys = fields.filter((f) => !f.stepped && !f.raw && !barred.has(f)).map((f) => f.key);
  const sets = [];
  for (let i = 0; i < keys.length; i += MAX_FIELDS) sets.push(keys.slice(i, i + MAX_FIELDS));
  return Promise.all(sets.map((set) => history(name, set, LINE_HOURS, LINE_POINTS)));
}

/** The fields by what `by` says of them, in their order: a Map of lists. */
function grouped(fields, by) {
  const groups = new Map();
  for (const f of fields) groups.set(by(f), [...groups.get(by(f)) ?? [], f]);
  return groups;
}

const numbered = (field) => /^(.*?)(\d+)$/.exec(field.key);

/** The sets of fields that are the same quantity at numbered places: same group and
 *  unit, and keys that differ in the number at their end only. Without a unit nothing
 *  says that they can be compared, so those are no set. */
function series(fields) {
  const sets = grouped(fields.filter((f) => f.unit && !f.stepped && numbered(f)),
    (f) => JSON.stringify([f.group, f.unit, numbered(f)[1]]));
  return [...sets.values()].filter((set) => set.length > 1);
}

function Group({ title, fields, device, lines }) {
  const { values } = device.now;
  const isNumber = (f) => !f.stepped && typeof values[f.key] === "number";
  // the declared sets, as in linesOf, so that a field without a value now changes nothing
  const sets = series(device.fields)
    .map((set) => set.filter((f) => fields.includes(f) && isNumber(f)))
    .filter((set) => set.length);
  const bars = sets.filter((set) => set.length > 1); // one alone has nothing beside it
  const barred = new Set(bars.flat());
  const tiles = fields.filter((f) => isNumber(f) && !barred.has(f));
  const states = fields.filter((f) => !isNumber(f));
  // what is compared needs its small differences, also beside the bars
  const fine = (f) => sets.some(([first]) => first.unit === f.unit);
  return html`
    <section class="card group">
      <h3>${title}</h3>
      ${bars.map((set) => html`
        <${Bars} key=${set[0].key} fields=${set} device=${device} />`)}
      ${tiles.length > 0 && html`
        <div class="tiles">
          ${tiles.map((f) => {
            const [text, unit] = fieldParts(f, values[f.key], fine(f));
            return html`
              <a key=${f.key} class="tile" href=${deviceLink(device.name, "charts", f.key)}>
                <span>${f.title}</span> <b>${text} <small>${unit}</small></b>
                ${lines.map((found) => html`
                  <${Spark} found=${found} field=${f} hours=${LINE_HOURS} fine=${fine(f)} />`)}
              </a>`;
          })}
        </div>`}
      ${states.length > 0 && html`
        <dl class="states">
          ${states.map((f) => html`
            <div key=${f.key}><dt>${f.title}</dt>
              <dd>${fieldParts(f, values[f.key]).join(" ").trim()}</dd></div>`)}
        </dl>`}
    </section>`;
}

/** How far apart the values are; volts that are close in mV. */
function apart(low, high, unit) {
  const spread = high - low;
  return unit === "V" && spread < 1 ? `${Math.round(1000 * spread)} mV` : difference(low, high, unit);
}

/** At least two values side by side. */
function Bars({ fields, device }) {
  const { unit, title } = fields[0];
  const value = (f) => device.now.values[f.key];
  const said = (v) => fieldParts(fields[0], v, true);
  const lowest = Math.min(...fields.map(value)), highest = Math.max(...fields.map(value));
  const spread = Number((highest - lowest).toFixed(6)); // 3.34 - 3.33 is a little less than 0.01
  const least = BARS_COVER[unit] ?? 0;
  const covered = Math.max(1.4 * spread, least), bottom = (lowest + highest - covered) / 2;
  const height = (v) => (covered ? 100 * (v - bottom) / covered : 50);
  const even = !spread || spread < least / MARKED_PART;
  const mark = (v) => {
    if (even || fields.filter((f) => value(f) === v).length > 1) return null;
    if (v === highest) return "highest";
    return v === lowest ? "lowest" : null;
  };
  const [from, to] = [bottom, bottom + covered].map((v) => said(v)[0]);
  const number = numbered(fields[0])[2];
  const name = title.replace(new RegExp(`\\s*\\b${number}\\b`), "").trim();
  return html`
    <div class="set">
      <h4>${name}<span>spread ${apart(lowest, highest, unit)}${even && " · even"}</span></h4>
      <div class="bars">
        ${fields.map((f) => html`
          <a key=${f.key} class=${mark(value(f))} href=${deviceLink(device.name, "charts", f.key)}
            aria-label=${[f.title, said(value(f)).join(" "), mark(value(f))].filter(Boolean).join(", ")}>
            <span class="column"><i style=${{ height: `${height(value(f))}%` }} /></span>
            <b>${said(value(f))[0]}</b>
            <span>${numbered(f)[2]}</span>
            <span class="mark">${{ highest: "▲ highest", lowest: "▼ lowest" }[mark(value(f))]}</span>
          </a>`)}
      </div>
      <p class="hint">In ${said(lowest)[1]}. ${covered
        ? `The bars cover ${from} to ${to}.` : "All the same."}</p>
    </div>`;
}
