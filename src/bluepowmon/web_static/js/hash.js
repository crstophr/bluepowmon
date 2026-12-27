// What is shown is in the hash of the address, so it survives a reload and can be kept.

/** The hash of a part of a device, and there of something in it. */
export function deviceLink(name, ...path) {
  return `#/devices/${[name, ...path].map(encodeURIComponent).join("/")}`;
}

export function decoded(text) {
  try {
    return decodeURIComponent(text);
  } catch {
    return text; // a hash typed by hand
  }
}

/** Another hash in place of the present one, without a step in the browser's history and
 *  without scrolling to the top. app.js hears of it. */
export function replaceHash(hash) {
  window.history.replaceState(null, "", hash);
  dispatchEvent(new Event("hashreplaced"));
}
