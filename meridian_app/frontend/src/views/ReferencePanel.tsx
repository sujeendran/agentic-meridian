/** Reference models (S6): headline numbers from a model built elsewhere, compared with one run. Context, not a target. */
import { useMemo, useRef, useState } from "react";
import { Banner, Button, Card, useConfirm } from "../components";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { theme, VegaChart, vlConfig } from "../charts";
import { fmt, fmtBig, fmtCI, fmtFrac, fmtPct, href, navigate, useReference, useReferenceCompare, useReferences } from "../lib";
import { Empty, ErrorBox, Toggle } from "../ui";

type Compare = S["ReferenceComparison"];
type Row = S["ChannelCompare"];
type CompareRow = S["CompareRow"];

const runRoute = (pid: string, runId: number, ref?: number) =>
  ({ pid, tab: "runs", item: String(runId), q: { reference: "1", ref: ref != null ? String(ref) : undefined } });

export function ReferencePanel({ pid, runId, refId }: { pid: string; runId: number; refId?: number }) {
  const confirm = useConfirm();
  const qc = useQueryClient();
  const list = useReferences(pid);
  const refs = list.data?.references ?? [];
  const selected = refId != null && refs.some((r) => r.id === refId) ? refId : refs[0]?.id;
  const input = useRef<HTMLInputElement>(null);
  const [editing, setEditing] = useState(false);
  const pick = (id: number | undefined) => navigate(runRoute(pid, runId, id));

  const imp = useMutation({
    mutationFn: async (file: File) => {
      const [up] = await api.uploadFiles(pid, [file]);
      return api.importReference(pid, { file_id: up.id, name: "", source: "", notes: "" });
    },
    onSuccess: (v) => {
      qc.invalidateQueries({ queryKey: ["files", pid] });
      qc.invalidateQueries({ queryKey: ["references", pid] });
      pick(v.id);
    },
    onSettled: () => { if (input.current) input.current.value = ""; },
  });
  const del = useMutation({
    mutationFn: (id: number) => api.deleteReference(pid, { reference_id: id }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["references", pid] }); setEditing(false); pick(undefined); },
  });
  const template = useMutation({
    mutationFn: () => api.referenceTemplate(),
    onSuccess: (t) => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(t, null, 2)], { type: "application/json" }));
      const a = document.createElement("a");
      a.href = url; a.download = "reference_template.json";
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  });
  const current = refs.find((r) => r.id === selected);

  return (
    <Card title={`Compare run ${runId} with a reference`} testid="reference-panel"
          actions={<Button onClick={() => navigate({ pid, tab: "runs", item: String(runId) })}>Close</Button>}>
      <div className="stack">
        <div className="small muted">A reference is context, not a target.</div>
        <div className="row gap wrap">
          {refs.length > 0 && (
            <label className="row gap small">Reference
              <select value={selected ?? ""} data-testid="reference-select" onChange={(e) => pick(Number(e.target.value))}>
                {refs.map((r) => <option key={r.id} value={r.id}>{r.name || `Reference ${r.id}`}{r.source ? ` · ${r.source}` : ""}</option>)}
              </select>
            </label>
          )}
          <label className="ui-btn" data-variant="primary" title="A Meridian results workbook (.xlsx), a run export (.xlsx) or the JSON template">
            {imp.isPending ? "Importing…" : "Import reference"}
            <input ref={input} type="file" hidden accept=".xlsx,.json" data-testid="reference-import"
                   onChange={(e) => { const f = e.target.files?.[0]; if (f) imp.mutate(f); }} />
          </label>
          <Button disabled={template.isPending} onClick={() => template.mutate()} data-testid="reference-template">Download template</Button>
          {current && <Button disabled={editing} onClick={() => setEditing(true)} data-testid="reference-edit">Edit details</Button>}
          {current && (
            <Button variant="danger" disabled={del.isPending} data-testid="reference-delete"
                    onClick={async () => {
                      if (await confirm({ title: `Delete the reference “${current.name || current.id}”?`, tone: "danger", confirmLabel: "Delete",
                                          body: "Its comparison numbers go with it. This can't be undone." })) del.mutate(current.id);
                    }}>
              Delete
            </Button>
          )}
        </div>
        <ErrorBox error={list.error || imp.error || del.error || template.error} />
        {!list.isPending && refs.length === 0 && (
          <Empty>No reference yet. Import a Meridian results workbook (.xlsx) or a run export, or start from the template (JSON).</Empty>
        )}
        {selected != null && (
          <ReferenceBody key={selected} pid={pid} runId={runId} refId={selected} editing={editing} onDoneEditing={() => setEditing(false)} />
        )}
      </div>
    </Card>
  );
}

function ReferenceBody({ pid, runId, refId, editing, onDoneEditing }: {
  pid: string; runId: number; refId: number; editing: boolean; onDoneEditing: () => void;
}) {
  const cmp = useReferenceCompare(pid, runId, refId);
  const ref = useReference(pid, refId);
  const c = cmp.data;
  return (
    <div className="stack" data-testid="reference-compare">
      <ErrorBox error={cmp.error || ref.error} />
      {editing && ref.data && <ReferenceEdit pid={pid} id={refId} model={ref.data.reference} onClose={onDoneEditing} />}
      {cmp.isPending && <div className="muted small">Loading…</div>}
      {c && <Summary c={c} ref_={ref.data?.reference} layout={ref.data?.layout} />}
      {c?.banners.map((b, i) => <Banner key={i} tone="warn" testid="reference-banner">{b}</Banner>)}
      {c && (
        <>
          <div className="card-grid">
            <Card title="Fit" level={3}><CompareTable rows={c.fit} /></Card>
            <Card title="Contribution split" level={3}><CompareTable rows={c.contributions} /></Card>
          </div>
          <MediaSection c={c} />
          <div className="card-grid">
            <Card title="Non-media contributions" level={3}><NonMedia rows={c.non_media} /></Card>
            <Card title="Optimization" level={3}><OptimizationBlock pid={pid} runId={runId} o={c.optimization} /></Card>
          </div>
          <Card title="Setup" level={3}><SpecTable rows={c.spec} /></Card>
        </>
      )}
    </div>
  );
}

function Summary({ c, ref_, layout }: { c: Compare; ref_?: S["ReferenceModel"]; layout?: string }) {
  return (
    <div className="stack tight">
      <div className="small"><b>This run:</b> {c.run_outcome} <span className="muted">vs</span> <b>reference:</b> {c.reference_outcome}</div>
      {ref_ && (ref_.source || ref_.notes) && (
        <div className="small muted">
          {ref_.source && <>Source: {ref_.source}. </>}{ref_.notes && <>Notes: {ref_.notes}</>}
          {layout && <> <span className="mono">({layout})</span></>}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------- small tables
function showValue(unit: string, x: number | null | undefined) {
  if (unit === "fraction") return fmtFrac(x);
  if (unit === "%") return fmtPct(x);
  return fmt(x, 3);
}
function showDiff(unit: string, x: number | null | undefined) {
  if (x == null) return "—";
  const sign = x > 0 ? "+" : "";
  if (unit === "fraction") return `${sign}${(x * 100).toFixed(1)} pts`;
  if (unit === "%") return `${sign}${x.toFixed(1)} pts`;
  return `${sign}${fmt(x, 3)}`;
}

function CompareTable({ rows }: { rows: CompareRow[] }) {
  if (!rows.length) return <Empty>Nothing to compare.</Empty>;
  return (
    <table className="grid dense">
      <thead><tr><th /><th className="num">This run</th><th className="num">Reference</th><th className="num" title="this run minus reference">Difference</th></tr></thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.label}>
            <td>{r.label}</td>
            <td className="num">{showValue(r.unit, r.run)}</td>
            <td className="num">{showValue(r.unit, r.reference)}</td>
            <td className="num muted">{showDiff(r.unit, r.diff)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function MatchBadge({ match }: { match: string }) {
  if (match === "run_only") return <span className="badge warn" title="Only this run has it">run only</span>;
  if (match === "reference_only") return <span className="badge warn" title="Only the reference has it">reference only</span>;
  return null;
}

function NonMedia({ rows }: { rows: Row[] }) {
  if (!rows.length) return <Empty>None.</Empty>;
  return (
    <table className="grid dense">
      <thead><tr><th>Variable</th><th className="num">This run (% of outcome)</th><th className="num">Reference (% of outcome)</th><th /></tr></thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.key}><td>{r.name}</td><td className="num">{fmtPct(r.run_pct, 2)}</td><td className="num">{fmtPct(r.ref_pct, 2)}</td><td><MatchBadge match={r.match} /></td></tr>
        ))}
      </tbody>
    </table>
  );
}

function OptimizationBlock({ pid, runId, o }: { pid: string; runId: number; o: Compare["optimization"] }) {
  if (!o) return <Empty>The reference has no optimization.</Empty>;
  return (
    <div className="stack tight">
      <table className="grid dense">
        <tbody>
          <tr><td>Reference lift</td><td className="num">{fmtPct(o.ref_lift_pct)}</td>
            <td className="small muted">{o.ref_spend_constraint != null ? `spend within ±${fmt(o.ref_spend_constraint * 100, 0)}% per channel` : "no constraint stated"}</td></tr>
          <tr><td>This run's lift</td><td className="num">{fmtPct(o.run_lift_pct)}</td>
            <td className="small muted">
              {o.run_optimization_id != null
                ? <><a href={href({ pid, tab: "optimize", item: String(o.run_optimization_id), q: { run: String(runId) } })}>{o.run_optimization_name || `Scenario ${o.run_optimization_id}`}</a>{o.run_bounds && ` · ${o.run_bounds}`}</>
                : "no matching scenario"}
            </td></tr>
        </tbody>
      </table>
      {o.note && <div className="small muted">{o.note}</div>}
      {o.run_optimization_id == null && (
        <div><a className="button small" data-testid="reference-optimize-link"
                href={href({ pid, tab: "optimize", q: { run: String(runId), new: "1" } })}>Optimize budget for this run</a></div>
      )}
    </div>
  );
}

function SpecTable({ rows }: { rows: S["SpecRow"][] }) {
  if (!rows.length) return <Empty>No setup facts.</Empty>;
  return (
    <table className="grid dense">
      <thead><tr><th /><th>This run</th><th>Reference</th></tr></thead>
      <tbody>{rows.map((r) => <tr key={r.label}><td>{r.label}</td><td>{r.run || "—"}</td><td>{r.reference || "—"}</td></tr>)}</tbody>
    </table>
  );
}

// ---------------------------------------------------------------- ROAS by driver / channel
type SortKey = "spend" | "roas";

function MediaSection({ c }: { c: Compare }) {
  const [view, setView] = useState<"drivers" | "channels">("drivers");
  const [key, setKey] = useState<SortKey>("spend");
  const src = view === "drivers" ? c.drivers : c.channels;
  const spend = (r: Row) => r.run_spend ?? r.ref_spend ?? -Infinity;
  const roas = (r: Row) => r.run_roas ?? r.ref_roas ?? -Infinity;
  const rows = useMemo(() => [...src].sort((a, b) => (key === "spend" ? spend(b) - spend(a) : roas(b) - roas(a))), [src, key]);
  const th = (k: SortKey, label: string) => (
    <th className={`sortable ${key === k ? "sorted" : ""}`} onClick={() => setKey(k)}>{label}{key === k ? " ▾" : ""}</th>
  );
  const label = (r: Row) => rowLabel(r, view);
  return (
    <Card title="ROAS by driver" level={3} actions={
      <Toggle value={view} onChange={setView} label="Level"
              options={[{ id: "drivers", label: "By driver" }, { id: "channels", label: "By channel" }]} />
    }>
      <div className="stack">
        <div className="small muted">
          {view === "drivers" ? "Year splits are added up per driver on both sides. " : "One row per channel as each model lists it. "}
          Intervals are shown where a model gives them.
        </div>
        {rows.length === 0 ? <Empty>No media rows.</Empty> : (
          <>
            <RoasCompareChart rows={rows} view={view} />
            <div className="scroll-x">
              <table className="grid dense" data-testid="reference-media-table">
                <thead>
                  <tr>
                    <th>{view === "drivers" ? "Driver" : "Channel"}</th>
                    <th className="num sortable" onClick={() => setKey("spend")}>{`Spend (run | reference)${key === "spend" ? " ▾" : ""}`}</th>
                    {th("roas", "ROAS (run | reference)")}
                    <th className="num">mROAS (run | reference)</th>
                    <th className="num">% of outcome (run | reference)</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={`${r.key}-${r.period ?? ""}`}>
                      <td>{label(r)}</td>
                      <td className="num">{fmtBig(r.run_spend)} <span className="muted">|</span> {fmtBig(r.ref_spend)}</td>
                      <td className="num">
                        <b>{fmt(r.run_roas)}</b> <span className="muted small">{fmtCI(r.run_roas_lo, r.run_roas_hi)}</span>
                        <span className="muted"> | </span>
                        <b>{fmt(r.ref_roas)}</b> <span className="muted small">{fmtCI(r.ref_roas_lo, r.ref_roas_hi)}</span>
                      </td>
                      <td className="num">{fmt(r.run_mroas)} <span className="muted">|</span> {fmt(r.ref_mroas)}</td>
                      <td className="num">{fmtPct(r.run_pct)} <span className="muted">|</span> {fmtPct(r.ref_pct)}</td>
                      <td><MatchBadge match={r.match} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </div>
    </Card>
  );
}

const rowLabel = (r: Row, view: "drivers" | "channels") =>
  (view === "channels" && r.period && !r.name.includes(r.period) ? `${r.name} (${r.period})` : r.name);

function RoasCompareChart({ rows, view }: { rows: Row[]; view: "drivers" | "channels" }) {
  const spec = useMemo(() => {
    const t = theme();
    const pts: { name: string; series: string; roas: number; lo: number; hi: number }[] = [];
    const names: string[] = [];
    for (const r of rows) {
      const name = rowLabel(r, view);
      let any = false;
      if (r.run_roas != null) { pts.push({ name, series: "This run", roas: r.run_roas, lo: r.run_roas_lo ?? r.run_roas, hi: r.run_roas_hi ?? r.run_roas }); any = true; }
      if (r.ref_roas != null) { pts.push({ name, series: "Reference", roas: r.ref_roas, lo: r.ref_roas_lo ?? r.ref_roas, hi: r.ref_roas_hi ?? r.ref_roas }); any = true; }
      if (any && !names.includes(name)) names.push(name);
    }
    if (!pts.length) return null;
    const y = { field: "name", type: "nominal" as const, sort: names, title: null };
    const yOffset = { field: "series", type: "nominal" as const, sort: ["This run", "Reference"] };
    const color = { field: "series", type: "nominal" as const, title: null, scale: { domain: ["This run", "Reference"], range: [t.expected, t.saturation] } };
    return {
      $schema: "https://vega.github.io/schema/vega-lite/v6.json",
      width: "container", height: Math.max(140, names.length * 34), background: "transparent",
      data: { values: pts },
      layer: [
        { mark: { type: "rule", strokeWidth: 2, opacity: 0.55 }, encoding: { y, yOffset, color, x: { field: "lo", type: "quantitative" }, x2: { field: "hi" } } },
        { mark: { type: "point", filled: true, size: 60 },
          encoding: { y, yOffset, color, x: { field: "roas", type: "quantitative", title: "ROAS" },
            tooltip: [{ field: "name", title: "Driver" }, { field: "series", title: "Model" }, { field: "roas", format: ".2f" },
              { field: "lo", title: "interval low", format: ".2f" }, { field: "hi", title: "interval high", format: ".2f" }] } },
      ],
      config: vlConfig(t),
    };
  }, [rows, view]);
  if (!spec) return <Empty>No ROAS values on either side.</Empty>;
  return <VegaChart spec={spec} testid="reference-roas-chart" />;
}

// ---------------------------------------------------------------- edit name / source / notes / outcome
function ReferenceEdit({ pid, id, model, onClose }: { pid: string; id: number; model: S["ReferenceModel"]; onClose: () => void }) {
  const qc = useQueryClient();
  const [f, setF] = useState({ name: model.name, source: model.source, notes: model.notes, outcome: model.outcome });
  const set = (k: keyof typeof f) => (e: { target: { value: string } }) => setF({ ...f, [k]: e.target.value });
  const save = useMutation({
    mutationFn: () => api.saveReference(pid, { reference_id: id, reference: { ...model, ...f } }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["references", pid] }); onClose(); },
  });
  const dirty = (Object.keys(f) as (keyof typeof f)[]).some((k) => f[k] !== model[k]);
  return (
    <form className="form stack tight savebar-inline" data-testid="reference-edit-form"
          onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
      <div className="form-grid">
        <label>Name<input value={f.name} onChange={set("name")} /></label>
        <label>Source<input value={f.source} onChange={set("source")} placeholder="e.g. team report, Oct 2026" /></label>
        <label>What its numbers measure<input value={f.outcome} onChange={set("outcome")} placeholder="e.g. revenue (volume × price)" /></label>
      </div>
      <label>Notes<textarea rows={2} value={f.notes} onChange={set("notes")} placeholder="e.g. not the team's final model" /></label>
      <ErrorBox error={save.error} />
      <div className="row gap">
        <button type="submit" className="primary" disabled={!dirty || save.isPending}>{save.isPending ? "Saving…" : "Save"}</button>
        <button type="button" onClick={onClose}>Cancel</button>
        <span className="small muted">The numbers in the tables are not edited here.</span>
      </div>
    </form>
  );
}
