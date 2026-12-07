/** Where you are (per the "breadcrumbs" guide): an ordered list in a labelled nav, the current page
 *  as a link with aria-current, separators drawn in CSS and hidden from assistive tech. */
import type { ReactNode } from "react";

export interface Crumb { label: ReactNode; href: string; current?: boolean; after?: ReactNode; testid?: string }

export function Breadcrumbs({ items }: { items: Crumb[] }) {
  return (
    <nav aria-label="Breadcrumbs" className="ui-breadcrumbs">
      <ol>
        {items.map((c, i) => (
          <li key={i}>
            <a href={c.href} aria-current={c.current ? "page" : undefined} data-testid={c.testid}>{c.label}</a>
            {c.after}
          </li>
        ))}
      </ol>
    </nav>
  );
}
