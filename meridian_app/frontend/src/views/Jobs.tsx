import { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api } from "../api/client";
import { ACTIVE, fmtDuration, fmtTime, href, useJobs, type Job } from "../lib";
import { Badge, Collapsible, Empty, ErrorBox, Progress, Toggle } from "../ui";
import { Card } from "../components";

function progressOf(j: Job): { phase?: string; message?: string; fraction?: number | null } {
  return (j.progress ?? {}) as { phase?: string; message?: string; fraction?: number | null };
}

/** Re-render every second while something is running (elapsed times). */
function useTick(active: boolean) {
  const [, set] = useState(0);
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => set((n) => n + 1), 1000);
    return () => clearInterval(t);
  }, [active]);
}

function CancelButton({ pid, job }: { pid: string; job: Job }) {
  const cancel = useMutation({ mutationFn: () => api.cancelJob(pid, { job_id: job.id }) });
  return (
    <button className="ghost small danger" title="Cancel job" disabled={cancel.isPending}
            onClick={(e) => { e.stopPropagation(); cancel.mutate(); }}>
      {cancel.isPending ? "…" : "Cancel"}
    </button>
  );
}

function jobLink(pid: string, j: Job): string | null {
  const p = (j.payload ?? {}) as { optimization_id?: number; run_id?: number };
  if (j.kind === "optimize")
    return href({ pid, tab: "optimize", item: p.optimization_id != null ? String(p.optimization_id) : undefined });
  if (j.kind === "run_curves") {
    const rid = p.run_id ?? j.run_id;
    return href({ pid, tab: "curves", item: rid != null ? String(rid) : undefined });
  }
  if (j.kind === "propose_priors") {
    const pp = j.payload as { proposal_id?: number; context?: { config_id?: string } };
    return href({ pid, tab: "model", item: pp.context?.config_id, q: pp.proposal_id != null ? { proposal: String(pp.proposal_id) } : undefined });
  }
  if (j.run_id != null) return href({ pid, tab: "runs", item: String(j.run_id) });
  const cfg = (j.payload as { config?: { name?: string } })?.config;
  if (j.kind === "stage0" && cfg) return href({ pid, tab: "model" });
  if (j.kind === "recipe") return href({ pid, tab: "data" });
  // S4: a data-prep session (any of its jobs) and the packages an import build saved
  if (j.kind === "data_prep") {
    const root = (j.payload as { root_job_id?: number }).root_job_id ?? j.id;
    return href({ pid, tab: "data", item: "prep", q: { job: String(root) } });
  }
  if (j.kind === "build_package") {
    const ids = (j.result as { package_ids?: string[] } | null)?.package_ids;
    const spec = (j.payload as { spec_id?: number }).spec_id;
    return ids?.length ? href({ pid, tab: "data", item: ids[0] })
      : href({ pid, tab: "data", item: "import", q: spec != null ? { spec: String(spec) } : undefined });
  }
  return null;
}

/** Always-visible tray under the nav: active jobs with progress + cancel, plus the latest finished. */
export function JobsTray({ pid }: { pid: string }) {
  const jobs = useJobs(pid, false);
  const all = jobs.data ?? [];
  const active = all.filter((j) => ACTIVE.has(j.status));
  const recent = all.filter((j) => !ACTIVE.has(j.status)).slice(0, 3);
  useTick(active.length > 0);
  return (
    <div className="tray">
      <div className="tray-head">
        Jobs {active.length > 0 && <span className="count">{active.length}</span>}
      </div>
      {active.length === 0 && <div className="muted small">No active jobs</div>}
      {active.map((j) => {
        const pr = progressOf(j);
        const link = jobLink(pid, j);
        return (
          <div key={j.id} className="tray-job" data-testid={`tray-job-${j.id}`}>
            <div className="row between">
              <span>{link ? <a href={link}>#{j.id} {j.kind}</a> : <>#{j.id} {j.kind}</>}</span>
              <Badge status={j.status} />
            </div>
            {j.status === "running" && <Progress fraction={pr.fraction} />}
            <div className="row between small muted">
              <span className="ellipsis" title={pr.message}>{pr.phase ?? j.lane}{pr.message ? `: ${pr.message}` : ""}</span>
              <span>{j.status === "running" ? fmtDuration(j.started_at) : ""}</span>
            </div>
            <div className="row end"><CancelButton pid={pid} job={j} /></div>
          </div>
        );
      })}
      {recent.length > 0 && <div className="tray-sub muted small">Recent</div>}
      {recent.map((j) => {
        const link = jobLink(pid, j);
        return (
          <div key={j.id} className="tray-recent row between small">
            <span>{link ? <a href={link}>#{j.id} {j.kind}</a> : <>#{j.id} {j.kind}</>}</span>
            <Badge status={j.status} />
          </div>
        );
      })}
    </div>
  );
}

const LANES = ["gpu", "cpu", "io", "agent"] as const;
const LANE_TIP: Record<string, string> = {
  gpu: "model fits", cpu: "stage-0, curves, optimization, recipes, import builds", io: "LLM calls (prior proposals)", agent: "background agents (data prep)",
};

export function JobsView({ pid }: { pid: string }) {
  const jobs = useJobs(pid, false);
  const [lane, setLane] = useState<string>("all");
  const all = jobs.data ?? [];
  const shown = lane === "all" ? all : all.filter((j) => j.lane === lane);
  useTick(all.some((j) => ACTIVE.has(j.status)));
  return (
    <div className="results-page" data-testid="jobs-view">
    <header className="page-head">
      <h1 className="page-title" id="page-title" tabIndex={-1}>Jobs</h1>
      <p className="ui-muted">Everything that runs in the background: fits, stage-0, curves, optimizations, imports and agents.</p>
    </header>
    <Card title={`Jobs (${shown.length})`} flush actions={
      <Toggle label="lane" value={lane} onChange={setLane} options={[
        { id: "all", label: `all ${all.length}` },
        ...LANES.map((l) => {
          const n = all.filter((j) => j.lane === l).length;
          const active = all.filter((j) => j.lane === l && ACTIVE.has(j.status)).length;
          return { id: l, label: <span title={LANE_TIP[l]}>{l} {n}{active ? ` (${active} active)` : ""}</span> };
        }),
      ]} />
    }>
      <ErrorBox error={jobs.error} />
      {jobs.data?.length === 0 && <div className="card-pad"><Empty>No jobs yet. Recipes, stage-0 and fits run here.</Empty></div>}
      {jobs.data && jobs.data.length > 0 && shown.length === 0 && <div className="card-pad"><Empty>No {lane} jobs among the latest {all.length}.</Empty></div>}
      {shown.length > 0 && (
        <div className="scroll-x">
        <table className="grid">
          <thead>
            <tr><th>#</th><th>Kind</th><th>Lane</th><th>Status</th><th>Progress</th><th>By</th><th>Created</th><th>Duration</th><th>Run</th><th /></tr>
          </thead>
          <tbody>
            {shown.map((j) => {
              const pr = progressOf(j);
              const err = j.error as { type?: string; message?: string } | null;
              const link = jobLink(pid, j);
              return (
                <tr key={j.id}>
                  <td className="mono">{j.id}</td>
                  <td>{link ? <a href={link}>{j.kind}</a> : j.kind}</td>
                  <td title={LANE_TIP[j.lane]}>{j.lane}</td>
                  <td><Badge status={j.status} /></td>
                  <td style={{ minWidth: 220 }}>
                    {j.status === "running" && <Progress fraction={pr.fraction} />}
                    <span className="small muted">{pr.phase}{pr.message ? `: ${pr.message}` : ""}</span>
                    {err && <div className="small bad-text">{err.type}: {err.message}</div>}
                    {(j.result || j.error) && (
                      <Collapsible title={<span className="small">details</span>}>
                        <pre className="json">{JSON.stringify({ payload: j.payload, result: j.result, error: j.error }, null, 2).slice(0, 6000)}</pre>
                      </Collapsible>
                    )}
                  </td>
                  <td>{j.created_by}</td>
                  <td>{fmtTime(j.created_at)}</td>
                  <td>{fmtDuration(j.started_at, j.finished_at)}</td>
                  <td>{j.run_id != null && <a href={href({ pid, tab: "runs", item: String(j.run_id) })}>run {j.run_id}</a>}</td>
                  <td>{ACTIVE.has(j.status) && <CancelButton pid={pid} job={j} />}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
        </div>
      )}
    </Card>
    </div>
  );
}

/** Live feedback for a job the user just started: status, progress, link to its result. */
export function JobNotice({ pid, handle, onClose }: { pid: string; handle: { job_id: number; kind: string; run_id?: number | null } | null; onClose: () => void }) {
  const jobs = useJobs(pid, false).data ?? [];
  if (!handle) return null;
  const j = jobs.find((x) => x.id === handle.job_id);
  const status = j?.status ?? "queued";
  const pr = j ? progressOf(j) : {};
  const err = j?.error as { type?: string; message?: string } | null | undefined;
  const runId = j?.run_id ?? handle.run_id;
  return (
    <div className={`flash ${status === "failed" ? "failed" : ""}`} data-testid="job-notice">
      <div className="row gap">
        <span>Job #{handle.job_id} {handle.kind}</span><Badge status={status} />
        {status === "running" && <span className="grow"><Progress fraction={pr.fraction} /></span>}
        {status === "running" && pr.phase && <span className="small muted">{pr.phase}{pr.message ? `: ${pr.message}` : ""}</span>}
        {runId != null && <a href={href({ pid, tab: "runs", item: String(runId) })}>run {runId} →</a>}
        <span className="grow" />
        <button className="link" onClick={onClose}>dismiss</button>
      </div>
      {err && <div className="small bad-text">{err.type}: {err.message}</div>}
    </div>
  );
}
