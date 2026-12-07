/** Status and loading pieces: badges, spinner, skeleton, empty state, banner. */
import type { ReactNode } from "react";
import { toneOf } from "../ui";

/** Pill badge: colour plus the status word, never colour alone. */
export function StatusBadge({ status, children, testid }: { status: string; children?: ReactNode; testid?: string }) {
  return <span className="ui-badge" data-tone={toneOf(status)} data-testid={testid}>{children ?? status}</span>;
}

/** Indeterminate spinner on a native <progress> (announced as busy by assistive tech). */
export function Spinner({ label = "Loading", size = "sm" }: { label?: string; size?: "sm" | "md" }) {
  return <progress className="ui-spinner" data-size={size} aria-label={label} />;
}

/** Placeholder lines while content loads. The container that loads should carry aria-busy. */
export function Skeleton({ lines = 3, label = "Loading" }: { lines?: number; label?: string }) {
  return (
    <div className="ui-skeleton">
      {Array.from({ length: lines }, (_, i) => <span key={i} aria-hidden="true" />)}
      <span className="ui-visually-hidden" role="status">{label}</span>
    </div>
  );
}

/** What an empty list looks like: say what's missing and what to do about it. */
export function EmptyState({ title, children, action, testid }: { title: ReactNode; children?: ReactNode; action?: ReactNode; testid?: string }) {
  return (
    <div className="ui-empty" data-testid={testid}>
      <p className="ui-empty-title">{title}</p>
      {children != null && <div className="ui-empty-body">{children}</div>}
      {action != null && <div className="ui-empty-action">{action}</div>}
    </div>
  );
}

/** Inline message for things that need attention now (unlike a toast, it stays in the page). */
export function Banner({ tone = "info", children, actions, floating = false, testid }: {
  tone?: "info" | "ok" | "warn" | "bad"; children: ReactNode; actions?: ReactNode; floating?: boolean; testid?: string;
}) {
  return (
    <div className="ui-banner" data-tone={tone} data-floating={floating ? "" : undefined} role="status" data-testid={testid}>
      <div className="ui-banner-msg">{children}</div>
      {actions != null && <div className="ui-banner-actions">{actions}</div>}
    </div>
  );
}
