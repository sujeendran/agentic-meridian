/** Notifications: one screen-reader announcer, plus toasts for supplemental news (per the
 *  "persistent-toast-notifications" guide). Toasts never carry the only copy of information: whatever
 *  they say is also visible in the page. They wait while a modal dialog is open. */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { IconButton } from "./Button";

export type Tone = "info" | "ok" | "warn" | "bad";

interface ToastItem { id: number; message: ReactNode; text: string; tone: Tone; timeout?: number; announced: boolean; returnTo: Element | null }

interface NotifyApi {
  /** Read `text` to screen-reader users without showing anything. */
  announce: (text: string) => void;
  /** Show a toast. `text` is what gets announced (defaults to `message` when it's a string).
   *  Without `timeout` it stays until dismissed; with one, it waits while focus is inside it. */
  toast: (t: { message: ReactNode; text?: string; tone?: Tone; timeout?: number }) => void;
  /** Dialogs call this while open; toasts are held back until every modal closes. */
  enterModal: () => () => void;
}

const NotifyContext = createContext<NotifyApi | null>(null);
let seq = 0;

export function NotifyProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [modals, setModals] = useState(0);
  const [live, setLive] = useState("");
  const region = useRef<HTMLElement>(null);
  const focusAfter = useRef<{ id: number | null; fallback: Element | null } | null>(null);

  const announce = useCallback((text: string) => {
    const doc = document as Document & { ariaNotify?: (s: string) => void };
    if (typeof doc.ariaNotify === "function") doc.ariaNotify(text);
    else {
      // live region fallback: clear first so the same message twice is still announced
      setLive("");
      requestAnimationFrame(() => setLive(text));
    }
  }, []);

  const toast = useCallback<NotifyApi["toast"]>(({ message, text, tone = "info", timeout }) => {
    const id = ++seq;
    const t: ToastItem = { id, message, tone, timeout, announced: false, returnTo: document.activeElement,
                           text: text ?? (typeof message === "string" ? message : "") };
    setToasts((ts) => [...ts, t]);
  }, []);

  const enterModal = useCallback(() => {
    setModals((n) => n + 1);
    return () => setModals((n) => n - 1);
  }, []);

  const dismiss = useCallback((id: number) => {
    const el = document.getElementById(`ui-toast-${id}`);
    const hadFocus = !!el && el.contains(document.activeElement);
    setToasts((ts) => {
      const i = ts.findIndex((t) => t.id === id);
      const rest = ts.filter((t) => t.id !== id);
      if (hadFocus) {
        // focus the next toast, else go back to where the user was
        const next = rest[i] ?? rest[i - 1];
        focusAfter.current = { id: next?.id ?? null, fallback: ts[i]?.returnTo ?? null };
      }
      return rest;
    });
  }, []);

  const showing = modals === 0 && toasts.length > 0;

  // The region is one popover="manual" element: it stays up without light dismiss and stacks its toasts.
  useEffect(() => {
    const r = region.current;
    if (!r) return;
    const open = r.matches(":popover-open");
    if (showing && !open) r.showPopover();
    else if (!showing && open) r.hidePopover();
  }, [showing]);

  // Announce toasts once they are actually on screen (not while a modal hides them).
  useEffect(() => {
    if (!showing || !toasts.some((t) => !t.announced)) return;
    for (const t of toasts) if (!t.announced && t.text) announce(t.text);
    setToasts((ts) => ts.map((t) => (t.announced ? t : { ...t, announced: true })));
  }, [showing, toasts, announce]);

  // Timed toasts: dismiss after `timeout`, but never while focus is inside them.
  useEffect(() => {
    if (!showing) return;
    const timers = toasts.filter((t) => t.timeout).map((t) => {
      const tick = (): number => window.setTimeout(() => {
        const el = document.getElementById(`ui-toast-${t.id}`);
        if (el?.contains(document.activeElement)) timer = tick();
        else dismiss(t.id);
      }, t.timeout);
      let timer = tick();
      return () => clearTimeout(timer);
    });
    return () => timers.forEach((stop) => stop());
  }, [showing, toasts, dismiss]);

  useEffect(() => {
    const f = focusAfter.current;
    if (!f) return;
    focusAfter.current = null;
    const next = f.id != null ? document.querySelector<HTMLElement>(`#ui-toast-${f.id} button`) : null;
    if (next) next.focus();
    else if (f.fallback instanceof HTMLElement && f.fallback.isConnected) f.fallback.focus();
  }, [toasts]);

  const api = useMemo(() => ({ announce, toast, enterModal }), [announce, toast, enterModal]);
  return (
    <NotifyContext.Provider value={api}>
      {children}
      <section ref={region} className="ui-toasts" aria-label="Notifications" popover="manual" data-testid="toasts">
        {toasts.map((t) => (
          <div key={t.id} id={`ui-toast-${t.id}`} className="ui-toast" data-tone={t.tone}>
            <div className="ui-toast-msg">{t.message}</div>
            <IconButton label="Dismiss notification" glyph="close" onClick={() => dismiss(t.id)} />
          </div>
        ))}
      </section>
      {/* present from the start: live regions added later are often not announced */}
      <div className="ui-visually-hidden" aria-live="polite" data-testid="announcer">{live}</div>
    </NotifyContext.Provider>
  );
}

export function useNotify(): NotifyApi {
  const api = useContext(NotifyContext);
  if (!api) throw new Error("useNotify needs <NotifyProvider>");
  return api;
}

/** Optional variant for components that also render outside the provider (dialogs in tests). */
export function useNotifyOptional(): NotifyApi | null {
  return useContext(NotifyContext);
}
