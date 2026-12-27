// The Live part of a device: every value of its last reading, by group.
import { html, useEffect, useState } from "../vendor/htm-preact.module.js";
import { history } from "./api.js";
import { difference, fieldParts, parts, show } from "./format.js";
import { deviceLink } from "./hash.js";
import { Alerts } from "./overview.js";
import { Spark } from "./spark.js";

const LINE_HOURS = 6;
const LINE_POINTS = 48;
const MAX_FIELDS = 50; // in one history request; the limit of the service

export function Live({ device, refresh }) {
  const { fields, now } = device;
  const lines = useLines(device);
  const valued = fields.filter((f) => (now.values[f.key] ?? null) !== null);
  const groups = [...grouped(valued, (f) => f.group)];
  return html`
    <${Alerts} devices=${[device]} />
    <div class=${device.old ? "live old" : "live"}>
      <${Now} device=${device} refresh=${refresh} />
      ${!fields.length && html`<p class="notice">This driver declares no values.</p>`}
      ${fields.length > 0 && !groups.length && html`<p class="notice">No values yet.</p>`}
      ${groups.length > 0 && html`
        <p class="hint">${lines.failed
          ? `The small charts of the last ${LINE_HOURS} h could not be loaded.`
          : `Small charts: the last ${LINE_HOURS} h, each on its own scale.`}</p>
        <div class="cards">
          ${groups.map(([title, shown]) => html`
            <${Group} key=${title} title=${title} fields=${shown} device=${device}
              lines=${lines.found} />`)}
        </div>`}
    </div>`;
}

/** What the controller does, and the button for a new reading. */
function Now({ device, refresh }) {
  const [reading, setReading] = useState(false);
  const [error, setError] = useState(null);
  const read = async () => {
    setReading(true);
    try {
      await refresh(device.name);
      setError(null);
    } catch (e) {
      setError(e.message);
    }
    setReading(false);
  };
  const { mode, decision } = device.now;
  return html`
    <div class="card now">
      ${device.controllable && html`
        <dl>
          <div><dt>Mode</dt><dd>${mode}</dd></div>
          ${decision && html`<div><dt>Controller</dt><dd>${decision.reason}</dd></div>`}
        </dl>`}
      <div class="read">
        <button type="button" disabled=${reading} onClick=${read}>
          ${reading ? "Reading…" : "Read now"}</button>
        <span class="error" role="alert">${error}</span>
      </div>
    </div>`;
}

/** The history behind the small charts, asked for once: {found: [answer], failed}. */
function useLines({ name, fields }) {
  const [lines, setLines] = useState({ found: [], failed: false });
  useEffect(() => {
    const barred = new Set(series(fields).flat());
    const keys = fields.filter((f) => !f.stepped && !barred.has(f)).map((f) => f.key);
    for (let i = 0; i < keys.length; i += MAX_FIELDS) {
      history(name, keys.slice(i, i + MAX_FIELDS), LINE_HOURS, LINE_POINTS).then(
        (answer) => setLines((l) => ({ ...l, found: [...l.found, answer] })),
        () => setLines((l) => ({ ...l, failed: true })));
    }
  }, [name]);
  return lines;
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
  // the declared sets, as in useLines, so that a field without a value now changes nothing
  const bars = series(device.fields)
    .map((set) => set.filter((f) => fields.includes(f) && isNumber(f)))
    .filter((set) => set.length);
  const barred = new Set(bars.flat());
  const tiles = fields.filter((f) => isNumber(f) && !barred.has(f));
  const states = fields.filter((f) => !isNumber(f));
  // what is compared needs its small differences, also beside the bars
  const fine = (f) => bars.some(([first]) => first.unit === f.unit);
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

function Bars({ fields, device }) {
  const { unit, title } = fields[0];
  const value = (f) => device.now.values[f.key];
  const lowest = Math.min(...fields.map(value)), highest = Math.max(...fields.map(value));
  const margin = (highest - lowest) / 5;
  const height = (v) => (margin ? 100 * (v - lowest + margin) / (7 * margin) : 50);
  const mark = (v) => {
    if (!margin) return null;
    if (v === highest) return "highest";
    return v === lowest ? "lowest" : null;
  };
  const number = numbered(fields[0])[2];
  const name = title.replace(new RegExp(`\\s*\\b${number}\\b`), "").trim();
  return html`
    <div class="set">
      <h4>${name}${fields.length > 1
        && html`<span>spread ${difference(lowest, highest, unit)}</span>`}</h4>
      <div class="bars">
        ${fields.map((f) => html`
          <a key=${f.key} class=${mark(value(f))} href=${deviceLink(device.name, "charts", f.key)}
            aria-label=${[f.title, show(value(f), unit, true), mark(value(f))].filter(Boolean).join(", ")}>
            <span class="column"><i style=${{ height: `${height(value(f))}%` }} /></span>
            <b>${parts(value(f), unit, true)[0]}</b>
            <span>${numbered(f)[2]}</span>
            <span class="mark">${{ highest: "▲ highest", lowest: "▼ lowest" }[mark(value(f))]}</span>
          </a>`)}
      </div>
      <p class="hint">${margin
        ? `In ${parts(lowest, unit)[1]}. The bars start just below the lowest value, not at 0.`
        : `In ${parts(lowest, unit)[1]}.${fields.length > 1 ? " All the same." : ""}`}</p>
    </div>`;
}
