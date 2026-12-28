// Values and times as the page shows them. The API has C, UTC and SI units.
import { recall } from "./storage.js";

const DECIMALS = { "%": 0, W: 0, Wh: 0, A: 1, Ah: 1, C: 1, V: 2 };

/** A value of a field as [text, unit]: a state by its name, or as a code without one, and
 *  flags by the names of those that are set.
 *  `fine` here and below: with the decimals that values to be compared need. */
export function fieldParts(field, value, fine) {
  const { states, bits, unit, signed } = field;
  const state = states.find((s) => s.value === value);
  if (state) return [state.name, ""];
  if (typeof value !== "number" || !(states.length || bits.length)) return parts(value, unit, fine, signed);
  if (states.length) return [`code ${value}`, ""];
  const rest = bits.reduce((left, b) => left & ~b.mask, value);
  const names = bits.filter((b) => value & b.mask).map((b) => b.name);
  if (rest) names.push(`unknown 0x${rest.toString(16)}`);
  return [names.join(", ") || "none", ""];
}

/** A value in a unit as [text, unit]. `signed`: with "+" above zero. */
export function parts(value, unit = "", fine = false, signed = false) {
  if (value === null || value === undefined) return ["–", ""];
  if (typeof value === "boolean") return [value ? "on" : "off", ""];
  if (typeof value !== "number") return [String(value), unit];
  if (unit === "C") return [number(inShownUnit(value, unit), 1, true), shownUnit(unit)];
  const decimals = fine && unit === "V" ? 3 : DECIMALS[unit] ?? 3;
  const text = number(value, decimals, unit in DECIMALS);
  return [signed && sign(value, unit) > 0 ? `+${text}` : text, unit];
}

export function show(value, unit, fine) {
  return parts(value, unit, fine).join(" ").trim();
}

const inFahrenheit = (unit) => unit === "C" && recall("temperature") === "F";

/** The unit that values in `unit` are shown in. */
export function shownUnit(unit) {
  if (unit !== "C") return unit;
  return inFahrenheit(unit) ? "°F" : "°C";
}

/** A number in the unit it is shown in, for an axis; true and false are 1 and 0. */
export function inShownUnit(value, unit) {
  if (typeof value === "boolean") return Number(value);
  if (typeof value !== "number") return null;
  return inFahrenheit(unit) ? value * 1.8 + 32 : value;
}

/** The other way: what was typed in the unit shown, in `unit`. */
export function fromShownUnit(value, unit) {
  return inFahrenheit(unit) ? (value - 32) / 1.8 : value;
}

/** A value of a setting as a number in the unit shown. Without rounding for display; but the
 *  service keeps 0.001 C, so what was typed in F comes back only up to 0.01. */
export function settingNumber(value, unit) {
  return Number(inShownUnit(value, unit).toFixed(inFahrenheit(unit) ? 2 : 3));
}

/** A value of a setting: as it is, with the decimals of its step at least, and without a
 *  sign for its direction. */
export function settingText({ unit = "", step = 1 }, value) {
  if (value === null || value === undefined) return "not known";
  if (typeof value !== "number") return parts(value)[0];
  const shown = settingNumber(value, unit);
  const text = `${number(shown, Math.max(places(shown), places(step)), true)} ${shownUnit(unit)}`.trim();
  return unit === "s" && value >= 120 ? `${text} (${longTime(value)})` : text;
}

/** Many seconds in a larger unit: "30 min", "2 h", "7 days". */
function longTime(seconds) {
  const [size, name] = seconds < 3600 ? [60, "min"] : seconds < 172800 ? [3600, "h"] : [86400, "days"];
  return `${number(seconds / size, 1)} ${name}`;
}

/** A value that the service has put into words, such as "14.0 V". Only a temperature is
 *  not yet in the unit shown. */
export function said(text) {
  const celsius = /^(-?[\d.]+) C$/.exec(text ?? "");
  return celsius ? settingText({ unit: "C" }, Number(celsius[1])) : text || "not known";
}

/** A number at an axis whose numbers are `step` apart. */
export function tick(value, step) {
  return number(value, places(Number(step.toPrecision(6))), true);
}

/** How many decimals a number has. */
const places = (value) => String(value).split(".")[1]?.length ?? 0;

/** How far apart two values are. Not the same as showing a value: 1 °C more is 1.8 °F
 *  more, and there is no direction. */
export function difference(low, high, unit) {
  const [, shown] = parts(0, unit);
  const apart = (high - low) * (shown === "°F" ? 1.8 : 1);
  return `${number(apart, unit === "C" ? 1 : 3)} ${shown}`.trim();
}

/** 1, 0 or -1; 0 also for what would be shown as zero. */
export function sign(value, unit) {
  return Math.sign(Number((value ?? 0).toFixed(DECIMALS[unit] ?? 3)));
}

function number(value, decimals, all = false) {
  const rounded = Number(value.toFixed(decimals)) + 0; // no "-0"
  const text = all ? rounded.toFixed(decimals) : String(rounded);
  return text.replace("-", "−");
}

/** Seconds as "about ..." would have it: "40 min", "7 h", "3 days". */
function span(seconds) {
  const minutes = seconds / 60, hours = minutes / 60;
  if (hours < 0.95) return `${Math.max(10, Math.round(minutes / 10) * 10)} min`;
  if (hours < 36) return `${Math.round(hours)} h`;
  return `${Math.round(hours / 24)} days`;
}

export function estimate(found) {
  if (!found) return null;
  const about = `about ${span(found.hours * 3600)}`;
  return found.kind === "to_full" ? `full in ${about}` : `${about} left`;
}

export function age(seconds) {
  if (seconds === null) return "no reading yet";
  if (seconds < 90) return `${Math.max(0, Math.round(seconds))} s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 129600) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} days ago`;
}

/** A time of the API, or milliseconds, in the browser's time zone. */
export function localTime(time) {
  return new Date(time).toLocaleString(undefined, {
    weekday: "short", hour: "2-digit", minute: "2-digit",
  });
}

const DAY = { day: "numeric", month: "short" };
const CLOCK = { hour: "2-digit", minute: "2-digit" };
const KINDS = { time: CLOCK, day: DAY, month: { month: "short", year: "numeric" } };

/** Seconds as a short local time for an axis: its "time", "day" or "month". */
export function shortTime(seconds, kind) {
  return new Date(seconds * 1000).toLocaleString(undefined, KINDS[kind]);
}

/** Seconds as a local time that is clear years later, too. */
export function fullTime(seconds) {
  const time = new Date(seconds * 1000);
  const year = time.getFullYear() !== new Date().getFullYear() && { year: "numeric" };
  return time.toLocaleString(undefined, { weekday: "short", ...DAY, ...year, ...CLOCK });
}

/** From one time to another, in seconds; without `to`, until now. */
export function timeRange(from, to) {
  const [day, last] = [from, to].map((time) => time && shortTime(time, "day"));
  const end = to ? `${last === day ? "" : `${last}, `}${shortTime(to, "time")}` : "now";
  return `${day}, ${shortTime(from, "time")} to ${end}`;
}

/** How long something takes, exactly enough for a chart: "12 s", "29 min", "1.5 days". */
export function duration(seconds) {
  if (seconds < 90) return `${Math.round(seconds)} s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  if (seconds < 129600) return `${number(seconds / 3600, 1)} h`;
  return `${number(seconds / 86400, 1)} days`;
}
