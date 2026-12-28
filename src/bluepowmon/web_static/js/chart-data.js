// The history behind a chart: loads it for several devices and puts it on one time axis.
import { useEffect, useRef, useState } from "../vendor/htm-preact.module.js";
import { events, history, moment, serviceNow, since } from "./api.js";
import { fullTime, inShownUnit, shownUnit } from "./format.js";

export const RANGES = [
  { id: "1h", title: "1 h", hours: 1 }, { id: "6h", title: "6 h", hours: 6 },
  { id: "24h", title: "24 h", hours: 24 }, { id: "7d", title: "7 d", hours: 168 },
  { id: "30d", title: "30 d", hours: 720 }, { id: "all", title: "All", hours: 87840 }];
const MAX_HOURS = 87840; // the limit of the service
const MAX_EVENTS = 500; // likewise
const MAX_MARKS = 100;
const RELOAD_MS = 60000; // or a bucket, if that is longer: sooner there is nothing to see
const RETRY_MS = 900000; // at most; each failure in a row doubles the wait
const HOUR_S = 3600;
const MIN_BUCKET_S = 5; // the times of the answer are whole seconds
// what a scale covers at least, by the unit shown, so that noise does not fill the chart
const LANE = 0.05, LANES = 6; // of the height, and how many before they share
const SPANS = { V: 0.05, A: 1, W: 10, "°C": 2, "°F": 4, Ah: 1, Wh: 10 };

/** The chosen time as it can be asked for: not too short, and nothing after now. */
export function zoomWindow(from, to, now) {
  const length = Math.max(to - from, 600);
  const end = Math.min(Math.round((from + to + length) / 2), Math.floor(now));
  return { from: Math.round(end - length), to: end };
}

/**
 * Loads the history of `series` ([{id, device, field}]) and keeps it up to date while
 * the time shown ends now. `status` says since when there are readings. `width()` is the
 * chart's in px. What was found last stays
 * until there is something newer:
 *   {found, loading, error, retry}, found: null or the result of load()
 */
export function useHistory({ series, range, zoom, status, width }) {
  const [state, setState] = useState({ found: null, loading: false, error: null });
  const again = useRef(() => {});
  const firsts = series.map((s) => status.devices[s.device]?.first_reading).filter(Boolean);
  const failing = series.map((s) => s.device)
    .filter((device) => status.devices[device]?.summaries_failing);
  const wanted = JSON.stringify([series.map((s) => s.id), range.id, zoom, firsts, failing]);
  useEffect(() => {
    if (!series.length) {
      setState({ found: null, loading: false, error: null });
      return undefined;
    }
    const abort = new AbortController();
    let timer, busy = false, tried = null, wait = RELOAD_MS, failures = 0;
    const visible = () => document.visibilityState === "visible";
    async function run() {
      if (busy) return;
      clearTimeout(timer);
      busy = true;
      setState((s) => ({ ...s, loading: true }));
      let change;
      try {
        const found = await load(
          { series, range, zoom, firsts, failing, points: width() }, abort.signal);
        change = { found, error: null };
        wait = Math.max(RELOAD_MS, found.bucket * 1000);
        failures = 0;
      } catch (error) {
        change = { error: error.message };
        wait = Math.min(RELOAD_MS * 2 ** failures, RETRY_MS);
        failures += 1;
      }
      if (abort.signal.aborted) return;
      busy = false;
      tried = moment();
      setState((s) => ({ ...s, ...change, loading: false }));
      if (!zoom) timer = setTimeout(() => visible() && run(), wait);
    }
    const shown = () => {
      if (!zoom && visible() && tried && since(tried) >= wait) run();
    };
    again.current = () => {
      failures = 0;
      run();
    };
    document.addEventListener("visibilitychange", shown);
    run();
    return () => {
      abort.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", shown);
    };
  }, [wanted]);
  return { ...state, retry: () => again.current() };
}

const seconds = (time) => Date.parse(time) / 1000;

function ask(device, keys, from, to, points, now, signal) {
  const hours = Math.min((to - from) / HOUR_S, MAX_HOURS);
  return history(device, keys, hours, points,
    { endHoursAgo: Math.max(0, (now - to) / HOUR_S), signal });
}

/**
 * {from, to, zoomed, bucket, times, entries, begins, marks, notes}
 *   entries  by series id, as long as times: {avg, min, max}, null in a gap, or undefined
 *            where only other series have a point
 *   begins   [{device, time, some}]: no readings from before that time, or not of all fields
 *   marks    [{time, device, tier, message}], oldest first
 *   notes    what to say about the marks and what is missing
 */
async function load({ series, range, zoom, firsts, failing, points }, signal) {
  const devices = grouped(series);
  const present = serviceNow();
  const to = zoom?.to ?? present;
  let from = zoom?.from ?? to - range.hours * HOUR_S;
  if (!zoom && range.id === "all") {
    // half an hour at least, for a service that has only just begun
    from = Math.max(from, Math.min(to - HOUR_S / 2, ...firsts.map(seconds)));
  }
  const count = Math.round(Math.max(10, Math.min(
    Math.max(100, Math.min(500, points)), (to - from) / MIN_BUCKET_S)));
  const [answers, past] = await Promise.all([
    Promise.all([...devices].map(([device, wanted]) => (
      ask(device, wanted.map((s) => s.field.key), from, to, count, present, signal)))),
    alerts([...devices.keys()], from, to, present, signal)]);
  const merged = merge(answers, devices);
  for (const { device, not_summarised: left } of answers) {
    if (left) {
      past.notes.push(`${device}: ${fullTime(seconds(left.from))} to ${
        fullTime(seconds(left.to))} is ${failing.includes(device)
        ? "not shown: its hourly summaries cannot be made at present"
        : "still being prepared and not shown yet"}.`);
    }
  }
  return {
    from: zoom ? from : firstShown(range, from, to, merged.times),
    to, zoomed: zoom !== null, bucket: (to - from) / count, ...merged, ...past,
    begins: answers.filter((a) => a.truncated_before).map((a) => {
      const time = seconds(a.truncated_before);
      return { device: a.device, time,
        some: a.points.some((p) => seconds(p.time) < time - a.bucket_s) };
    }),
  };
}

/** Where the chart of a range begins: not long before there are readings. */
function firstShown(range, from, to, times) {
  if (range.id === "all") return times[0] ?? from;
  // from the first reading found; half an hour at least, as for all time
  return Math.max(from, Math.min(times[0] ?? from, to - HOUR_S / 2));
}

function grouped(series) {
  const devices = new Map();
  for (const s of series) devices.set(s.device, [...devices.get(s.device) ?? [], s]);
  return devices;
}

/** The answers on one time axis. Each covers the same time in as many buckets, but the
 *  service takes "now" a little later for each, so what counts is the bucket. */
function merge(answers, devices) {
  const start = seconds(answers[0].start), bucket = answers[0].bucket_s;
  const byIndex = answers.map((a) => new Map(a.points.map(
    (p) => [Math.round((seconds(p.time) - start) / bucket), p])));
  const indexes = [...new Set(byIndex.flatMap((points) => [...points.keys()]))]
    .sort((a, b) => a - b);
  // a place for the gap of a series where no other has a point
  const limits = byIndex.map((points) => gapOf([...points.keys()]));
  const holes = byIndex.flatMap((points, i) => [...points.keys()].flatMap(
    (at, k, all) => (all[k + 1] - at > limits[i] ? [at + 1] : [])));
  const axis = [...new Set([...indexes, ...holes])].sort((a, b) => a - b);
  const entries = {};
  answers.forEach((answer, i) => {
    for (const { id, field } of devices.get(answer.device)) {
      entries[id] = spread(axis, byIndex[i], field.key, limits[i]);
    }
  });
  return { times: axis.map((index) => start + index * bucket), entries };
}

/** How many buckets apart two points may be without a gap between them. The service is
 *  asked for more buckets than it has readings when the time is short. */
function gapOf(indexes) {
  const steps = indexes.slice(1).map((at, i) => at - indexes[i]).sort((a, b) => a - b);
  return Math.max(2.5, 3 * (steps[Math.floor(steps.length / 2)] ?? 1));
}

function spread(axis, points, key, limit) {
  const found = axis.map(
    (index) => (points.has(index) ? points.get(index)[key] ?? null : undefined));
  let last = -Infinity;
  const before = axis.map((index) => { // the last reading up to here
    if (points.has(index)) last = index;
    return last;
  });
  let next = Infinity;
  for (let i = axis.length - 1; i >= 0; i -= 1) {
    if (points.has(axis[i])) next = axis[i];
    else {
      const open = before[i] === -Infinity ? next - axis[i] : axis[i] - before[i];
      const apart = Number.isFinite(next - before[i]) ? next - before[i] : open;
      if (apart > limit) found[i] = null;
    }
  }
  return found;
}

/** The alerts raised in this time. They are an extra: without them there is a note. */
async function alerts(devices, from, to, now, signal) {
  const notes = [];
  let found;
  try {
    found = await Promise.all(devices.map((device) => (
      events(device, Math.min((now - from) / HOUR_S, MAX_HOURS), MAX_EVENTS, signal))));
  } catch {
    return { marks: [], notes: ["The alerts could not be loaded."] };
  }
  found.forEach((rows, i) => {
    if (rows.length === MAX_EVENTS && seconds(rows.at(-1).time) > from) {
      notes.push(`${devices[i]} has too many events to mark the alerts from before`
        + " the first mark. Choose a later or shorter time.");
    }
  });
  const marks = found.flat().filter((e) => ["raised", "returned"].includes(e.kind))
    .map(({ time, device, tier, message }) => ({ time: seconds(time), device, tier, message }))
    .filter((e) => e.time >= from && e.time <= to).sort((a, b) => a.time - b.time);
  if (marks.length > MAX_MARKS) {
    notes.push(`Only the last ${MAX_MARKS} of ${marks.length} alerts are marked.`);
  }
  return { marks: marks.slice(-MAX_MARKS), notes };
}

/**
 * What the chart needs of `series` that were found, in the units shown. Each gets a
 * `scale`; at most two scales have an axis:
 *   {series: [{...series, scale, unaxed, unscaled, line, low, high}],
 *    axes: [{scale, unit, names}], ranges: {scale: [lowest, highest]},
 *    spans: {scale: what it covers at least}}
 * A unit without an axis keeps its own scale (`unaxed`): on the axis of another unit it
 * would be misread, and would flatten the lines there.
 * States without an axis are drawn on a scale of their own each: they are names, not
 * quantities, and beside voltages, percents or larger codes their steps could not be
 * seen. Those scales put them in lanes at the bottom, one above the other.
 */
export function plotted(series, entries) {
  const drawn = series.filter((s) => entries[s.id]).map((s) => {
    const each = (pick) => entries[s.id].map(
      (e) => e && (inShownUnit(pick(e), s.field.unit) ?? null));
    return {
      ...s, stepped: s.field.stepped, unit: shownUnit(s.field.unit),
      // on or off needs no axis: it has a lane at the bottom, where it is not taken for a quantity
      lane: s.field.stepped && s.field.states.length === 2,
      scale: s.field.stepped ? `state ${s.field.unit}` : `unit ${s.field.unit}`,
      line: each(middle), low: each((e) => e.min ?? e.avg), high: each((e) => e.max ?? e.avg),
    };
  });
  const scaleOf = (scale, own) => {
    const values = own.flatMap((s) => [...s.low, ...s.high]).filter((v) => typeof v === "number");
    return {
      scale, unit: own[0].unit, state: own[0].stepped, lane: own[0].lane, names: namesOf(own),
      low: Math.min(...values), high: Math.max(...values), known: values.length > 0,
    };
  };
  for (const s of drawn) if (s.lane) s.scale = s.id;
  const scales = [...new Set(drawn.map((s) => s.scale))].map(
    (scale) => scaleOf(scale, drawn.filter((s) => s.scale === scale)));
  const known = scales.filter((s) => s.known);
  const axes = [...known.filter((s) => !s.state), ...known.filter((s) => s.state && !s.lane)].slice(0, 2);
  const placed = drawn.map((s) => {
    const bare = !axes.some((a) => a.scale === s.scale), unscaled = s.stepped && bare;
    return { ...s, scale: unscaled ? s.id : s.scale, unaxed: !s.stepped && bare, unscaled };
  });
  const lanes = placed.filter((s) => s.unscaled).map((s) => scaleOf(s.id, [s]))
    .filter((s) => s.known);
  const extent = (s) => {
    const values = [s.low, s.high, ...Object.keys(s.names ?? {}).map(Number)];
    const low = Math.min(...values), high = Math.max(...values);
    return [low, high, high - low || 1];
  };
  const quantities = scales.filter((s) => !s.state);
  const percents = known.filter((s) => !s.state && s.unit === "%");
  return {
    series: placed,
    axes: axes.map(({ scale, unit, names }) => ({ scale, unit, names })),
    spans: Object.fromEntries(quantities.filter((s) => SPANS[s.unit])
      .map((s) => [s.scale, SPANS[s.unit]])),
    ranges: Object.fromEntries([
      // a little more than 0 to 100, or a line there would be on the edge
      ...percents.map((s) => [s.scale, [Math.min(-2, s.low), Math.max(102, s.high)]]),
      ...axes.filter((s) => s.state).map((s) => {
        const [low, high, apart] = extent(s);
        return [s.scale, [low - apart / 5, high + apart / 5]];
      }),
      ...lanes.map((s, i) => {
        const [low, , apart] = extent(s), height = apart / LANE; // of the whole plot
        const bottom = low - (0.02 + 1.4 * LANE * (i % LANES)) * height;
        return [s.scale, [bottom, bottom + height]];
      })]),
  };
}

/** The average. Old readings may be kept as one of lowest and highest only. */
export function middle({ avg, min, max }) {
  if (typeof avg === "number") return avg;
  return (min ?? null) === null || (max ?? null) === null ? min ?? max : null;
}

/** The names of the states if they mean the same for all of these series. Flags have none:
 *  there are too many sets of them for an axis, but their numbers are whole. */
function namesOf(series) {
  if (series.every((s) => s.field.bits.length)) return {};
  const [first, ...rest] = series.map((s) => JSON.stringify(s.field.states));
  if (!series[0].field.states.length || rest.some((r) => r !== first)) return null;
  return Object.fromEntries(series[0].field.states.map((s) => [Number(s.value), s.name]));
}
