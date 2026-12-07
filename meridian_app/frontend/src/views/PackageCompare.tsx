/** Compare a package with another (compare_packages): verdict, role counts, differences by level. */
import { useState } from "react";
import type { S } from "../api/client";
import { href, useComparePackages, usePackages } from "../lib";
import { Collapsible, ErrorBox, Panel, Spinner } from "../ui";
import { PackageStatusBadge, ROLE_ORDER } from "./PackageBits";

type Cmp = S["PackageComparison"];
const LEVELS = [
  { id: "substantive", label: "Substantive", hint: "the model sees different data or roles", open: true },
  { id: "labels", label: "Labels", hint: "driver, channel type, period or name", open: true },
  { id: "cosmetic", label: "Cosmetic", hint: "unit wording, description, reason text", open: false },
] as const;

export function PackageCompare({ pid, id, initial }: { pid: string; id: string; initial?: string }) {
  const pkgs = usePackages(pid).data ?? [];
  const [other, setOther] = useState(initial && initial !== id ? initial : "");
  const q = useComparePackages(pid, id, other || undefined);
  const others = pkgs.filter((p) => p.id !== id);
  return (
    <Panel title="Compare with another package" actions={
      <select value={other} onChange={(e) => setOther(e.target.value)} aria-label="Package to compare with" data-testid="compare-pick">
        <option value="">— pick a package —</option>
        {others.map((p) => <option key={p.id} value={p.id}>{p.name}{p.variant && !p.name.includes(p.variant) ? ` (${p.variant})` : ""} {p.id}{p.status !== "approved" ? ` [${p.status}]` : ""}</option>)}
      </select>
    }>
      {!other && <div className="muted small">Pick a package to see how this one differs from it (weeks, roles, data of model variables, labels).</div>}
      <ErrorBox error={q.error} />
      {other && q.isFetching && !q.data && <div className="computing"><Spinner /> Comparing…</div>}
      {q.data && <ComparisonView pid={pid} cmp={q.data} pkgs={pkgs} />}
    </Panel>
  );
}

function ComparisonView({ pid, cmp, pkgs }: { pid: string; cmp: Cmp; pkgs: S["PackageSummary"][] }) {
  const tone = cmp.identical || cmp.equivalent ? "ok" : "warn";
  const pa = pkgs.find((p) => p.id === cmp.a);
  const pb = pkgs.find((p) => p.id === cmp.b);
  const roles = [...ROLE_ORDER.filter((r) => cmp.roles_a[r] != null || cmp.roles_b[r] != null),
    ...Object.keys({ ...cmp.roles_a, ...cmp.roles_b }).filter((r) => !(ROLE_ORDER as string[]).includes(r))];
  // summary lines: "[level] id (name): detail"; others are the weeks line and a truncation note
  const byLevel: Record<string, string[]> = { substantive: [], labels: [], cosmetic: [] };
  const extra: string[] = [];
  for (const line of cmp.summary) {
    const m = /^\[(substantive|labels|cosmetic)\]\s*(.*)$/.exec(line);
    if (m) byLevel[m[1]].push(m[2]);
    else if (!line.startsWith("weeks differ")) extra.push(line);
  }
  const counts: Record<string, number> = { substantive: cmp.n_substantive, labels: cmp.n_labels, cosmetic: cmp.n_cosmetic };
  const label = (p: S["PackageSummary"] | undefined, id: string) => (
    <a href={href({ pid, tab: "data", item: id })}>{p?.name ?? id}</a>
  );
  return (
    <div className="stack tight" data-testid="package-comparison">
      <div className={`verdict ${tone}`}>{cmp.verdict}</div>
      <div className="kv-row small">
        <span>a: {label(pa, cmp.a)} <span className="mono muted">{cmp.a}</span> {pa && <PackageStatusBadge status={pa.status} />}</span>
        <span>b: {label(pb, cmp.b)} <span className="mono muted">{cmp.b}</span> {pb && <PackageStatusBadge status={pb.status} />}</span>
        <span>{cmp.n_substantive} substantive · {cmp.n_labels} label · {cmp.n_cosmetic} cosmetic</span>
      </div>
      {cmp.times !== "same" && <div className="warn-text">Weeks differ: {cmp.times}</div>}
      <div className="cols-2">
        <div>
          <h4>Roles</h4>
          <table className="grid dense">
            <thead><tr><th>Role</th><th className="num">a</th><th className="num">b</th></tr></thead>
            <tbody>
              {roles.map((r) => {
                const a = cmp.roles_a[r] ?? 0;
                const b = cmp.roles_b[r] ?? 0;
                return (
                  <tr key={r} className={a !== b ? "hl-warn" : ""}>
                    <td><span className={`role role-${r}`}>{r}</span></td><td className="num">{a}</td><td className="num">{b}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <div className="stack tight">
          {LEVELS.map((lv) => {
            const lines = byLevel[lv.id];
            if (!lines.length) return null;
            return (
              <Collapsible key={lv.id} open={lv.open} title={<><b>{lv.label}</b> <span className="muted small">{counts[lv.id]} variable{counts[lv.id] === 1 ? "" : "s"}: {lv.hint}</span></>}>
                <ul className={`notes small diff-${lv.id}`}>
                  {lines.map((l, i) => {
                    const m = /^([^\s:]+)(.*?):\s(.*)$/.exec(l);
                    return <li key={i}>{m ? <><span className="mono">{m[1]}</span>{m[2]}: {m[3]}</> : l}</li>;
                  })}
                </ul>
              </Collapsible>
            );
          })}
          {extra.map((l, i) => <div key={i} className="muted small">{l}</div>)}
          {cmp.identical && <div className="muted small">Same package id: same data and dictionary.</div>}
        </div>
      </div>
    </div>
  );
}
