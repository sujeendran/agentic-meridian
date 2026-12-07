/** Popup menus (MenuButton, SplitButton) per the Modern Web Guidance "menu" guide:
 *  - the trigger is a command invoker (`commandfor` + `toggle-popover`), the popover sits right after it;
 *  - items live in a nested `focusgroup="menu nomemory"`, which supplies roles and arrow keys;
 *  - script adds only what the platform doesn't: enter-on-keyboard-open, Home/End, hover focus,
 *    close on activation, and fallbacks for missing invoker commands or anchor positioning. */
import { useEffect, useId, useRef, useState, type ReactNode, type RefObject } from "react";
import { Glyph } from "./Glyph";
import type { ButtonVariant } from "./Button";
import { hasAnchorPositioning, hasInvokers } from "./polyfills";

export type MenuEntry =
  | { id: string; label: ReactNode; onSelect: () => void; disabled?: boolean; tone?: "danger"; hint?: ReactNode; testid?: string }
  | "separator";

const ITEM = "[data-menu-item]:not(:disabled)";

function useMenu() {
  const id = useId();
  const triggerId = `${id}trigger`;
  const menuId = `${id}menu`;
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    const t = trigger.current;
    const m = menu.current;
    if (!t || !m) return;
    let enter = false;          // keyboard open: focus the first item once the menu is open
    let fromPointer = false;    // fallback path only: the press started on the trigger
    let wasOpen = false;        // fallback path only: open state at pointerdown, before light dismiss ran
    const items = () => [...m.querySelectorAll<HTMLButtonElement>(ITEM)];
    const isOpen = () => m.matches(":popover-open");

    // Focus moves here, not on `command`: the menu isn't open yet when `command` fires.
    const onToggle = (e: Event) => {
      const nowOpen = (e as ToggleEvent).newState === "open";
      setOpen(nowOpen);
      if (nowOpen) {
        if (!hasAnchorPositioning) placeBelow(t, m);
        if (enter) items()[0]?.focus();
        else if (document.activeElement !== t) t.focus(); // pointer open: keep arrow keys working
      }
      enter = false;
    };
    const onTriggerKey = (e: KeyboardEvent) => {
      if (e.key === "Enter" || e.key === " ") enter = !isOpen(); // the invoker toggles natively
      else if (e.key === "ArrowDown") {
        e.preventDefault();
        if (isOpen()) items()[0]?.focus();
        else { enter = true; t.click(); }
      }
    };
    const onMenuKey = (e: KeyboardEvent) => {
      if (e.key === "Home" || e.key === "End") {
        e.preventDefault();
        const list = items();
        (e.key === "Home" ? list[0] : list[list.length - 1])?.focus();
      } else if (e.key === "Tab") {
        m.hidePopover(); // Tab leaves the menu; focus returns to the trigger, then moves on
      }
    };
    // Runs before React's delegated onClick (which calls onSelect): restore focus, then close.
    const onMenuClick = (e: MouseEvent) => {
      const item = (e.target as Element).closest<HTMLButtonElement>("[data-menu-item]");
      if (!item || item.disabled) return;
      t.focus();
      m.hidePopover();
    };
    // Hover follows focus, so pointer and keyboard always agree on the current item.
    const onPointerMove = (e: PointerEvent) => {
      const item = (e.target as Element).closest<HTMLButtonElement>(ITEM);
      if (item && document.activeElement !== item) item.focus();
    };
    const onPointerDown = () => { fromPointer = true; wasOpen = isOpen(); };
    const onFallbackClick = () => {
      const opened = fromPointer ? wasOpen : isOpen();
      fromPointer = false;
      if (opened) m.hidePopover();
      else (m.showPopover as (o?: { source?: HTMLElement }) => void)({ source: t });
    };

    m.addEventListener("toggle", onToggle);
    m.addEventListener("keydown", onMenuKey);
    m.addEventListener("click", onMenuClick);
    m.addEventListener("pointermove", onPointerMove);
    t.addEventListener("keydown", onTriggerKey);
    if (!hasInvokers) {
      t.addEventListener("pointerdown", onPointerDown);
      t.addEventListener("click", onFallbackClick);
    }
    return () => {
      m.removeEventListener("toggle", onToggle);
      m.removeEventListener("keydown", onMenuKey);
      m.removeEventListener("click", onMenuClick);
      m.removeEventListener("pointermove", onPointerMove);
      t.removeEventListener("keydown", onTriggerKey);
      t.removeEventListener("pointerdown", onPointerDown);
      t.removeEventListener("click", onFallbackClick);
    };
  }, []);

  const triggerProps = {
    ref: trigger,
    id: triggerId,
    type: "button" as const,
    "aria-haspopup": "menu" as const,
    "aria-expanded": open,
    ...(hasInvokers ? { commandfor: menuId, command: "toggle-popover" } : {}),
  };
  return { triggerProps, menuRef: menu, menuId, triggerId };
}

/** Without anchor positioning: pin the menu under its trigger (fixed, so scrolling containers don't matter). */
function placeBelow(t: HTMLElement, m: HTMLElement) {
  const r = t.getBoundingClientRect();
  const left = Math.max(8, Math.min(r.left, window.innerWidth - m.offsetWidth - 8));
  const below = r.bottom + 4 + m.offsetHeight <= window.innerHeight;
  Object.assign(m.style, {
    position: "fixed", inset: "auto", margin: "0", left: `${left}px`,
    top: below ? `${r.bottom + 4}px` : `${Math.max(8, r.top - 4 - m.offsetHeight)}px`,
  });
}

function MenuPopover({ menuRef, id, labelledBy, items, testid }: {
  menuRef: RefObject<HTMLDivElement | null>; id: string; labelledBy: string; items: MenuEntry[]; testid?: string;
}) {
  return (
    <div ref={menuRef} id={id} popover="auto" className="ui-menu" data-testid={testid}>
      {/* focusgroup on a nested element: Chromium drops its keyboard behaviour on the popover itself */}
      <div focusgroup="menu nomemory" aria-labelledby={labelledBy} className="ui-menu-list">
        {items.map((it, i) =>
          it === "separator" ? <hr key={`sep-${i}`} /> : (
            <button key={it.id} type="button" data-menu-item="" disabled={it.disabled} data-tone={it.tone}
                    data-testid={it.testid} onClick={it.onSelect}>
              <span className="ui-menu-label">{it.label}</span>
              {it.hint != null && <span className="ui-menu-hint" aria-hidden="true">{it.hint}</span>}
            </button>
          ))}
      </div>
    </div>
  );
}

/** A button that opens a menu of commands ("Actions ▾"). */
export function MenuButton({ label, items, variant = "secondary", size = "md", testid, menuTestid }: {
  label: ReactNode; items: MenuEntry[]; variant?: ButtonVariant; size?: "sm" | "md"; testid?: string; menuTestid?: string;
}) {
  const { triggerProps, menuRef, menuId, triggerId } = useMenu();
  return (
    <>
      <button {...triggerProps} className="ui-btn" data-variant={variant} data-size={size} data-testid={testid}>
        {label}
        <Glyph name="chevron-down" />
      </button>
      <MenuPopover menuRef={menuRef} id={menuId} labelledBy={triggerId} items={items} testid={menuTestid} />
    </>
  );
}

/** The main action plus a menu of variants ("Fit quick | ▾" with full and custom fits). */
export function SplitButton({ label, onClick, items, groupLabel, moreLabel, variant = "primary", size = "md", disabled, testid, moreTestid, menuTestid }: {
  label: ReactNode; onClick: () => void; items: MenuEntry[]; groupLabel: string; moreLabel: string;
  variant?: ButtonVariant; size?: "sm" | "md"; disabled?: boolean; testid?: string; moreTestid?: string; menuTestid?: string;
}) {
  const { triggerProps, menuRef, menuId, triggerId } = useMenu();
  return (
    <div className="ui-split" role="group" aria-label={groupLabel}>
      <button type="button" className="ui-btn" data-variant={variant} data-size={size} onClick={onClick} disabled={disabled} data-testid={testid}>
        {label}
      </button>
      <button {...triggerProps} className="ui-btn ui-split-more" data-variant={variant} data-size={size} aria-label={moreLabel}
              title={moreLabel} disabled={disabled} data-testid={moreTestid}>
        <Glyph name="chevron-down" />
      </button>
      <MenuPopover menuRef={menuRef} id={menuId} labelledBy={triggerId} items={items} testid={menuTestid} />
    </div>
  );
}
