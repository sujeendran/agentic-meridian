/** Results: the runs list, and one run per page (UX slices U4/U5). The list used to sit above the
 *  selected run, so a long list pushed the results far down; now a run has its own page with a summary,
 *  then tabs, and links to the next and previous run. */
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { ACTIVE, fmt, fmtBig, fmtCI, fmtDuration, fmtFrac, fmtPct, fmtTime, href, useConfigs, useJobs, useRun, useRuns } from "../lib";
import { Collapsible, Empty, ErrorBox, Progress } from "../ui";
import { Banner, Button, Card, DataTable, Glyph, KeyStat, MenuButton, Skeleton, SortHeader, Spinner, StatusBadge, Tabs, type Column } from "../components";
import { RunChecksPanel } from "./ExpectationChecks";
import { RunCharts } from "./RunCharts";
import { theme, vlConfig } from "../charts";
import { ReferencePanel } from "./ReferencePanel";
import { fmtRhat } from "./Overview";

type Scorecard = S["Scorecard"];
type ChannelResult = S["ChannelResult"];
type RunBrief = S["RunBrief"];

export function RunsView({ pid, item, q }: { pid: string; item?: string; q: Record<string, string | undefined> }) {
  const runId = item != null && item !== "" ? Number(item) : NaN;
  if (!Number.isFinite(runId)) return <RunListPage pid={pid} />;
  return <RunPage key={runId} pid={pid} id={runId} q={q} />;
}

/* ================================================================ the list */

function RunListPage({ pid }: { pid: string }) {
  const runs = useRuns(pid);
  const configs = useConfigs(pid).data ?? [];
  const names = Object.fromEntries(configs.map((c) => [c.id, c.name]));
  const [picked, setPicked] = useState<number[]>([]);
  const [comparing, setComparing] = useState<number[] | null>(null);
  const [config, setConfig] = useState("");
  const [status, setStatus] = useState("");
  const toggle = (id: number) => setPicked((p) => (p.includes(id) ? p.filter((x) => x !== id) : [...p, id].slice(-20)));
  const all = runs.data ?? [];
  const usedConfigs = [...new Set(all.map((r) => r.config_id))];
  const rows = all.filter((r) => (!config || r.config_id === config) && (!status || (status === "active" ? ACTIVE.has(r.status) : r.status === status)));
  const name = (r: RunBrief) => names[r.config_id] ?? r.config_id;

  const columns: Column<RunBrief>[] = [
    { key: "pick", header: "Compare", width: "5.5rem",
      cell: (r) => <input type="checkbox" aria-label={`Select run ${r.id} for comparison`} checked={picked.includes(r.id)} onChange={() => toggle(r.id)} /> },
    { key: "id", header: "Run", sortValue: (r) => r.id,
      cell: (r) => <span className="run-name"><a href={href({ pid, tab: "runs", item: String(r.id) })}>Run {r.id}</a>
        {r.promoted && <StatusBadge status="ok">reference</StatusBadge>}</span> },
    { key: "config", header: "Config", sortValue: name, truncate: name, cell: name },
    { key: "preset", header: "Preset", sortValue: (r) => r.preset, cell: (r) => r.preset },
    { key: "status", header: "Status", sortValue: (r) => r.status, cell: (r) => <StatusBadge status={r.status} /> },
    { key: "r2", header: "R²", numeric: true, sortValue: (r) => r.r2,
      cell: (r) => <>{fmt(r.r2, 3)}{r.eval_set && r.r2 != null && <span className="ui-muted"> {r.eval_set}</span>}</> },
    { key: "mape", header: "MAPE", numeric: true, sortValue: (r) => r.mape, cell: (r) => fmtFrac(r.mape) },
    { key: "rhat", header: "Max R-hat", numeric: true, sortValue: (r) => r.max_rhat,
      cell: (r) => <span className={r.max_rhat != null && r.max_rhat > 1.2 ? "ui-text-bad" : undefined}>{fmtRhat(r.max_rhat)}</span> },
    { key: "created", header: "Started", sortValue: (r) => r.created_at, cell: (r) => fmtTime(r.created_at) },
    { key: "error", header: "Error", truncate: (r) => r.error ?? "", cell: (r) => <span className="ui-text-bad">{r.error}</span> },
  ];

  return (
    <div className="results-page">
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Runs</h1>
        <p className="ui-muted">Every fit in this project. Open a run for its results, or tick two or more to compare them.</p>
      </header>
      {comparing && <RunCompare pid={pid} ids={comparing} onClose={() => setComparing(null)} />}
      <Card title={`Runs (${rows.length}${rows.length !== all.length ? ` of ${all.length}` : ""})`} flush testid="runs-card" actions={<>
        <label className="toolbar-field">Config
          <select value={config} onChange={(e) => setConfig(e.target.value)} data-testid="runs-filter-config">
            <option value="">All configs</option>
            {usedConfigs.map((id) => <option key={id} value={id}>{names[id] ?? id}</option>)}
          </select>
        </label>
        <label className="toolbar-field">Status
          <select value={status} onChange={(e) => setStatus(e.target.value)} data-testid="runs-filter-status">
            <option value="">Any</option><option value="succeeded">Succeeded</option><option value="failed">Failed</option><option value="active">Running or queued</option>
          </select>
        </label>
        {picked.length > 0 && <Button variant="ghost" onClick={() => { setPicked([]); setComparing(null); }}>Clear {picked.length}</Button>}
        <Button variant="primary" disabled={picked.length < 2} title="Tick two or more runs to compare them side by side"
                onClick={() => setComparing([...picked].sort((a, b) => a - b))} data-testid="runs-compare">Compare{picked.length >= 2 ? ` ${picked.length}` : ""}</Button>
      </>}>
        <ErrorBox error={runs.error} />
        {runs.isPending ? <div className="card-pad"><Skeleton lines={5} label="Loading runs" /></div> : (
          <DataTable caption="Runs" captionHidden columns={columns} rows={rows} rowKey={(r) => String(r.id)} testid="runs-table"
                     initialSort={{ key: "id", dir: "descending" }}
                     empty={all.length ? "No runs match these filters." : "No runs yet. Fit a config from the Configs page."} />
        )}
      </Card>
    </div>
  );
}

/** compare_runs side by side: fit per eval set, convergence, contributions, ROAS per channel. */
function RunCompare({ pid, ids, onClose }: { pid: string; ids: number[]; onClose: () => void }) {
  // Key under "runs" so run entity_changed events refresh it.
  const cmp = useQuery({ queryKey: ["runs", pid, "compare", ids], queryFn: () => api.compareRuns(pid, { run_ids: ids }) });
  const rows = cmp.data?.runs ?? [];
  const evalSets = [...new Set(rows.flatMap((r) => r.fit.map((f) => f.eval_set)))];
  const channels = [...new Set(rows.flatMap((r) => r.channels.map((c) => c.channel)))];
  const fit = (r: S["RunComparison"], set: string) => r.fit.find((f) => f.eval_set === set);
  const ch = (r: S["RunComparison"], name: string) => r.channels.find((c) => c.channel === name);
  const outcomes = new Set(rows.map((r) => r.outcome).filter(Boolean));
  const line = (label: string, cell: (r: S["RunComparison"]) => ReactNode, cls = "num") => (
    <tr><th className="row-head">{label}</th>{rows.map((r) => <td key={r.run_id} className={cls}>{cell(r)}</td>)}</tr>
  );
  return (
    <Card title={`Compare runs ${ids.join(", ")}`} actions={<Button onClick={onClose}>Close</Button>} testid="run-compare-card">
      <ErrorBox error={cmp.error} />
      {cmp.isPending && <Skeleton lines={4} label="Comparing runs" />}
      {outcomes.size > 1 && <Banner tone="warn">These runs measure different outcomes (revenue vs KPI): ROAS values are not comparable.</Banner>}
      {rows.length > 0 && (
        <div className="scroll-x">
          <table className="grid dense" data-testid="run-compare">
            <thead>
              <tr><th />{rows.map((r) => (
                <th key={r.run_id} className="num">
                  <a href={href({ pid, tab: "runs", item: String(r.run_id) })}>Run {r.run_id}</a>{" "}
                  <span className="muted small">{r.config_name} · {r.preset}</span>
                </th>
              ))}</tr>
            </thead>
            <tbody>
              {line("Status", (r) => <StatusBadge status={r.status} />)}
              {line("Config", (r) => <a className="small" href={href({ pid, tab: "model", item: r.config_id })}>{r.config_name || r.config_id}</a>)}
              {line("Outcome", (r) => r.outcome ?? "—")}
              {evalSets.map((set) => line(`R² (${set})`, (r) => fmt(fit(r, set)?.r2, 3)))}
              {evalSets.map((set) => line(`MAPE (${set})`, (r) => fmtFrac(fit(r, set)?.mape)))}
              {line("Max R-hat", (r) => <span className={r.max_rhat != null && r.max_rhat > 1.2 ? "bad-text" : ""}>{fmtRhat(r.max_rhat)}</span>)}
              {line("Baseline %", (r) => fmtPct(r.contributions?.baseline_pct))}
              {line("Media %", (r) => fmtPct(r.contributions?.media_pct))}
              {line("Non-media %", (r) => fmtPct(r.contributions?.non_media_pct))}
              {rows.some((r) => (r.contributions?.organic_pct ?? 0) > 0) && line("Organic media %", (r) => fmtPct(r.contributions?.organic_pct))}
              {line("P(negative baseline)", (r) => fmtFrac(r.negative_baseline_probability))}
              {channels.length > 0 && <tr><th className="row-head" colSpan={rows.length + 1}>ROAS by channel (mean, CI)</th></tr>}
              {channels.map((name) => line(name, (r) => {
                const c = ch(r, name);
                return c ? <><b>{fmt(c.roas)}</b> <span className="muted small">{fmtCI(c.roas_lo, c.roas_hi)}</span></> : "—";
              }))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

/* ================================================================ one run */

/** export_run: a job that usually finishes within the call; follows the job if it does not. */
function useRunExport(pid: string, runId: number) {
  const jobs = useJobs(pid, false).data ?? [];
  const [sent, setSent] = useState<{ h: S["JobHandle"]; kind: string } | null>(null);
  const start = useMutation({
    mutationFn: (kind: "workbook" | "bundle") => api.exportRun(pid, { run_id: runId, kind }),
    onSuccess: (h, kind) => setSent({ h, kind }),
  });
  const done = (s?: string) => s === "succeeded" || s === "failed" || s === "cancelled";
  const job = sent ? jobs.find((j) => j.id === sent.h.job_id) : undefined;
  // the handle's own status wins once final: the cached jobs list may still show the job as queued
  const status = !sent ? undefined : done(sent.h.status) ? sent.h.status : job?.status ?? sent.h.status;
  const result = ((done(sent?.h.status) ? sent?.h.result : job?.result ?? sent?.h.result) ?? null) as
    { filename?: string; url?: string; missing?: string[] } | null;
  const error = (sent && (done(sent.h.status) ? sent.h.error : job?.error ?? sent.h.error)) as { type?: string; message?: string } | null;
  const busy = start.isPending || (status != null && ACTIVE.has(status));
  const what = (start.variables ?? sent?.kind) === "bundle" ? "bundle" : "workbook";
  const menu = (
    <MenuButton label={busy ? "Exporting…" : "Export"} testid="run-export" items={[
      { id: "workbook", label: "Excel workbook", testid: "run-export-workbook", disabled: busy, onSelect: () => start.mutate("workbook"),
        hint: "Results, weekly decomposition, curves, optimizations, checks and config" },
      { id: "bundle", label: "Bundle (zip)", testid: "run-export-bundle", disabled: busy, onSelect: () => start.mutate("bundle"),
        hint: "The workbook, the config, the data and the Meridian model file" },
    ]} />
  );
  const dismiss = <Button variant="ghost" size="sm" onClick={() => setSent(null)}>Dismiss</Button>;
  const notice = (start.error || sent) && (
    <div data-testid="run-export-status">
      <ErrorBox error={start.error} />
      {busy && <Banner><span className="row gap"><Spinner /> Preparing the {what}… this can take a little while.</span></Banner>}
      {!busy && status === "succeeded" && result?.url && (
        <Banner tone="ok" actions={<>
          <a className="ui-btn" data-variant="primary" href={result.url} download={result.filename} data-testid="run-export-link">Download {result.filename ?? "file"}</a>
          {dismiss}
        </>}>
          The {what} is ready.
          {!!result?.missing?.length && <span className="ui-text-warn" data-testid="run-export-missing"> Not included: {result.missing.join(", ")}</span>}
        </Banner>
      )}
      {!busy && status === "succeeded" && !result?.url && <Banner tone="bad">The export finished but returned no download link.</Banner>}
      {!busy && status && status !== "succeeded" && (
        <Banner tone="bad" actions={dismiss}>Export {status}{error ? `: ${error.message ?? error.type ?? ""}` : ""}</Banner>
      )}
    </div>
  );
  return { menu, notice };
}

const RUN_TABS = ["summary", "channels", "charts", "priors"] as const;
type RunTab = (typeof RUN_TABS)[number];

function RunPage({ pid, id, q }: { pid: string; id: number; q: Record<string, string | undefined> }) {
  const run = useRun(pid, id);
  const exp = useRunExport(pid, id);
  const jobs = useJobs(pid, false).data ?? [];
  const configs = useConfigs(pid).data ?? [];
  const briefs = useRuns(pid).data ?? [];
  const [tab, setTab] = useState<RunTab>(RUN_TABS.includes(q.tab as RunTab) ? (q.tab as RunTab) : "summary");

  // neighbours by run number, for stepping through runs without going back to the list
  const ids = briefs.map((b) => b.id).sort((a, b) => a - b);
  const at = ids.indexOf(id);
  const older = at > 0 ? ids[at - 1] : undefined;
  const newer = at >= 0 && at < ids.length - 1 ? ids[at + 1] : undefined;
  const back = (
    <div className="detail-nav">
      <a className="back-link" href={href({ pid, tab: "runs" })}><Glyph name="chevron-left" /> All runs</a>
      <nav className="step-links" aria-label="Other runs">
        {older != null && <a href={href({ pid, tab: "runs", item: String(older) })} data-testid="run-older"><Glyph name="chevron-left" /> Run {older}</a>}
        {newer != null && <a href={href({ pid, tab: "runs", item: String(newer) })} data-testid="run-newer">Run {newer} <Glyph name="chevron-right" /></a>}
      </nav>
    </div>
  );

  if (run.error) return <div className="results-page">{back}<ErrorBox error={run.error} /></div>;
  if (!run.data) return <div className="results-page" aria-busy="true">{back}<Skeleton lines={6} label="Loading the run" /></div>;
  const r = run.data;
  const brief = briefs.find((b) => b.id === id);
  const sc = r.scorecard;
  const paid = (sc?.channels ?? []).filter((c) => c.kind !== "organic");
  const organic = (sc?.channels ?? []).filter((c) => c.kind === "organic");
  const job = jobs.find((j) => j.id === r.job_id);
  const pr = (job?.progress ?? {}) as { phase?: string; message?: string; fraction?: number };
  const cfg = configs.find((c) => c.id === r.config_id);
  const unit = sc?.outcome === "kpi" ? "KPI units" : "revenue";
  const succeeded = r.status === "succeeded";
  const headline = sc?.fit.find((f) => f.eval_set === brief?.eval_set) ?? sc?.fit.find((f) => f.eval_set === "test") ?? sc?.fit[0];
  const conv = sc?.convergence;

  return (
    <div className="results-page" data-testid="run-detail">
      {back}
      <header className="detail-head">
        <div className="detail-title-block">
          <h1 className="detail-title" id="page-title" tabIndex={-1}>
            Run {r.id} <StatusBadge status={r.status} />
            {brief?.promoted && <StatusBadge status="ok">reference</StatusBadge>}
          </h1>
          <span className="ui-muted">{cfg?.name ?? r.config_id} · {r.preset} fit</span>
        </div>
        {succeeded && (
          <div className="detail-actions">
            {exp.menu}
            <a className="ui-btn" href={href({ pid, tab: "runs", item: String(r.id), q: { reference: "1" } })} data-testid="run-reference-link"
               title="Put this run next to headline numbers from a model built elsewhere">Compare with reference</a>
            <a className="ui-btn" href={href({ pid, tab: "curves", item: String(r.id) })} data-testid="run-curves-link">Response curves</a>
            <a className="ui-btn" data-variant="primary" href={href({ pid, tab: "optimize", q: { run: String(r.id), new: "1" } })} data-testid="run-optimize-link">Optimize budget</a>
          </div>
        )}
      </header>

      <dl className="facts">
        <div><dt>Config</dt><dd><a href={href({ pid, tab: "model", item: r.config_id })}>{cfg?.name ?? r.config_id}</a></dd></div>
        <div><dt>Preset</dt><dd>{r.preset}</dd></div>
        {sc && <div><dt>Outcome</dt><dd>{sc.outcome} · {Math.round(sc.confidence_level * 100)}% intervals</dd></div>}
        <div><dt>Started</dt><dd>{fmtTime(r.started_at ?? r.created_at)} by {r.created_by}</dd></div>
        <div><dt>Duration</dt><dd>{fmtDuration(r.started_at, r.finished_at) || "—"}</dd></div>
        {r.job_id != null && <div><dt>Job</dt><dd>#{r.job_id}</dd></div>}
      </dl>

      {succeeded && exp.notice}
      {job && ACTIVE.has(job.status) && (
        <div className="inline-job">
          <StatusBadge status={job.status} /><span className="grow"><Progress fraction={pr.fraction} /></span>
          <span className="small muted">{pr.phase}{pr.message ? `: ${pr.message}` : ""}</span>
        </div>
      )}
      {r.error && <Banner tone="bad">{r.error}</Banner>}
      {!!sc?.warnings?.length && (
        <Banner tone="warn" testid="run-warnings">
          {sc.warnings.length === 1 ? sc.warnings[0] : <ul className="banner-list">{sc.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>}
        </Banner>
      )}
      {q.reference === "1" && <ReferencePanel key={`reference-${r.id}`} pid={pid} runId={r.id} refId={q.ref ? Number(q.ref) : undefined} />}
      {!sc && !r.error && <Empty>{ACTIVE.has(r.status) ? "Fitting… the results appear here when the run finishes." : "No scorecard."}</Empty>}

      {sc && conv && (
        <>
          <div className="run-stats" data-testid="run-stats">
            <KeyStat label={`R²${headline ? ` (${headline.eval_set})` : ""}`} value={fmt(headline?.r2, 3)} />
            <KeyStat label={`MAPE${headline ? ` (${headline.eval_set})` : ""}`} value={fmtFrac(headline?.mape)} />
            <KeyStat label="Max R-hat" value={fmtRhat(conv.max_rhat)} tone={conv.converged === false ? "bad" : undefined}
                     sub={conv.converged ? "converged" : conv.converged === false ? "not converged" : "convergence unknown"} />
            <KeyStat label="Baseline share" value={fmtPct(sc.contributions.baseline_pct)} sub={`media ${fmtPct(sc.contributions.media_pct)}`} />
            <KeyStat label="Total outcome" value={fmtBig(sc.contributions.total_outcome)} sub={sc.outcome} />
          </div>
          <Tabs label="Run results" testid="run-tabs" value={tab} onChange={(t) => setTab(t as RunTab)} tabs={[
            { id: "summary", label: "Summary", testid: "run-tab-summary", content: (
              <div className="tab-stack">
                <div className="card-grid">
                  <Card title="Fit by eval set" level={3}>
                    <table className="grid dense">
                      <thead><tr><th>Eval set</th><th className="num">R²</th><th className="num">MAPE</th><th className="num">wMAPE</th></tr></thead>
                      <tbody>{sc.fit.map((f) => <tr key={f.eval_set}><td>{f.eval_set}</td><td className="num">{fmt(f.r2, 3)}</td><td className="num">{fmtFrac(f.mape)}</td><td className="num">{fmtFrac(f.wmape)}</td></tr>)}</tbody>
                    </table>
                  </Card>
                  <Card title="Convergence" level={3}>
                    <div className="kv-row">
                      <StatusBadge status={conv.converged ? "ok" : conv.converged === false ? "failed" : "info"}>
                        {conv.converged ? "converged" : conv.converged === false ? "not converged" : "unknown"}
                      </StatusBadge>
                      <span>&gt;1.1: <b>{conv.n_over_1_1 ?? "—"}</b></span>
                      <span>&gt;1.2: <b>{conv.n_over_1_2 ?? "—"}</b></span>
                    </div>
                    <Collapsible title={<span className="small">R-hat by parameter</span>}>
                      <table className="grid dense">
                        <tbody>
                          {Object.entries(conv.by_parameter ?? {}).sort((a, b) => b[1] - a[1]).map(([k, v]) => (
                            <tr key={k}><td className="mono">{k}</td><td className={`num ${v > 1.2 ? "bad-text" : v > 1.1 ? "warn-text" : ""}`}>{fmt(v, 3)}</td></tr>
                          ))}
                        </tbody>
                      </table>
                    </Collapsible>
                  </Card>
                  <Card title="Contributions" level={3}>
                    <ContributionBar c={sc.contributions} />
                    <div className="kv-row small">
                      <span>P(negative baseline) <b>{fmtFrac(sc.negative_baseline_probability)}</b></span>
                    </div>
                  </Card>
                </div>
                {succeeded && <RunChecksPanel pid={pid} runId={r.id} />}
                <Card title={<>Model health {sc.health.status && <StatusBadge status={sc.health.status} />} {sc.health.score != null && <span className="ui-muted small">score {fmt(sc.health.score, 1)}</span>}</>} flush>
                  <div className="scroll-x">
                    <table className="grid dense">
                      <thead><tr><th>Check</th><th>Status</th><th>Message</th></tr></thead>
                      <tbody>{sc.health.checks.map((c) => <tr key={c.name}><td>{c.name}</td><td><StatusBadge status={c.status} /></td><td className="small">{c.message}</td></tr>)}</tbody>
                    </table>
                  </div>
                </Card>
              </div>
            ) },
            { id: "channels", label: `Channels (${paid.length + organic.length})`, testid: "run-tab-channels", lazy: true, content: (
              <div className="tab-stack">
                <Card title={`Media channels (ROAS in ${unit} per unit spend)`}>
                  <div className="stack">
                    <ChannelTable channels={paid} level={sc.confidence_level} />
                    <RoasChart channels={paid} level={sc.confidence_level} breakeven={sc.outcome === "revenue"} />
                  </div>
                </Card>
                {organic.length > 0 && (
                  <Card title="Organic media" testid="organic-channels">
                    <OrganicTable channels={organic} level={sc.confidence_level} />
                    <p className="muted small">Organic media have no spend, so there is no ROAS, mROAS or CPIK; they are not in the response curves or the optimizer.</p>
                  </Card>
                )}
              </div>
            ) },
            { id: "charts", label: "Fit and decomposition", testid: "run-tab-charts", lazy: true, content: (
              <div className="tab-stack"><RunCharts pid={pid} runId={r.id} succeeded={succeeded} /></div>
            ) },
            { id: "priors", label: "Priors and treatments", testid: "run-tab-priors", content: (
              <div className="tab-stack">
                <Card title="Prior → posterior shift" flush>
                  {sc.prior_shift.length === 0 ? <div className="card-pad"><Empty>Not available.</Empty></div> : (
                    <div className="scroll-x">
                      <table className="grid dense">
                        <thead><tr><th>Param</th><th>Variable</th><th className="num">Prior mean ± sd</th><th className="num">Posterior mean ± sd</th><th className="num">sd ratio</th><th className="num" title="Share of the posterior outside the prior's 90% range, on the side with more: from 15% the prior is holding the estimate">Outside prior</th></tr></thead>
                        <tbody>{sc.prior_shift.map((p) => (
                          <tr key={`${p.parameter}-${p.variable}`}>
                            <td className="mono">{p.parameter}</td><td>{p.variable}</td>
                            <td className="num">{fmt(p.prior_mean)} ± {fmt(p.prior_sd)}</td>
                            <td className="num">{fmt(p.posterior_mean)} ± {fmt(p.posterior_sd)}</td>
                            <td className={`num ${p.sd_ratio != null && p.sd_ratio > 0.9 ? "warn-text" : ""}`} title="≈1 means the data added little">{fmt(p.sd_ratio)}</td>
                            <td className={`num ${p.beyond != null && p.beyond >= 0.15 ? "warn-text" : "muted"}`} data-testid="prior-beyond"
                                title={p.prior_lo != null ? `prior 90% range ${fmt(p.prior_lo)}–${fmt(p.prior_hi)}` : undefined}>
                              {p.beyond != null ? `${fmtPct(p.beyond * 100, 0)} ${p.beyond_side === "below" ? "↓" : "↑"}` : ""}
                            </td>
                          </tr>
                        ))}</tbody>
                      </table>
                    </div>
                  )}
                </Card>
                <Card title="Non-media treatments" flush>
                  {sc.non_media.length === 0 ? <div className="card-pad"><Empty>None.</Empty></div> : (
                    <div className="scroll-x">
                      <table className="grid dense">
                        <thead><tr><th>Treatment</th><th className="num">Incremental</th><th className="num">% outcome</th><th className="num">CI</th><th className="num">γ (posterior mean)</th></tr></thead>
                        <tbody>{sc.non_media.map((n) => (
                          <tr key={n.name}><td>{n.name}</td><td className="num">{fmtBig(n.incremental_outcome)}</td><td className="num">{fmtPct(n.pct_of_outcome, 2)}</td>
                            <td className="num muted">{n.pct_lo != null ? `[${fmt(n.pct_lo)}, ${fmt(n.pct_hi)}]` : ""}</td><td className="num">{fmt(n.coefficient, 3)}</td></tr>
                        ))}</tbody>
                      </table>
                    </div>
                  )}
                </Card>
              </div>
            ) },
          ]} />
        </>
      )}
    </div>
  );
}

/** Organic media rows (scorecard kind "organic"): no spend, ROAS, mROAS or CPIK. */
function OrganicTable({ channels, level }: { channels: ChannelResult[]; level: number }) {
  const rows = [...channels].sort((a, b) => (b.incremental_outcome ?? -Infinity) - (a.incremental_outcome ?? -Infinity));
  return (
    <div className="scroll-x">
      <table className="grid dense">
        <thead>
          <tr><th>Variable</th><th /><th className="num">Spend</th><th className="num">Incremental</th><th className="num">{Math.round(level * 100)}% CI</th>
            <th className="num">% outcome</th><th className="num">ROAS</th><th className="num">mROAS</th><th className="num">CPIK</th></tr>
        </thead>
        <tbody>
          {rows.map((c) => (
            <tr key={c.channel} data-testid="organic-row">
              <td title={c.variable ?? ""}>{c.channel}</td>
              <td><span className="badge muted" title="Organic media: no spend, so no ROAS">organic</span></td>
              <td className="num muted">—</td>
              <td className="num">{fmtBig(c.incremental_outcome)}</td>
              <td className="num muted">{c.incremental_outcome_lo != null ? `[${fmtBig(c.incremental_outcome_lo)}, ${fmtBig(c.incremental_outcome_hi)}]` : ""}</td>
              <td className="num">{fmtPct(c.pct_of_outcome, 2)}</td>
              <td className="num muted">—</td><td className="num muted">—</td><td className="num muted">—</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

type SortKey = "spend" | "roas" | "mroas" | "cpik" | "pct_of_outcome" | "incremental_outcome";

function ChannelTable({ channels, level }: { channels: ChannelResult[]; level: number }) {
  const [key, setKey] = useState<SortKey>("spend");
  const rows = [...channels].sort((a, b) => (b[key] ?? -Infinity) - (a[key] ?? -Infinity));
  const total = channels.reduce((a, c) => a + (c.spend ?? 0), 0);
  const th = (k: SortKey, label: string) => (
    <SortHeader label={label} numeric sort={key === k ? "descending" : undefined} onSort={() => setKey(k)} />
  );
  return (
    <div className="scroll-x">
      <table className="grid dense">
        <thead>
          <tr><th>Channel</th>{th("spend", "Spend")}<th className="num">Share</th>{th("incremental_outcome", "Incremental")}{th("pct_of_outcome", "% outcome")}{th("roas", "ROAS")}<th className="num">{Math.round(level * 100)}% CI</th>{th("mroas", "mROAS")}{th("cpik", "CPIK")}</tr>
        </thead>
        <tbody>
          {rows.map((c) => (
            <tr key={c.channel}>
              <td title={c.variable ?? ""}>{c.channel}</td>
              <td className="num">{fmtBig(c.spend)}</td>
              <td className="num muted">{total ? fmtPct(((c.spend ?? 0) / total) * 100) : "—"}</td>
              <td className="num">{fmtBig(c.incremental_outcome)}</td>
              <td className="num">{fmtPct(c.pct_of_outcome, 2)}</td>
              <td className="num"><b>{fmt(c.roas)}</b></td>
              <td className="num muted">{fmtCI(c.roas_lo, c.roas_hi)}</td>
              <td className="num">{fmt(c.mroas)}</td>
              <td className="num">{fmt(c.cpik, 4)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function RoasChart({ channels, level, breakeven }: { channels: ChannelResult[]; level: number; breakeven: boolean }) {
  const el = useRef<HTMLDivElement>(null);
  const data = useMemo(() => channels.filter((c) => c.roas != null).map((c) => ({
    channel: c.channel, roas: c.roas, lo: c.roas_lo ?? c.roas, hi: c.roas_hi ?? c.roas, spend: c.spend,
  })), [channels]);
  useEffect(() => {
    if (!el.current || !data.length) return;
    const t = theme();
    const accent = t.curve;
    // explicit order: a field sort conflicts across layers and Vega falls back to alphabetical
    const order = [...data].sort((a, b) => (b.roas ?? 0) - (a.roas ?? 0)).map((c) => c.channel);
    const y = { field: "channel", type: "nominal" as const, sort: order, title: null };
    const layers: object[] = [
      { mark: { type: "rule", strokeWidth: 2, color: accent, opacity: 0.55 }, encoding: { y, x: { field: "lo", type: "quantitative" }, x2: { field: "hi" } } },
      { mark: { type: "point", filled: true, size: 60, color: accent },
        encoding: { y, x: { field: "roas", type: "quantitative", title: `ROAS (mean, ${Math.round(level * 100)}% CI)` },
          tooltip: [{ field: "channel" }, { field: "roas", format: ".2f" }, { field: "lo", title: "CI low", format: ".2f" }, { field: "hi", title: "CI high", format: ".2f" }, { field: "spend", format: ",.0f" }] } },
    ];
    if (breakeven) layers.push({ data: { values: [{ x: 1 }] }, mark: { type: "rule", strokeDash: [4, 4], color: t.breakeven }, encoding: { x: { field: "x", type: "quantitative" } } });
    const spec = {
      $schema: "https://vega.github.io/schema/vega-lite/v6.json",
      width: "container" as const, height: Math.max(120, data.length * 20), background: "transparent",
      data: { values: data }, layer: layers,
      config: vlConfig(t),
    };
    const target = el.current;
    const res = import("vega-embed").then((m) => m.default(target, spec as never, { actions: false, renderer: "svg" }));
    return () => { res.then((r) => r.finalize()).catch(() => {}); };
  }, [data, level, breakeven]);
  if (!data.length) return <Empty>No ROAS values.</Empty>;
  return <div ref={el} className="chart" data-testid="roas-chart" />;
}

function ContributionBar({ c }: { c: Scorecard["contributions"] }) {
  const parts = [
    { k: "baseline", v: c.baseline_pct, cls: "seg-base" },
    { k: "media", v: c.media_pct, cls: "seg-media" },
    { k: "non-media", v: c.non_media_pct, cls: "seg-nm" },
    // only when the model has organic media
    ...((c.organic_pct ?? 0) > 0 ? [{ k: "Organic media", v: c.organic_pct, cls: "seg-om" }] : []),
  ];
  const pos = parts.reduce((a, p) => a + Math.max(0, p.v ?? 0), 0) || 1;
  return (
    <div>
      <div className="stackbar">
        {parts.map((p) => (p.v ?? 0) > 0 && <div key={p.k} className={p.cls} style={{ width: `${((p.v ?? 0) / pos) * 100}%` }} title={`${p.k} ${fmtPct(p.v)}`} />)}
      </div>
      <div className="kv-row small">
        {parts.map((p) => <span key={p.k}><i className={`swatch ${p.cls}`} /> {p.k} <b>{fmtPct(p.v)}</b></span>)}
      </div>
    </div>
  );
}
