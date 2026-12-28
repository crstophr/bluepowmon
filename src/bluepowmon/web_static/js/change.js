// Changing something: propose, confirm, apply. Nothing else in the page writes, and each
// proposal is applied at most once, by the button that is under its old and new value.
import { html, useEffect, useRef, useState } from "../vendor/htm-preact.module.js";
import { request } from "./api.js";
import { said } from "./format.js";

export const DEVICE_TIMEOUT_MS = 240000; // the service gives up on a busy or slow device before

const READ_MS = 800; // a proposal is on screen this long before it can be applied

/** What a result means. "started" is only in the log of changes. */
export const RESULTS = {
  confirmed: "Done. The new value was read back from the device.",
  applied: "Saved.",
  not_changed: "The device did not take the new value.",
  unverified: "It was sent, but it is not known whether it took effect.",
  refused: "Nothing was changed.",
  started: "The outcome is not known; it may still be running.",
};

/** The declaration of a setting or option; `own`: a setting of the device itself. */
export function declared(catalogue, target, key) {
  const device = catalogue.devices.find((d) => d.name === target);
  const find = (settings) => settings?.find((s) => s.key === key);
  const own = find(device?.settings);
  return { title: key, ...(own ?? find(device?.options ?? catalogue.service_options)),
    own: own !== undefined };
}

/**
 * The change in hand, one at a time. `after(target, key, sent)` runs when one was tried;
 * `sent`: something may have changed. For the screens:
 *   ask(target, key, value)  propose this; null takes an option back to the config file
 *   waiting(target, key)     whether the answer to that is awaited
 * and for Sheet: `state`, null or {ask, step, shown, proposal, result, error, unknown}, where
 * step is "proposing", "confirm", "applying", "done" or "failed"; `watch`, for as long as a
 * proposal is on screen; and `ready`, the one that has been there for READ_MS. Before that
 * apply() does nothing: the button can appear where the one before it was, under the
 * second tap of a double tap.
 */
export function useChange(after) {
  const [state, setState] = useState(null);
  const latest = useRef(null); // not a render behind, so a double tap does nothing
  const set = (next) => setState(latest.current = next);
  const seen = useRef({}); // {proposal, at}: on screen since then
  const [ready, setReady] = useState(null);

  function watch(proposal) {
    let timer;
    const frame = requestAnimationFrame(() => {
      const at = performance.now(); // unlike the time of day, nothing sets it back
      seen.current = { proposal, at };
      const check = () => {
        const left = READ_MS - (performance.now() - at);
        if (left > 0) timer = setTimeout(check, left);
        else setReady(proposal);
      };
      check();
    });
    return () => {
      cancelAnimationFrame(frame);
      clearTimeout(timer);
      seen.current = {};
    };
  }

  async function propose(ask, shown) {
    const mine = { ask, shown, step: "proposing" };
    set(mine);
    let next;
    try {
      const proposal = await request("/api/changes",
        { method: "POST", body: ask, timeout: DEVICE_TIMEOUT_MS });
      next = { step: "confirm", proposal };
    } catch (error) {
      next = { step: "failed", error: error.message };
    }
    if (latest.current === mine) set({ ask, shown: true, ...next }); // else it was cancelled
  }

  async function apply() {
    const { step, ...rest } = latest.current;
    const { ask, proposal } = rest;
    const { proposal: shown, at } = seen.current;
    if (step !== "confirm" || shown !== proposal || !(performance.now() - at >= READ_MS)) return;
    set({ ...rest, step: "applying" });
    let next;
    try {
      const result = await request(`/api/changes/${proposal.change_id}/apply`,
        { method: "POST", timeout: DEVICE_TIMEOUT_MS });
      next = { step: "done", result };
    } catch (error) {
      const unknown = error.status === 0 || error.status >= 500;
      next = { step: "failed", error: error.message, unknown };
    }
    set({ ...rest, ...next });
    after(ask.target, ask.key, next.result !== undefined || next.unknown);
  }

  const close = () => latest.current?.step !== "applying" && set(null);
  useEffect(() => {
    addEventListener("hashchange", close);
    return () => removeEventListener("hashchange", close);
  }, []);
  return {
    state, apply, close, watch, ready,
    ask: (target, key, value) => latest.current || propose({ target, key, value }, false),
    again: () => propose(latest.current.ask, true),
    waiting: (target, key) => state?.step === "proposing"
      && state.ask.target === target && state.ask.key === key,
  };
}

/** Buttons for a few values: [[value, name]]. `again`: the present one can be chosen too. */
export function Buttons({ label, choices, value, choose, again }) {
  return html`
    <div class="choice" role="group" aria-label=${label}>
      ${choices.map(([v, name]) => html`
        <button key=${name} type="button" aria-pressed=${v === value}
          onClick=${() => (again || v !== value) && choose(v)}>${name}</button>`)}
    </div>`;
}

/** The dialog of a change, over everything else. The browser keeps the focus in it. */
export function Sheet({ change: { state, apply, close, again, watch, ready }, catalogue }) {
  const dialog = useRef(null), heading = useRef(null);
  const [understood, setUnderstood] = useState(null); // the proposal that was ticked
  const { ask: { target, key, value }, step, proposal, result, error, unknown } = state;
  const { title, own } = declared(catalogue, target, key);
  useEffect(() => {
    const shown = dialog.current;
    shown.showModal();
    return () => shown.close();
  }, []);
  useEffect(() => heading.current.focus(), [step]); // the button that had it may be gone
  useEffect(() => (step === "confirm" ? watch(proposal) : undefined), [step, proposal]);
  const busy = step === "applying";
  const end = () => dialog.current.close();
  const closed = ({ target: shown }) => {
    if (!shown.isConnected) return;
    if (busy) shown.showModal(); // some browsers close it in any case
    else close();
  };
  const refused = (step === "failed" && !unknown) || result?.result === "refused";
  return html`
    <dialog ref=${dialog} aria-labelledby="change" onClose=${closed}
      onKeyDown=${(event) => busy && event.key === "Escape" && event.preventDefault()}>
      <h2 id="change" ref=${heading} tabindex="-1">${title}<small> · ${target}</small></h2>
      ${proposal && html`
        <p class="diff"><b>${said(proposal.old)}</b> → <b>${said(proposal.new)}</b></p>`}
      ${step === "confirm" && html`
        <div>
          ${value === null && html`<p>The value of the config file applies again.</p>`}
          <ul class="alerts">${proposal.warnings.map((text) => html`
            <li class=${`alert ${proposal.dangerous ? "urgent" : "warning"}`}><span>${text}</span></li>`)}
          </ul>
          ${proposal.dangerous && html`
            <label class="tick"><input type="checkbox" checked=${understood === proposal}
              onChange=${(event) => setUnderstood(event.target.checked ? proposal : null)} />
              I understand</label>`}
        </div>`}
      <div role="status">
        ${step === "proposing" && html`<p>Checking…</p>`}
        ${busy && html`<p>${own
          ? `Writing to ${target} and reading it back. This can take a minute or more. Closing the page does not stop it, and the result will be in Events.`
          : "Saving…"}</p>`}
        ${error && html`<p class="error">${error}</p>`}
        ${unknown && html`<p>It is not known whether the change was made. Look in Events and at
          the present value before you try again.</p>`}
        ${result && html`<${Result} result=${result} />`}
      </div>
      <div class="actions">
        <button type="button" disabled=${busy} onClick=${end}>
          ${step === "confirm" || busy || step === "proposing" ? "Cancel" : "Close"}</button>
        ${(step === "confirm" || busy) && html`
          <button type="button" class="go"
            onClick=${(event) => event.detail > 1 || apply()}
            disabled=${busy || ready !== proposal || (proposal.dangerous && understood !== proposal)}>
            ${own ? `Write to ${target}` : "Save option"}</button>`}
        ${refused && html`<button type="button" class="go" onClick=${again}>Propose again</button>`}
      </div>
    </dialog>`;
}

function Result({ result }) {
  const { actual, detail, also_changed: others } = result;
  return html`
    <p><strong>${RESULTS[result.result] ?? result.result}</strong></p>
    ${actual !== null && actual !== result.new && html`<p>It is now ${said(actual)}.</p>`}
    ${detail && html`<p>${detail}</p>`}
    ${others.length > 0 && html`
      <p>Also changed:</p>
      <ul class="also">${others.map((o) => html`
        <li key=${o.key}>${o.title}: ${said(o.old)} → ${said(o.new)}</li>`)}</ul>`}`;
}
