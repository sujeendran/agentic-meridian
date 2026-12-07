/** A button that opens a panel of links and short content (project switcher, activity list).
 *  Not a menu: the links stay in the Tab order, with no arrow-key roving (per the "navbar" and
 *  "viewport-aware-dropdowns" guides). `popovertarget` gives toggling, light dismiss, Esc and the
 *  implicit anchor; the panel sits right after its button, positioned with anchor positioning
 *  (script placement where that's missing). Content renders only while open. */
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { hasAnchorPositioning } from "./polyfills";

export function PopoverButton({ label, title, children, align = "end", variant = "ghost", className, testid, panelTestid, panelLabel }: {
  /** Button content. Give `title` (the accessible name) when it's not plain text. */
  label: ReactNode;
  title?: string;
  /** Panel content; a function gets a `close` callback (for buttons inside the panel). */
  children: ReactNode | ((close: () => void) => ReactNode);
  /** Which edge of the button the panel lines up with. */
  align?: "start" | "end";
  variant?: "ghost" | "secondary" | "primary";
  className?: string;
  testid?: string;
  panelTestid?: string;
  /** Heading shown at the top of the panel. */
  panelLabel?: string;
}) {
  const id = useId();
  const panelId = `${id}panel`;
  const button = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    const b = button.current;
    const p = panel.current;
    if (!b || !p) return;
    // beforetoggle: render the content before the panel shows, so it never opens empty
    const onBefore = (e: Event) => { if ((e as ToggleEvent).newState === "open") setOpen(true); };
    const onToggle = (e: Event) => {
      const nowOpen = (e as ToggleEvent).newState === "open";
      setOpen(nowOpen);
      if (nowOpen && !hasAnchorPositioning) placeNear(b, p, align);
    };
    // following a link inside changes the hash route: close the panel behind it
    const onRoute = () => { if (p.matches(":popover-open")) p.hidePopover(); };
    p.addEventListener("beforetoggle", onBefore);
    p.addEventListener("toggle", onToggle);
    window.addEventListener("hashchange", onRoute);
    return () => {
      p.removeEventListener("beforetoggle", onBefore);
      p.removeEventListener("toggle", onToggle);
      window.removeEventListener("hashchange", onRoute);
    };
  }, [align]);

  const close = () => {
    button.current?.focus();
    panel.current?.hidePopover();
  };

  return (
    <>
      <button ref={button} type="button" className={`ui-btn ${className ?? ""}`} data-variant={variant} popoverTarget={panelId}
              aria-label={title} title={title} data-testid={testid}>
        {label}
      </button>
      <div ref={panel} id={panelId} popover="auto" className="ui-popover" data-align={align} data-testid={panelTestid}>
        {open && (
          <>
            {panelLabel && <h2 className="ui-popover-title">{panelLabel}</h2>}
            {typeof children === "function" ? children(close) : children}
          </>
        )}
      </div>
    </>
  );
}

/** Without anchor positioning: pin the panel under its button (fixed), flipping above when needed. */
function placeNear(b: HTMLElement, p: HTMLElement, align: "start" | "end") {
  const r = b.getBoundingClientRect();
  const w = p.offsetWidth;
  const h = p.offsetHeight;
  const rawLeft = align === "end" ? r.right - w : r.left;
  const left = Math.max(8, Math.min(rawLeft, window.innerWidth - w - 8));
  const top = r.bottom + 6 + h <= window.innerHeight ? r.bottom + 6 : Math.max(8, r.top - 6 - h);
  Object.assign(p.style, { position: "fixed", inset: "auto", margin: "0", left: `${left}px`, top: `${top}px` });
}
