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
import { Wifi } from "./wifi.js";

const NO_WRITES = "Writes are switched off in the config file";
const SERVICE = "service";
const ALERTS = "alert."; // what the keys of the many options for alerts begin with

/** The Settings tab. */
export function Settings({ catalogue, change, forget, wifi }) {
  const [unit, setUnit] = useState(recall("temperature") ?? "C");
  const choose = (chosen) => {
    remember("temperature", chosen);
    setUnit(chosen);
  };
  return html`
    <div class="forms">
      <${Options} target=${SERVICE} title="bluepowmon service" change=${change} />
      <${Wifi} wifi=${wifi} />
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
      <${Options} target=${device.name} title=${`How bluepowmon manages ${device.name}`}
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
  const settings = found?.writable ?? [];
  const sharing = (reason) => settings.filter((s) => s.not_applicable === reason).length;
  const shared = [...new Set(settings.map((s) => s.not_applicable))]
    .filter((reason) => reason && sharing(reason) > 1); // said once, above the list
  return html`
    <section class="card">
      <h2>Settings stored in ${device.name}</h2>
      <p class="hint">${!device.allow_writes && html`<strong>${NO_WRITES}</strong>. `}
        ${found && (found.as_of
          ? `As read from the device ${fullTime(Date.parse(found.as_of) / 1000)}.`
          : "Not read from the device yet.")}</p>
      <div class="read"><button type="button" onClick=${() => loading
        || load(`${path}1`, { timeout: DEVICE_TIMEOUT_MS })}>${loading ? "Reading…" : "Read settings"}</button>
      </div>
      <${Failed} error=${error} found=${found} />
      ${shared.map((reason) => html`
        <p key=${reason} class="hint">${sharing(reason)} settings below are fixed: ${reason}.</p>`)}
      <ul class="settings">${settings.map((s) => html`
        <${Row} key=${s.key} setting=${s} target=${device.name} change=${change} off=${s.not_applicable}
          reason=${!shared.includes(s.not_applicable) && s.not_applicable} fixed=${!device.allow_writes || s.not_applicable} />`)}</ul>
    </section>`;
}

/** The options of the service for a device, or for itself. */
function Options({ target, title, change }) {
  const { found, error } = useAnswer("/api/options", change.version.option);
  const [alerts, others] = [true, false].map((wanted) => (found?.[target] ?? [])
    .filter((o) => o.key.startsWith(ALERTS) === wanted));
  const groups = new Map(); // alerts by the alert they belong to, in the order of the service
  for (const o of alerts) groups.set(o.group, [...groups.get(o.group) ?? [], o]);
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
        <details>
          <summary>Alerts: ${groups.size}, with ${alerts.length} thresholds</summary>
          ${[...groups].map(([group, options]) => html`
            <section key=${group} class="thresholds">
              ${group && html`<h3>${group}</h3>`}${rows(options)}</section>`)}
        </details>`}
    </section>`;
}

/** Where the value of an option comes from, unless it is the default. */
function Source({ option, back }) {
  if (option.source !== "override") {
    return html`<div class="hint">${option.source !== "default" && "From the config file"}</div>`;
  }
  return html`
    <div class="top"><span class="hint">Changed while running</span>
      <button type="button" onClick=${back}>Back to the config file value:
        ${" "}${settingText(option, option.without_override)}</button></div>`;
}

/** One setting or option. `fixed`: it cannot be changed; `off`: because of other settings,
 *  for this `reason` if it is not said elsewhere. */
function Row({ setting, target, change, fixed, off, reason, children }) {
  const { key, title, label, kind, value, choices, help } = setting;
  const ask = (next) => change.ask(target, key, next);
  const choose = (next) => next !== value && ask(next);
  return html`
    <li class=${off ? "off" : ""}>
      <div class="top"><span>${label ?? title}</span>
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
      ${help && !off && html`<p class="hint">${help}</p>`}
      ${reason && html`<p class="hint">${reason}</p>`}
      ${!fixed && kind === "number" && html`<${NumberForm} setting=${setting} ask=${ask} />`}
      <div role="status">${change.waiting(target, key) && html`<p class="hint">Checking…</p>`}</div>
      ${children}
    </li>`;
}

/** A number to type, with its bounds; `ask(next)` gets it in the unit of the service. */
export function NumberForm({ setting, ask }) {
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
