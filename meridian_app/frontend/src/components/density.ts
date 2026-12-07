/** Density preference (comfortable by default, compact for power users), kept per browser. */
import { useState } from "react";

export type Density = "comfortable" | "compact";
const KEY = "meridian.density";

export function readDensity(): Density {
  try { return localStorage.getItem(KEY) === "compact" ? "compact" : "comfortable"; } catch { return "comfortable"; }
}

export function applyDensity(d: Density) {
  if (d === "compact") document.documentElement.dataset.density = "compact";
  else delete document.documentElement.dataset.density;
}

export function useDensity(): [Density, (d: Density) => void] {
  const [d, setD] = useState(readDensity);
  const set = (next: Density) => {
    setD(next);
    try { localStorage.setItem(KEY, next); } catch { /* private mode: still applies for this visit */ }
    applyDensity(next);
  };
  return [d, set];
}
