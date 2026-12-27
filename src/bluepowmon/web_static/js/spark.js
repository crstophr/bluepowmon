// Small lines of history points, as inline SVG.
import { html } from "../vendor/htm-preact.module.js";
import { parts, show } from "./format.js";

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

/** The line of one field on a scale of its own; nothing if there are no points. */
export function Spark({ found, field, hours, fine }) {
  const points = pointsOf(found, field.key);
  if (!points.length) return null;
  const averages = points.map((p) => p.avg);
  const low = Math.min(...averages), range = Math.max(...averages) - low;
  const y = (v) => (range ? 22 - 20 * (v - low) / range : 12); // of 24, clear of the edges
  const lowest = parts(Math.min(...points.map((p) => p.min)), field.unit, fine)[0];
  const highest = show(Math.max(...points.map((p) => p.max)), field.unit, fine);
  return html`
    <svg class="spark" viewBox="0 0 100 24" preserveAspectRatio="none" role="img"
      aria-label=${`Last ${hours} h: ${lowest} to ${highest}`}>
      ${paths(found, points, y).map(({ d }) => html`<path d=${d} />`)}
    </svg>`;
}
