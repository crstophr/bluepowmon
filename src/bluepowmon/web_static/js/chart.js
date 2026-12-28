// The chart: uPlot with a line, a band from lowest to highest, marks on the time axis,
// and zooming by mouse and touch. Data in, chart out: it asks nobody for anything.
import { html, useEffect, useRef } from "../vendor/htm-preact.module.js";
import { shortTime, tick } from "./format.js";

/** How many series have a colour of their own: --series-1 and so on in app.css. */
export const COLOURS = 8;
const DAY_S = 86400;
const NEAR_PX = 16; // a mark this close to the cursor is meant
const DRAG_PX = 8; // less is a click

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const colour = (slot, alpha = "") => css(`--series-${slot + 1}`) + alpha;

/**
 *   times    of the data, in seconds
 *   series   [{id, slot, scale, stepped, line, low, high}], the last three as long as
 *            `times`; null is a gap, undefined no data of this series at that time
 *   axes     [{scale, unit, names}], at most two; names: {value: text} for states, or null
 *   ranges   {scale: [lowest, highest]} of the scales that do not follow their values
 *   spans    {scale: what it covers at least} of those that do, where there is such a limit
 *   from, to the time shown, in seconds
 *   marks    [{time}] in seconds
 *   zoomed(from, to)         the user chose this time
 *   pointed(indexes, marks)  the index into the data for each series and the marks at the
 *                            cursor; or null, when there is none
 */
export function Chart(props) {
  const { times, series, axes, ranges, spans, from, to, marks, label } = props;
  const box = useRef(null);
  const plot = useRef(null);
  const latest = useRef(props); // for what uPlot calls later
  latest.current = props;
  const structure = JSON.stringify([
    series.map((s) => [s.id, s.slot, s.scale, s.stepped]), axes, ranges, spans]);

  useEffect(() => {
    const u = new uPlot(options(latest, box.current), [[], ...series.flatMap(() => [[], [], []])],
      box.current);
    plot.current = u;
    const stopTouch = touch(u, latest);
    const fit = new ResizeObserver(() => {
      const size = sizeOf(box.current);
      if (size.width > 0 && size.width !== u.width) u.setSize(size);
    });
    fit.observe(box.current);
    const theme = matchMedia("(prefers-color-scheme: dark)");
    const repaint = () => u.redraw();
    theme.addEventListener("change", repaint);
    return () => {
      theme.removeEventListener("change", repaint);
      fit.disconnect();
      stopTouch();
      u.destroy();
    };
  }, [structure]);

  useEffect(() => {
    const u = plot.current;
    u.batch(() => {
      u.setData([times, ...series.flatMap((s) => [s.low, s.high, s.line])], false);
      u.setScale("x", { min: from, max: to });
    });
    const { left, top } = u.cursor; // it stays in place, but over other data
    if (left >= 0) u.setCursor({ left, top });
  }, [structure, times, series, from, to]);
  useEffect(() => { plot.current.redraw(false); }, [marks]);

  return html`
    <div>
      <div class="units" aria-hidden="true">
        ${axes.map((a) => html`<span key=${a.scale}>${a.unit}</span>`)}</div>
      <div class="plot" ref=${box} role="img" aria-label=${label} />
    </div>`;
}

/** Whether an axis shows names of states: it is wider, and has no numbers between them. */
const named = (names) => Boolean(names) && Object.keys(names).length > 0;

const sizeOf = (box) => ({
  width: box.clientWidth, height: box.clientWidth < 500 ? 260 : 340 });

function options(latest, box) {
  const { series, axes, ranges, spans } = latest.current;
  const dim = () => css("--dim");
  const grid = { stroke: () => css("--edge"), width: 1 };
  const ticks = { ...grid, size: 5 };
  const font = "12px system-ui, sans-serif";
  const scales = { x: { time: true } };
  for (const { scale } of series) {
    scales[scale] = {
      range: ranges[scale] ?? ((u, low, high) => around(low, high, spans[scale] ?? 0)) };
  }
  return {
    ...sizeOf(box),
    legend: { show: false },
    padding: [10, axes.length > 1 ? 0 : 26, 0, 0],
    scales,
    axes: [
      { stroke: dim, grid, ticks, font, space: 64, size: 44, values: timeTexts },
      ...axes.map(({ scale, names }, i) => ({
        scale, stroke: dim, font, ticks, size: named(names) ? 116 : 50, side: i ? 1 : 3, space: 34,
        grid: i ? { show: false } : grid,
        ...(names && { incrs: [1, 2, 5, 10, 20, 50, 100, 1000, 10000, 100000] }),
        values: (u, splits, axis, space, step) => splits.map((v) => (named(names) ? names[v] ?? "" : tick(v, step))),
      })),
    ],
    series: [{}, ...series.flatMap(({ scale, slot, stepped }) => {
      const edge = { scale, width: 0, stroke: "transparent", points: { show: false } };
      const stroke = () => colour(slot);
      return [edge, edge, {
        scale, stroke, width: 2, points: { stroke, fill: stroke, size: 5 },
        ...(stepped && { paths: uPlot.paths.stepped({ align: 1 }) }),
      }];
    })],
    bands: series.flatMap(({ slot, stepped }, i) => (stepped ? [] : [{
      series: [3 * i + 2, 3 * i + 1], fill: () => colour(slot, "38") }])),
    cursor: {
      y: false,
      points: { size: (u, i) => (i % 3 ? 0 : 9), width: 0 },
      drag: { x: true, y: false, setScale: false, dist: DRAG_PX },
      bind: { dblclick: () => null },
    },
    hooks: {
      setCursor: [(u) => {
        const { left, idx, idxs } = u.cursor;
        const { marks, pointed } = latest.current;
        if (!(left >= 0) || idx === null || idx === undefined) pointed(null);
        else {
          pointed({ time: u.data[0][idx], indexes: series.map((s, i) => idxs[3 * i + 3]) },
            marks.filter((m) => Math.abs(u.valToPos(m.time, "x") - left) <= NEAR_PX));
        }
      }],
      setSelect: [(u) => {
        const { left, width } = u.select;
        if (width < DRAG_PX) return;
        u.setSelect({ left: 0, width: 0, top: 0, height: 0 }, false);
        latest.current.zoomed(u.posToVal(left, "x"), u.posToVal(left + width, "x"));
      }],
      draw: [(u) => drawMarks(u, latest.current.marks)],
    },
  };
}

/** The range of a scale: some room around the values, also when all are the same,
 *  and `span` at least, so that small changes look small. */
function around(low, high, span) {
  if (low === null || low === undefined) return [null, null];
  if (low === high) {
    const room = Math.max(Math.abs(low) * 0.01, 0.1, span / 2);
    return [low - room, high + room];
  }
  const more = Math.max(0, span - (high - low)) / 2;
  return uPlot.rangeNum(low - more, high + more, 0.1, true);
}

/** Times under the axis; the day also under the first one and where it changes. */
function timeTexts(u, splits, axis, space, step) {
  let last = null;
  return splits.map((s) => {
    const day = shortTime(s, step >= 28 * DAY_S ? "month" : "day");
    if (step >= DAY_S) return day;
    const text = shortTime(s, "time") + (day === last ? "" : `\n${day}`);
    last = day;
    return text;
  });
}

/** A dashed line with a triangle on the axis. */
function drawMarks(u, marks) {
  const { ctx } = u, { left, top, width, height } = u.bbox, px = devicePixelRatio;
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, top, width, height);
  ctx.clip();
  ctx.strokeStyle = ctx.fillStyle = css("--text");
  ctx.lineWidth = px;
  for (const { time } of marks) {
    const x = u.valToPos(time, "x", true), bottom = top + height;
    ctx.globalAlpha = 0.45;
    ctx.setLineDash([3 * px, 4 * px]);
    ctx.beginPath();
    ctx.moveTo(x, top);
    ctx.lineTo(x, bottom);
    ctx.stroke();
    ctx.globalAlpha = 1;
    ctx.beginPath();
    ctx.moveTo(x - 6 * px, bottom);
    ctx.lineTo(x + 6 * px, bottom);
    ctx.lineTo(x, bottom - 11 * px);
    ctx.fill();
  }
  ctx.restore();
}

/**
 * uPlot knows the mouse only. One finger moves the cursor, two stretch and shift the
 * time shown. Up and down stay with the browser (touch-action in app.css), so the page
 * scrolls; it then takes the finger away with pointercancel.
 */
function touch(u, latest) {
  const fingers = new Map(); // pointer id: x in the plot
  let held = null; // the times under the two fingers when the second came down
  const { over } = u;
  const place = (event) => event.clientX - over.getBoundingClientRect().left;
  const show = (from, to) => u.setScale("x", { min: from, max: to });

  function stretched() {
    const [a, b] = [...fingers.values()].sort((p, q) => p - q);
    const perPx = (held[1] - held[0]) / Math.max(b - a, 10);
    const from = held[0] - a * perPx;
    return [from, from + over.clientWidth * perPx];
  }
  function down(event) {
    if (event.pointerType === "mouse" || fingers.size === 2) return;
    over.setPointerCapture(event.pointerId);
    fingers.set(event.pointerId, place(event));
    if (fingers.size === 2) {
      held = [...fingers.values()].sort((p, q) => p - q).map((x) => u.posToVal(x, "x"));
      u.setCursor({ left: -10, top: -10 });
    }
  }
  function move(event) {
    if (!fingers.has(event.pointerId)) return;
    fingers.set(event.pointerId, place(event));
    if (held) show(...stretched());
    else u.setCursor({ left: Math.min(Math.max(place(event), 0), over.clientWidth), top: 0 });
  }
  function up(event) {
    if (!fingers.has(event.pointerId)) return;
    const chosen = held && event.type === "pointerup" ? stretched() : null;
    if (held) fingers.clear(); // the finger that stays does nothing more
    else fingers.delete(event.pointerId);
    if (chosen) latest.current.zoomed(...chosen);
    // what came of it: perhaps the same time as before, and then nothing else draws it
    if (held) requestAnimationFrame(() => show(latest.current.from, latest.current.to));
    held = null;
  }
  const events = { pointerdown: down, pointermove: move, pointerup: up, pointercancel: up };
  for (const [name, act] of Object.entries(events)) over.addEventListener(name, act);
  return () => {
    for (const [name, act] of Object.entries(events)) over.removeEventListener(name, act);
  };
}
