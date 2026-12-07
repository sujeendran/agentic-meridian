/** The one header for every page: skip link, app name, breadcrumbs, then page actions and Settings. */
import type { ReactNode } from "react";
import { Breadcrumbs, Logo, type Crumb } from "../../components";

export function AppHeader({ crumbs, actions }: { crumbs: Crumb[]; actions?: ReactNode }) {
  return (
    <header className="app-header">
      {/* hash routing: a plain #main link would change the route, so move focus by hand */}
      <a href="#main" className="skip-link" data-testid="skip-link"
         onClick={(e) => { e.preventDefault(); document.getElementById("main")?.focus(); }}>
        Skip to main content
      </a>
      <Logo />
      <Breadcrumbs items={crumbs} />
      <div className="app-header-actions">
        {actions}
        <a href="#/settings" className="ui-btn" data-variant="ghost" title="Company defaults: expectations, channel types, prior envelope">Settings</a>
      </div>
    </header>
  );
}

/** The skip link's target: the page's main content. */
export function MainRegion({ children, className, testid }: { children: ReactNode; className?: string; testid?: string }) {
  return <main id="main" tabIndex={-1} className={className} data-testid={testid}>{children}</main>;
}
