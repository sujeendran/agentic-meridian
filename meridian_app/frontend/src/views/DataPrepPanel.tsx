/**
 * Data-prep agent (S4): start a session (task + files), list sessions (data_prep jobs grouped by
 * root job), and a session view: jobs, the live step transcript (code and outputs), the agent's
 * question with an answer box, Cancel, and the recorded steps (steps.py).
 * Routes: #/p/{pid}/data/prep and #/p/{pid}/data/prep?job=<any job id of the session>.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { ACTIVE, fmtDuration, fmtTime, href, navigate, prepSessions, useDataPrep, useFiles, useJobs, usePackages, type Route } from "../lib";
import { Markdown } from "../markdown";
import { Badge, Collapsible, Empty, ErrorBox, Spinner } from "../ui";
import { Card } from "../components";
import { cellText, PackageStatusBadge, ReproMark } from "./PackageBits";

export const prepRoute = (pid: string, job?: number): Route => ({ pid, tab: "data", item: "prep", q: job != null ? { job: String(job) } : {} });

export type Entry = { kind: string; job_id?: number; t?: number; [k: string]: unknown };
type Obj = Record<string, unknown>;
const str = (x: unknown): string => (typeof x === "string" ? x : x == null ? "" : String(x));
const obj = (x: unknown): Obj => (x && typeof x === "object" && !Array.isArray(x) ? (x as Obj) : {});
const arr = (x: unknown): unknown[] => (Array.isArray(x) ? x : []);

export function DataPrepPanel({ pid, jobId }: { pid: string; jobId?: number }) {
  const jobs = useJobs(pid, false).data ?? [];
  const sessions = prepSessions(jobs);
  // no ?job: fall back to the most recent session (sessions are sorted newest first)
  const current = jobId != null ? sessions.find((s) => s.root === jobId || s.jobs.some((j) => j.id === jobId)) : sessions[0];
  const shownJob = jobId ?? current?.root;
  return (
    <div className="split prep-split">
      <div className="stack">
        <StartPrep pid={pid} />
        <Card title={`Sessions (${sessions.length})`}>
          {sessions.length === 0 && <Empty>No data-prep sessions yet.</Empty>}
          <ul className="list" data-testid="prep-sessions">
            {sessions.map((s) => (
              <li key={s.root} className={s.root === current?.root ? "selected" : ""}>
                <a href={href(prepRoute(pid, s.root))}>
                  <div className="row between">
                    <span className="mono">dp-{s.root}</span>
                    <Badge status={s.latest.status} />
                  </div>
                  <div className="small ellipsis" title={s.task}>{s.task || <span className="muted">(default task)</span>}</div>
                  <div className="small muted">{s.jobs.length} job{s.jobs.length === 1 ? "" : "s"} · {fmtTime(s.jobs[0].created_at)}</div>
                </a>
              </li>
            ))}
          </ul>
          <div className="small muted">Showing sessions among the latest 50 jobs.</div>
        </Card>
      </div>
      <div className="stack">
        {shownJob != null ? <SessionView key={shownJob} pid={pid} jobId={shownJob} />
          : <Empty>Start a session, or pick one on the left. The agent inspects the files, drafts an import spec, runs Python where needed and builds draft packages for you to review.</Empty>}
      </div>
    </div>
  );
}

function StartPrep({ pid }: { pid: string }) {
  const qc = useQueryClient();
  const files = useFiles(pid).data ?? [];
  const [task, setTask] = useState("");
  const [off, setOff] = useState<Set<number>>(new Set()); // unchecked files (default: all checked)
  const chosen = files.filter((f) => !off.has(f.id));
  const start = useMutation({
    mutationFn: () => api.startDataPrep(pid, { task: task.trim(), file_ids: chosen.map((f) => f.id) }),
    onSuccess: (h) => {
      setTask("");
      qc.invalidateQueries({ queryKey: ["jobs", pid] });
      navigate(prepRoute(pid, h.job_id));
    },
  });
  const toggle = (id: number) => setOff((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  return (
    <Card title="Data-prep agent">
      <form className="form" onSubmit={(e) => { e.preventDefault(); if (chosen.length) start.mutate(); }}>
        <label>Task
          <textarea rows={4} value={task} onChange={(e) => setTask(e.target.value)} data-testid="prep-task"
                    placeholder="e.g. packages from the POS file; the report's Input Data sheet names the variables (empty: build Meridian-ready packages from the files)" />
        </label>
        {files.length === 0 ? <div className="muted small">Upload files first.</div> : (
          <div>
            <div className="small muted">Files</div>
            {files.map((f) => (
              <label key={f.id} className="check small"><input type="checkbox" checked={!off.has(f.id)} onChange={() => toggle(f.id)} /> {f.filename}</label>
            ))}
          </div>
        )}
        <div className="row gap">
          <button className="primary" type="submit" disabled={!chosen.length || start.isPending} data-testid="start-prep">
            {start.isPending ? "Starting…" : "Start data prep"}
          </button>
        </div>
        <div className="small muted">Runs in the background (agent lane). Packages it builds are drafts until you approve them.</div>
        <ErrorBox error={start.error} />
      </form>
    </Card>
  );
}

function SessionView({ pid, jobId }: { pid: string; jobId: number }) {
  const qc = useQueryClient();
  const [entries, setEntries] = useState(300);
  const q = useDataPrep(pid, jobId, entries);
  const allJobs = useJobs(pid, false).data ?? [];
  const pkgs = usePackages(pid).data ?? [];
  const [answer, setAnswer] = useState("");
  const [followUp, setFollowUp] = useState(false);
  const refresh = () => { for (const k of ["data-prep", "jobs"]) qc.invalidateQueries({ queryKey: [k, pid] }); };
  const d = q.data;
  const runningJob = d?.jobs.find((j) => ACTIVE.has(j.status));
  const last = d?.jobs[d.jobs.length - 1];
  const cancel = useMutation({ mutationFn: (id: number) => api.cancelJob(pid, { job_id: id }), onSuccess: refresh });
  const send = useMutation({
    mutationFn: () => api.continueDataPrep(pid, { job_id: last!.job_id, answer: answer.trim() }),
    onSuccess: () => { setAnswer(""); setFollowUp(false); refresh(); },
  });

  if (q.error) return <ErrorBox error={q.error} />;
  if (!d) return <div className="computing"><Spinner /> Loading session…</div>;
  const live = runningJob ? allJobs.find((j) => j.id === runningJob.job_id) : undefined;
  const pr = (live?.progress ?? {}) as { phase?: string; message?: string };
  const asking = !d.running && !!last?.question;

  return (
    <>
      <Card title={<>Session <span className="mono">{d.session_id}</span> {d.running ? <Badge status="running" /> : last && <Badge status={last.status} />}</>} actions={
        runningJob && (
          <button className="danger" disabled={cancel.isPending} onClick={() => cancel.mutate(runningJob.job_id)} data-testid="cancel-prep">
            {cancel.isPending ? "Cancelling…" : `Cancel job #${runningJob.job_id}`}
          </button>
        )
      }>
        {d.running && (
          <div className="computing"><Spinner /> Working{live?.started_at ? ` for ${fmtDuration(live.started_at)}` : ""}…
            {pr.message && <span className="small">{pr.phase ? `${pr.phase}: ` : ""}{pr.message}</span>}</div>
        )}
        <ErrorBox error={cancel.error} />
        {d.package_ids.length > 0 && (
          <>
            <h4>Packages built</h4>
            <PackageList pid={pid} ids={d.package_ids} pkgs={pkgs} />
          </>
        )}
        <h4>Jobs</h4>
        <table className="grid dense" data-testid="prep-jobs">
          <thead><tr><th>#</th><th>Status</th><th>Summary / question</th><th>Packages</th></tr></thead>
          <tbody>
            {d.jobs.map((j) => (
              <tr key={j.job_id}>
                <td className="mono">{j.job_id}</td>
                <td><Badge status={j.status} />{j.stopped && j.stopped !== "finished" && <div className="small muted">{j.stopped}</div>}</td>
                <td>
                  {j.answer != null && <div className="small"><span className="muted">answer:</span> {j.answer}</div>}
                  {j.summary ? <div className="md"><Markdown text={j.summary} /></div> : ACTIVE.has(j.status) && <span className="muted small">running…</span>}
                </td>
                <td className="small">{j.package_ids.map((id) => <div key={id}><a className="mono" href={href({ pid, tab: "data", item: id })}>{id}</a></div>)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>

      {asking && (
        <Card title="The agent asks" className="question-card">
          <div className="wrap-text md"><Markdown text={last!.question ?? ""} /></div>
          <form className="stack tight" onSubmit={(e) => { e.preventDefault(); if (answer.trim()) send.mutate(); }}>
            <textarea rows={3} value={answer} onChange={(e) => setAnswer(e.target.value)} placeholder="Your answer (starts a new job in the same session)" data-testid="prep-answer" />
            <div className="row gap"><button className="primary" type="submit" disabled={!answer.trim() || send.isPending}>{send.isPending ? "Sending…" : "Send answer"}</button></div>
            <ErrorBox error={send.error} />
          </form>
        </Card>
      )}
      {!d.running && !asking && last && (
        followUp ? (
          <Card title="Continue the session">
            <form className="stack tight" onSubmit={(e) => { e.preventDefault(); if (answer.trim()) send.mutate(); }}>
              <textarea rows={3} value={answer} onChange={(e) => setAnswer(e.target.value)} placeholder="New instructions for the agent (a new job in the same session)" />
              <div className="row gap">
                <button className="primary" type="submit" disabled={!answer.trim() || send.isPending}>Send</button>
                <button type="button" onClick={() => setFollowUp(false)}>Cancel</button>
              </div>
              <ErrorBox error={send.error} />
            </form>
          </Card>
        ) : <div><button className="small" onClick={() => setFollowUp(true)}>Continue with new instructions…</button></div>
      )}

      <Card title={<>Transcript <span className="muted small">{d.transcript.length < d.n_entries ? `last ${d.transcript.length} of ${d.n_entries}` : `${d.n_entries}`} entries</span></>} actions={
        d.transcript.length < d.n_entries && entries < 2000 && (
          <button className="small" onClick={() => setEntries(Math.min(2000, Math.max(d.n_entries, entries * 2)))}>Load earlier entries</button>
        )
      }>
        <Transcript pid={pid} entries={d.transcript as Entry[]} total={d.n_entries} running={d.running} pkgs={pkgs} />
      </Card>

      <Collapsible title={<span>Recorded steps (steps.py){d.steps_py ? "" : ": none yet"}</span>}>
        {d.steps_py ? <pre className="code" data-testid="steps-py">{d.steps_py}</pre> : <div className="muted small">The agent hasn't recorded any Python steps (packages read the uploaded files directly).</div>}
      </Collapsible>
    </>
  );
}

function PackageList({ pid, ids, pkgs }: { pid: string; ids: string[]; pkgs: S["PackageSummary"][] }) {
  return (
    <table className="grid dense">
      <thead><tr><th>Package</th><th>Variant</th><th>Status</th><th>Reproducible</th><th>Validation</th></tr></thead>
      <tbody>
        {ids.map((id) => {
          const p = pkgs.find((x) => x.id === id);
          return (
            <tr key={id}>
              <td><a href={href({ pid, tab: "data", item: id })}>{p?.name ?? id}</a> <span className="mono muted small">{id}</span></td>
              <td>{p?.variant}</td>
              <td>{p ? <PackageStatusBadge status={p.status} /> : <span className="muted small">not found</span>}</td>
              <td><ReproMark value={p?.reproducible} /></td>
              <td className="small">{p ? `${p.n_errors} errors · ${p.n_warnings} warnings` : ""}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

// ------------------------------------------------------------------ transcript

export type Item =
  | { type: "entry"; e: Entry }
  | { type: "tool"; tool: string; call?: Entry; result?: Entry; job_id?: number };

/** Pair each tool call with the next result of the same tool; the finish tool is shown by its finish entry. */
export function toItems(entries: Entry[]): Item[] {
  const items: Item[] = [];
  const pending = new Map<string, number[]>();
  for (const e of entries) {
    if (e.kind === "call" || e.kind === "result") {
      const tool = str(e.tool);
      if (tool === "finish") continue;
      if (e.kind === "call") {
        items.push({ type: "tool", tool, call: e, job_id: e.job_id });
        pending.set(tool, [...(pending.get(tool) ?? []), items.length - 1]);
      } else {
        const queue = pending.get(tool);
        const idx = queue?.shift();
        if (idx != null) (items[idx] as Extract<Item, { type: "tool" }>).result = e;
        else items.push({ type: "tool", tool, result: e, job_id: e.job_id });
      }
    } else items.push({ type: "entry", e });
  }
  return items;
}

function Transcript({ pid, entries, total, running, pkgs }: { pid: string; entries: Entry[]; total: number; running: boolean; pkgs: S["PackageSummary"][] }) {
  const items = useMemo(() => toItems(entries), [entries]);
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true); // follow new entries while the user is at the bottom
  useEffect(() => {
    const el = box.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [total, running]);
  if (!entries.length) return <Empty>{running ? "Waiting for the agent's first step…" : "No transcript entries."}</Empty>;
  let lastJob: number | undefined;
  // keys from entry timestamps stay stable while the "last N entries" window slides
  const seen = new Map<string, number>();
  const keyOf = (it: Item) => {
    const e = it.type === "entry" ? it.e : it.call ?? it.result;
    const base = `${e?.t ?? ""}:${it.type === "entry" ? it.e.kind : it.tool}`;
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return `${base}:${n}`;
  };
  return (
    <div className="prep-log" ref={box} data-testid="prep-transcript"
         onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }}>
      {items.map((it) => {
        const job = it.type === "entry" ? it.e.job_id : it.job_id;
        const divider = job != null && job !== lastJob ? <div className="prep-divider">job #{job}</div> : null;
        if (job != null) lastJob = job;
        return (
          <div key={keyOf(it)} className="stack tight">
            {divider}
            {it.type === "tool" ? <ToolEntry tool={it.tool} call={it.call} result={it.result} /> : <EntryView pid={pid} e={it.e} pkgs={pkgs} />}
          </div>
        );
      })}
      {running && <div className="computing small"><Spinner /> working…</div>}
    </div>
  );
}

function EntryView({ pid, e, pkgs }: { pid: string; e: Entry; pkgs: S["PackageSummary"][] }) {
  switch (e.kind) {
    case "user": {
      const text = str(e.text);
      if (text.startsWith("[system]")) return <div className="msg system small">{text.replace(/^\[system\]\s*/, "")}</div>;
      return <div className="msg user"><div className="bubble">{text.replace(/^\[user answer\]\s*/, "")}</div></div>;
    }
    case "text":
      return <div className="msg assistant md"><Markdown text={str(e.text)} /></div>;
    case "python":
      return <PythonEntry e={e} />;
    case "build":
      return <BuildEntry pid={pid} e={e} pkgs={pkgs} />;
    case "note":
      return <div className="msg system small">{str(e.text)}</div>;
    case "finish": {
      const why = str(e.why);
      return (
        <div className={`prep-finish ${why && why !== "finished" ? "stopped" : ""}`} data-testid="prep-finish">
          <div className="row gap"><b>Finished</b>{why && why !== "finished" && <span className="badge muted">{why}</span>}</div>
          {str(e.summary) && <div className="md"><Markdown text={str(e.summary)} /></div>}
          {str(e.question) && <div className="question"><b>Question:</b> <Markdown text={str(e.question)} /></div>}
        </div>
      );
    }
    default:
      return (
        <Collapsible title={<span className="small mono">{e.kind}</span>}>
          <pre className="json">{JSON.stringify(e, null, 2).slice(0, 6000)}</pre>
        </Collapsible>
      );
  }
}

/** A short "k=v, k=v" line from tool args. */
function argLine(args: Obj): string {
  return Object.entries(args).map(([k, v]) => {
    const s = typeof v === "string" ? v : JSON.stringify(v);
    return `${k}=${s.length > 40 ? s.slice(0, 40) + "…" : s}`;
  }).join(", ").slice(0, 160);
}

export function ToolEntry({ tool, call, result }: { tool: string; call?: Entry; result?: Entry }) {
  const [open, setOpen] = useState(false);
  const args = obj(call?.args);
  const res = result ? result.result : undefined;
  const err = str(obj(res).error);
  return (
    <div className={`tool ${err ? "failed" : ""}`}>
      <button type="button" className="tool-head" onClick={() => setOpen(!open)}>
        <span className="chev">{open ? "▾" : "▸"}</span>
        <span className="mono">{tool}</span>
        <span className="small muted ellipsis grow" style={{ textAlign: "left" }}>{argLine(args)}</span>
        {!result ? <span className="small muted">no result</span> : err ? <span className="small bad-text">error</span> : <span className="small ok-text">done</span>}
      </button>
      {err && !open && <div className="small bad-text tool-err">{err}</div>}
      {open && (
        <div className="tool-body">
          {call && <><div className="small muted">args</div><pre className="json">{JSON.stringify(args, null, 2)}</pre></>}
          {result && <><div className="small muted">result</div><pre className="json">{JSON.stringify(res, null, 2)?.slice(0, 12000)}</pre></>}
        </div>
      )}
    </div>
  );
}

function PythonEntry({ e }: { e: Entry }) {
  const r = obj(e.result);
  const ok = r.ok === true;
  const files = arr(r.files).map(str);
  const frames = arr(r.frames).map(obj);
  const seconds = typeof r.seconds === "number" ? r.seconds : null;
  return (
    <div className={`prep-step ${ok ? "" : "failed"}`} data-testid="prep-python">
      <div className="row gap wrap small">
        <b>run_python</b><span className="muted">step {str(e.step ?? r.step)}</span>
        <span className={`badge ${ok ? "ok" : "bad"}`}>{ok ? "ok" : "failed"}</span>
        {r.recorded === true ? <span className="badge muted" title="kept in steps.py">recorded</span> : <span className="muted">exploration (not recorded)</span>}
        {seconds != null && <span className="muted">{seconds.toFixed(1)}s</span>}
      </div>
      {str(e.purpose) && <div>{str(e.purpose)}</div>}
      <pre className="code">{str(e.code)}</pre>
      {str(r.stdout) && <Out label="stdout">{str(r.stdout)}</Out>}
      {str(r.stderr) && <Out label="stderr" muted>{str(r.stderr)}</Out>}
      {str(r.value) && <Out label="value">{str(r.value)}</Out>}
      {str(r.error) && <pre className="out bad">{str(r.error)}</pre>}
      {frames.map((f, i) => <FramePreview key={i} f={f} />)}
      {files.length > 0 && <div className="row gap wrap small">files written: {files.map((f) => <code key={f}>{f}</code>)}</div>}
      {str(r.note) && <div className="small muted">{str(r.note)}</div>}
    </div>
  );
}

function Out({ label, muted, children }: { label: string; muted?: boolean; children: string }) {
  return (
    <div>
      <div className="small muted">{label}</div>
      <pre className={`out ${muted ? "dim" : ""}`}>{children}</pre>
    </div>
  );
}

function FramePreview({ f }: { f: Obj }) {
  const shape = arr(f.shape).map((x) => Number(x));
  const head = arr(f.head).map(obj);
  const cols = Object.keys(obj(f.dtypes)).length ? Object.keys(obj(f.dtypes)).filter((c) => !head.length || c in head[0]) : Object.keys(head[0] ?? {});
  const cut = Number(f.columns_cut ?? 0);
  return (
    <div className="frame-preview">
      <div className="small"><b className="mono">{str(f.name)}</b> <span className="muted">{shape.length === 2 ? `${shape[0].toLocaleString()} × ${shape[1].toLocaleString()}` : ""}{cut > 0 ? ` (first ${cols.length} columns shown)` : ""}</span></div>
      {head.length > 0 && (
        <div className="scroll-box small-box">
          <table className="grid dense nowrap-cells">
            <thead><tr>{cols.map((c) => <th key={c} className="mono">{c}</th>)}</tr></thead>
            <tbody>{head.map((row, i) => <tr key={i}>{cols.map((c) => <td key={c} className={typeof row[c] === "number" ? "num" : ""}>{cellText(row[c])}</td>)}</tr>)}</tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function BuildEntry({ pid, e, pkgs }: { pid: string; e: Entry; pkgs: S["PackageSummary"][] }) {
  const r = obj(e.result);
  const built = arr(r.packages).map(obj);
  const repro = typeof r.reproducible === "boolean" ? r.reproducible : null;
  return (
    <div className="prep-step build" data-testid="prep-build">
      <div className="row gap wrap small">
        <b>build_package</b><span className="muted">spec v{str(e.spec_id)}</span>
        <span>reproducible <ReproMark value={repro} /></span>
        {str(r.reproducibility) && <span className="muted">{str(r.reproducibility)}</span>}
      </div>
      <table className="grid dense">
        <thead><tr><th>Package</th><th>Variant</th><th>Status</th><th className="num">Warnings</th></tr></thead>
        <tbody>
          {built.map((b) => {
            const id = str(b.id);
            const cur = pkgs.find((p) => p.id === id);
            return (
              <tr key={id}>
                <td><a href={href({ pid, tab: "data", item: id })}>{str(b.name) || id}</a> <span className="mono muted small">{id}</span></td>
                <td>{str(b.variant)}</td>
                <td><PackageStatusBadge status={cur?.status ?? str(b.status)} /></td>
                <td className="num">{str(b.n_warnings)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

