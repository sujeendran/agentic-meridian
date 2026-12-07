/** Budget optimization (S2; UX slice U5): the scenarios list, one scenario per page, and the
 *  new-scenario form on its own page. The list used to sit above the form and the selected scenario,
 *  so a long list pushed both far down. */
import { useMemo, useState, type ReactNode } from "react";
import type { Raw, S } from "../api/client";
import { theme, VegaChart, vlConfig, VL_SCHEMA } from "../charts";
import {
  ACTIVE, fmt, fmtBig, fmtPct, fmtTime, href, navigate, OBJECTIVE_LABEL, useCompareOptimizations, useConfigs, useJobs,
  useOptimization, useOptimizations, useRuns, windowToQ, WINDOW_LABEL, type Route,
} from "../lib";
import { Empty, ErrorBox, Progress } from "../ui";
import { Banner, Button, Card, DataTable, Glyph, KeyStat, Skeleton, SortHeader, StatusBadge, Tabs, type Column } from "../components";
import { ScenarioForm } from "./ScenarioForm";

type Q = NonNullable<Route["q"]>;
type Result = S["OptimizationResult"];
type Alloc = S["ChannelAllocation"];
type Totals = S["OptimizationTotals"];
type Req = Raw["OptimizationRequest"];
type Brief = S["OptimizationBrief"];

const signed = (x: number | null | undefined, f: (v: number) => string) => (x == null ? "—" : `${x > 0 ? "+" : ""}${f(x)}`);
const tone = (x: number | null | undefined) => (x == null || x === 0 ? undefined : x > 0 ? "ok" : "bad") as "ok" | "bad" | undefined;
const toneCls = (x: number | null | undefined) => (x == null || x === 0 ? "" : x > 0 ? "ok-text" : "bad-text");

export function OptimizeView({ pid, item, q }: { pid: string; item?: string; q: Q }) {
  if (q.new === "1") return <NewScenarioPage pid={pid} q={q} />;
  const id = item ? Number(item) : NaN;
  if (Number.isFinite(id)) return <ScenarioPage key={id} pid={pid} id={id} />;
  return <ScenarioListPage pid={pid} q={q} />;
}

const listHref = (pid: string, run?: number) => href({ pid, tab: "optimize", q: run != null ? { run: String(run) } : undefined });
const newHref = (pid: string, q: Q) => href({ pid, tab: "optimize", q: { new: "1", ...q } });

// ---------------------------------------------------------------- list

function ScenarioListPage({ pid, q }: { pid: string; q: Q }) {
  const runFilter = q.run ? Number(q.run) : undefined;
  const list = useOptimizations(pid, runFilter);
  const runs = useRuns(pid).data ?? [];
  const names = Object.fromEntries((useConfigs(pid).data ?? []).map((c) => [c.id, c.name]));
  const [picked, setPicked] = useState<number[]>([]);
  const [comparing, setComparing] = useState<number[] | null>(null);
  const toggle = (sid: number) => setPicked((p) => (p.includes(sid) ? p.filter((x) => x !== sid) : [...p, sid].slice(-10)));
  const rows = list.data ?? [];

  const columns: Column<Brief>[] = [
    { key: "pick", header: "Compare", width: "5.5rem",
      cell: (o) => <input type="checkbox" aria-label={`Select scenario ${o.id} for comparison`} checked={picked.includes(o.id)} onChange={() => toggle(o.id)} /> },
    { key: "id", header: "Scenario", sortValue: (o) => o.id, truncate: (o) => o.name || `Scenario ${o.id}`,
      cell: (o) => <a href={href({ pid, tab: "optimize", item: String(o.id) })}>{o.name || OBJECTIVE_LABEL[o.objective] || "Scenario"} <span className="ui-muted">#{o.id}</span></a> },
    { key: "run", header: "Run", sortValue: (o) => o.run_id, cell: (o) => <a href={href({ pid, tab: "runs", item: String(o.run_id) })}>Run {o.run_id}</a> },
    { key: "objective", header: "Objective", sortValue: (o) => o.objective, cell: (o) => <>{OBJECTIVE_LABEL[o.objective] ?? o.objective} <span className="ui-muted">· {o.mode}</span></> },
    { key: "status", header: "Status", sortValue: (o) => o.status, cell: (o) => <StatusBadge status={o.status} /> },
    { key: "spend", header: "Spend", numeric: true, sortValue: (o) => o.totals?.optimized_spend,
      cell: (o) => (o.totals ? <>{fmtBig(o.totals.current_spend)} → <b>{fmtBig(o.totals.optimized_spend)}</b></> : "—") },
    { key: "lift", header: "Lift", numeric: true, sortValue: (o) => o.totals?.lift_pct,
      cell: (o) => (o.totals ? <b className={toneCls(o.totals.lift_pct)}>{signed(o.totals.lift_pct, (v) => fmtPct(v))}</b> : "—") },
    { key: "roas", header: "ROAS", numeric: true, sortValue: (o) => o.totals?.optimized_roas,
      cell: (o) => (o.totals ? <>{fmt(o.totals.current_roas)} → <b>{fmt(o.totals.optimized_roas)}</b></> : "—") },
    { key: "created", header: "Created", sortValue: (o) => o.created_at, cell: (o) => <>{fmtTime(o.created_at)} <span className="ui-muted">by {o.created_by}</span></> },
    { key: "error", header: "Error", truncate: (o) => o.error ?? "", cell: (o) => <span className="ui-text-bad">{o.error}</span> },
  ];

  return (
    <div className="results-page" data-testid="optimize-view">
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Optimize</h1>
        <p className="ui-muted">Budget scenarios: each one reallocates a run's spend for an objective. Open one for its allocation, or tick two or more to compare.</p>
      </header>
      {comparing && <ScenarioCompare pid={pid} ids={comparing} onClose={() => setComparing(null)} />}
      <Card title={`Scenarios (${rows.length})`} flush testid="scenarios-card" actions={<>
        <label className="toolbar-field">Run
          <select value={runFilter ?? ""} onChange={(e) => navigate({ pid, tab: "optimize", q: e.target.value ? { run: e.target.value } : undefined })} aria-label="Filter by run">
            <option value="">All runs</option>
            {runFilter != null && !runs.some((r) => r.id === runFilter) && <option value={runFilter}>Run {runFilter}</option>}
            {runs.filter((r) => r.status === "succeeded" || r.id === runFilter).map((r) => (
              <option key={r.id} value={r.id}>Run {r.id} · {names[r.config_id] ?? r.config_id} · {r.preset}</option>
            ))}
          </select>
        </label>
        {picked.length > 0 && <Button variant="ghost" onClick={() => { setPicked([]); setComparing(null); }}>Clear {picked.length}</Button>}
        <Button disabled={picked.length < 2} title="Tick two or more scenarios to compare them side by side"
                onClick={() => setComparing([...picked].sort((a, b) => a - b))} data-testid="scenarios-compare">Compare{picked.length >= 2 ? ` ${picked.length}` : ""}</Button>
        <a className="ui-btn" data-variant="primary" href={newHref(pid, runFilter != null ? { run: String(runFilter) } : {})} data-testid="new-scenario">New scenario</a>
      </>}>
        <ErrorBox error={list.error} />
        {list.isPending ? <div className="card-pad"><Skeleton lines={4} label="Loading scenarios" /></div> : (
          <DataTable caption="Optimization scenarios" captionHidden columns={columns} rows={rows} rowKey={(o) => String(o.id)} testid="scenario-list"
                     initialSort={{ key: "id", dir: "descending" }}
                     empty={`No scenarios${runFilter != null ? ` for run ${runFilter}` : ""} yet. Create one with “New scenario”, or ask the copilot.`} />
        )}
      </Card>
    </div>
  );
}

// ---------------------------------------------------------------- new scenario

function NewScenarioPage({ pid, q }: { pid: string; q: Q }) {
  const from = q.from ? Number(q.from) : undefined;
  const src = useOptimization(pid, from);
  const runFilter = q.run ? Number(q.run) : undefined;
  const back = listHref(pid, runFilter);
  return (
    <div className="results-page" data-testid="optimize-view">
      <a className="back-link" href={back}><Glyph name="chevron-left" /> All scenarios</a>
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>New scenario</h1>
        <p className="ui-muted">{from != null ? `Starting from scenario ${from}'s settings: change what you need, then run it.` : "Choose the run, the objective, the budget and the limits per channel, then run the optimization."}</p>
      </header>
      {from != null && src.error && <ErrorBox error={src.error} />}
      {from != null && !src.data && !src.error ? <Skeleton lines={6} label="Loading the scenario" /> : (
        <ScenarioForm key={from ?? "new"} pid={pid} seed={src.data?.request} defaultRun={src.data?.request.run_id ?? runFilter}
                      onClose={() => { window.location.hash = back; }}
                      onCreated={(sid) => navigate({ pid, tab: "optimize", item: String(sid) })} />
      )}
    </div>
  );
}

// ---------------------------------------------------------------- one scenario

function describeBudget(r: Req) {
  if (r.objective === "target_roi") return `target ROI ${fmt(r.target_value)}`;
  if (r.objective === "target_mroi") return `target mROI ${fmt(r.target_value)}`;
  if (r.budget != null) return `budget ${fmtBig(r.budget)}`;
  if (r.budget_change_pct != null) return `budget ${signed(r.budget_change_pct, (v) => fmtPct(v))} vs historical`;
  return "budget = historical spend";
}

function ScenarioPage({ pid, id }: { pid: string; id: number }) {
  const d = useOptimization(pid, id);
  const jobs = useJobs(pid, false).data ?? [];
  const back = <a className="back-link" href={listHref(pid)}><Glyph name="chevron-left" /> All scenarios</a>;
  if (d.error) return <div className="results-page">{back}<ErrorBox error={d.error} /></div>;
  if (!d.data) return <div className="results-page" aria-busy="true">{back}<Skeleton lines={6} label="Loading the scenario" /></div>;
  const o = d.data;
  const req = o.request;
  const res = o.result;
  const job = jobs.find((j) => j.id === o.job_id);
  const pr = (job?.progress ?? {}) as { phase?: string; message?: string; fraction?: number | null };
  const reqWin = req.window ?? { mode: req.mode === "forward" ? ("latest_52" as const) : ("all" as const) };
  const win = res?.window;
  const top = res ? [...res.channels].sort((a, b) => Math.abs(b.delta_spend) - Math.abs(a.delta_spend))[0]?.channel : undefined;
  const curvesHref = href({ pid, tab: "curves", item: String(o.run_id), q: { ...windowToQ(win ?? reqWin), opt: String(o.id), ch: top } });
  const nOverrides = req.channel_constraints?.length ?? 0;
  const nGroups = req.group_constraints?.length ?? 0;
  return (
    <div className="results-page" id="scenario-detail" data-testid="scenario-detail">
      {back}
      <header className="detail-head">
        <div className="detail-title-block">
          <h1 className="detail-title" id="page-title" tabIndex={-1}>{o.name || "Scenario"} <span className="ui-muted">#{o.id}</span> <StatusBadge status={o.status} /></h1>
          <span className="ui-muted">{OBJECTIVE_LABEL[req.objective]} · {describeBudget(req)}</span>
        </div>
        <div className="detail-actions">
          <a className="ui-btn" href={newHref(pid, { from: String(o.id) })} data-testid="scenario-edit"
             title="Open the form pre-filled with this scenario's settings">Edit as new scenario</a>
          <a className="ui-btn" data-variant="primary" href={curvesHref} data-testid="scenario-curves"
             title="Open the response curves with this scenario's optimized spend overlaid">Show on curves</a>
        </div>
      </header>
      <dl className="facts">
        <div><dt>Run</dt><dd><a href={href({ pid, tab: "runs", item: String(o.run_id) })}>Run {o.run_id}</a></dd></div>
        <div><dt>Mode</dt><dd>{req.mode}</dd></div>
        <div><dt>Window</dt><dd>{win ? `${win.start} – ${win.end} (${win.times.length} weeks)` : WINDOW_LABEL[reqWin.mode]}</dd></div>
        <div><dt>Limits</dt><dd>{req.default_lower_pct}% / +{req.default_upper_pct}%{nOverrides ? ` · ${nOverrides} channel override${nOverrides > 1 ? "s" : ""}` : ""}{nGroups ? ` · ${nGroups} group${nGroups > 1 ? "s" : ""}` : ""}</dd></div>
        <div><dt>Created</dt><dd>{fmtTime(o.created_at)} by {o.created_by}</dd></div>
        {res && <div><dt>Method</dt><dd>{res.method}{res.seconds != null ? ` · ${fmt(res.seconds, 1)}s` : ""} {res.fake && <StatusBadge status="warning">fake fit</StatusBadge>}</dd></div>}
      </dl>
      {ACTIVE.has(o.status) && (
        <div className="inline-job">
          <StatusBadge status={o.status} /><span className="grow"><Progress fraction={o.status === "running" ? pr.fraction : null} /></span>
          <span className="small muted">{pr.phase ? `${pr.phase}${pr.message ? `: ${pr.message}` : ""}` : "optimizing… the result appears here when the job finishes"}</span>
        </div>
      )}
      {o.error && <Banner tone="bad">{o.error}</Banner>}
      {req.mode === "forward" && <p className="ui-muted page-note">Forward plan: the latest 52 weeks' flighting stands in for next year; media in the weeks before the window is scaled with each channel's new spend, so carryover into the window moves with the plan.</p>}
      {res && <ScenarioResult res={res} />}
    </div>
  );
}

function ScenarioResult({ res }: { res: Result }) {
  const t = res.totals;
  const unit = res.outcome === "kpi" ? "KPI" : "revenue";
  const ci = t.optimized_incremental_lo != null && t.optimized_incremental_hi != null ? `CI ${fmtBig(t.optimized_incremental_lo)} – ${fmtBig(t.optimized_incremental_hi)}` : null;
  const rows = [...res.channels].sort((a, b) => b.current_spend - a.current_spend);
  const groups = res.groups ?? [];
  const spendDelta = t.optimized_spend - t.current_spend;
  const [tab, setTab] = useState("allocation");
  return (
    <>
      <div className="run-stats" data-testid="scenario-totals">
        <KeyStat label="Spend" value={<>{fmtBig(t.current_spend)} → {fmtBig(t.optimized_spend)}</>}
                 sub={<>{signed(spendDelta, fmtBig)}{t.current_spend ? ` (${signed((spendDelta / t.current_spend) * 100, (v) => fmtPct(v))})` : ""}</>} />
        <KeyStat label={`Incremental ${unit}`} value={fmtBig(t.optimized_incremental)}
                 sub={<>now {fmtBig(t.current_incremental)}{ci ? ` · ${ci}` : ""}</>} />
        <KeyStat label="Lift" value={signed(t.lift, fmtBig)} tone={tone(t.lift)}
                 sub={<>{t.lift_pct != null && `${signed(t.lift_pct, (v) => fmtPct(v))} vs actual spend`}
                   {t.lift_vs_scaled_mix_pct != null && <><br />{signed(t.lift_vs_scaled_mix_pct, (v) => fmtPct(v))} vs the old mix at the new budget</>}</>} />
        <KeyStat label="ROAS" value={<>{fmt(t.current_roas)} → {fmt(t.optimized_roas)}</>}
                 tone={tone(t.optimized_roas != null && t.current_roas != null ? t.optimized_roas - t.current_roas : null)}
                 sub={`incremental ${unit} per unit spend`} />
      </div>
      <Tabs label="Scenario results" testid="scenario-tabs" value={tab} onChange={setTab} tabs={[
        { id: "allocation", label: `Allocation (${rows.length})`, testid: "scenario-tab-allocation", content: (
          <div className="tab-stack">
            <Card title={<>Allocation <span className="ui-muted small">{res.window.start} – {res.window.end}</span></>}>
              <AllocationTable rows={rows} totals={t} outcome={res.outcome} />
            </Card>
            {groups.length > 0 && (
              <Card title="Group constraints" flush>
                <div className="scroll-x">
                  <table className="grid dense" data-testid="scenario-groups">
                    <thead><tr><th>Group</th><th>Channels</th><th className="num">Current</th><th className="num">Optimized</th><th className="num">Min</th><th className="num">Max</th><th>Binding</th></tr></thead>
                    <tbody>{groups.map((g) => (
                      <tr key={g.name}><td>{g.name}</td><td className="small">{g.channels.join(", ")}</td><td className="num">{fmtBig(g.current_spend)}</td><td className="num"><b>{fmtBig(g.optimized_spend)}</b></td>
                        <td className="num">{fmtBig(g.min_spend)}</td><td className="num">{fmtBig(g.max_spend)}</td><td>{g.binding ? <StatusBadge status="warning">at limit</StatusBadge> : ""}</td></tr>
                    ))}</tbody>
                  </table>
                </div>
              </Card>
            )}
          </div>
        ) },
        { id: "charts", label: "Charts", testid: "scenario-tab-charts", lazy: true, content: (
          <div className="card-grid wide">
            <Card title="Spend change by channel"><DeltaChart rows={res.channels} /></Card>
            <Card title="Current vs optimized allocation"><AllocChart rows={rows} /></Card>
          </div>
        ) },
        ...(res.notes.length > 0 ? [{ id: "notes", label: `Notes (${res.notes.length})`, testid: "scenario-tab-notes", content: (
          <Card title="Notes">
            <ul className="notes" data-testid="scenario-notes">{res.notes.map((n, i) => <li key={i}>{n}</li>)}</ul>
          </Card>
        ) }] : []),
      ]} />
    </>
  );
}

type AllocSort = "current_spend" | "optimized_spend" | "delta_spend" | "delta_pct" | "optimized_roas" | "optimized_mroas";

function AllocationTable({ rows, totals, outcome }: { rows: Alloc[]; totals: Totals; outcome: string }) {
  const [key, setKey] = useState<AllocSort>("current_spend");
  const sorted = [...rows].sort((a, b) => (b[key] ?? -Infinity) - (a[key] ?? -Infinity));
  const th = (k: AllocSort, label: ReactNode) => (
    <SortHeader label={label} numeric sort={key === k ? "descending" : undefined} onSort={() => setKey(k)} />
  );
  const revenue = outcome === "revenue";
  return (
    <div className="scroll-x">
      <table className="grid dense" data-testid="allocation-table">
        <thead>
          <tr><th>Channel</th>{th("current_spend", "Current")}{th("optimized_spend", "Optimized")}{th("delta_spend", "Δ")}{th("delta_pct", "Δ %")}
            <th className="num">Bounds</th><th className="num">Incremental</th><th className="num">ROAS (cur → opt)</th>{th("optimized_mroas", "mROAS")}<th className="num">CPIK</th><th>Status</th></tr>
        </thead>
        <tbody>
          {sorted.map((a) => {
            const atBound = a.status === "optimized" && (Math.abs(a.optimized_spend - a.upper_bound) < 1e-6 * Math.max(1, a.upper_bound) ? "upper"
              : Math.abs(a.optimized_spend - a.lower_bound) < 1e-6 * Math.max(1, a.lower_bound) ? "lower" : null);
            return (
              <tr key={a.channel} className={a.status === "excluded" || a.status === "no_spend" ? "dim" : ""}>
                <td title={a.variable ?? ""}>{a.channel}</td>
                <td className="num">{fmtBig(a.current_spend)}</td>
                <td className="num"><b>{fmtBig(a.optimized_spend)}</b></td>
                <td className={`num ${toneCls(a.delta_spend)}`}>{signed(a.delta_spend, fmtBig)}</td>
                <td className={`num ${toneCls(a.delta_pct)}`}>{signed(a.delta_pct, (v) => fmtPct(v))}</td>
                <td className="num muted" title={atBound ? `at its ${atBound} bound` : undefined}>
                  [{fmtBig(a.lower_bound)}, {fmtBig(a.upper_bound)}]{atBound && <span className="warn-text"> {atBound === "upper" ? "▲" : "▼"}</span>}
                </td>
                <td className="num">{fmtBig(a.current_incremental)} → {fmtBig(a.optimized_incremental)}</td>
                <td className="num">{fmt(a.current_roas)} → <b className={revenue && a.optimized_roas != null && a.optimized_roas < 1 ? "bad-text" : ""}>{fmt(a.optimized_roas)}</b></td>
                <td className={`num ${revenue && a.optimized_mroas != null && a.optimized_mroas < 1 ? "warn-text" : ""}`}>{fmt(a.optimized_mroas)}</td>
                <td className="num">{fmt(a.optimized_cpik, 4)}</td>
                <td><StatusBadge status={a.status}>{a.status.replace("_", " ")}</StatusBadge></td>
              </tr>
            );
          })}
          <tr className="total-row">
            <td><b>Total</b></td><td className="num"><b>{fmtBig(totals.current_spend)}</b></td><td className="num"><b>{fmtBig(totals.optimized_spend)}</b></td>
            <td className={`num ${toneCls(totals.optimized_spend - totals.current_spend)}`}>{signed(totals.optimized_spend - totals.current_spend, fmtBig)}</td>
            <td /><td /><td className="num"><b>{fmtBig(totals.current_incremental)} → {fmtBig(totals.optimized_incremental)}</b></td>
            <td className="num"><b>{fmt(totals.current_roas)} → {fmt(totals.optimized_roas)}</b></td><td /><td /><td />
          </tr>
        </tbody>
      </table>
      <div className="muted small">▲/▼ = optimized spend sits on its upper/lower bound (widen the bound to let it move further).</div>
    </div>
  );
}

export function deltaSpec(rows: Alloc[]) {
  const t = theme();
  const data = rows.map((a) => ({
    channel: a.channel, delta: a.delta_spend, pct: a.delta_pct, current: a.current_spend, optimized: a.optimized_spend,
    dir: a.delta_spend >= 0 ? "increase" : "decrease", status: a.status,
  }));
  const xTitle = "Δ spend (optimized − current)";
  return {
    $schema: VL_SCHEMA, width: "container", height: Math.max(120, data.length * 20), background: "transparent", config: vlConfig(t),
    layer: [
      { data: { values: data }, mark: { type: "bar", cornerRadiusEnd: 2 },
        encoding: {
          y: { field: "channel", type: "nominal", sort: { field: "delta", order: "descending" }, title: null },
          x: { field: "delta", type: "quantitative", title: xTitle, axis: { format: "~s" } },
          color: { field: "dir", type: "nominal", scale: { domain: ["increase", "decrease"], range: [t.pos, t.neg] }, legend: null },
          tooltip: [{ field: "channel" }, { field: "current", title: "Current", format: ",.0f" }, { field: "optimized", title: "Optimized", format: ",.0f" },
            { field: "delta", title: "Δ spend", format: "+,.0f" }, { field: "pct", title: "Δ %", format: "+.1f" }, { field: "status" }],
        } },
      { data: { values: [{ delta: 0 }] }, mark: { type: "rule", color: t.muted }, encoding: { x: { field: "delta", type: "quantitative", title: xTitle } } },
    ],
  };
}

function DeltaChart({ rows }: { rows: Alloc[] }) {
  const spec = useMemo(() => deltaSpec(rows), [rows]);
  return rows.length ? <VegaChart spec={spec} testid="delta-chart" /> : <Empty>No channels.</Empty>;
}

export function allocSpec(rows: Alloc[]) {
  const t = theme();
  const data = rows.flatMap((a) => [
    { channel: a.channel, series: "Current", spend: a.current_spend, roas: a.current_roas },
    { channel: a.channel, series: "Optimized", spend: a.optimized_spend, roas: a.optimized_roas },
  ]);
  return {
    $schema: VL_SCHEMA, width: "container", height: Math.max(120, rows.length * 26), background: "transparent", config: vlConfig(t),
    data: { values: data }, mark: { type: "bar", cornerRadiusEnd: 2 },
    encoding: {
      y: { field: "channel", type: "nominal", sort: rows.map((r) => r.channel), title: null },
      yOffset: { field: "series", sort: ["Current", "Optimized"] },
      x: { field: "spend", type: "quantitative", title: "Spend in window", axis: { format: "~s" } },
      color: { field: "series", type: "nominal", title: null, scale: { domain: ["Current", "Optimized"], range: [t.baseline, t.curve] } },
      tooltip: [{ field: "channel" }, { field: "series" }, { field: "spend", format: ",.0f" }, { field: "roas", title: "ROAS", format: ".2f" }],
    },
  };
}

function AllocChart({ rows }: { rows: Alloc[] }) {
  const spec = useMemo(() => allocSpec(rows), [rows]);
  return rows.length ? <VegaChart spec={spec} testid="alloc-chart" /> : <Empty>No channels.</Empty>;
}

// ---------------------------------------------------------------- compare

function ScenarioCompare({ pid, ids, onClose }: { pid: string; ids: number[]; onClose: () => void }) {
  const cmp = useCompareOptimizations(pid, ids);
  const rows = cmp.data?.scenarios ?? [];
  const channels = [...new Set(rows.flatMap((r) => r.channels.map((c) => c.channel)))];
  const spendOf = (name: string) => Math.max(...rows.map((r) => r.channels.find((c) => c.channel === name)?.current_spend ?? 0));
  channels.sort((a, b) => spendOf(b) - spendOf(a));
  const runsDiffer = new Set(rows.map((r) => r.run_id)).size > 1;
  const windowsDiffer = new Set(rows.map((r) => (r.window ? `${r.window.start}_${r.window.end}` : ""))).size > 1;
  const line = (label: string, cell: (r: S["ScenarioComparison"]) => ReactNode, cls = "num") => (
    <tr><th className="row-head">{label}</th>{rows.map((r) => <td key={r.id} className={cls}>{cell(r)}</td>)}</tr>
  );
  return (
    <Card title={`Compare scenarios ${ids.join(", ")}`} actions={<Button onClick={onClose}>Close</Button>} testid="scenario-compare-card">
      <ErrorBox error={cmp.error} />
      {cmp.isPending && <Skeleton lines={4} label="Comparing scenarios" />}
      {runsDiffer && <Banner tone="warn">These scenarios come from different runs: each lift is relative to its own run's model.</Banner>}
      {windowsDiffer && <Banner tone="warn">The scenarios cover different windows: spend totals are not directly comparable.</Banner>}
      {rows.length > 0 && (
        <div className="scroll-x">
          <table className="grid dense" data-testid="scenario-compare">
            <thead>
              <tr><th />{rows.map((r) => (
                <th key={r.id} className="num">
                  <a href={href({ pid, tab: "optimize", item: String(r.id) })}>#{r.id}</a> <span className="muted small">{r.name}</span>
                </th>
              ))}</tr>
            </thead>
            <tbody>
              {line("Run", (r) => <a href={href({ pid, tab: "runs", item: String(r.run_id) })}>Run {r.run_id}</a>)}
              {line("Objective", (r) => OBJECTIVE_LABEL[r.objective] ?? r.objective)}
              {line("Window", (r) => (r.window ? `${r.window.start} – ${r.window.end}` : "—"))}
              {line("Current spend", (r) => fmtBig(r.totals?.current_spend))}
              {line("Optimized spend", (r) => <b>{fmtBig(r.totals?.optimized_spend)}</b>)}
              {line("Current incremental", (r) => fmtBig(r.totals?.current_incremental))}
              {line("Optimized incremental", (r) => <>
                <b>{fmtBig(r.totals?.optimized_incremental)}</b>
                {r.totals?.optimized_incremental_lo != null && <span className="muted small"> [{fmtBig(r.totals.optimized_incremental_lo)}, {fmtBig(r.totals.optimized_incremental_hi)}]</span>}
              </>)}
              {line("Lift", (r) => <span className={toneCls(r.totals?.lift)}>{signed(r.totals?.lift, fmtBig)}</span>)}
              {line("Lift %", (r) => <b className={toneCls(r.totals?.lift_pct)}>{signed(r.totals?.lift_pct, (v) => fmtPct(v))}</b>)}
              {line("ROAS", (r) => <>{fmt(r.totals?.current_roas)} → <b>{fmt(r.totals?.optimized_roas)}</b></>)}
              {channels.length > 0 && <tr><th className="row-head" colSpan={rows.length + 1}>Optimized spend by channel (Δ % vs current)</th></tr>}
              {channels.map((name) => line(name, (r) => {
                const c = r.channels.find((x) => x.channel === name);
                if (!c) return "—";
                return (
                  <span title={`current ${fmtBig(c.current_spend)} · optimized ROAS ${fmt(c.optimized_roas)}`}>
                    <b>{fmtBig(c.optimized_spend)}</b> <span className={`small ${toneCls(c.delta_pct)}`}>{signed(c.delta_pct, (v) => fmtPct(v, 0))}</span>
                  </span>
                );
              }))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
