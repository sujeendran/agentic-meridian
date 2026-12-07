/** "New scenario" form for run_optimization: objective, window, default bounds, per-channel and group constraints. */
import { useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type Raw, type S } from "../api/client";
import { ACTIVE, defaultRunId, errMsg, fmtBig, href, useConfigs, useJobs, useRun, useRuns, useRunWeeks, useWindowSpend, type WindowIn } from "../lib";
import { Badge, ErrorBox, Panel, Progress, Spinner } from "../ui";

type Req = Raw["OptimizationRequest"];
type Objective = Req["objective"];
type BudgetKind = "historical" | "absolute" | "change";

interface ChRow { locked: boolean; excluded: boolean; lower: string; upper: string; min: string; max: string }
const EMPTY_ROW: ChRow = { locked: false, excluded: false, lower: "", upper: "", min: "", max: "" };
interface Group { key: number; name: string; channels: string[]; min: string; max: string }

interface FormState {
  runId?: number; name: string; mode: Req["mode"]; custom: boolean; start: string; end: string;
  objective: Objective; budgetKind: BudgetKind; budget: string; changePct: string; target: string;
  lower: string; upper: string; rows: Record<string, ChRow>; groups: Group[];
}

const str = (x: number | null | undefined) => (x == null ? "" : String(x));

/** "" -> null; "1.5M", "250k", "1,000" -> number; garbage -> NaN (flagged invalid). */
export function parseAmount(x: string): number | null {
  const t = x.trim().replace(/,/g, "");
  if (!t) return null;
  const m = /^(-?\d*\.?\d+)\s*([kmb])?$/i.exec(t);
  if (!m) return NaN;
  const mult = { k: 1e3, m: 1e6, b: 1e9 }[(m[2] ?? "").toLowerCase() as "k" | "m" | "b"] ?? 1;
  return Number(m[1]) * mult;
}

function initState(seed: Req | undefined, defaultRun: number | undefined): FormState {
  return {
    runId: seed?.run_id ?? defaultRun,
    name: seed?.name ?? "",
    mode: seed?.mode ?? "forward",
    custom: seed?.window?.mode === "custom",
    start: seed?.window?.start ?? "", end: seed?.window?.end ?? "",
    objective: seed?.objective ?? "fixed_budget",
    budgetKind: seed?.budget != null ? "absolute" : seed?.budget_change_pct != null ? "change" : "historical",
    budget: str(seed?.budget), changePct: str(seed?.budget_change_pct), target: str(seed?.target_value),
    lower: str(seed?.default_lower_pct ?? -30), upper: str(seed?.default_upper_pct ?? 30),
    rows: Object.fromEntries((seed?.channel_constraints ?? []).map((c) => [c.channel, {
      locked: !!c.locked, excluded: !!c.excluded, lower: str(c.lower_pct), upper: str(c.upper_pct), min: str(c.min_spend), max: str(c.max_spend),
    }])),
    groups: (seed?.group_constraints ?? []).map((g, i) => ({ key: i, name: g.name, channels: [...g.channels], min: str(g.min_spend), max: str(g.max_spend) })),
  };
}

const isDefaultRow = (r: ChRow) => !r.locked && !r.excluded && !r.lower.trim() && !r.upper.trim() && !r.min.trim() && !r.max.trim();

/** Build the request and collect validation problems (field ids for highlighting + messages). */
function build(s: FormState, channels: string[]): { req: Req | null; bad: Set<string>; errors: string[] } {
  const bad = new Set<string>();
  const errors: string[] = [];
  const flag = (id: string, msg: string) => { bad.add(id); errors.push(msg); };
  const pct = (x: string) => { const t = x.trim(); return t ? Number(t) : null; };
  if (s.runId == null) flag("run", "pick a run");
  if (s.custom) {
    if (!s.start || !s.end) flag("window", "custom window needs a start and an end week");
    else if (s.start > s.end) flag("window", "window start is after its end");
  }
  let budget: number | null = null, change: number | null = null, target: number | null = null;
  if (s.objective === "fixed_budget") {
    if (s.budgetKind === "absolute") {
      budget = parseAmount(s.budget);
      if (budget == null || !(budget > 0)) flag("budget", "budget must be a positive amount");
    } else if (s.budgetKind === "change") {
      change = pct(s.changePct);
      if (change == null || !Number.isFinite(change) || change <= -100) flag("changePct", "budget change % must be a number above -100");
    }
  } else {
    target = pct(s.target);
    if (target == null || !(target > 0)) flag("target", `${s.objective === "target_roi" ? "target ROI" : "target mROI"} must be a positive number`);
  }
  const lower = pct(s.lower) ?? -30, upper = pct(s.upper) ?? 30;
  if (!(lower >= -100 && lower <= 0)) flag("lower", "default lower % must be between -100 and 0 (e.g. -30)");
  if (!(upper >= 0)) flag("upper", "default upper % must be ≥ 0 (e.g. 30)");

  const cc: Raw["ChannelConstraint"][] = [];
  for (const ch of channels) {
    const r = s.rows[ch];
    if (!r || isDefaultRow(r)) continue;
    const lo = pct(r.lower), up = pct(r.upper), mn = parseAmount(r.min), mx = parseAmount(r.max);
    if (lo != null && !(lo >= -100 && lo <= 0)) flag(`${ch}:lower`, `${ch}: lower % must be between -100 and 0`);
    if (up != null && !(up >= 0)) flag(`${ch}:upper`, `${ch}: upper % must be ≥ 0`);
    if (mn != null && !(mn >= 0)) flag(`${ch}:min`, `${ch}: min spend must be ≥ 0`);
    if (mx != null && !(mx >= 0)) flag(`${ch}:max`, `${ch}: max spend must be ≥ 0`);
    if (mn != null && mx != null && mn > mx) flag(`${ch}:max`, `${ch}: min spend is above max spend`);
    cc.push({
      channel: ch, locked: r.locked, excluded: r.excluded,
      ...(r.locked || r.excluded ? {} : { lower_pct: lo, upper_pct: up, min_spend: mn, max_spend: mx }),
    });
  }
  const gc: Raw["GroupConstraint"][] = [];
  s.groups.forEach((g, i) => {
    const blank = !g.name.trim() && !g.channels.length && !g.min.trim() && !g.max.trim();
    if (blank) return;
    const label = g.name.trim() || `group ${i + 1}`;
    const chs = g.channels.filter((c) => channels.includes(c));
    const mn = parseAmount(g.min), mx = parseAmount(g.max);
    if (!g.name.trim()) flag(`g${g.key}:name`, `${label}: needs a name`);
    if (!chs.length) flag(`g${g.key}:channels`, `${label}: pick at least one channel`);
    if (mn == null && mx == null) flag(`g${g.key}:max`, `${label}: set a min and/or max spend`);
    if (mn != null && !(mn >= 0)) flag(`g${g.key}:min`, `${label}: min spend must be ≥ 0`);
    if (mx != null && !(mx >= 0)) flag(`g${g.key}:max`, `${label}: max spend must be ≥ 0`);
    if (mn != null && mx != null && mn > mx) flag(`g${g.key}:max`, `${label}: min is above max`);
    gc.push({ name: g.name.trim(), channels: chs, min_spend: mn, max_spend: mx });
  });
  if (errors.length || s.runId == null) return { req: null, bad, errors };
  return {
    bad, errors,
    req: {
      run_id: s.runId, name: s.name.trim(), mode: s.mode,
      window: s.custom ? { mode: "custom", start: s.start, end: s.end } : null,
      objective: s.objective, budget, budget_change_pct: change, target_value: target,
      default_lower_pct: lower, default_upper_pct: upper, channel_constraints: cc, group_constraints: gc,
    },
  };
}

/** The new scenario's id: from the job handle/result if the backend puts it there, else the run's newest scenario. */
async function resolveScenarioId(pid: string, h: S["JobHandle"], runId: number): Promise<number | undefined> {
  const pick = (o: unknown) => {
    const v = (o as { optimization_id?: unknown } | null | undefined)?.optimization_id;
    return typeof v === "number" ? v : undefined;
  };
  const direct = pick(h.result);
  if (direct != null) return direct;
  try {
    const job = await api.getJob(pid, { job_id: h.job_id });
    const fromJob = pick(job.payload) ?? pick(job.result);
    if (fromJob != null) return fromJob;
  } catch { /* fall through */ }
  const list = await api.listOptimizations(pid, { run_id: runId });
  return list[0]?.id; // newest first
}

export function ScenarioForm({ pid, seed, defaultRun, onClose, onCreated }: {
  pid: string; seed?: Req; defaultRun?: number; onClose: () => void; onCreated: (id: number) => void;
}) {
  const qc = useQueryClient();
  const runs = useRuns(pid).data ?? [];
  const names = Object.fromEntries((useConfigs(pid).data ?? []).map((c) => [c.id, c.name]));
  const succeeded = runs.filter((r) => r.status === "succeeded");
  const [st, setSt] = useState<FormState>(() => initState(seed, defaultRun));
  const set = (patch: Partial<FormState>) => setSt((s) => ({ ...s, ...patch }));
  const runId = st.runId ?? defaultRunId(runs);
  const s = { ...st, runId };
  const run = useRun(pid, runId);
  const sc = run.data?.scorecard;
  const channels = useMemo(() => (sc?.channels ?? []).map((c) => c.channel), [sc]);
  const totalSpend = new Map((sc?.channels ?? []).map((c) => [c.channel, c.spend]));

  // Spend per channel in the plan window (instant lookup from the package, any window).
  const win: WindowIn = s.custom ? (s.start && s.end ? { mode: "custom", start: s.start, end: s.end } : { mode: "all" })
    : s.mode === "forward" ? { mode: "latest_52" } : { mode: "all" };
  const spendQ = useWindowSpend(pid, runId, win, run.data?.status === "succeeded" && (!s.custom || (!!s.start && !!s.end && s.start <= s.end)));
  const windowSpend = spendQ.data ? new Map(spendQ.data.channels.map((c) => [c.channel, c.spend])) : null;
  const noSpend = new Map((spendQ.data?.channels ?? []).filter((c) => !(c.spend > 0)).map((c) => [c.channel, "no spend in the window"]));
  const historical = windowSpend ? [...windowSpend.values()].reduce((a, b) => a + b, 0) : null;
  const weeks = useRunWeeks(pid, runId, s.custom).data?.weeks ?? [];

  const { req, bad, errors } = build(s, channels);
  const [showErrors, setShowErrors] = useState(false);
  const [handle, setHandle] = useState<{ h: S["JobHandle"]; sid?: number } | null>(null);
  const submit = useMutation({
    mutationFn: async (r: Req) => {
      const h = await api.runOptimization(pid, r);
      const sid = await resolveScenarioId(pid, h, r.run_id).catch(() => undefined);
      return { h, sid };
    },
    onSuccess: (out) => {
      setHandle(out);
      qc.invalidateQueries({ queryKey: ["optimizations", pid] });
      if (out.sid != null) {
        onCreated(out.sid);
        setTimeout(() => document.getElementById("scenario-detail")?.scrollIntoView({ behavior: "smooth", block: "start" }), 250);
      }
    },
  });
  const onSubmit = () => {
    setShowErrors(true);
    if (req) submit.mutate(req);
  };

  // Bounds preview: center = budget x share of historical window spend (flexible objectives: historical spend).
  const budgetTotal = s.objective !== "fixed_budget" || historical == null ? historical
    : s.budgetKind === "absolute" ? parseAmount(s.budget)
    : s.budgetKind === "change" ? historical * (1 + (Number(s.changePct) || 0) / 100) : historical;
  const lowerDef = Number(s.lower.trim() || -30), upperDef = Number(s.upper.trim() || 30);
  const range = (ch: string): [number, number] | null => {
    const sp = windowSpend?.get(ch);
    if (sp == null || historical == null || budgetTotal == null || !Number.isFinite(budgetTotal)) return null;
    const r = st.rows[ch] ?? EMPTY_ROW;
    if (r.excluded || sp === 0) return [0, 0];
    if (r.locked) return [sp, sp];
    const center = historical > 0 ? (budgetTotal * sp) / historical : sp;
    const lo = parseAmount(r.min) ?? center * (1 + (r.lower.trim() ? Number(r.lower) : lowerDef) / 100);
    const hi = parseAmount(r.max) ?? center * (1 + (r.upper.trim() ? Number(r.upper) : upperDef) / 100);
    return [lo, hi];
  };

  const setRow = (ch: string, patch: Partial<ChRow>) =>
    setSt((p) => ({ ...p, rows: { ...p.rows, [ch]: { ...(p.rows[ch] ?? EMPTY_ROW), ...patch } } }));
  const setGroup = (key: number, patch: Partial<Group>) =>
    setSt((p) => ({ ...p, groups: p.groups.map((g) => (g.key === key ? { ...g, ...patch } : g)) }));
  const overrides = channels.filter((ch) => st.rows[ch] && !isDefaultRow(st.rows[ch])).length;
  const cls = (id: string) => (showErrors && bad.has(id) ? "invalid" : "");

  const jobs = useJobs(pid, false).data ?? [];
  const job = handle ? jobs.find((j) => j.id === handle.h.job_id) : undefined;
  const jstatus = job?.status ?? handle?.h.status ?? "queued";
  const pr = (job?.progress ?? {}) as { phase?: string; message?: string; fraction?: number | null };
  const jerr = (job?.error ?? handle?.h.error) as { type?: string; message?: string } | null | undefined;

  return (
    <Panel title={<span id="scenario-form">Scenario settings</span>} actions={<button onClick={onClose}>Cancel</button>}>
      <form className="stack" onSubmit={(e) => { e.preventDefault(); onSubmit(); }} data-testid="scenario-form">
        <div className="form-grid">
          <label>Run
            <select value={runId ?? ""} className={cls("run")} onChange={(e) => set({ runId: Number(e.target.value) })} aria-label="Run">
              {succeeded.length === 0 && <option value="">no succeeded runs</option>}
              {runId != null && !succeeded.some((r) => r.id === runId) && <option value={runId}>#{runId}</option>}
              {succeeded.map((r) => <option key={r.id} value={r.id}>Run {r.id} · {names[r.config_id] ?? r.config_id} · {r.preset}</option>)}
            </select>
          </label>
          <label>Name
            <input value={s.name} placeholder="e.g. flat budget, +10%" onChange={(e) => set({ name: e.target.value })} aria-label="Scenario name" />
          </label>
          <label>Mode
            <select value={s.mode} onChange={(e) => set({ mode: e.target.value as Req["mode"] })} aria-label="Mode">
              <option value="forward">forward plan (latest 52 weeks)</option>
              <option value="historical">historical reallocation (all weeks)</option>
            </select>
          </label>
          <label className="check"><input type="checkbox" checked={s.custom} onChange={(e) => set({ custom: e.target.checked })} /> custom window</label>
          {s.custom && (
            <div className="span-2 row gap">
              <WeekInput value={s.start} weeks={weeks} onChange={(v) => set({ start: v })} label="Window start" cls={cls("window")} />
              –
              <WeekInput value={s.end} weeks={weeks} onChange={(v) => set({ end: v })} label="Window end" cls={cls("window")} />
            </div>
          )}
        </div>
        <div className="form-grid">
          <label>Objective
            <select value={s.objective} onChange={(e) => set({ objective: e.target.value as Objective })} aria-label="Objective">
              <option value="fixed_budget">fixed budget (maximize outcome)</option>
              <option value="target_roi">target ROI (flexible budget)</option>
              <option value="target_mroi">target mROI (flexible budget)</option>
            </select>
          </label>
          {s.objective === "fixed_budget" ? (
            <>
              <label>Budget
                <select value={s.budgetKind} onChange={(e) => set({ budgetKind: e.target.value as BudgetKind })} aria-label="Budget kind">
                  <option value="historical">historical spend in window</option>
                  <option value="absolute">total budget</option>
                  <option value="change">change vs historical (%)</option>
                </select>
              </label>
              {s.budgetKind === "absolute" && (
                <label>Total budget
                  <input className={cls("budget")} value={s.budget} placeholder={historical != null ? fmtBig(historical) : "e.g. 12.5M"}
                         onChange={(e) => set({ budget: e.target.value })} aria-label="Total budget" />
                </label>
              )}
              {s.budgetKind === "change" && (
                <label>Budget change %
                  <input className={cls("changePct")} value={s.changePct} placeholder="e.g. 10 or -15" inputMode="decimal"
                         onChange={(e) => set({ changePct: e.target.value })} aria-label="Budget change percent" />
                </label>
              )}
            </>
          ) : (
            <label>{s.objective === "target_roi" ? "Target ROI" : "Target mROI"}
              <input className={cls("target")} value={s.target} placeholder={s.objective === "target_roi" ? "e.g. 1.5" : "e.g. 1.0"} inputMode="decimal"
                     onChange={(e) => set({ target: e.target.value })} aria-label="Target value" />
            </label>
          )}
          <label>Default lower %
            <input className={cls("lower")} value={s.lower} placeholder="-30" inputMode="decimal" onChange={(e) => set({ lower: e.target.value })} aria-label="Default lower percent" />
          </label>
          <label>Default upper %
            <input className={cls("upper")} value={s.upper} placeholder="30" inputMode="decimal" onChange={(e) => set({ upper: e.target.value })} aria-label="Default upper percent" />
          </label>
        </div>
        <div className="kv-row small muted">
          {historical != null ? <span>Historical spend in window {spendQ.data && <>({spendQ.data.window.start} – {spendQ.data.window.end}) </>}<b>{fmtBig(historical)}</b>{s.objective === "fixed_budget" && budgetTotal != null && Number.isFinite(budgetTotal) && <> · planned budget <b>{fmtBig(budgetTotal)}</b></>}</span>
            : spendQ.isFetching ? <span><Spinner /> loading window spend…</span>
            : s.custom ? <span>Pick a start and end week to see the window's spend.</span>
            : null}
          {s.objective !== "fixed_budget" && <span>Flexible budget: total spend is chosen by the optimizer; bounds are relative to historical spend.</span>}
        </div>

        <h4>Channel constraints <span className="muted small">({overrides} overridden; blank = default bounds)</span>{" "}
          {overrides > 0 && <button type="button" className="small" onClick={() => set({ rows: {} })}>Reset all</button>}</h4>
        {run.isPending && runId != null && <div className="muted small">Loading channels…</div>}
        {run.data && !sc && <div className="muted small">This run has no scorecard channels.</div>}
        {channels.length > 0 && (
          <div className="scroll-x">
            <table className="grid dense constraints" data-testid="channel-constraints">
              <thead>
                <tr>
                  <th>Channel</th><th className="num">{windowSpend ? "Spend in window" : "Spend (all weeks)"}</th>
                  <th title="keep at historical spend">Lock</th><th title="force to zero spend">Exclude</th>
                  <th className="num">Lower %</th><th className="num">Upper %</th><th className="num">Min spend</th><th className="num">Max spend</th>
                  <th className="num" title="approximate absolute range implied by the bounds">Range ≈</th><th />
                </tr>
              </thead>
              <tbody>
                {channels.map((ch) => {
                  const r = st.rows[ch] ?? EMPTY_ROW;
                  const fixed = r.locked || r.excluded;
                  const sp = windowSpend ? windowSpend.get(ch) : totalSpend.get(ch);
                  const rg = range(ch);
                  const zero = noSpend.get(ch);
                  return (
                    <tr key={ch} className={zero ? "dim" : !isDefaultRow(r) ? "selected" : ""} title={zero ? `auto-excluded: ${zero}` : undefined}>
                      <td>{ch}{zero && <span className="muted small"> (no spend)</span>}</td>
                      <td className="num">{fmtBig(sp)}</td>
                      <td><input type="checkbox" aria-label={`Lock ${ch}`} checked={r.locked} onChange={(e) => setRow(ch, { locked: e.target.checked, excluded: e.target.checked ? false : r.excluded })} /></td>
                      <td><input type="checkbox" aria-label={`Exclude ${ch}`} checked={r.excluded} onChange={(e) => setRow(ch, { excluded: e.target.checked, locked: e.target.checked ? false : r.locked })} /></td>
                      <td className="num"><input className={`num-input ${cls(`${ch}:lower`)}`} value={r.lower} placeholder={s.lower || "-30"} disabled={fixed} inputMode="decimal" aria-label={`${ch} lower percent`} onChange={(e) => setRow(ch, { lower: e.target.value })} /></td>
                      <td className="num"><input className={`num-input ${cls(`${ch}:upper`)}`} value={r.upper} placeholder={s.upper || "30"} disabled={fixed} inputMode="decimal" aria-label={`${ch} upper percent`} onChange={(e) => setRow(ch, { upper: e.target.value })} /></td>
                      <td className="num"><input className={`num-input ${cls(`${ch}:min`)}`} value={r.min} placeholder="—" disabled={fixed} aria-label={`${ch} min spend`} onChange={(e) => setRow(ch, { min: e.target.value })} /></td>
                      <td className="num"><input className={`num-input ${cls(`${ch}:max`)}`} value={r.max} placeholder="—" disabled={fixed} aria-label={`${ch} max spend`} onChange={(e) => setRow(ch, { max: e.target.value })} /></td>
                      <td className="num muted small">{rg ? (rg[0] === rg[1] ? fmtBig(rg[0]) : `${fmtBig(rg[0])} – ${fmtBig(rg[1])}`) : "—"}</td>
                      <td>{!isDefaultRow(r) && <button type="button" className="link small" title="Back to default bounds" onClick={() => setRow(ch, EMPTY_ROW)}>reset</button>}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        <h4>Group constraints <span className="muted small">(e.g. all TV ≤ $X; uses an app-side greedy search)</span></h4>
        <div className="stack tight" data-testid="group-constraints">
          {st.groups.map((g) => {
            const cur = windowSpend ? g.channels.reduce((a, c) => a + (windowSpend.get(c) ?? 0), 0) : null;
            return (
              <div key={g.key} className="group-edit">
                <div className="row gap wrap">
                  <input className={cls(`g${g.key}:name`)} value={g.name} placeholder="Group name, e.g. TV" aria-label="Group name" onChange={(e) => setGroup(g.key, { name: e.target.value })} />
                  <label className="inline small muted">min <input className={`num-input ${cls(`g${g.key}:min`)}`} value={g.min} placeholder="—" aria-label="Group min spend" onChange={(e) => setGroup(g.key, { min: e.target.value })} /></label>
                  <label className="inline small muted">max <input className={`num-input ${cls(`g${g.key}:max`)}`} value={g.max} placeholder="—" aria-label="Group max spend" onChange={(e) => setGroup(g.key, { max: e.target.value })} /></label>
                  {cur != null && <span className="small muted">current {fmtBig(cur)}</span>}
                  <span className="grow" />
                  <button type="button" className="small" onClick={() => setGroup(g.key, { channels: g.channels.length === channels.length ? [] : [...channels] })}>
                    {g.channels.length === channels.length ? "none" : "all"}
                  </button>
                  <button type="button" className="small danger" onClick={() => set({ groups: st.groups.filter((x) => x.key !== g.key) })}>Remove</button>
                </div>
                <div className={`chips ${cls(`g${g.key}:channels`)}`} role="group" aria-label={`Channels in ${g.name || "group"}`}>
                  {channels.map((ch) => {
                    const on = g.channels.includes(ch);
                    return (
                      <button type="button" key={ch} className={`chip ${on ? "on" : ""}`} aria-pressed={on}
                              onClick={() => setGroup(g.key, { channels: on ? g.channels.filter((c) => c !== ch) : [...g.channels, ch] })}>{ch}</button>
                    );
                  })}
                </div>
              </div>
            );
          })}
          <div><button type="button" className="small" onClick={() => set({ groups: [...st.groups, { key: Date.now(), name: "", channels: [], min: "", max: "" }] })}>+ Add group</button></div>
        </div>

        {showErrors && errors.length > 0 && (
          <div className="error-box" data-testid="form-errors">{errors.map((e, i) => <div key={i}>• {e}</div>)}</div>
        )}
        <ErrorBox error={submit.error ? errMsg(submit.error) : null} />
        <div className="row gap">
          <button type="submit" className="primary">Run optimization</button>
          {submit.isPending && <span className="muted small"><Spinner /> submitting…</span>}
          <span className="muted small">Runs on the CPU lane; you can keep editing and submit more what-ifs.</span>
        </div>
        {handle && (
          <div className={`flash ${jstatus === "failed" ? "failed" : ""}`} data-testid="optimize-notice">
            <div className="row gap">
              <span>Job #{handle.h.job_id} optimize</span><Badge status={jstatus} />
              {ACTIVE.has(jstatus) && <span className="grow"><Progress fraction={jstatus === "running" ? pr.fraction : null} /></span>}
              {pr.phase && ACTIVE.has(jstatus) && <span className="small muted">{pr.phase}{pr.message ? `: ${pr.message}` : ""}</span>}
              {handle.sid != null && <a href={href({ pid, tab: "optimize", item: String(handle.sid), q: { new: "1" } })}>scenario #{handle.sid} →</a>}
              <span className="grow" />
              <button type="button" className="link" onClick={() => setHandle(null)}>dismiss</button>
            </div>
            {jerr && <div className="small bad-text">{jerr.type}: {jerr.message}</div>}
          </div>
        )}
      </form>
    </Panel>
  );
}

function WeekInput({ value, weeks, onChange, label, cls }: { value: string; weeks: string[]; onChange: (v: string) => void; label: string; cls: string }) {
  if (!weeks.length) return <input type="date" className={cls} value={value} onChange={(e) => onChange(e.target.value)} aria-label={label} />;
  return (
    <select className={cls} value={value} onChange={(e) => onChange(e.target.value)} aria-label={label}>
      {!weeks.includes(value) && <option value={value}>{value || "—"}</option>}
      {weeks.map((t) => <option key={t} value={t}>{t}</option>)}
    </select>
  );
}
