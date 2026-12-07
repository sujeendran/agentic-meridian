/**
 * One experiment (S5; UX slice U6): header with the actions (add scenarios, confirm selected, stop),
 * key facts, the budget, the modeler's question, the summary and shortlist, then tabs for the
 * sortable leaderboard and the modeler's log. The page follows the experiment live through entity
 * events (see events.tsx).
 */
import { Fragment, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { fmt, fmtFrac, fmtPct, fmtTime, href, useExperiment, useRuns } from "../lib";
import { Markdown } from "../markdown";
import { Badge, Collapsible, ErrorBox, Spinner } from "../ui";
import { Banner, Button, Card, Dialog, Glyph, Skeleton, SortHeader, Tabs } from "../components";
import { ModelerLog } from "./ModelerLog";
import { newDraft, ScenarioBuilder, toScenarios, type ScenarioDraft } from "./ScenarioBuilder";

type Scenario = S["ScenarioView"];
type ExperimentView = S["ExperimentView"];

export const experimentRoute = (pid: string, id: number | "new") => ({ pid, tab: "experiments", item: String(id) });

/** Experiment status -> Badge tone (Badge knows the generic ones). */
export function ExperimentStatus({ status }: { status: string }) {
  const tone: Record<string, string> = { reviewing: "running", waiting: "review", idle: "queued", done: "ok", stopped: "cancelled" };
  return <Badge status={tone[status] ?? status}>{status}</Badge>;
}

const SC_TONE: Record<string, string> = {
  queued: "queued", stage0: "running", screening: "running", screened: "info", confirming: "running", confirmed: "ok",
  discarded: "cancelled", skipped: "cancelled", failed: "failed", cancelled: "cancelled",
};
const BUSY = new Set(["queued", "stage0", "screening", "confirming"]);
const scoreOf = (s: Scenario) => s.score ?? s.screen_score;

export function ExperimentDetail({ pid, id }: { pid: string; id: number }) {
  const qc = useQueryClient();
  const q = useExperiment(pid, id);
  const runs = useRuns(pid).data ?? [];
  const [picked, setPicked] = useState<number[]>([]);
  const [adding, setAdding] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [asking, setAsking] = useState(false);
  const [tab, setTab] = useState("leaderboard");

  const refresh = () => {
    for (const k of ["experiment", "experiments", "runs", "jobs", "configs", "state"]) qc.invalidateQueries({ queryKey: [k, pid] });
  };
  const confirm = useMutation({
    mutationFn: () => api.confirmScenarios(pid, { experiment_id: id, scenario_ids: picked }),
    onSuccess: () => { setPicked([]); refresh(); },
  });
  const cancel = useMutation({
    mutationFn: (scenario_id: number) => api.cancelScenario(pid, { experiment_id: id, scenario_id }),
    onSuccess: refresh,
  });
  const promote = useMutation({
    mutationFn: (run_id: number) => api.promoteRun(pid, { experiment_id: id, run_id }),
    onSuccess: refresh,
  });

  const back = <a className="back-link" href={href({ pid, tab: "experiments" })}><Glyph name="chevron-left" /> All experiments</a>;
  if (q.error) return <div className="results-page">{back}<ErrorBox error={q.error} /></div>;
  if (!q.data) return <div className="results-page" aria-busy="true">{back}<Skeleton lines={6} label="Loading the experiment" /></div>;
  const v = q.data;
  const e = v.experiment;
  const open = e.status !== "stopped" && e.status !== "failed";
  const canStop = ["running", "reviewing", "idle", "waiting"].includes(e.status);
  const byId = new Map(v.scenarios.map((s) => [s.id, s]));
  const okRuns = new Set(runs.filter((r) => r.status === "succeeded").map((r) => r.id));
  const picks = picked.filter((sid) => byId.get(sid)?.status === "screened");
  const canAsk = e.status === "done" || e.status === "idle";

  return (
    <div className="results-page" data-testid="experiment-detail">
      {back}
      <header className="detail-head">
        <div className="detail-title-block">
          <h1 className="detail-title" id="page-title" tabIndex={-1}>{e.name} <span className="ui-muted">#{e.id}</span> <ExperimentStatus status={e.status} /></h1>
          {e.goal && <span className="ui-muted wrap-text">{e.goal}</span>}
        </div>
        <div className="detail-actions">
          {canAsk && !asking && <Button variant="ghost" onClick={() => setAsking(true)} data-testid="ask-modeler">Ask the modeler…</Button>}
          <Button onClick={() => setAdding(!adding)} disabled={!open} aria-expanded={adding} data-testid="add-scenarios">Add scenarios</Button>
          <Button variant="primary" disabled={!open || picks.length === 0 || confirm.isPending} onClick={() => confirm.mutate()} data-testid="confirm-selected"
                  title="Re-fit the selected screened scenarios with the confirmation preset (one fit each)">
            {confirm.isPending ? "Confirming…" : `Confirm selected${picks.length ? ` (${picks.length})` : ""}`}
          </Button>
          <Button variant="danger" disabled={!canStop} onClick={() => setStopping(true)} data-testid="stop-experiment">Stop</Button>
        </div>
      </header>

      <dl className="facts">
        <div><dt>Base config</dt><dd><a href={href({ pid, tab: "model", item: e.base_config_id })}>{v.base_config_name || e.base_config_id}</a></dd></div>
        <div><dt>Autopilot</dt><dd>{e.autopilot ? "on" : "off"}</dd></div>
        <div><dt>Priors</dt><dd title={e.prior_freedom === "free" ? "The modeler may set any priors in this experiment's scenarios" : "The modeler's prior changes must stay near the approved priors"}>
          {e.prior_freedom === "free" ? "free" : "near the approved ones"}</dd></div>
        {e.lock_media && <div><dt>Media</dt><dd title="Scenarios cannot drop or move a media channel, or change the package">all kept</dd></div>}
        <div><dt>Fits</dt><dd>screening {e.screen_preset} · confirmation {e.confirm_preset}</dd></div>
        {v.promoted_run_id != null && <div><dt>Promoted run</dt><dd><a href={href({ pid, tab: "runs", item: String(v.promoted_run_id) })}>Run {v.promoted_run_id}</a></dd></div>}
        <div><dt>Created</dt><dd>{fmtTime(e.created_at)} by {e.created_by}</dd></div>
      </dl>

      <BudgetMeter budget={v.budget} />
      {e.status === "running" && v.scenarios.some((s) => BUSY.has(s.status)) === false && (
        <Banner><span className="row gap"><Spinner /> Waiting for the next step…</span></Banner>
      )}
      {e.status === "reviewing" && <Banner><span className="row gap"><Spinner /> The modeler is reviewing the results…</span></Banner>}
      {e.status === "idle" && <Banner>Idle: nothing is running. Add scenarios, confirm results, or hand over to the modeler.</Banner>}
      {e.status === "failed" && <Banner tone="bad">This experiment failed. See the modeler's log.</Banner>}
      <StopDialog pid={pid} id={id} autopilot={e.autopilot} open={stopping} onClose={() => setStopping(false)} onDone={refresh} />
      <ErrorBox error={confirm.error || cancel.error || promote.error} />

      {e.status === "waiting" && <AnswerBox pid={pid} id={id} kind="question" question={e.question} onDone={refresh} />}
      {canAsk && asking && <AnswerBox pid={pid} id={id} kind="instruction" autopilot={e.autopilot} onClose={() => setAsking(false)}
                                      onDone={() => { setAsking(false); refresh(); }} />}

      {adding && <AddScenarios pid={pid} view={v} onDone={() => { setAdding(false); refresh(); }} onClose={() => setAdding(false)} />}

      {(e.summary || e.shortlist.length > 0) && (
        <Card title="Summary" testid="experiment-summary">
          {e.summary && <div className="md"><Markdown text={e.summary} /></div>}
          {e.shortlist.length > 0 && (
            <div className="row gap wrap small">
              <span className="ui-muted">Shortlist</span>
              {e.shortlist.map((sid, i) => (
                <button key={sid} type="button" className="chip" onClick={() => { setTab("leaderboard"); window.setTimeout(() => jumpTo(sid), 50); }}
                        title="Show this scenario in the leaderboard">
                  {i + 1}. {byId.get(sid)?.name ?? `scenario ${sid}`}
                </button>
              ))}
            </div>
          )}
        </Card>
      )}

      <Tabs label="Experiment results" testid="experiment-tabs" value={tab} onChange={setTab} tabs={[
        { id: "leaderboard", label: `Leaderboard (${v.scenarios.length})`, testid: "experiment-tab-leaderboard", content: (
          <Leaderboard pid={pid} view={v} okRuns={okRuns} picked={picked} setPicked={setPicked} open={open}
                       onCancel={(sid) => cancel.mutate(sid)} onPromote={(rid) => promote.mutate(rid)} busy={cancel.isPending || promote.isPending} />
        ) },
        { id: "log", label: "Modeler's log", testid: "experiment-tab-log", content: <ModelerLog pid={pid} id={id} scenarios={v.scenarios} /> },
      ]} />
    </div>
  );
}

function jumpTo(sid: number) {
  const el = document.getElementById(`scenario-${sid}`);
  if (!el) return;
  el.scrollIntoView({ behavior: "smooth", block: "center" });
  el.classList.add("flash");
  window.setTimeout(() => el.classList.remove("flash"), 1600);
}

// ------------------------------------------------------------------ budget

function BudgetMeter({ budget: b }: { budget: S["Budget"] }) {
  const pct = (n: number) => `${Math.min(100, (n / Math.max(1, b.max_fits)) * 100)}%`;
  return (
    <div className="budget budget-band" data-testid="budget-meter">
      <div className="row between small">
        <span><b>{b.fits_used}</b> / {b.max_fits} fits used <span className="muted">({b.screen_used} screening · {b.confirm_used} confirmation)</span></span>
        <span className="muted">
          {b.screens_left} screening fit{b.screens_left === 1 ? "" : "s"} left · {b.confirm_reserve} kept for confirmation
          {b.minutes_left != null && <> · <b>~{Math.round(b.minutes_left)} min</b> left</>}
        </span>
      </div>
      <div className="budget-bar" role="progressbar" aria-valuemin={0} aria-valuemax={b.max_fits} aria-valuenow={b.fits_used}
           title={b.minutes_per_fit != null ? `~${fmt(b.minutes_per_fit, 1)} min per fit (from this project's past fits)` : undefined}>
        <div className="seg screen" style={{ width: pct(b.screen_used) }} />
        <div className="seg confirm" style={{ width: pct(b.confirm_used) }} />
        <div className="reserve-mark" style={{ left: pct(b.max_fits - b.confirm_reserve) }} title="screening stops here; the rest is kept for confirmation" />
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ stop / ask / answer

function StopDialog({ pid, id, autopilot, open, onClose, onDone }: {
  pid: string; id: number; autopilot: boolean; open: boolean; onClose: () => void; onDone: () => void;
}) {
  const [summarize, setSummarize] = useState(autopilot);
  const stop = useMutation({
    mutationFn: () => api.stopExperiment(pid, { experiment_id: id, summarize: autopilot && summarize }),
    onSuccess: onDone,
  });
  return (
    <>
      <Dialog open={open} title="Stop this experiment?" width="sm" testid="stop-confirm"
              onClose={(rv) => { onClose(); if (rv === "stop") stop.mutate(); }}
              footer={<>
                <button className="ui-btn" value="keep" data-autofocus>Keep running</button>
                <button className="ui-btn" data-variant="danger" value="stop" data-testid="stop-confirm-yes">Stop experiment</button>
              </>}>
        <p>Queued and running fits are cancelled and open scenarios are marked cancelled.</p>
        <label className="ui-check">
          <input type="checkbox" checked={autopilot && summarize} disabled={!autopilot} onChange={(e) => setSummarize(e.target.checked)} />
          <span>Let the modeler write a shortlist from what was screened{!autopilot && <span className="ui-muted"> (needs autopilot)</span>}</span>
        </label>
      </Dialog>
      {stop.isPending && <Banner><span className="row gap"><Spinner /> Stopping…</span></Banner>}
      <ErrorBox error={stop.error} />
    </>
  );
}

/** continue_experiment: the modeler's question answered, or a new instruction for it. */
function AnswerBox({ pid, id, kind, question, autopilot, onDone, onClose }: {
  pid: string; id: number; kind: "question" | "instruction"; question?: string; autopilot?: boolean; onDone: () => void; onClose?: () => void;
}) {
  const [text, setText] = useState("");
  const send = useMutation({
    mutationFn: () => api.continueExperiment(pid, { experiment_id: id, answer: text.trim() }),
    onSuccess: () => { setText(""); onDone(); },
  });
  const asking = kind === "question";
  return (
    <Card title={asking ? "The modeler asks" : "Ask the modeler"} className={asking ? "question-card" : undefined} testid={asking ? "experiment-question" : undefined}
          actions={onClose && <Button variant="ghost" size="sm" onClick={onClose}>Cancel</Button>}>
      {asking && <div className="wrap-text md"><Markdown text={question ?? ""} /></div>}
      <form className="stack tight" onSubmit={(e) => { e.preventDefault(); if (text.trim()) send.mutate(); }}>
        <textarea rows={3} value={text} onChange={(e) => setText(e.target.value)} data-testid={asking ? "experiment-answer" : "experiment-instruction"}
                  placeholder={asking ? "Your answer (the modeler reviews again in the background)" : "A new instruction, e.g. “try dropping the overlapping promo variables”"} />
        <div className="row gap">
          <Button variant="primary" type="submit" disabled={!text.trim() || send.isPending}>{send.isPending ? "Sending…" : asking ? "Send answer" : "Send to the modeler"}</Button>
          {autopilot === false && <span className="muted small">This turns autopilot on for the experiment.</span>}
        </div>
        <ErrorBox error={send.error} />
      </form>
    </Card>
  );
}

// ------------------------------------------------------------------ add scenarios

function AddScenarios({ pid, view, onDone, onClose }: { pid: string; view: ExperimentView; onDone: () => void; onClose: () => void }) {
  const [drafts, setDrafts] = useState<ScenarioDraft[]>(() => [newDraft()]);
  const { scenarios, errors } = toScenarios(drafts);
  const left = view.budget.screens_left;
  const add = useMutation({
    mutationFn: () => api.addScenarios(pid, { experiment_id: view.experiment.id, scenarios }),
    onSuccess: onDone,
  });
  const problems = [...errors];
  if (drafts.length === 0) problems.push("add at least one scenario");
  return (
    <Card title="Add scenarios (a new batch)" testid="add-scenarios-card" actions={<Button variant="ghost" onClick={onClose}>Cancel</Button>}>
      <div className="stack tight">
        <div className="muted small">Each scenario changes the base config <b>{view.base_config_name}</b> and is screened with one quick fit. {left} screening fit{left === 1 ? "" : "s"} left.</div>
        <ScenarioBuilder pid={pid} baseConfigId={view.experiment.base_config_id} drafts={drafts} onChange={setDrafts} lockMedia={view.experiment.lock_media} />
        {drafts.length > left && <div className="warn-text small">{drafts.length} scenarios but {left} screening fit{left === 1 ? "" : "s"} left: the rest will be skipped.</div>}
        {problems.length > 0 && drafts.some((d) => d.name) && <ul className="small warn-text problem-list">{problems.map((p, i) => <li key={i}>{p}</li>)}</ul>}
        <div className="row gap">
          <Button variant="primary" disabled={problems.length > 0 || add.isPending} onClick={() => add.mutate()} data-testid="submit-scenarios">
            {add.isPending ? "Adding…" : `Add ${drafts.length} scenario${drafts.length === 1 ? "" : "s"}`}
          </Button>
        </div>
        <ErrorBox error={add.error} />
      </div>
    </Card>
  );
}

// ------------------------------------------------------------------ leaderboard

type SortKey = "rank" | "name" | "status" | "stage" | "gates" | "score" | "fit" | "baseline" | "rhat" | "echo" | "checks";
const COLS: { key: SortKey; label: string; num?: boolean; first: "asc" | "desc"; tip?: string }[] = [
  { key: "rank", label: "#", num: true, first: "asc" },
  { key: "name", label: "Scenario", first: "asc" },
  { key: "status", label: "Status", first: "asc" },
  { key: "stage", label: "Stage", first: "asc", tip: "Which fit the numbers come from: quick screening or full confirmation" },
  { key: "gates", label: "Gates", first: "desc", tip: "The fit succeeded and no hard expectation failed (a confirmed run must also converge)" },
  { key: "score", label: "Score", num: true, first: "desc", tip: "Share of active expectation checks passed, weighted" },
  { key: "fit", label: "Fit (R² · wMAPE)", num: true, first: "asc", tip: "On the holdout when there is one, otherwise on all weeks. Sorts by wMAPE" },
  { key: "baseline", label: "Baseline %", num: true, first: "desc" },
  { key: "rhat", label: "max R-hat", num: true, first: "asc", tip: "Short screening chains: R-hat is unreliable until confirmation" },
  { key: "echo", label: "Prior echo", num: true, first: "asc", tip: "Variables whose posterior barely moved from the prior" },
  { key: "checks", label: "Failed checks", num: true, first: "asc" },
];

function sortValue(s: Scenario, k: SortKey): number | string | null {
  const sc = scoreOf(s);
  switch (k) {
    case "rank": return s.rank ?? null;
    case "name": return s.name.toLowerCase();
    case "status": return s.status;
    case "stage": return sc?.stage ?? null;
    case "gates": return sc ? (sc.gates_passed ? 1 : 0) : null;
    case "score": return sc?.score ?? null;
    case "fit": return sc?.wmape ?? null;
    case "baseline": return sc?.baseline_pct ?? null;
    case "rhat": return sc?.max_rhat ?? null;
    case "echo": return sc?.prior_echo ?? null;
    case "checks": return sc ? sc.failed.length : null;
  }
}

function Leaderboard({ pid, view, okRuns, picked, setPicked, open, onCancel, onPromote, busy }: {
  pid: string; view: ExperimentView; okRuns: Set<number>; picked: number[]; setPicked: (p: number[]) => void; open: boolean;
  onCancel: (id: number) => void; onPromote: (runId: number) => void; busy: boolean;
}) {
  const [sort, setSort] = useState<{ key: SortKey; dir: "asc" | "desc" } | null>(null);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const promoted = view.promoted_run_id;
  const toggle = (id: number) => setExpanded((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  const rows = sort
    ? view.scenarios.map((s, i) => ({ s, i })).sort((a, b) => {
        const x = sortValue(a.s, sort.key), y = sortValue(b.s, sort.key);
        if (x == null && y == null) return a.i - b.i;
        if (x == null) return 1; // missing values always last
        if (y == null) return -1;
        const c = typeof x === "string" || typeof y === "string" ? String(x).localeCompare(String(y)) : x - y;
        return (sort.dir === "asc" ? c : -c) || a.i - b.i;
      }).map((r) => r.s)
    : view.scenarios; // server order: ranked rows first
  const click = (c: (typeof COLS)[number]) =>
    setSort(sort?.key === c.key ? { key: c.key, dir: sort.dir === "asc" ? "desc" : "asc" } : { key: c.key, dir: c.first });
  const ncols = COLS.length + 3;

  return (
    <Card title={`Leaderboard (${view.scenarios.length} scenario${view.scenarios.length === 1 ? "" : "s"})`} flush actions={
      sort && <Button variant="ghost" size="sm" onClick={() => setSort(null)}>Reset order</Button>
    }>
      {view.scenarios.length === 0 ? (
        <p className="ui-muted card-pad">No scenarios yet. {view.experiment.autopilot ? "The modeler plans the first batch." : "Add scenarios to start."}</p>
      ) : (
        <div className="scroll-x">
          <table className="grid dense leaderboard" data-testid="leaderboard">
            <thead>
              <tr>
                <th title="Select screened scenarios to confirm with a full fit" />
                {COLS.map((c) => (
                  <SortHeader key={c.key} label={c.label} numeric={c.num} title={c.tip} onSort={() => click(c)}
                              sort={sort?.key === c.key ? (sort.dir === "asc" ? "ascending" : "descending") : undefined} />
                ))}
                <th>Config · run</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {rows.map((s) => {
                const sc = scoreOf(s);
                const isOpen = expanded.has(s.id);
                const runId = [s.confirm_run_id, s.screen_run_id].find((r): r is number => r != null && okRuns.has(r)) ?? null;
                const shownRun = s.confirm_run_id ?? s.screen_run_id;
                const isPromoted = promoted != null && (s.confirm_run_id === promoted || s.screen_run_id === promoted);
                const canPick = open && s.status === "screened";
                return (
                  <Fragment key={s.id}>
                    <tr id={`scenario-${s.id}`} className={`${s.rank == null && !BUSY.has(s.status) ? "dim" : ""} ${isOpen ? "open" : ""}`} data-testid="scenario-row">
                      <td>
                        <input type="checkbox" disabled={!canPick} checked={picked.includes(s.id)} aria-label={`Select ${s.name} for confirmation`}
                               onChange={() => setPicked(picked.includes(s.id) ? picked.filter((x) => x !== s.id) : [...picked, s.id])} />
                      </td>
                      <td className="num">{s.rank ?? "—"}</td>
                      <td className="sc-name">
                        <button type="button" className="link-row" onClick={() => toggle(s.id)} aria-expanded={isOpen} title={s.hypothesis || "Show details"}>
                          <span className="chev">{isOpen ? "▾" : "▸"}</span><b>{s.name}</b>
                        </button>
                        <div className="small muted sc-summary" title={s.summary || undefined}>{s.summary || "no changes"}</div>
                        {s.reason && <div className="small sc-reason" title={s.reason}>{s.reason}</div>}
                      </td>
                      <td>
                        <span className="row gap">{BUSY.has(s.status) && <Spinner />}<Badge status={SC_TONE[s.status] ?? "info"}>{s.status}</Badge>
                          {isPromoted && <span className="badge ok" title="This experiment's promoted run">promoted</span>}</span>
                      </td>
                      <td>{sc?.stage ?? "—"}</td>
                      <td title={sc?.gate_failures.join("\n") || undefined}>
                        {sc ? (sc.gates_passed ? <span className="ok-text">✓</span> : <span className="bad-text">✗</span>) : "—"}
                      </td>
                      <td className="num">{sc?.score != null ? fmtFrac(sc.score, 0) : "—"}</td>
                      <td className="num" title={sc ? `R² ${fmt(sc.r2, 3)} · MAPE ${fmtFrac(sc.mape)} · wMAPE ${fmtFrac(sc.wmape)}` : undefined}>
                        {sc ? <>{sc.eval_set && <span className="muted small">{sc.eval_set} </span>}{fmt(sc.r2, 3)} · {fmtFrac(sc.wmape)}</> : "—"}
                      </td>
                      <td className="num">{sc ? fmtPct(sc.baseline_pct) : "—"}</td>
                      <td className={`num ${sc?.max_rhat != null && sc.max_rhat > 1.2 && sc.stage === "confirm" ? "bad-text" : ""}`}>{sc ? fmt(sc.max_rhat, 3) : "—"}</td>
                      <td className="num">{sc?.prior_echo ?? "—"}</td>
                      <td className="num">
                        {sc ? (sc.failed.length
                          ? <button type="button" className="link small" onClick={() => toggle(s.id)} title={sc.failed.join("\n")}>{sc.failed.length}</button>
                          : "0") : "—"}
                      </td>
                      <td className="small">
                        {s.config_id ? <a className="mono" href={href({ pid, tab: "model", item: s.config_id })} title="Open this scenario's config in the Model view">{s.config_id}</a> : <span className="muted">—</span>}
                        {shownRun != null && <div><a href={href({ pid, tab: "runs", item: String(shownRun) })}>run #{shownRun}</a></div>}
                      </td>
                      <td className="nowrap">
                        {BUSY.has(s.status) && <button className="small danger" disabled={busy} onClick={() => onCancel(s.id)}>Cancel</button>}
                        {runId != null && (
                          <button className="small" disabled={busy || isPromoted} onClick={() => onPromote(runId)}
                                  title={`Make run #${runId} the project's reference run (Curves and Optimize open it by default)`}>
                            {isPromoted ? "Promoted" : "Promote"}
                          </button>
                        )}
                      </td>
                    </tr>
                    {isOpen && (
                      <tr className="detail-row">
                        <td colSpan={ncols}><ScenarioDetail s={s} /></td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

function ScenarioDetail({ s }: { s: Scenario }) {
  const sc = scoreOf(s);
  return (
    <div className="stack tight small">
      {s.hypothesis && <div><span className="muted">Hypothesis</span> {s.hypothesis}</div>}
      <div><span className="muted">Changes</span> {s.summary || "none"}</div>
      {s.reason && <div><span className="muted">Status reason</span> {s.reason}</div>}
      {(s.notes ?? []).length > 0 && (
        <div>
          <span className="muted">Automatic adjustments</span>
          <ul className="plain-list">{s.notes.map((n, i) => <li key={i}>{n}</li>)}</ul>
        </div>
      )}
      {sc && (
        <div>
          <span className="muted">Checks ({sc.stage})</span> {sc.n_pass} passed · {sc.n_fail} failed · {sc.n_na} n/a
          {sc.gate_failures.length > 0 && <div className="bad-text">Gate failures: {sc.gate_failures.join("; ")}</div>}
          {sc.failed.length > 0 && <ul className="plain-list">{sc.failed.map((f, i) => <li key={i} className="bad-text">✗ {f}</li>)}</ul>}
        </div>
      )}
      {s.score && s.screen_score && s.screen_score.run_id !== s.score.run_id && (
        <div className="muted">Screening result (replaced by the confirmation): score {fmtFrac(s.screen_score.score, 0)}, R² {fmt(s.screen_score.r2, 3)}, wMAPE {fmtFrac(s.screen_score.wmape)}</div>
      )}
      {s.changes && (
        <Collapsible title={<span className="small">Changes (JSON)</span>}>
          <pre className="json">{JSON.stringify(s.changes, null, 2)}</pre>
        </Collapsible>
      )}
    </div>
  );
}
