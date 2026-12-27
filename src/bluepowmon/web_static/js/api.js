// Everything the page asks of the service: requests with the token, and the status poll.
import { recall, remember } from "./storage.js";

const POLL_MS = 5000;
const POLL_TIMEOUT_MS = 5000;
const TIMEOUT_MS = 60000; // for a long history on a small Pi
const REFRESH_TIMEOUT_MS = 120000; // the service waits up to 100 s for the device
const LOST_AFTER = 3; // failures in a row
const MAX_OTHERS = 3; // requests at once beside the poll; the service has few connections

let unauthorized = () => {};

/** `status` is the HTTP status, 0 if there was no answer. `message` is for the user. */
export class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function send(path, { method = "GET", body, timeout = TIMEOUT_MS } = {}) {
  const token = recall("token");
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (method === "POST") headers["Content-Type"] = "application/json";
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), timeout);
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

/** The JSON answer to a request under /api, or a RequestError. */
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

export function history(device, fields, hours, points) {
  const query = new URLSearchParams({ fields: fields.join(","), hours, points });
  return request(`/api/devices/${encodeURIComponent(device)}/history?${query}`);
}

function covers(catalogue, status) {
  const known = catalogue?.devices.map((d) => d.name).sort().join();
  return known === Object.keys(status.devices).sort().join();
}

/**
 * How old the last reading of a device is at this moment, in seconds or null, going by
 * the state of connect(). `stale`: too old to count as the present. `old`: that, or
 * there is no connection, so do not show it as the present.
 */
export function freshness({ status, askedAt, lost }, name) {
  const { age_s, stale } = status.devices[name];
  const age = age_s === null ? null : age_s + Math.max(0, Date.now() - askedAt) / 1000;
  const past = stale || age === null || age > status.stale_after_s;
  return { age, stale: past, old: past || lost !== null };
}

/**
 * Asks for the status every few seconds while the page is visible, and tells
 * `changed` the state of the connection each time, also when only time has passed:
 *   catalogue, status   the last ones received, or null
 *   askedAt             when that status was asked for (Date.now). Not when it came: a
 *                       page that was asleep can get the answer long after
 *   lost                null, or why there has been no answer for some time
 *   token               null, or "missing" or "refused": nothing is asked until
 *                       useToken gives another one
 */
export function connect(changed) {
  let state = { catalogue: null, status: null, askedAt: 0, lost: null, token: null };
  let timer, failures = 0, busy = false;
  // Status requests in the order they were made. Not by the clock: it can be set back
  let asked = 0, applied = 0;
  const visible = () => document.visibilityState === "visible";
  const set = (change) => changed(state = { ...state, ...change });

  /** Takes the answer of status request `turn`, unless a later one is there already. */
  function apply(turn, askedAt, status, change = {}) {
    const later = turn > applied;
    if (later) applied = turn;
    set({ ...change, ...(later && { status, askedAt }), lost: null });
  }

  async function poll() {
    clearTimeout(timer);
    if (state.token || !visible()) return;
    set({}); // the page may have been hidden or asleep: its values have aged
    if (busy) return;
    busy = true;
    const turn = ++asked, askedAt = Date.now(), began = performance.now();
    const options = { timeout: POLL_TIMEOUT_MS };
    try {
      const status = await send("/api/status", options);
      let { catalogue } = state;
      // after an interruption it may be another version, or have another config file
      if (failures || !covers(catalogue, status)) {
        catalogue = await send("/api/catalogue", options);
      }
      failures = 0;
      apply(turn, askedAt, status, { catalogue });
    } catch (error) {
      if (error.status !== 401 && visible()) { // a hidden page may have had no network
        failures += 1;
        set(failures >= LOST_AFTER ? { lost: error.message } : {});
      }
    } finally {
      busy = false;
      timer = setTimeout(poll, Math.max(1000, POLL_MS - (performance.now() - began)));
    }
  }

  unauthorized = (token) => set({ token, status: null, lost: null });
  document.addEventListener("visibilitychange", poll);
  poll();

  return {
    /** Has the service read a device now, or throws a RequestError. */
    async refresh(device) {
      await request(`/api/devices/${encodeURIComponent(device)}/refresh`,
        { method: "POST", timeout: REFRESH_TIMEOUT_MS });
      // That answer has the status too, but its age is unknown if the page slept
      const turn = ++asked, askedAt = Date.now();
      try {
        apply(turn, askedAt, await request("/api/status", { timeout: POLL_TIMEOUT_MS }));
      } catch { /* the device was read; the poll brings it, or says what is wrong */ }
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
