/** After a rebuild, an open tab still asks for the old hashed chunks (charts, polyfills) and gets 404s.
 *  Instead of reloading on its own (which would drop unsaved edits), the app shows a "Reload" notice. */
import { useSyncExternalStore } from "react";

let stale = false;
const subscribers = new Set<() => void>();

export function markStale() {
  if (stale) return;
  stale = true;
  subscribers.forEach((fn) => fn());
}

/** True for the errors browsers raise when a dynamic import's file is gone. */
export function isChunkLoadError(err: unknown): boolean {
  return err instanceof Error
    && /dynamically imported module|Importing a module script failed|Unable to preload|module script/i.test(err.message);
}

export function useStale(): boolean {
  return useSyncExternalStore((fn) => { subscribers.add(fn); return () => { subscribers.delete(fn); }; }, () => stale);
}

// Vite fires this when a chunk or its CSS fails to preload; the import still rejects for its caller.
window.addEventListener("vite:preloadError", () => markStale());
