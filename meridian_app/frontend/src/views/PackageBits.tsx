/** Small shared pieces for data packages (S4): roles, status badge, reproducibility mark. */
import type { Raw } from "../api/client";

export type Role = Raw["VariableRow"]["role"];

/** Display order of roles (filters, counts, role selects). */
export const ROLE_ORDER: Role[] = ["kpi", "revenue_per_kpi", "media", "non_media", "control", "organic_media", "population", "time", "geo", "other", "excluded"];
/** Roles that need a reason (they don't enter the model). */
export const REASON_ROLES = new Set<string>(["excluded", "other"]);

export function roleCounts(roles: Record<string, number> | undefined | null): string {
  const r = roles ?? {};
  const known = ROLE_ORDER.filter((x) => r[x]).map((x) => `${r[x]} ${x}`);
  const extra = Object.keys(r).filter((x) => r[x] && !(ROLE_ORDER as string[]).includes(x)).map((x) => `${r[x]} ${x}`);
  return [...known, ...extra].join(" · ");
}

const STATUS_TONE: Record<string, string> = { draft: "warn", approved: "ok", rejected: "bad" };
const STATUS_TIP: Record<string, string> = {
  draft: "Draft: built by the agent; approve it before configs can use it",
  approved: "Approved: configs can use it",
  rejected: "Rejected: hidden from the config picker",
};

/** Package review status: draft (warning colour), approved, rejected. Packages from before S4 count as approved. */
export function PackageStatusBadge({ status }: { status?: string | null }) {
  const s = status || "approved";
  return <span className={`badge ${STATUS_TONE[s] ?? "muted"}`} title={STATUS_TIP[s]} data-testid="package-status">{s}</span>;
}

/** ✓ reproducible (a replay gives the same package id), ✗ not, — not checked. */
export function ReproMark({ value }: { value?: boolean | null }) {
  if (value == null) return <span className="muted" title="Not checked">—</span>;
  return value
    ? <span className="ok-text" title="Reproducible: replaying prep.py gives the same package id">✓</span>
    : <span className="bad-text" title="Not reproducible: a replay gave a different package id">✗</span>;
}

/** Error / warning counts as badges ("valid" when there are none). */
export function IssueCountBadges({ errors, warnings }: { errors: number; warnings: number }) {
  return (
    <>
      {errors > 0 ? <span className="badge bad">{errors} error{errors === 1 ? "" : "s"}</span> : <span className="badge ok">valid</span>}
      {warnings > 0 && <> <span className="badge warn">{warnings} warning{warnings === 1 ? "" : "s"}</span></>}
    </>
  );
}

/** A table cell value from a JSON row (numbers grouped, objects as JSON). */
export function cellText(v: unknown): string {
  if (v == null) return "";
  if (typeof v === "number") return Number.isFinite(v) ? v.toLocaleString(undefined, { maximumFractionDigits: 4 }) : String(v);
  if (typeof v === "string") return v;
  if (typeof v === "boolean") return String(v);
  return JSON.stringify(v);
}
