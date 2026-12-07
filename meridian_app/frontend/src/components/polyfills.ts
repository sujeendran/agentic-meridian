/** Feature-detected polyfills: each loads only where the browser lacks the feature. */
export function loadPolyfills() {
  // focusgroup (menus, tab lists): Limited availability, native in Chromium 150+.
  // The polyfill reads the attributes, never the `focusGroup` property, so detecting the property is safe.
  if (!Object.hasOwn(HTMLElement.prototype, "focusGroup")) {
    import("@microsoft/focusgroup-polyfill/shadowless")
      .then((m) => m.polyfillBodyAndObserve())
      .catch(() => { /* arrow keys degrade to Tab; everything stays usable */ });
  }
}

/** Invoker commands (`commandfor` / `command`): Baseline since Dec 2025; components add a click fallback without them. */
export const hasInvokers = typeof HTMLButtonElement !== "undefined" && "commandForElement" in HTMLButtonElement.prototype;
/** CSS anchor positioning: Limited availability; menus fall back to script placement. */
export const hasAnchorPositioning = typeof CSS !== "undefined" && CSS.supports("position-area", "block-end");
