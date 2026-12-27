// The Settings tab, and the Settings part of a device: forms made from what the service
// declares. A choice made here only proposes; change.js does the rest.
import { html, useEffect, useState } from "../vendor/htm-preact.module.js";
import { request } from "./api.js";
import { Buttons, DEVICE_TIMEOUT_MS } from "./change.js";
import {
  difference, fromShownUnit, fullTime, inShownUnit, settingNumber, settingText,
  shownUnit,
} from "./format.js";
import { deviceLink } from "./hash.js";
import { recall, remember } from "./storage.js";

const NO_WRITES = "Writes are switched off in the config file";
const SERVICE = "service";
const ALERTS = "alert."; // what the keys of the many options for alerts begin with

/** The Settings tab. */
export function Settings({ catalogue, change, forget }) {
  const [unit, setUnit] = useState(recall("temperature") ?? "C");
  const choose = (chosen) => {
    remember("temperature", chosen);
    setUnit(chosen);
  };
  return html`
    <div class="forms">
      <${Options} target=${SERVICE} title="The service" change=${change} />
      <section class="card">
        <h2>Devices</h2>
        <ul class="settings">${catalogue.devices.map((d) => html`
          <li key=${d.name}><a class="back" href=${deviceLink(d.name, "settings")}>
            ${d.name} ›</a></li>`)}</ul>
      </section>
      <section class="card">
        <h2>This browser</h2>
        <ul class="settings">
          <li><div class="top"><span>Temperatures in</span>
            <${Buttons} label="Temperatures in" choices=${[["C", "°C"], ["F", "°F"]]} value=${unit}
              choose=${choose} /></div></li>
          ${recall("token") && html`
            <li><div class="top"><span>The token of this Pi is remembered</span>
              <button type="button" onClick=${forget}>Forget token</button></div></li>`}
        </ul>
      </section>
    </div>`;
}

/** The Settings part of a device. */
export function DeviceSettings({ device, change }) {
  return html`
    <div class="forms">
      ${device.settings.length > 0 && html`<${Own} device=${device} change=${change} />`}
      <${Options} target=${device.name} title=${`What the service does with ${device.name}`}
        change=${change} />
    </div>`;
}

/** The answer of a GET request, asked again with every `version`: {found, error, load}. */
function useAnswer(path, version) {
  const [state, setState] = useState({ found: null, error: null, loading: true });
  const load = async (from = path, options = {}) => {
    setState((s) => ({ ...s, loading: true }));
    let next;
    try {
      next = { found: await request(from, options), error: null };
    } catch (error) {
      next = { error: error.message };
    }
    if (!options.signal?.aborted) setState((s) => ({ ...s, ...next, loading: false }));
  };
  useEffect(() => {
    const abort = new AbortController();
    load(path, { signal: abort.signal });
    return () => abort.abort();
  }, [path, version]);
  return { ...state, load };
}

function Failed({ error, found }) {
  return html`<div role="alert">${error && html`
    <p class="error">${error}${found && " (The values below are from before.)"}</p>`}</div>`;
}

/** The settings of the device itself. */
function Own({ device, change }) {
  const path = `/api/devices/${encodeURIComponent(device.name)}/settings?live=`;
  const { found, error, loading, load } = useAnswer(`${path}0`, change.version.own);
  return html`
    <section class="card">
      <h2>In ${device.name} itself</h2>
      <p class="hint">${!device.allow_writes && html`<strong>${NO_WRITES}</strong>. `}
        ${found && (found.as_of
          ? `As read from the device ${fullTime(Date.parse(found.as_of) / 1000)}.`
          : "Not read from the device yet.")}</p>
      <div class="read"><button type="button" onClick=${() => loading
        || load(`${path}1`, { timeout: DEVICE_TIMEOUT_MS })}>${loading ? "Reading…" : "Read now"}</button>
      </div>
      <${Failed} error=${error} found=${found} />
      <ul class="settings">${found?.writable.map((s) => html`
        <${Row} key=${s.key} setting=${s} target=${device.name} change=${change}
          reason=${s.not_applicable} fixed=${!device.allow_writes || s.not_applicable} />`)}</ul>
    </section>`;
}

/** The options of the service for a device, or for itself. */
function Options({ target, title, change }) {
  const { found, error } = useAnswer("/api/options", change.version.option);
  const [alerts, others] = [true, false].map((wanted) => (found?.[target] ?? [])
    .filter((o) => o.key.startsWith(ALERTS) === wanted));
  const rows = (options) => html`
    <ul class="settings">${options.map((o) => html`
      <${Row} key=${o.key} setting=${o} target=${target} change=${change}>
        <${Source} option=${o} back=${() => change.ask(target, o.key, null)} />
      <//>`)}</ul>`;
  return html`
    <section class="card">
      <h2>${title}</h2>
      <${Failed} error=${error} found=${found} />
      ${!found && !error && html`<p class="hint">Loading…</p>`}
      ${rows(others)}
      ${alerts.length > 0 && html`
        <details><summary>${alerts.length} alert thresholds</summary>${rows(alerts)}</details>`}
    </section>`;
}

/** Where the value of an option comes from. */
function Source({ option, back }) {
  if (option.source !== "override") {
    return html`<p class="hint">${option.source === "default" ? "The default" : "From the config file"}</p>`;
  }
  return html`
    <div class="top"><span class="hint">Changed while running</span>
      <button type="button" onClick=${back}>Back to the config file value
        (${settingText(option, option.without_override)})</button></div>`;
}

/** One setting or option. `fixed`: it cannot be changed, for this `reason` if it is one of
 *  this setting alone. */
function Row({ setting, target, change, fixed, reason, children }) {
  const { key, title, kind, value, choices } = setting;
  const ask = (next) => change.ask(target, key, next);
  const choose = (next) => next !== value && ask(next);
  return html`
    <li class=${reason ? "off" : ""}>
      <div class="top"><span>${title}</span>
        ${(fixed || kind === "number") && html`<b>${settingText(setting, value)}</b>`}
        ${!fixed && kind === "switch" && html`
          <${Buttons} label=${title} choices=${[[false, "off"], [true, "on"]]} value=${value}
            choose=${ask} />`}
        ${!fixed && kind === "choice" && html`
          <select aria-label=${title} value=${value ?? ""}
            onChange=${(event) => choose(event.target.value)}>
            ${!choices.includes(value) && html`
              <option value=${value ?? ""} disabled>${settingText(setting, value)}</option>`}
            ${choices.map((c) => html`<option key=${c} value=${c}>${c}</option>`)}
          </select>`}</div>
      ${reason && html`<p class="hint">${reason}</p>`}
      ${!fixed && kind === "number" && html`<${NumberForm} setting=${setting} ask=${ask} />`}
      <div role="status">${change.waiting(target, key) && html`<p class="hint">Checking…</p>`}</div>
      ${children}
    </li>`;
}

function NumberForm({ setting, ask }) {
  const { title, unit = "", value, min, max, step } = setting;
  const converted = inShownUnit(1, unit) !== 1;
  const [draft, setDraft] = useState(null);
  const [wrong, setWrong] = useState(false);
  const type = (text) => {
    setDraft(text);
    setWrong(false);
  };
  useEffect(() => type(null), [value]);
  const shown = (v) => ((v ?? null) === null ? undefined : settingNumber(v, unit));
  const submit = (event) => {
    event.preventDefault();
    if (draft === null) return;
    // "1,500" can be two numbers. A field of type number would drop the comma and make "15,5" 155
    if (!/^-?\d*\.?\d+$/.test(draft.trim())) return setWrong(true);
    let next = Number(draft);
    if (converted) { // the nearest step in the unit of the service
      next = fromShownUnit(next, unit);
      const base = min ?? 0;
      if (step) next = base + Math.round((next - base) / step) * step;
      next = Number(next.toFixed(3));
    }
    if (next === value) type(null);
    else ask(next);
  };
  const [low, high] = [min, max].map((v) => v !== undefined && settingText(setting, v));
  const range = [low && (high ? low : `at least ${low}`), high && (low ? high : `at most ${high}`)]
    .filter(Boolean).join(" to ");
  return html`
    <form class="number" noValidate onSubmit=${submit}>
      <input aria-label=${title} autocomplete="off" aria-invalid=${wrong}
        value=${draft ?? shown(value) ?? ""} onInput=${(event) => type(event.target.value)} />
      <span>${shownUnit(unit)}</span>
      <button type="submit">Change…</button>
    </form>
    <div role="alert">${wrong && html`
      <p class="error">Type a plain number, with a point for decimals: 15.5</p>`}</div>
    <p class="hint">${range}${step && `, in steps of ${difference(0, step, unit)}`}</p>`;
}
