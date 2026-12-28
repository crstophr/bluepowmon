// Everything the page asks of the service: requests with the token, and the status poll.
import { recall, remember } from "./storage.js";

const POLL_MS = 15000;
const QUICK_MS = 2000; // instead, for QUICK_FOR_MS after a change or a refresh
const QUICK_FOR_MS = 30000;
const AGE_MS = 5000; // the ages shown go on counting between two answers
const POLL_TIMEOUT_MS = 5000;
const TIMEOUT_MS = 60000; // for a long history on a small Pi
const REFRESH_TIMEOUT_MS = 120000; // the service waits up to 100 s for the device
const LOST_AFTER = 2; // failures in a row
const MAX_OTHERS = 3; // requests at once beside the poll; the service has few connections

let unauthorized = () => {};

/** `status` is the HTTP status, 0 if there was no answer. `message` is for the user. */
export class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function send(path, { method = "GET", body, timeout = TIMEOUT_MS, signal } = {}) {
  const token = recall("token");
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (method === "POST") headers["Content-Type"] = "application/json";
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), timeout);
  const stop = () => abort.abort();
  signal?.addEventListener("abort", stop);
  if (signal?.aborted) stop(); // while it waited for its turn
  let response, text;
  try {
    response = await fetch(path, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      signal: abort.signal, cache: "no-store",
    });
    text = await response.text();
  } catch {
    throw new RequestError(0, "No answer");
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", stop);
  }
  let answer = null;
  try {
    answer = JSON.parse(text);
  } catch { /* a refusal by the listener is plain text */ }
  if (response.ok && answer !== null) return answer;
  if (response.status === 401 && token === recall("token")) { // not one replaced meanwhile
    remember("token");
    unauthorized(token ? "refused" : "missing");
  }
  throw new RequestError(response.status, answer?.error ?? (text.slice(0, 200).trim()
    || `The Pi answered with status ${response.status}`));
}

let running = 0;
const waiting = [];

/** The JSON answer to a request under /api, or a RequestError. An aborted `signal` ends
 *  it; the service then stops looking, too. */
export async function request(path, options) {
  while (running >= MAX_OTHERS) await new Promise((resolve) => waiting.push(resolve));
  running += 1;
  try {
    return await send(path, options);
  } finally {
    running -= 1;
    waiting.shift()?.();
  }
}

export function history(device, fields, hours, points, { endHoursAgo = 0, signal } = {}) {
  const query = new URLSearchParams(
    { fields: fields.join(","), hours, points, end_hours_ago: endHoursAgo });
  return request(`/api/devices/${encodeURIComponent(device)}/history?${query}`, { signal });
}

/** The events of a device, newest first; with "" those of the service, without one all. */
export function events(device, hours, limit, signal) {
  const query = new URLSearchParams({ hours, limit, ...(device !== undefined && { device }) });
  return request(`/api/events?${query}`, { signal });
}

/** This moment, for since(). */
export function moment() {
  return { wall: Date.now(), mono: performance.now() };
}

/** Milliseconds since a moment(). The larger of two clocks: the wall clock can be set
 *  back, and the other one may stand still while the device sleeps. */
export function since({ wall, mono }) {
  return Math.max(0, Date.now() - wall, performance.now() - mono);
}

let service = null; // the time of the service, and the moment that was asked for

/** The time by the clock of the service, in seconds; this browser's may be wrong. */
export function serviceNow() {
  return (service.time + since(service.at)) / 1000;
}

/**
 * How old the last reading of a device is at this moment, in seconds or null, going by
 * the state of connect(). `stale`: too old to count as the present. `old`: that, or
 * there is no connection, so do not show it as the present.
 */
export function freshness({ status, askedAt, lost }, name) {
  const { age_s, stale } = status.devices[name];
  const age = age_s === null ? null : age_s + since(askedAt) / 1000;
  const past = stale || age === null || age > status.stale_after_s;
  return { age, stale: past, old: past || lost !== null };
}

/**
 * Asks for the status regularly while the page is visible, and tells
 * `changed` the state of the connection each time, also when only time has passed:
 *   catalogue, status   the last ones received, or null
 *   askedAt             the moment() that status was asked for. Not when it came: a
 *                       page that was asleep can get the answer long after
 *   missing             null, or why there is no catalogue, though there is a status
 *   lost                null, or why there has been no answer for some time
 *   answered            whether that was an answer, but an error
 *   token               null, or "missing" or "refused": nothing is asked until
 *                       useToken gives another one
 */
export function connect(changed) {
  let state = { catalogue: null, status: null, askedAt: null, missing: null, lost: null, token: null };
  let timer, quickUntil = 0, failures = 0, busy = false;
  // Status requests in the order they were made. Not by the clock: it can be set back
  let asked = 0, applied = 0;
  const visible = () => document.visibilityState === "visible";
  const set = (change) => changed(state = { ...state, ...change });

  /** Takes the answer of status request `turn`, unless a later one is there already. */
  function apply(turn, askedAt, status, change = {}) {
    const later = turn > applied;
    if (later) {
      applied = turn;
      service = { time: Date.parse(status.time), at: askedAt };
    }
    set({ ...change, ...(later && { status, askedAt }), lost: null });
  }

  async function poll() {
    clearTimeout(timer);
    if (state.token || !visible()) return;
    set({}); // the page may have been hidden or asleep: its values have aged
    if (busy) return;
    busy = true;
    const turn = ++asked, askedAt = moment();
    const options = { timeout: POLL_TIMEOUT_MS };
    try {
      const status = await send("/api/status", options);
      let { catalogue } = state, missing = null;
      // after a restart it may be another version, or have another config file
      if (catalogue?.run_id !== status.run_id) {
        try {
          catalogue = await send("/api/catalogue", options);
        } catch (error) {
          if (error.status < 500) throw error;
          [catalogue, missing] = [null, error.message]; // the status has the faults
        }
      }
      failures = 0;
      apply(turn, askedAt, status, { catalogue, missing });
    } catch (error) {
      if (error.status !== 401 && visible()) { // a hidden page may have had no network
        failures += 1;
        set(failures >= LOST_AFTER ? { lost: error.message, answered: error.status > 0 } : {});
      }
    } finally {
      busy = false;
      const now = performance.now(), every = now < quickUntil ? QUICK_MS : POLL_MS;
      timer = setTimeout(poll, Math.max(1000, every - (now - askedAt.mono)));
    }
  }

  /** Asks for the status now, beside the poll, and more often for a while. */
  async function hurry() {
    quickUntil = performance.now() + QUICK_FOR_MS;
    clearTimeout(timer);
    timer = setTimeout(poll, QUICK_MS);
    const turn = ++asked, askedAt = moment();
    try {
      apply(turn, askedAt, await request("/api/status", { timeout: POLL_TIMEOUT_MS }));
      failures = 0;
    } catch { /* the poll brings it, or says what is wrong */ }
  }

  unauthorized = (token) => set({ token, status: null, lost: null });
  document.addEventListener("visibilitychange", poll);
  setInterval(() => visible() && set({}), AGE_MS);
  poll();

  return {
    hurry,
    /** Has the service read a device now, or throws a RequestError. */
    async refresh(device) {
      await request(`/api/devices/${encodeURIComponent(device)}/refresh`,
        { method: "POST", timeout: REFRESH_TIMEOUT_MS });
      // That answer has the status too, but its age is unknown if the page slept
      await hurry();
    },
    useToken(text) {
      // a header cannot hold anything else, and no token of the service does
      if (!/^[!-~]+$/.test(text)) return set({ token: "refused" });
      remember("token", text);
      set({ token: null });
      poll();
    },
  };
}
