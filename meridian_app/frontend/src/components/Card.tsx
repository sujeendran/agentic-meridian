/** Flat, bordered surfaces (the brand avoids drop shadows) and the brand's key-stat treatment. */
import { useId, type ReactNode } from "react";

export function Card({ title, actions, children, level = 2, flush = false, testid, className }: {
  title?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  /** Heading level of the title within the page outline. */
  level?: 2 | 3;
  /** No body padding (for tables and charts that run edge to edge). */
  flush?: boolean;
  testid?: string;
  className?: string;
}) {
  const id = useId();
  const Heading = level === 2 ? "h2" : "h3";
  return (
    <section className={`ui-card ${className ?? ""}`} aria-labelledby={title ? id : undefined} data-testid={testid}>
      {(title != null || actions != null) && (
        <header className="ui-card-head">
          {title != null && <Heading id={id} className="ui-card-title">{title}</Heading>}
          {actions != null && <div className="ui-card-actions">{actions}</div>}
        </header>
      )}
      <div className="ui-card-body" data-flush={flush ? "" : undefined}>{children}</div>
    </section>
  );
}

/** A headline number: bold figure with regular supporting text (brand "key stat"). */
export function KeyStat({ label, value, sub, tone, testid }: {
  label: ReactNode; value: ReactNode; sub?: ReactNode; tone?: "ok" | "bad"; testid?: string;
}) {
  return (
    <div className="ui-stat" data-testid={testid}>
      <div className="ui-stat-label">{label}</div>
      <div className="ui-stat-value" data-tone={tone}>{value}</div>
      {sub != null && <div className="ui-stat-sub">{sub}</div>}
    </div>
  );
}
