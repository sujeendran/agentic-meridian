/** In-page tabs (per the "tabs" guide; not for page navigation):
 *  - `focusgroup="tablist nomemory"` supplies roles and arrow keys; focus enters on the selected tab;
 *  - selection follows focus by default; use activation="manual" when showing a panel is costly;
 *  - hidden panels use hidden="until-found", so find-in-page still reaches them and selects their tab;
 *  - tabs stay on one row and the list scrolls sideways (with edge fades) when they don't fit. */
import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";

export interface TabDef {
  id: string; label: ReactNode; content: ReactNode; testid?: string;
  /** Render this panel only while selected (charts that measure their container). */
  lazy?: boolean;
}

export function Tabs({ label, tabs, value, onChange, activation = "auto", lazy = false, testid }: {
  /** Accessible name of the tab list. */
  label: string;
  tabs: TabDef[];
  /** Controlled selection; leave out to let the component keep it. */
  value?: string;
  onChange?: (id: string) => void;
  activation?: "auto" | "manual";
  /** Render only the selected panel's content (for heavy panels such as charts). */
  lazy?: boolean;
  testid?: string;
}) {
  const [own, setOwn] = useState(tabs[0]?.id);
  const selected = value ?? own;
  const base = useId();
  const list = useRef<HTMLDivElement>(null);

  const select = (id: string) => {
    if (id === selected) return;
    setOwn(id);
    onChange?.(id);
  };

  // Keep the selected tab inside the scrolled list without ever scrolling the page.
  useEffect(() => {
    const l = list.current;
    const tab = l?.querySelector<HTMLElement>('[aria-selected="true"]');
    if (!l || !tab || l.scrollWidth <= l.clientWidth) return;
    const fade = 32;
    if (tab.offsetLeft < l.scrollLeft + fade) l.scrollLeft = tab.offsetLeft - fade;
    else if (tab.offsetLeft + tab.offsetWidth > l.scrollLeft + l.clientWidth - fade) {
      l.scrollLeft = tab.offsetLeft + tab.offsetWidth - l.clientWidth + fade;
    }
  }, [selected]);

  const tabId = (id: string) => `${base}tab-${id}`;
  return (
    <div className="ui-tabs" data-testid={testid}>
      <div ref={list} className="ui-tablist" focusgroup="tablist nomemory" aria-label={label}>
        {tabs.map((t) => {
          const on = t.id === selected;
          return (
            <button key={t.id} type="button" id={tabId(t.id)} aria-selected={on} focusgroupstart={on ? "" : undefined}
                    data-testid={t.testid} onClick={() => select(t.id)}
                    onFocus={activation === "auto" ? () => select(t.id) : undefined}>
              {t.label}
            </button>
          );
        })}
      </div>
      {tabs.map((t) => (
        <TabPanel key={t.id} labelledBy={tabId(t.id)} selected={t.id === selected} onFound={() => select(t.id)}>
          {!(lazy || t.lazy) || t.id === selected ? t.content : null}
        </TabPanel>
      ))}
    </div>
  );
}

function TabPanel({ labelledBy, selected, onFound, children }: {
  labelledBy: string; selected: boolean; onFound: () => void; children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const found = useRef(onFound);
  found.current = onFound;

  // React renders plain `hidden`; upgrade it to until-found before paint (plain hidden where unsupported).
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (selected) el.removeAttribute("hidden");
    else el.setAttribute("hidden", "until-found");
  }, [selected]);

  // find-in-page revealed this panel: make its tab the selected one
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const on = () => found.current();
    el.addEventListener("beforematch", on);
    return () => el.removeEventListener("beforematch", on);
  }, []);

  return (
    <div ref={ref} role="tabpanel" aria-labelledby={labelledBy} tabIndex={selected ? 0 : undefined} hidden={!selected}>
      {/* spacing lives on this wrapper: a hidden=until-found panel still renders its own box */}
      <div className="ui-tabpanel">{children}</div>
    </div>
  );
}
