/** Response curves (S2; UX slice U5): pick a run + window; small multiples per channel; single-channel explorer.
 *  Layout: page heading, one bar of controls, the key facts, then the explorer and the channel grid. */
import { useEffect, useMemo, useState } from "react";
import { api, type S } from "../api/client";
import { theme, VegaChart, vlConfig, VL_SCHEMA, type Theme } from "../charts";
import {
  ACTIVE, defaultRunId, fmt, fmtBig, fmtCI, fmtPct, href, navigate, OBJECTIVE_LABEL, useConfigs, useCurveSummary, useJobs,
  useOptimization, useOptimizations, useRunCurves, useRuns, useRunWeeks, windowFromQ, windowToQ, WINDOW_LABEL,
  type Route,
} from "../lib";
import { Badge, Empty, ErrorBox, Progress, Spinner, Toggle } from "../ui";
import { Banner, Button, Card, IconButton } from "../components";

type Curves = S["RunCurves"];
type Curve = S["ChannelCurve"];
type Alloc = S["ChannelAllocation"];
type Resolved = S["ResolvedWindow"];
type Metric = "incremental" | "roas" | "mroas";
type SortKey = "spend" | "roas" | "mroas";
type Q = NonNullable<Route["q"]>;

const METRIC_LABEL: Record<Metric, string> = { incremental: "Incremental outcome", roas: "ROAS", mroas: "mROAS" };
const METRICS: { id: Metric; label: string }[] = [
  { id: "incremental", label: "Incremental" }, { id: "roas", label: "ROAS" }, { id: "mroas", label: "mROAS" },
];

export function CurvesView({ pid, item, q }: { pid: string; item?: string; q: Q }) {
  const runs = useRuns(pid);
  const names = Object.fromEntries((useConfigs(pid).data ?? []).map((c) => [c.id, c.name]));
  const all = runs.data ?? [];
  const succeeded = all.filter((r) => r.status === "succeeded");
  const runId = item ? Number(item) : defaultRunId(all);
  const run = all.find((r) => r.id === runId);
  const ok = run?.status === "succeeded";
  const w = windowFromQ(q);
  const [metric, setMetric] = useState<Metric>("incremental");
  const [sort, setSort] = useState<SortKey>("spend");
  const curves = useRunCurves(pid, runId, w, ok);
  const go = (patch: Q, rid = runId) =>
    navigate({ pid, tab: "curves", item: rid != null ? String(rid) : undefined, q: { ...q, ...patch } });

  // Optimized-spend overlay from a scenario of this run.
  const scenarios = useOptimizations(pid, runId).data ?? [];
  const optId = q.opt ? Number(q.opt) : undefined;
  const scen = useOptimization(pid, optId);
  const result = scen.data?.run_id === runId ? scen.data?.result ?? null : null;
  const allocs = useMemo(() => new Map((result?.channels ?? []).map((a) => [a.channel, a])), [result]);
  const runOptions = run && !ok ? [run, ...succeeded] : succeeded;

  return (
    <div className="results-page" data-testid="curves-view">
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Response curves</h1>
        <p className="ui-muted">How each channel's incremental outcome, ROAS and mROAS change with spend. Click a channel to explore it.</p>
      </header>
      <Card className="toolbar-card" testid="curves-toolbar">
        <div className="toolbar">
          <label className="toolbar-field">Run
            <select value={runId ?? ""} onChange={(e) => go({ opt: undefined, ch: undefined }, Number(e.target.value))} aria-label="Run">
              {runOptions.length === 0 && <option value="">no succeeded runs</option>}
              {runOptions.map((r) => (
                <option key={r.id} value={r.id}>Run {r.id} · {names[r.config_id] ?? r.config_id} · {r.preset}{r.status !== "succeeded" ? ` (${r.status})` : ""}</option>
              ))}
            </select>
          </label>
          <WindowPicker pid={pid} runId={runId} q={q} go={go} resolved={curves.data?.data?.window} />
          <span className="toolbar-field">Show <Toggle label="Metric" value={metric} options={METRICS} onChange={setMetric} /></span>
          <label className="toolbar-field">Sort
            <select value={sort} onChange={(e) => setSort(e.target.value as SortKey)} aria-label="Sort channels">
              <option value="spend">by spend</option><option value="roas">by ROAS</option><option value="mroas">by mROAS</option>
            </select>
          </label>
          <label className="toolbar-field">Overlay scenario
            <select value={optId ?? ""} onChange={(e) => go({ opt: e.target.value || undefined })} aria-label="Overlay scenario">
              <option value="">none</option>
              {optId != null && !scenarios.some((s) => s.id === optId) && <option value={optId}>#{optId}</option>}
              {scenarios.filter((s) => s.status === "succeeded" || s.id === optId).map((s) => (
                <option key={s.id} value={s.id}>
                  #{s.id} {s.name || OBJECTIVE_LABEL[s.objective]}{s.totals?.lift_pct != null ? ` (${s.totals.lift_pct >= 0 ? "+" : ""}${fmtPct(s.totals.lift_pct)})` : ""}
                </option>
              ))}
            </select>
          </label>
          {runId != null && <a className="toolbar-link" href={href({ pid, tab: "runs", item: String(runId) })}>Open run {runId}</a>}
        </div>
        <ErrorBox error={runs.error || scen.error} />
        {runs.isPending && <div className="muted small">Loading…</div>}
        {!runs.isPending && runId == null && <Empty>No succeeded runs yet. Fit a model first; curves are computed from the fitted posterior.</Empty>}
        {run && !ok && <Empty>Run #{run.id} is {run.status}: response curves need a succeeded fit.</Empty>}
        {ok && curves.error && <ErrorBox error={curves.error} />}
        {ok && !curves.data && !curves.error && <div className="computing"><Spinner /> Loading curves…</div>}
        {ok && curves.data?.status === "computing" && (
          <Computing pid={pid} jobId={curves.data.job_id} what={`Computing response curves (${WINDOW_LABEL[w.mode]})…`}
                     message={curves.data.message} onRetry={() => curves.refetch()} />
        )}
        {ok && curves.data?.status === "unavailable" && (
          <Empty>Curves unavailable{curves.data.message ? `: ${curves.data.message}` : "."}{" "}
            {runId != null && <button className="small" onClick={() => api.getRunCurves(pid, { run_id: runId, window: w, retry: true }).then(() => curves.refetch())}>Retry</button>}
          </Empty>
        )}
      </Card>
      {ok && curves.data?.status === "ready" && curves.data.data && (
        <CurvesBody pid={pid} data={curves.data.data} metric={metric} setMetric={setMetric} sort={sort}
                    selected={q.ch} onSelect={(ch) => go({ ch })} allocs={allocs}
                    scenario={result && scen.data ? { id: scen.data.id, name: scen.data.name, window: result.window } : null}
                    onUseWindow={(rw) => go(windowToQ(rw))} />
      )}
    </div>
  );
}

/** Spinner for a "computing" response; shows the job's progress, and its error if it failed. */
export function Computing({ pid, jobId, what, message, onRetry }: {
  pid: string; jobId?: number | null; what: string; message?: string; onRetry?: () => void;
}) {
  const job = useJobs(pid, false).data?.find((j) => j.id === jobId);
  const pr = (job?.progress ?? {}) as { phase?: string; message?: string; fraction?: number | null };
  const err = job?.error as { type?: string; message?: string } | null | undefined;
  if (job && !ACTIVE.has(job.status) && job.status !== "succeeded") {
    return (
      <div className="error-box">
        Job #{job.id} {job.kind} {job.status}{err ? `: ${err.type}: ${err.message}` : ""}
        {onRetry && <> <button className="small" onClick={onRetry}>Retry</button></>}
      </div>
    );
  }
  return (
    <div className="computing" data-testid="computing">
      <Spinner />
      <span>{what}</span>
      {jobId != null && <span className="muted small">job #{jobId}{job ? ` · ${job.status}` : ""}</span>}
      {job?.status === "running" && pr.fraction != null && <span className="grow"><Progress fraction={pr.fraction} /></span>}
      <span className="muted small">{pr.phase ? `${pr.phase}${pr.message ? `: ${pr.message}` : ""}` : message}</span>
    </div>
  );
}

function WindowPicker({ pid, runId, q, go, resolved }: {
  pid: string; runId?: number; q: Q; go: (patch: Q) => void; resolved?: Resolved | null;
}) {
  const mode = q.win === "all" || q.win === "custom" ? q.win : "latest_52";
  // The run's weeks feed the custom pickers (instant lookup; no job).
  const weeks = useRunWeeks(pid, runId, mode === "custom").data?.weeks ?? [];
  const [start, setStart] = useState(q.start ?? "");
  const [end, setEnd] = useState(q.end ?? "");
  useEffect(() => { setStart(q.start ?? ""); setEnd(q.end ?? ""); }, [q.start, q.end]);
  const pick = (m: string) => {
    if (m !== "custom") return go({ win: m, start: undefined, end: undefined });
    const s = q.start ?? resolved?.start ?? weeks[Math.max(0, weeks.length - 52)];
    const e = q.end ?? resolved?.end ?? weeks[weeks.length - 1];
    go({ win: "custom", start: s, end: e });
  };
  const bad = !!start && !!end && start > end;
  const dirty = start !== (q.start ?? "") || end !== (q.end ?? "");
  const weekSelect = (v: string, set: (x: string) => void, label: string) => weeks.length ? (
    <select value={v} onChange={(e) => set(e.target.value)} aria-label={label}>
      {!weeks.includes(v) && <option value={v}>{v || "—"}</option>}
      {weeks.map((t) => <option key={t} value={t}>{t}</option>)}
    </select>
  ) : <input type="date" value={v} onChange={(e) => set(e.target.value)} aria-label={label} />;
  return (
    <span className="toolbar-group">
      <label className="toolbar-field">Window
        <select value={mode} onChange={(e) => pick(e.target.value)} aria-label="Window">
          <option value="latest_52">Latest 52 weeks</option>
          <option value="all">All weeks</option>
          <option value="custom">Custom…</option>
        </select>
      </label>
      {mode === "custom" && (
        <>
          {weekSelect(start, setStart, "Window start")}–{weekSelect(end, setEnd, "Window end")}
          <button type="button" className={dirty ? "primary small" : "small"} onClick={() => !bad && start && end && go({ win: "custom", start, end })}>Apply</button>
          {bad && <span className="bad-text">start after end</span>}
        </>
      )}
    </span>
  );
}

// ---------------------------------------------------------------- body

interface ScenarioRef { id: number; name: string; window: Resolved }

function CurvesBody({ pid, data, metric, setMetric, sort, selected, onSelect, allocs, scenario, onUseWindow }: {
  pid: string; data: Curves; metric: Metric; setMetric: (m: Metric) => void; sort: SortKey; selected?: string;
  onSelect: (ch: string | undefined) => void; allocs: Map<string, Alloc>; scenario: ScenarioRef | null;
  onUseWindow: (w: Resolved) => void;
}) {
  const key = (c: Curve) => (sort === "spend" ? c.current_spend : sort === "roas" ? c.current_roas : c.current_mroas);
  const sorted = [...data.channels].sort((a, b) => (key(b) ?? -Infinity) - (key(a) ?? -Infinity));
  const sel = sorted.find((c) => c.channel === selected);
  const win = data.window;
  const sameWindow = !scenario || (scenario.window.start === win.start && scenario.window.end === win.end);
  const revenue = data.outcome === "revenue";
  const totalSpend = data.channels.reduce((a, c) => a + c.current_spend, 0);
  return (
    <>
      <dl className="facts" data-testid="curves-meta">
        <div><dt>Window</dt><dd>{win.start} – {win.end} <span className="ui-muted">({win.times.length} weeks, {WINDOW_LABEL[win.mode]})</span></dd></div>
        <div><dt>Outcome</dt><dd>{data.outcome} · {Math.round(data.confidence_level * 100)}% intervals</dd></div>
        <div><dt>Channels</dt><dd>{data.channels.length}</dd></div>
        <div><dt>Spend in window</dt><dd>{fmtBig(totalSpend)}</dd></div>
        {scenario && <div><dt>Overlay</dt><dd><a href={href({ pid, tab: "optimize", item: String(scenario.id) })}>{scenario.name || "scenario"} #{scenario.id}</a></dd></div>}
        {data.seconds != null && <div><dt>Computed in</dt><dd>{fmt(data.seconds, 1)} s</dd></div>}
      </dl>
      {!sameWindow && scenario && (
        <Banner tone="warn" actions={<Button size="sm" onClick={() => onUseWindow(scenario.window)}>Use the scenario's window</Button>}>
          Scenario #{scenario.id} was optimized over {scenario.window.start} – {scenario.window.end}; these curves show {win.start} – {win.end}, so its spend markers are on a different scale.
        </Banner>
      )}
      <Legend metric={metric} revenue={revenue} overlay={allocs.size > 0} />
      {sel && (
        <Explorer key={sel.channel} c={sel} data={data} metric={metric} setMetric={setMetric} alloc={allocs.get(sel.channel)}
                  onClose={() => onSelect(undefined)}
                  onStep={(d) => {
                    const i = sorted.findIndex((c) => c.channel === sel.channel);
                    onSelect(sorted[(i + d + sorted.length) % sorted.length].channel);
                  }} />
      )}
      <Card title={<>Channels <span className="ui-muted small">{METRIC_LABEL[metric]} vs spend · click a chart to explore</span></>}>
        {sorted.length === 0 ? <Empty>No channels with spend in this window.</Empty> : (
          <div className="multiples" data-testid="curve-multiples">
            {sorted.map((c) => (
              <MiniCurve key={c.channel} c={c} metric={metric} outcome={data.outcome} alloc={allocs.get(c.channel)}
                         selected={c.channel === selected} onClick={() => onSelect(c.channel === selected ? undefined : c.channel)} />
            ))}
          </div>
        )}
        {data.excluded.length > 0 && (
          <div className="stack tight" style={{ marginTop: 10 }}>
            <h4>Excluded channels ({data.excluded.length})</h4>
            <table className="grid dense" data-testid="curves-excluded">
              <tbody>{data.excluded.map((e) => <tr key={e.channel}><td>{e.channel}</td><td className="small muted">{e.reason}</td></tr>)}</tbody>
            </table>
          </div>
        )}
      </Card>
      <ReadOut pid={pid} runId={data.run_id} win={win} onSelect={onSelect} />
    </>
  );
}

function Legend({ metric, revenue, overlay }: { metric: Metric; revenue: boolean; overlay: boolean }) {
  const t = theme();
  const sw = (color: string, shape: "dot" | "diamond" | "line" | "dash" | "band") => (
    <i className={`lg lg-${shape}`} style={{ ["--c" as string]: color }} />
  );
  return (
    <div className="legend-row">
      <span>{sw(t.curve, "line")} mean curve</span>
      {metric !== "mroas" && <span>{sw(t.band, "band")} CI band</span>}
      <span>{sw(t.current, "dot")} current spend</span>
      <span>{sw(t.saturation, "diamond")} breakeven (mROAS = 1; beyond it spend returns &lt; 1)</span>
      {overlay && <span>{sw(t.optimized, "dash")} optimized spend (shaded: bounds)</span>}
      {metric !== "incremental" && revenue && <span>{sw(t.breakeven, "dash")} breakeven (1.0)</span>}
    </div>
  );
}

// ---------------------------------------------------------------- chart specs

interface Row { spend: number; mult: number; y: number; lo: number | null; hi: number | null; incremental: number; roas: number | null; mroas: number | null }
const finite = (x: number | null | undefined): x is number => typeof x === "number" && Number.isFinite(x);

function rowsOf(c: Curve, m: Metric): Row[] {
  const out: Row[] = [];
  for (const p of c.points) {
    const y = m === "incremental" ? p.incremental : m === "roas" ? p.roas : p.mroas;
    if (!finite(y)) continue;
    const lo = m === "incremental" ? p.incremental_lo : m === "roas" && p.spend > 0 ? p.incremental_lo / p.spend : null;
    const hi = m === "incremental" ? p.incremental_hi : m === "roas" && p.spend > 0 ? p.incremental_hi / p.spend : null;
    out.push({ spend: p.spend, mult: p.multiplier, y, lo, hi, incremental: p.incremental, roas: p.roas ?? null, mroas: p.mroas ?? null });
  }
  return out;
}

/** Linear interpolation of the plotted value at a spend level (null outside the curve). */
function valueAt(rows: Row[], spend: number): number | null {
  for (let i = 0; i + 1 < rows.length; i++) {
    const a = rows[i], b = rows[i + 1];
    if (spend >= a.spend && spend <= b.spend) return b.spend === a.spend ? a.y : a.y + ((b.y - a.y) * (spend - a.spend)) / (b.spend - a.spend);
  }
  return null;
}
const atMult = (rows: Row[], m: number | null | undefined) =>
  m == null ? undefined : rows.reduce<Row | undefined>((best, r) => (!best || Math.abs(r.mult - m) < Math.abs(best.mult - m) ? r : best), undefined);

const MK = { current: "Current spend", saturation: "Breakeven (mROAS = 1)", peak: "Peak ROAS", optimized: "Optimized spend" };

export function curveSpec(c: Curve, m: Metric, o: { t: Theme; outcome: string; big: boolean; alloc?: Alloc }) {
  const { t, big, alloc } = o;
  const rows = rowsOf(c, m);
  const xTitle = big ? "Spend in window" : null;
  const yTitle = big ? METRIC_LABEL[m] : null;
  const xEnc = (field: string) => ({ field, type: "quantitative", title: xTitle, axis: { format: "~s", tickCount: big ? 8 : 4 } });
  const yEnc = (field: string) => ({ field, type: "quantitative", title: yTitle, axis: { format: m === "incremental" ? "~s" : ".2~f", tickCount: big ? 8 : 4 } });
  const tooltip = [
    { field: "mult", title: "× current spend", format: ".2f" }, { field: "spend", title: "Spend", format: ",.0f" },
    { field: "incremental", title: "Incremental", format: ",.0f" }, { field: "roas", title: "ROAS", format: ".2f" },
    { field: "mroas", title: "mROAS", format: ".2f" },
  ];
  const layers: object[] = [];
  if (alloc && alloc.upper_bound > alloc.lower_bound) layers.push({
    data: { values: [{ spend: alloc.lower_bound, spend2: alloc.upper_bound }] },
    mark: { type: "rect", color: t.optimized, opacity: 0.09 },
    encoding: { x: xEnc("spend"), x2: { field: "spend2" } },
  });
  const band = rows.filter((r) => r.lo != null && r.hi != null);
  if (m !== "mroas" && band.length) layers.push({
    data: { values: band }, mark: { type: "area", color: t.band, opacity: 0.15 },
    encoding: { x: xEnc("spend"), y: yEnc("lo"), y2: { field: "hi" } },
  });
  layers.push(
    { data: { values: rows }, mark: { type: "line", color: t.curve, strokeWidth: big ? 2 : 1.6 }, encoding: { x: xEnc("spend"), y: yEnc("y") } },
    { data: { values: rows }, mark: { type: "point", filled: true, color: t.curve, size: big ? 18 : 40, opacity: big ? 0.7 : 0 },
      encoding: { x: xEnc("spend"), y: yEnc("y"), tooltip } },
  );
  if (m !== "incremental" && o.outcome === "revenue") layers.push({
    data: { values: [{ y: 1 }] }, mark: { type: "rule", strokeDash: [4, 4], color: t.breakeven, opacity: 0.8 }, encoding: { y: yEnc("y") },
  });
  // Markers: current, saturation, peak ROAS (big only), optimized (overlay).
  const curY = m === "incremental" ? c.current_incremental : m === "roas" ? c.current_roas : c.current_mroas;
  const marks: { spend: number; y: number; marker: string; mult: number | null }[] = [];
  const rules: { spend: number; marker: string }[] = [];
  if (finite(curY)) marks.push({ spend: c.current_spend, y: curY, marker: MK.current, mult: 1 });
  if (big) rules.push({ spend: c.current_spend, marker: MK.current });
  const sat = atMult(rows, c.saturation_multiplier);
  if (sat && c.saturation_multiplier != null) marks.push({ spend: sat.spend, y: sat.y, marker: MK.saturation, mult: sat.mult });
  const peak = big ? atMult(rows, c.peak_roas_multiplier) : undefined;
  if (peak && c.peak_roas_multiplier != null) marks.push({ spend: peak.spend, y: peak.y, marker: MK.peak, mult: peak.mult });
  if (alloc) {
    rules.push({ spend: alloc.optimized_spend, marker: MK.optimized });
    const oy = valueAt(rows, alloc.optimized_spend);
    if (oy != null) marks.push({ spend: alloc.optimized_spend, y: oy, marker: MK.optimized, mult: c.current_spend ? alloc.optimized_spend / c.current_spend : null });
  }
  const all: [string, string, string][] = [
    [MK.current, t.current, "circle"], [MK.saturation, t.saturation, "diamond"], [MK.peak, t.peak, "triangle-up"], [MK.optimized, t.optimized, "square"],
  ];
  const present = all.filter(([k]) => marks.some((x) => x.marker === k) || rules.some((x) => x.marker === k));
  const color = { field: "marker", type: "nominal", title: null, scale: { domain: present.map((p) => p[0]), range: present.map((p) => p[1]) }, legend: big ? {} : null };
  if (rules.length) layers.push({
    data: { values: rules }, mark: { type: "rule", strokeDash: [5, 3], strokeWidth: 1.4, opacity: 0.85 },
    encoding: { x: xEnc("spend"), color },
  });
  if (marks.length) layers.push({
    data: { values: marks }, mark: { type: "point", filled: true, size: big ? 120 : 60, opacity: 1, stroke: t.grid, strokeWidth: 0.5 },
    encoding: {
      x: xEnc("spend"), y: yEnc("y"), color,
      shape: { field: "marker", type: "nominal", scale: { domain: present.map((p) => p[0]), range: present.map((p) => p[2]) }, legend: big ? {} : null },
      tooltip: [{ field: "marker", title: "Marker" }, { field: "mult", title: "× current spend", format: ".2f" },
        { field: "spend", title: "Spend", format: ",.0f" }, { field: "y", title: METRIC_LABEL[m], format: m === "incremental" ? ",.0f" : ".2f" }],
    },
  });
  return {
    $schema: VL_SCHEMA, width: "container", height: big ? 320 : 140, background: "transparent", padding: big ? 5 : 2,
    config: { ...vlConfig(t), axis: { ...vlConfig(t).axis, labelFontSize: big ? 11 : 10 } }, layer: layers,
  };
}

function MiniCurve({ c, metric, outcome, alloc, selected, onClick }: {
  c: Curve; metric: Metric; outcome: string; alloc?: Alloc; selected: boolean; onClick: () => void;
}) {
  const spec = useMemo(() => curveSpec(c, metric, { t: theme(), outcome, big: false, alloc }), [c, metric, outcome, alloc]);
  const breakeven = outcome === "revenue";
  return (
    <div className={`mini ${selected ? "selected" : ""}`} onClick={onClick} role="button" tabIndex={0}
         onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onClick(); } }}
         data-testid={`mini-${c.channel}`} title={`Explore ${c.channel}`}>
      <div className="mini-head">
        <b className="ellipsis" title={c.variable ?? c.channel}>{c.channel}</b>
        <span className="muted nowrap">{fmtBig(c.current_spend)}</span>
      </div>
      <div className="mini-sub small">
        <span>ROAS <b className={breakeven && c.current_roas != null && c.current_roas < 1 ? "bad-text" : ""}>{fmt(c.current_roas)}</b></span>
        <span>mROAS <b className={breakeven && c.current_mroas != null && c.current_mroas < 1 ? "warn-text" : ""}>{fmt(c.current_mroas)}</b></span>
        {c.saturation_multiplier != null && <span className="warn-text" title="breakeven: highest spend level where the next dollar still returns at least 1">{c.saturation_multiplier === 0 ? "mROAS < 1 at any spend" : c.saturation_multiplier < 1 ? `past breakeven (${fmt(c.saturation_multiplier)}×)` : `breakeven ${fmt(c.saturation_multiplier)}×`}</span>}
        {c.shape !== "concave" && <span className="muted">{c.shape.replace("_", "-")}</span>}
        {alloc && <span className={alloc.delta_spend >= 0 ? "ok-text" : "bad-text"}>opt {alloc.delta_pct != null ? `${alloc.delta_pct >= 0 ? "+" : ""}${fmtPct(alloc.delta_pct, 0)}` : fmtBig(alloc.optimized_spend)}</span>}
      </div>
      <VegaChart spec={spec} testid={`curve-${c.channel}`} />
    </div>
  );
}

// ---------------------------------------------------------------- explorer

function Explorer({ c, data, metric, setMetric, alloc, onClose, onStep }: {
  c: Curve; data: Curves; metric: Metric; setMetric: (m: Metric) => void; alloc?: Alloc;
  onClose: () => void; onStep: (d: number) => void;
}) {
  const spec = useMemo(() => curveSpec(c, metric, { t: theme(), outcome: data.outcome, big: true, alloc }), [c, metric, data.outcome, alloc]);
  const adstockSpec = useMemo(() => adstockSpecOf(c, theme()), [c]);
  const at = (m: number | null | undefined) => (m == null ? undefined : c.points.find((p) => Math.abs(p.multiplier - m) < 1e-6));
  const cur = at(1);
  const p20 = at(1.2);
  const sat = at(c.saturation_multiplier);
  const level = Math.round(data.confidence_level * 100);
  return (
    <Card className="explorer" testid="curve-explorer"
          title={<>{c.channel} {c.variable && c.variable !== c.channel && <span className="mono ui-muted small">{c.variable}</span>} <Badge status="info">{c.shape.replace("_", "-")}</Badge></>}
          actions={<>
            <Toggle label="Explorer metric" value={metric} options={METRICS} onChange={setMetric} />
            <IconButton glyph="chevron-left" label="Previous channel" onClick={() => onStep(-1)} />
            <IconButton glyph="chevron-right" label="Next channel" onClick={() => onStep(1)} />
            <Button size="sm" onClick={onClose}>Close</Button>
          </>}>
      <div className="kv-row small" data-testid="explorer-stats">
        <span>current spend <b>{fmtBig(c.current_spend)}</b></span>
        <span>incremental <b>{fmtBig(c.current_incremental)}</b>{cur && <span className="muted"> [{fmtBig(cur.incremental_lo)}, {fmtBig(cur.incremental_hi)}]</span>}</span>
        <span>ROAS <b>{fmt(c.current_roas)}</b>{cur && cur.spend > 0 && <span className="muted"> {fmtCI(cur.incremental_lo / cur.spend, cur.incremental_hi / cur.spend)}</span>}</span>
        <span>mROAS <b>{fmt(c.current_mroas)}</b></span>
        {p20 && <span>at +20%: ROAS <b>{fmt(p20.roas)}</b>, mROAS <b>{fmt(p20.mroas)}</b></span>}
        <span>peak ROAS at <b>{c.peak_roas_multiplier != null ? `${fmt(c.peak_roas_multiplier)}×` : "—"}</b></span>
        <span>breakeven <b>{c.saturation_multiplier === 0 ? "mROAS < 1 at every spend level" : c.saturation_multiplier != null ? `${fmt(c.saturation_multiplier)}× (${fmtBig(sat?.spend)})` : data.outcome === "kpi" ? "n/a (KPI)" : "not reached by 2×"}</b></span>
      </div>
      {alloc && (
        <div className="kv-row small" data-testid="explorer-alloc">
          <Badge status={alloc.status} />
          <span>optimized <b>{fmtBig(alloc.optimized_spend)}</b> <span className={alloc.delta_spend >= 0 ? "ok-text" : "bad-text"}>({alloc.delta_spend >= 0 ? "+" : ""}{fmtBig(alloc.delta_spend)}{alloc.delta_pct != null ? `, ${alloc.delta_pct >= 0 ? "+" : ""}${fmtPct(alloc.delta_pct)}` : ""})</span></span>
          <span>bounds <b>[{fmtBig(alloc.lower_bound)}, {fmtBig(alloc.upper_bound)}]</b></span>
          <span>ROAS {fmt(alloc.current_roas)} → <b>{fmt(alloc.optimized_roas)}</b></span>
          <span>optimized mROAS <b>{fmt(alloc.optimized_mroas)}</b></span>
          {Math.abs(alloc.current_spend - c.current_spend) > 0.005 * Math.max(1, c.current_spend) && <span className="warn-text">scenario's current spend {fmtBig(alloc.current_spend)} differs from this window</span>}
        </div>
      )}
      <VegaChart spec={spec} testid="explorer-chart" />
      <div className="auto-cols">
        <div>
          <h4>Adstock decay</h4>
          {c.adstock.length ? <VegaChart spec={adstockSpec} testid="adstock-chart" /> : <Empty>No adstock weights.</Empty>}
        </div>
        <div>
          <h4>Curve points ({level}% CI)</h4>
          <div className="scroll-y">
            <table className="grid dense" data-testid="curve-points">
              <thead><tr><th className="num">×</th><th className="num">Spend</th><th className="num">Incremental</th><th className="num">CI</th><th className="num">ROAS</th><th className="num">mROAS</th></tr></thead>
              <tbody>
                {c.points.map((p) => {
                  const isCur = Math.abs(p.multiplier - 1) < 1e-6;
                  const isSat = c.saturation_multiplier != null && Math.abs(p.multiplier - c.saturation_multiplier) < 1e-6;
                  return (
                    <tr key={p.multiplier} className={isCur ? "selected" : ""} title={isCur ? "current spend" : isSat ? "saturation" : undefined}>
                      <td className="num">{fmt(p.multiplier)}{isCur ? " ●" : isSat ? " ◆" : ""}</td>
                      <td className="num">{fmtBig(p.spend)}</td>
                      <td className="num">{fmtBig(p.incremental)}</td>
                      <td className="num muted">[{fmtBig(p.incremental_lo)}, {fmtBig(p.incremental_hi)}]</td>
                      <td className="num">{fmt(p.roas)}</td>
                      <td className={`num ${data.outcome === "revenue" && p.mroas != null && p.mroas < 1 ? "warn-text" : ""}`}>{fmt(p.mroas)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </Card>
  );
}

export function adstockSpecOf(c: Curve, t: Theme) {
  const x = { field: "lag", type: "ordinal", title: "Lag (weeks)", axis: { labelAngle: 0 } };
  const y = (field: string) => ({ field, type: "quantitative", title: "Decay weight" });
  return {
    $schema: VL_SCHEMA, width: "container", height: 170, background: "transparent", config: vlConfig(t),
    data: { values: c.adstock },
    layer: [
      ...(c.adstock.some((a) => a.weight_lo != null && a.weight_hi != null) ? [{
        transform: [{ filter: "isValid(datum.weight_lo) && isValid(datum.weight_hi)" }],
        mark: { type: "rule", color: t.curve, strokeWidth: 2, opacity: 0.45 }, encoding: { x, y: y("weight_lo"), y2: { field: "weight_hi" } } }] : []),
      { mark: { type: "line", color: t.curve, point: { filled: true, color: t.curve } },
        encoding: { x, y: y("weight"), tooltip: [{ field: "lag" }, { field: "weight", format: ".3f" }, { field: "weight_lo", title: "CI low", format: ".3f" }, { field: "weight_hi", title: "CI high", format: ".3f" }] } },
    ],
  };
}

// ---------------------------------------------------------------- read-out (agent parity)

function ReadOut({ pid, runId, win, onSelect }: { pid: string; runId: number; win: Resolved; onSelect: (ch: string) => void }) {
  const [open, setOpen] = useState(false);
  const w = win.mode === "custom" ? { mode: win.mode, start: win.start, end: win.end } : { mode: win.mode };
  const sum = useCurveSummary(pid, runId, w, open);
  const rows = sum.data?.channels ?? [];
  return (
    <details className="ui-details" data-testid="curve-readout-section" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>Curve read-out <span className="ui-muted">the per-channel summary the copilot sees: ROAS and mROAS now and at +20% spend, peak and breakeven, shape</span></summary>
      {open && (
        <>
          <ErrorBox error={sum.error} />
          {sum.isPending && <div className="computing"><Spinner /> Loading…</div>}
          {sum.data?.status === "computing" && <Computing pid={pid} jobId={sum.data.job_id} what="Computing curves…" message={sum.data.message} />}
          {sum.data?.status === "unavailable" && <Empty>{sum.data.message || "Unavailable."}</Empty>}
          {rows.length > 0 && (
            <table className="grid dense clickable" data-testid="curve-readout">
              <thead><tr><th>Channel</th><th className="num">Spend</th><th className="num">ROAS</th><th className="num">mROAS</th><th className="num">ROAS +20%</th><th className="num">mROAS +20%</th><th className="num">Peak ROAS ×</th><th className="num">Saturation ×</th><th>Shape</th></tr></thead>
              <tbody>{rows.map((r) => (
                <tr key={r.channel} onClick={() => onSelect(r.channel)}>
                  <td><button type="button" className="link" onClick={(e) => { e.stopPropagation(); onSelect(r.channel); }}>{r.channel}</button></td><td className="num">{fmtBig(r.current_spend)}</td><td className="num">{fmt(r.current_roas)}</td>
                  <td className="num">{fmt(r.current_mroas)}</td><td className="num">{fmt(r.roas_at_plus_20pct)}</td><td className="num">{fmt(r.mroas_at_plus_20pct)}</td>
                  <td className="num">{fmt(r.peak_roas_multiplier)}</td><td className="num">{fmt(r.saturation_multiplier)}</td><td>{r.shape}</td>
                </tr>
              ))}</tbody>
            </table>
          )}
          {rows.length === 0 && sum.data?.status === "ready" && <Empty>No channels.</Empty>}
        </>
      )}
    </details>
  );
}
