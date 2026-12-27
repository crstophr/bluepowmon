// What the browser remembers for this page. Where it refuses to (a private window),
// the value lasts until the page is closed.

const kept = {};

export function recall(name) {
  try {
    return localStorage.getItem(`bluepowmon.${name}`) ?? kept[name] ?? null;
  } catch {
    return kept[name] ?? null;
  }
}

/** Without a value, forget it. */
export function remember(name, value = null) {
  kept[name] = value;
  try {
    if (value === null) localStorage.removeItem(`bluepowmon.${name}`);
    else localStorage.setItem(`bluepowmon.${name}`, value);
  } catch { /* kept above */ }
}
