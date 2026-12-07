/** Validation issues grouped by severity, then code, with counts; variables link to their dictionary row. */
import { Fragment, useMemo, useState } from "react";
import type { S } from "../api/client";
import { Badge, Empty, Panel } from "../ui";

type Issue = S["ValidationIssue"];
const SEVERITIES = ["error", "warning", "info"] as const;
const SHOW = 5; // issues shown per code group until expanded

export function ValidationPanel({ issues, ok, onPick }: { issues: Issue[]; ok?: boolean; onPick?: (variable: string) => void }) {
  const [sev, setSev] = useState<string>("all");
  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    for (const i of issues) c[i.severity] = (c[i.severity] ?? 0) + 1;
    return c;
  }, [issues]);
  return (
    <Panel title={`Validation (${issues.length} issue${issues.length === 1 ? "" : "s"})`} actions={
      <span className="row gap" role="group" aria-label="severity filter">
        <button type="button" className={`chip ${sev === "all" ? "on" : ""}`} onClick={() => setSev("all")}>all {issues.length}</button>
        {SEVERITIES.filter((s) => counts[s]).map((s) => (
          <button type="button" key={s} className={`chip ${sev === s ? "on" : ""}`} onClick={() => setSev(s)}>{s} {counts[s]}</button>
        ))}
      </span>
    }>
      {ok != null && (ok ? <Badge status="ok">no errors</Badge> : <Badge status="error">has errors</Badge>)}
      {onPick && issues.some((i) => i.variable) && <span className="muted small"> Click a variable to find it in the dictionary.</span>}
      <IssueGroups issues={sev === "all" ? issues : issues.filter((i) => i.severity === sev)} onPick={onPick} />
    </Panel>
  );
}

/** The grouped issue table (also used by the import preview). */
export function IssueGroups({ issues, onPick }: { issues: Issue[]; onPick?: (variable: string) => void }) {
  const [open, setOpen] = useState<Set<string>>(new Set());
  const groups = useMemo(() => {
    const out: { sev: string; codes: { code: string; items: Issue[] }[]; n: number }[] = [];
    for (const sev of SEVERITIES) {
      const mine = issues.filter((i) => i.severity === sev);
      if (!mine.length) continue;
      const byCode = new Map<string, Issue[]>();
      for (const i of mine) byCode.set(i.code, [...(byCode.get(i.code) ?? []), i]);
      out.push({ sev, n: mine.length, codes: [...byCode].map(([code, items]) => ({ code, items })).sort((a, b) => b.items.length - a.items.length) });
    }
    return out;
  }, [issues]);
  if (!issues.length) return <Empty>No issues.</Empty>;
  const toggle = (k: string) => setOpen((s) => { const n = new Set(s); if (n.has(k)) n.delete(k); else n.add(k); return n; });
  return (
    <table className="grid dense issues" data-testid="issue-groups">
      <thead><tr><th>Code</th><th>Variable</th><th>Message</th></tr></thead>
      <tbody>
        {groups.map((g) => (
          <Fragment key={g.sev}>
            <tr className="group-row"><td colSpan={3}><Badge status={g.sev} /> <b>{g.n}</b> {g.sev}{g.n === 1 ? "" : "s"}</td></tr>
            {g.codes.map(({ code, items }) => {
              const key = `${g.sev}:${code}`;
              const expanded = open.has(key);
              const visible = expanded ? items : items.slice(0, SHOW);
              return (
                <Fragment key={key}>
                  {visible.map((i, n) => (
                    <tr key={n}>
                      <td className="mono small nowrap">{n === 0 ? <>{code} <span className="muted">×{items.length}</span></> : ""}</td>
                      <td className="mono nowrap">
                        {i.variable && onPick
                          ? <button type="button" className="link mono" title="Show in the dictionary" onClick={() => onPick(i.variable!)}>{i.variable}</button>
                          : i.variable}
                      </td>
                      <td>{i.message}</td>
                    </tr>
                  ))}
                  {items.length > SHOW && (
                    <tr><td /><td colSpan={2}>
                      <button type="button" className="link small" onClick={() => toggle(key)}>
                        {expanded ? "show fewer" : `show all ${items.length} ${code}`}
                      </button>
                    </td></tr>
                  )}
                </Fragment>
              );
            })}
          </Fragment>
        ))}
      </tbody>
    </table>
  );
}
