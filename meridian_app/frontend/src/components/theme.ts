/** Colour theme (per the "dark-mode-toggle" guide): follow the system unless the user pins light or
 *  dark in Settings. The choice lives in localStorage and is applied by setting
 *  <meta name="color-scheme"> (index.html applies it before first paint; tokens.css maps the meta
 *  back to the `color-scheme` property, which drives every light-dark() token). */
import { useEffect, useState } from "react";

export type Theme = "system" | "light" | "dark";
const KEY = "meridian.theme";

export function readTheme(): Theme {
  try {
    const t = localStorage.getItem(KEY);
    return t === "light" || t === "dark" ? t : "system";
  } catch { return "system"; }
}

export function applyTheme(t: Theme) {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
  if (meta) meta.content = t === "system" ? "light dark" : t;
}

/** Another tab changed the theme: follow it. */
export function watchTheme() {
  window.addEventListener("storage", (e) => { if (e.key === KEY || e.key === null) applyTheme(readTheme()); });
}

export function useTheme(): [Theme, (t: Theme) => void] {
  const [t, setT] = useState(readTheme);
  useEffect(() => {
    const on = (e: StorageEvent) => { if (e.key === KEY || e.key === null) setT(readTheme()); };
    window.addEventListener("storage", on);
    return () => window.removeEventListener("storage", on);
  }, []);
  const set = (next: Theme) => {
    setT(next);
    // "system" removes the entry, so the page follows later system changes again
    try { if (next === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, next); } catch { /* still applies for this visit */ }
    applyTheme(next);
  };
  return [t, set];
}

/** The system's current scheme (kept up to date), for "System (currently dark)". */
export function useSystemScheme(): "light" | "dark" {
  const query = "(prefers-color-scheme: dark)";
  const [dark, setDark] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const mq = window.matchMedia(query);
    const on = () => setDark(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  return dark ? "dark" : "light";
}
