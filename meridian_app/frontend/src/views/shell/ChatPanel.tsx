/** Copilot panel state (open, width) kept per browser, and the splitter that resizes it.
 *  The splitter follows the ARIA window-splitter pattern: focusable separator with a value,
 *  arrow keys and Home/End to resize, Enter to collapse. */
import { useCallback, useEffect, useRef, useState } from "react";

const OPEN_KEY = "meridian.chat.open";
const WIDTH_KEY = "meridian.chat.width";
export const CHAT_MIN = 320;
const DEFAULT_WIDTH = 400;
const chatMax = () => Math.max(CHAT_MIN, Math.min(760, Math.round(window.innerWidth * 0.5)));
const clamp = (w: number) => Math.min(chatMax(), Math.max(CHAT_MIN, Math.round(w)));

function read(key: string): string | null {
  try { return localStorage.getItem(key); } catch { return null; }
}
function write(key: string, value: string) {
  try { localStorage.setItem(key, value); } catch { /* private mode: still works for this visit */ }
}

export function useChatPanel() {
  // collapsed by default (decision D4); the last choice is remembered
  const [open, setOpenState] = useState(() => read(OPEN_KEY) === "1");
  const [width, setWidthState] = useState(() => clamp(Number(read(WIDTH_KEY)) || DEFAULT_WIDTH));
  const setOpen = useCallback((o: boolean) => { setOpenState(o); write(OPEN_KEY, o ? "1" : "0"); }, []);
  const setWidth = useCallback((w: number) => { const c = clamp(w); setWidthState(c); write(WIDTH_KEY, String(c)); }, []);
  // a smaller window must not leave the panel wider than half of it
  useEffect(() => {
    const on = () => setWidthState((w) => clamp(w));
    window.addEventListener("resize", on);
    return () => window.removeEventListener("resize", on);
  }, []);
  return { open, setOpen, width, setWidth };
}

export function ChatSplitter({ width, onWidth, onCollapse }: { width: number; onWidth: (w: number) => void; onCollapse: () => void }) {
  const drag = useRef<{ startX: number; startW: number } | null>(null);
  const onKey = (e: React.KeyboardEvent) => {
    const step = e.shiftKey ? 80 : 20;
    // the panel is on the right: moving the splitter left makes it wider
    if (e.key === "ArrowLeft") onWidth(width + step);
    else if (e.key === "ArrowRight") onWidth(width - step);
    else if (e.key === "Home") onWidth(chatMax());
    else if (e.key === "End") onWidth(CHAT_MIN);
    else if (e.key === "Enter") onCollapse();
    else return;
    e.preventDefault();
  };
  return (
    <div role="separator" aria-orientation="vertical" aria-label="Resize copilot panel" aria-controls="copilot-panel"
         aria-valuenow={width} aria-valuemin={CHAT_MIN} aria-valuemax={chatMax()} tabIndex={0}
         className="chat-splitter" data-testid="chat-splitter"
         onKeyDown={onKey}
         onPointerDown={(e) => { drag.current = { startX: e.clientX, startW: width }; e.currentTarget.setPointerCapture(e.pointerId); }}
         onPointerMove={(e) => { if (drag.current) onWidth(drag.current.startW + (drag.current.startX - e.clientX)); }}
         onPointerUp={() => { drag.current = null; }}
         onPointerCancel={() => { drag.current = null; }} />
  );
}

/** Header button that opens and closes the copilot panel, with a badge for approvals and new replies. */
export function ChatToggle({ open, onToggle, pending, unread, busy }: {
  open: boolean; onToggle: () => void; pending: number; unread: boolean; busy: boolean;
}) {
  const extra = pending ? `, ${pending} approval${pending === 1 ? "" : "s"} waiting` : unread ? ", new reply" : busy ? ", working" : "";
  return (
    <button type="button" className="ui-btn" data-variant={open ? "secondary" : "ghost"} aria-expanded={open} aria-controls="copilot-panel"
            onClick={onToggle} data-testid="chat-toggle" title={`${open ? "Hide" : "Show"} the copilot${extra}`}>
      Copilot
      {pending > 0 && <span className="ui-count" data-tone="attention" aria-hidden="true">{pending}</span>}
      {!pending && unread && <span className="ui-dot" aria-hidden="true" />}
      {extra && <span className="ui-visually-hidden">{extra}</span>}
    </button>
  );
}
