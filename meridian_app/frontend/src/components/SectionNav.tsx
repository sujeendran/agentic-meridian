/** Sub-navigation between the pages of one area (Data: Packages, Files, Import, Data-prep).
 *  These are pages with their own URLs, so this is navigation (links, aria-current), not tabs:
 *  the tabs guide reserves the tab pattern for panels within one page. */
import type { ReactNode } from "react";

export interface SectionLink {
  id: string;
  label: ReactNode;
  href: string;
  /** Shown as a small count; `countLabel` is what screen readers hear ("2 drafts to review"). */
  count?: number;
  countLabel?: string;
  countTone?: "attention" | "run";
  testid?: string;
}

export function SectionNav({ label, items, current }: { label: string; items: SectionLink[]; current: string }) {
  return (
    <nav className="ui-subnav" aria-label={label}>
      <ul>
        {items.map((it) => (
          <li key={it.id}>
            <a href={it.href} aria-current={it.id === current ? "page" : undefined} data-testid={it.testid}>
              {it.label}
              {!!it.count && (
                <>
                  <span className="ui-count" data-tone={it.countTone ?? "run"} aria-hidden="true">{it.count}</span>
                  {it.countLabel && <span className="ui-visually-hidden">, {it.countLabel}</span>}
                </>
              )}
            </a>
          </li>
        ))}
      </ul>
    </nav>
  );
}
