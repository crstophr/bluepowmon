// History: any values of any devices on one chart. A device's Charts part is the same
// with the values of that device only.
import { html, useEffect, useMemo, useRef, useState } from "../vendor/htm-preact.module.js";
import { Chart, COLOURS } from "./chart.js";
import { middle, plotted, RANGES, useHistory, zoomWindow } from "./chart-data.js";
import { serviceNow } from "./api.js";
import { duration, fieldParts, fullTime, parts, timeRange } from "./format.js";
import { decoded, deviceLink, replaceHash } from "./hash.js";

const DEFAULT_RANGE = RANGES.find((r) => r.id === "24h");
const SEARCH_FROM = 12; // fields of a device; fewer can be looked through
const FINE_SPAN = 0.5; // V between lowest and highest: then the third decimal counts
const EVENTS_SHOWN = 4;

const idOf = (device, key) => `${encodeURIComponent(device)}:${key}`;

/** The hash is #/history/<range>/<device>:<key>/..., and the range can be
 *  <range>~<from>~<to> in seconds while a part of it is shown. */
export function History({ catalogue, status, path: [time, ...ids] }) {
  const { devices } = catalogue;
  const write = (chosen, when) => replaceHash(`#/${["history", when, ...chosen].join("/")}`);
  return html`<${Charts} devices=${devices} status=${status} time=${time} write=${write}
    ids=${time === undefined ? firstChoice(devices) : ids.map(canonical)} />`;
}

/** The hash goes on with <key>,<key>.../<range>, the range as above. */
export function DeviceCharts({ device, status, path: [keys, time] }) {
  const chosen = keys === undefined
    ? device.fields.filter((f) => f.overview).map((f) => f.key)
    : decoded(keys).split(",").filter(Boolean);
  const write = (ids, when) => replaceHash(
    `${deviceLink(device.name, "charts")}/${ids.map((id) => id.split(":")[1]).join(",")}/${when}`);
  return html`<${Charts} devices=${[device]} status=${status} time=${time} write=${write}
    ids=${chosen.map((key) => idOf(device.name, key))} />`;
}

/** An id as idOf makes it: a browser or a person may write the same name differently. */
function canonical(text) {
  const at = text.lastIndexOf(":");
  return idOf(decoded(text.slice(0, Math.max(at, 0))), text.slice(at + 1));
}

/** What History starts with: how full the batteries are, else what the first device
 *  shows on the Overview. */
function firstChoice(devices) {
  const shown = devices.flatMap((d) => d.fields.filter((f) => f.overview)
    .map((f) => ({ id: idOf(d.name, f.key), device: d, field: f })));
  const levels = shown.filter((s) => s.field.unit === "%");
  return (levels.length ? levels : shown.filter((s) => s.device === devices[0]))
    .slice(0, COLOURS).map((s) => s.id);
}

function readTime(text = "") {
  const [id, from, to] = decoded(text).split("~");
  const zoom = { from: Number(from), to: Number(to) };
  return {
    range: RANGES.find((r) => r.id === id) ?? DEFAULT_RANGE,
    zoom: zoom.from > 0 && zoom.to > zoom.from && zoom.from < serviceNow() ? zoom : null,
  };
}

const writeTime = (range, zoom) => [range.id, ...(zoom ? [zoom.from, zoom.to] : [])].join("~");

/** `write(ids, time)` puts a choice into the hash, from where it comes back as `ids`
 *  and `time`. */
function Charts({ devices, status, ids, time, write }) {
  const box = useRef(null);
  const [refused, setRefused] = useState(null);
  const known = useMemo(() => new Map(devices.flatMap((d) => d.fields.map(
    (field) => [idOf(d.name, field.key), { id: idOf(d.name, field.key), device: d.name, field }]))),
  [devices.map((d) => `${d.name} ${d.fields.length}`).join()]);
  const unique = [...new Set(ids)], found = unique.filter((id) => known.has(id));
  const chosen = found.slice(0, COLOURS);
  const slots = useSlots(chosen);
  const series = useMemo(() => chosen.map((id) => ({ ...known.get(id), slot: slots.get(id) })),
    [known, chosen.join("/")]);
  const { range, zoom } = readTime(time);
  const history = useHistory({ series, range, zoom, status, width: () => box.current.clientWidth });

  const change = (next, when = writeTime(range, zoom)) => {
    setRefused(null);
    write(next, when);
  };
  const toggle = (id) => {
    if (chosen.includes(id)) change(chosen.filter((other) => other !== id));
    else if (chosen.length < COLOURS) change([...chosen, id]);
    else setRefused(`At most ${COLOURS} values fit on one chart. Remove one first.`);
  };
  const zoomed = (from, to) => {
    const part = zoomWindow(from, to, serviceNow());
    change(chosen, writeTime(range, part));
  };
  return html`
    <section class="card charts"><div ref=${box}>
      <div class="ranges" role="group" aria-label="Time shown">
        ${RANGES.map((r) => html`
          <button key=${r.id} type="button" aria-pressed=${r === range && !zoom}
            onClick=${() => change(chosen, r.id)}>${r.title}</button>`)}
      </div>
      <${State} history=${history} zoom=${zoom} reset=${() => change(chosen, range.id)} />
      <div>
        ${unique.length > found.length && html`
          <p class="hint">${unique.length - found.length} of the values in this address do not
            exist here.</p>`}
        ${found.length > chosen.length && html`
          <p class="hint">At most ${COLOURS} values fit on one chart; the first ${COLOURS} are
            shown.</p>`}
      </div>
      <${Plot} series=${series} found=${history.found} zoom=${zoom} zoomed=${zoomed}
        failed=${history.error !== null} remove=${toggle} />
    </div></section>
    <${Picker} devices=${devices} chosen=${chosen} toggle=${toggle} refused=${refused} />`;
}

/** A colour for each series that stays when others come and go. */
function useSlots(ids) {
  const slots = useRef(new Map()).current;
  for (const id of slots.keys()) if (!ids.includes(id)) slots.delete(id);
  for (const id of ids) {
    if (slots.has(id)) continue;
    const used = new Set(slots.values());
    slots.set(id, [...Array(COLOURS).keys()].find((slot) => !used.has(slot)));
  }
  return slots;
}

/** What time is shown, whether something is loading, and what went wrong. */
function State({ history: { found, loading, error, retry }, zoom, reset }) {
  const from = zoom?.from ?? found?.from;
  const to = zoom?.to ?? (found?.zoomed ? found.to : undefined); // undefined is now
  return html`
    <div class="shown">
      <span>${from && timeRange(from, to)}</span>
      ${loading && html`<span class="loading">Loading…</span>`}
      ${zoom && html`<button type="button" onClick=${reset}>Reset zoom</button>`}
    </div>
    <div role="alert">${error && html`
      <p class="failed">Could not be loaded: ${error}.${found && " The chart is an earlier one."}
        <button type="button" disabled=${loading} onClick=${retry}>Try again</button></p>`}</div>`;
}

function Plot({ series, found, zoom, zoomed, failed, remove }) {
  const [cursor, setCursor] = useState(null);
  const drawn = useMemo(() => plotted(series, found?.entries ?? {}), [series, found]);
  const from = zoom?.from ?? found?.from, to = zoom?.to ?? found?.to;
  // the cursor may be from before the last change of the data
  const at = cursor?.indexes.length === drawn.series.length ? cursor : null;
  const label = `Chart of ${drawn.series.map((s) => `${s.device} ${s.field.title}`).join(", ")}`;
  const empty = found && (!found.times.length || (drawn.series.length > 0
    && !drawn.series.some((s) => found.entries[s.id].some(Boolean))));
  // Each part has an element of its own: this Preact can put a component that begins or
  // ends with something conditional in the wrong place among its neighbours
  return html`
    <div>
      ${!series.length && html`<p class="notice">Choose a value below.</p>`}
      ${series.length > 0 && !found && html`
        <p class="notice space">${failed ? "Nothing to show yet." : "Loading…"}</p>`}
      ${empty && html`<p class="notice space">No data in this range.</p>`}
      ${found && !empty && drawn.series.length > 0 && html`
        <div>
          <${Chart} times=${found.times} series=${drawn.series} axes=${drawn.axes}
            ranges=${drawn.ranges} from=${from} to=${to} marks=${found.marks} label=${label}
            zoomed=${zoomed}
            pointed=${(where, marks) => setCursor(where && { ...where, marks })} />
          <${Marked} marks=${at?.marks ?? []} />
          <p class="at">${at ? fullTime(at.time) : "The newest values shown:"}</p>
        </div>`}
    </div>
    <ul class="legend">
      ${series.map((s) => html`
        <${Entry} key=${s.id} series=${s} loaded=${found !== null} entries=${found?.entries[s.id]}
          drawn=${drawn.series.find((d) => d.id === s.id)} remove=${() => remove(s.id)}
          index=${at?.indexes[drawn.series.findIndex((d) => d.id === s.id)]}
          pointing=${at !== null} />`)}
    </ul>
    <div>${found && html`<${Notes} found=${found} series=${series} empty=${empty} />`}</div>`;
}

function Marked({ marks }) {
  return marks.length > 0 && html`
    <ul class="marked">
      ${marks.slice(-EVENTS_SHOWN).map((m) => html`<${Mark} mark=${m} />`)}
      ${marks.length > EVENTS_SHOWN && html`
        <li>and ${marks.length - EVENTS_SHOWN} more, see the list below</li>`}
    </ul>`;
}

const Mark = ({ mark }) => html`
  <li><b>▲ ${mark.tier}</b>, ${fullTime(mark.time)}: ${mark.message}</li>`;

/** One series: its colour, its name, and its value at the cursor or the newest one. */
function Entry({ series, entries, drawn, index, pointing, loaded, remove }) {
  const { field, device, slot } = series;
  const last = entries?.findLastIndex?.((e) => e) ?? -1;
  const entry = entries?.[pointing ? index : last];
  const unit = drawn?.shared ? ` · on the ${drawn.shared || "unitless"} axis` : "";
  const none = loaded && entries && last < 0;
  const fine = useMemo(() => drawn && spanOf(drawn) < FINE_SPAN, [drawn]);
  return html`
    <li>
      <i class=${field.stepped ? "swatch step" : "swatch"}
        style=${{ background: `var(--series-${slot + 1})` }} />
      <span>${device} · ${field.title}<small>
        ${none && " · no data in this range"}${unit}${drawn?.unscaled && !none && " · steps without an axis"}
      </small></span>
      <b>${entry ? value(field, entry, fine) : "–"}</b>
      <button type="button" aria-label=${`Remove ${device} ${field.title}`} onClick=${remove}>×</button>
    </li>`;
}

function spanOf({ low, high }) {
  const values = [...low, ...high].filter((v) => typeof v === "number");
  return Math.max(...values) - Math.min(...values);
}

/** The average with the lowest and highest; a state by its name. */
function value(field, entry, fine) {
  const { min, max } = entry, average = middle(entry);
  if (field.stepped) return fieldParts(field, average).join(" ").trim();
  // an average of whole numbers has decimals that say nothing
  const whole = Number.isInteger(min) && Number.isInteger(max);
  const text = (v) => fieldParts(field, whole && v !== null ? Number(v.toFixed(1)) : v, fine);
  const [low, high] = [min, max].map((v) => parts(v, field.unit, fine)[0]);
  if (average === null) return `${low} to ${text(max).join(" ")}`.trim();
  if (typeof entry.avg !== "number") {
    return `${(max ?? null) === null ? "from" : "up to"} ${text(average).join(" ")}`.trim();
  }
  const [middling, unit] = text(average);
  return html`${middling} <small>${unit}</small>${low !== high && low !== "–" && high !== "–"
    && html`<small class="band">${low} to ${high}</small>`}`;
}

function Notes({ found, series, empty }) {
  const { begins, marks, notes, bucket } = found;
  const quantities = series.some((s) => !s.field.stepped);
  return html`
    ${begins.map((b) => html`
      <p key=${b.device} class="hint">${b.some
        ? `Some of these values of ${b.device} are only there from ${fullTime(b.time)} on.`
        : `The readings of ${b.device} begin ${fullTime(b.time)}.`}</p>`)}
    ${!empty && quantities && html`
      <p class="hint">Line: average of ${duration(bucket)} each. Band: lowest to highest.</p>`}
    ${notes.map((note) => html`<p key=${note} class="hint">${note}</p>`)}
    ${marks.length > 0 && html`
      <details class="events">
        <summary>▲ ${marks.length} ${marks.length === 1 ? "alert" : "alerts"} in this time</summary>
        <ul>${[...marks].reverse().map((m) => html`<${Mark} mark=${m} />`)}</ul>
      </details>`}`;
}

function Picker({ devices, chosen, toggle, refused }) {
  const [open, setOpen] = useState(chosen.length === 0);
  useEffect(() => { if (!chosen.length) setOpen(true); }, [chosen.length]);
  const [text, setText] = useState("");
  const words = text.toLowerCase().split(/\s+/).filter(Boolean);
  const matches = (d) => d.fields.filter((f) => {
    const said = `${d.name} ${f.group} ${f.title}`.toLowerCase();
    return words.every((word) => said.includes(word));
  });
  const shown = devices.map((d) => ({ name: d.name, fields: matches(d) }))
    .filter((d) => d.fields.length);
  return html`
    <section class="card picker">
      <button type="button" class="more" aria-expanded=${open} onClick=${() => setOpen(!open)}>
        ${open ? "Close the list of values" : "+ Add a value"}</button>
      <div role="alert">${refused && html`<p class="error">${refused}</p>`}</div>
      ${open && html`
        ${devices.some((d) => d.fields.length > SEARCH_FROM) && html`
          <input type="search" placeholder="Search, for example voltage" aria-label="Search the values"
            value=${text} onInput=${(event) => setText(event.target.value)} />`}
        ${!shown.length && html`<p class="notice">Nothing found.</p>`}
        ${shown.map((d) => html`
          <details key=${`${d.name} ${words.length > 0}`} open=${devices.length === 1 || words.length > 0}>
            <summary>${d.name}</summary>
            ${[...new Set(d.fields.map((f) => f.group))].map((group) => html`
              <fieldset key=${group}>
                <legend>${group}</legend>
                ${d.fields.filter((f) => f.group === group).map((f) => {
                  const id = idOf(d.name, f.key), checked = chosen.includes(id);
                  return html`
                    <label key=${f.key}>
                      <input type="checkbox" checked=${checked} onClick=${(event) => {
                        toggle(id);
                        if (!checked && chosen.length >= COLOURS) event.preventDefault();
                      }} />
                      ${f.title}${f.unit && html` <small>${parts(0, f.unit)[1]}</small>`}
                    </label>`;
                })}
              </fieldset>`)}
          </details>`)}`}
    </section>`;
}
