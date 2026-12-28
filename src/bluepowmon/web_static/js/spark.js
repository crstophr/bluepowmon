// Small lines of history points, as inline SVG.
import { html, useEffect, useRef, useState } from "../vendor/htm-preact.module.js";
import { moment, since } from "./api.js";
import { fieldParts } from "./format.js";

const EVERY_MS = 300000;
const RETRY_MS = 30000;
// what a line covers at least, by unit, so that what hardly changes looks flat
const COVER = { V: 0.1, A: 1, W: 10, C: 2, "%": 5, Ah: 1, Wh: 10 };
const FINE_COVER = { ...COVER, V: 0.02 };

/** What `load` gives, asked for again every few minutes: {found, failed}, with the last
 *  answer, or null, and whether there was none this time. `time` is that of the status. */
export function useLines(load, time) {
  const [state, setState] = useState({ found: null, failed: false });
  const asked = useRef(null); // {at, wait}: not again before that has passed
  useEffect(() => { // runs with every status, so only while the page is visible
    if (asked.current && since(asked.current.at) < asked.current.wait) return;
    asked.current = { at: moment(), wait: Infinity }; // while this one is running
    load().then((found) => ({ found, failed: false }), () => ({ failed: true })).then((next) => {
      asked.current = { at: moment(), wait: next.failed ? RETRY_MS : EVERY_MS };
      setState((s) => ({ ...s, ...next }));
    });
  }, [time]);
  return state;
}

/** The points of an answer of history() that have this field, as {t, avg, min, max}. */
export function pointsOf(found, key) {
  return (found?.points ?? []).filter((p) => typeof p[key]?.avg === "number")
    .map((p) => ({ t: Date.parse(p.time), ...p[key] }));
}

/** SVG paths through the averages of these points, 100 wide, a new one after every
 *  gap in the readings: [{d, from}] with `from` the x it starts at. `y` places a value. */
export function paths(found, points, y) {
  const start = Date.parse(found.start), length = Date.parse(found.end) - start;
  const gap = 2500 * found.bucket_s;
  const runs = [];
  points.forEach(({ t, avg }, i) => {
    if (!i || t - points[i - 1].t > gap) runs.push([]);
    runs.at(-1).push([(100 * (t - start) / length).toFixed(2), y(avg).toFixed(2)]);
  });
  // the last bit makes a single point visible
  return runs.map((run) => ({ d: `M${run.map((p) => p.join(" ")).join("L")}h.01`, from: run[0][0] }));
}

/** The line of one field on a scale of its own; nothing if there are no points,
 *  or for a count that stays the same. */
export function Spark({ found, field, hours, fine }) {
  const points = pointsOf(found, field.key);
  if (!points.length) return null;
  const averages = points.map((p) => p.avg);
  const low = Math.min(...averages), high = Math.max(...averages);
  if (!field.unit && low === high) return null;
  const range = Math.max(high - low, (fine ? FINE_COVER : COVER)[field.unit] ?? 1);
  const y = (v) => 12 - 20 * (v - (low + high) / 2) / range; // of 24, clear of the edges
  const lowest = fieldParts(field, Math.min(...points.map((p) => p.min)), fine)[0];
  const highest = fieldParts(field, Math.max(...points.map((p) => p.max)), fine).join(" ");
  return html`
    <svg class="spark" viewBox="0 0 100 24" preserveAspectRatio="none" role="img"
      aria-label=${`Last ${hours} h: ${lowest} to ${highest}`}>
      ${paths(found, points, y).map(({ d }) => html`<path d=${d} />`)}
    </svg>`;
}
