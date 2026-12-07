/** Tiny presentational pieces shared by the views. */
import { useState, type ReactNode } from "react";
import { errMsg } from "./lib";

const TONE: Record<string, string> = {
  succeeded: "ok", ok: "ok", pass: "ok", approved: "ok", info: "muted",
  running: "run", queued: "wait", pending: "wait", review: "warn", warning: "warn",
  failed: "bad", error: "bad", fail: "bad", cancelled: "muted", interrupted: "muted", denied: "bad", expired: "muted",
  ready: "ok", computing: "run", unavailable: "muted",
  optimized: "ok", locked: "wait", excluded: "muted", no_spend: "muted",
};

/** Status word → tone (ok, warn, bad, run, wait, muted); shared with components/StatusBadge. */
export function toneOf(status: string): string {
  return TONE[status.toLowerCase()] ?? "muted";
}

export function Badge({ status, children }: { status: string; children?: ReactNode }) {
  return <span className={`badge ${toneOf(status)}`}>{children ?? status}</span>;
}

export function ErrorBox({ error }: { error: unknown }) {
  if (!error) return null;
  return <div className="error-box">{errMsg(error)}</div>;
}

export function Progress({ fraction }: { fraction?: number | null }) {
  const pct = typeof fraction === "number" ? Math.max(0, Math.min(1, fraction)) * 100 : null;
  return (
    <div className={`progress ${pct == null ? "indeterminate" : ""}`}>
      <div style={{ width: pct == null ? "30%" : `${pct}%` }} />
    </div>
  );
}

export function Panel({ title, actions, children, className, "data-testid": testId }: {
  title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string; "data-testid"?: string;
}) {
  return (
    <section className={`panel ${className ?? ""}`} data-testid={testId}>
      {(title || actions) && (
        <header className="panel-head">
          <h3>{title}</h3>
          <div className="row gap">{actions}</div>
        </header>
      )}
      <div className="panel-body">{children}</div>
    </section>
  );
}

export function Collapsible({ title, children, open: initial = false }: { title: ReactNode; children: ReactNode; open?: boolean }) {
  const [open, setOpen] = useState(initial);
  return (
    <div className={`collapsible ${open ? "open" : ""}`}>
      <button type="button" className="collapsible-head" onClick={() => setOpen(!open)}>
        <span className="chev">{open ? "▾" : "▸"}</span> {title}
      </button>
      {open && <div className="collapsible-body">{children}</div>}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function Spinner() {
  return <span className="spinner" role="status" aria-label="loading" />;
}

/** Headline number card: label, big value, optional sub-line. */
export function StatCard({ label, value, sub, tone }: { label: ReactNode; value: ReactNode; sub?: ReactNode; tone?: "pos" | "neg" }) {
  return (
    <div className="card">
      <div className="label">{label}</div>
      <div className={`value ${tone ?? ""}`}>{value}</div>
      {sub != null && <div className="sub">{sub}</div>}
    </div>
  );
}

/** Small segmented control (chips). */
export function Toggle<T extends string>({ value, options, onChange, label }: {
  value: T; options: { id: T; label: ReactNode }[]; onChange: (v: T) => void; label?: string;
}) {
  return (
    <span className="row gap" role="group" aria-label={label}>
      {options.map((o) => (
        <button key={o.id} type="button" className={`chip ${o.id === value ? "on" : ""}`} aria-pressed={o.id === value}
                onClick={() => onChange(o.id)}>{o.label}</button>
      ))}
    </span>
  );
}
