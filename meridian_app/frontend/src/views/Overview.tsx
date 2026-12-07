/** Project Overview, the landing page of a project: the next step, what needs the user, the
 *  reference (or latest) run, what's running, and recent runs. Everything comes from the project
 *  state the shell already loads, so the page costs no extra requests. */
import type { S } from "../api/client";
import { Card, DataTable, KeyStat, Skeleton, StatusBadge, type Column } from "../components";
import { fmt, fmtFrac, fmtTime, href, useProjectState } from "../lib";
import { AttentionList } from "./shell/ActivityButton";
import { attentionItems, nextStep } from "./shell/attention";

type Run = S["RunBrief"];

/** R-hat far above 1 means the chains never agreed: say so instead of printing a huge number. */
export function fmtRhat(x: number | null | undefined): string {
  if (x == null || !Number.isFinite(x)) return "—";
  return x > 10 ? "diverged" : fmt(x, 3);
}

export function Overview({ pid, chatPending, onOpenChat }: { pid: string; chatPending: number; onOpenChat: () => void }) {
  const state = useProjectState(pid);
  const st = state.data;
  if (!st) {
    return (
      <div className="overview" aria-busy="true">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Overview</h1>
        <Skeleton lines={6} label="Loading the project" />
      </div>
    );
  }
  const p = st.project;
  const next = nextStep(pid, st);
  const attention = attentionItems(pid, st, chatPending);
  const byNewest = [...st.runs].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const reference = st.runs.find((r) => r.promoted);
  const shown = reference ?? byNewest.find((r) => r.status === "succeeded");
  const configName = (id: string) => st.configs.find((c) => c.id === id)?.name ?? id;
  const approvedPkgs = st.packages.filter((x) => x.status === "approved").length;

  const columns: Column<Run>[] = [
    { key: "id", header: "Run", sortValue: (r) => r.id,
      cell: (r) => <a href={href({ pid, tab: "runs", item: String(r.id) })}>Run {r.id}{r.promoted ? " (reference)" : ""}</a> },
    { key: "config", header: "Config", sortValue: (r) => configName(r.config_id), truncate: (r) => configName(r.config_id),
      cell: (r) => configName(r.config_id) },
    { key: "status", header: "Status", sortValue: (r) => r.status, cell: (r) => <StatusBadge status={r.status} /> },
    { key: "r2", header: "R²", numeric: true, sortValue: (r) => r.r2, cell: (r) => fmt(r.r2, 3) },
    { key: "mape", header: "MAPE", numeric: true, sortValue: (r) => r.mape, cell: (r) => fmtFrac(r.mape) },
    { key: "rhat", header: "Max R-hat", numeric: true, sortValue: (r) => r.max_rhat,
      cell: (r) => <span className={r.max_rhat != null && r.max_rhat > 1.2 ? "ui-text-bad" : undefined}>{fmtRhat(r.max_rhat)}</span> },
    { key: "created", header: "Started", sortValue: (r) => r.created_at, cell: (r) => fmtTime(r.created_at) },
  ];

  return (
    <div className="overview" data-testid="overview">
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>{p.name}</h1>
        {(p.client || p.brand || p.description) && (
          <p className="ui-muted">{[p.client, p.brand].filter(Boolean).join(" · ")}{p.description ? ` — ${p.description}` : ""}</p>
        )}
      </header>

      <div className="overview-grid">
        <div className="overview-main">
          <Card title="Next step" className="overview-next" testid="overview-next">
            <p className="overview-next-text">{next.text}</p>
            <p className="ui-muted">{next.detail}</p>
            <div><a className="ui-btn" data-variant="primary" href={next.href} data-testid="overview-next-link">{next.cta}</a></div>
          </Card>

          <Card title={reference ? "Reference run" : "Latest run"} testid="overview-run"
                actions={shown && <a href={href({ pid, tab: "runs", item: String(shown.id) })}>Open run {shown.id}</a>}>
            {shown ? (
              <>
                <p className="ui-muted">{configName(shown.config_id)} · {shown.preset} fit · {fmtTime(shown.finished_at ?? shown.created_at)}</p>
                <div className="overview-stats">
                  <KeyStat label={`R²${shown.eval_set ? ` (${shown.eval_set})` : ""}`} value={fmt(shown.r2, 3)} />
                  <KeyStat label={`MAPE${shown.eval_set ? ` (${shown.eval_set})` : ""}`} value={fmtFrac(shown.mape)} />
                  <KeyStat label="Max R-hat" value={fmtRhat(shown.max_rhat)} sub="below 1.2 means the sampler converged"
                           tone={shown.max_rhat != null && shown.max_rhat > 1.2 ? "bad" : undefined} />
                </div>
                {!reference && <p className="ui-muted">No reference run yet: promote one from an experiment to pin it here.</p>}
              </>
            ) : (
              <p className="ui-muted">No finished runs yet.</p>
            )}
          </Card>
        </div>

        <div className="overview-side">
          <Card title="Needs you" testid="overview-attention">
            <AttentionList items={attention} onOpenChat={onOpenChat} empty="Nothing is waiting for you." testid="overview-attention-list" />
          </Card>

          <Card title="Running now" testid="overview-running">
            {st.active_jobs.length ? (
              <ul className="overview-jobs">
                {st.active_jobs.map((j) => {
                  const pr = (j.progress ?? {}) as { phase?: string; message?: string };
                  return (
                    <li key={j.id}>
                      <StatusBadge status={j.status} />
                      <span>{j.run_id != null ? <a href={href({ pid, tab: "runs", item: String(j.run_id) })}>{j.kind} (run {j.run_id})</a> : j.kind}</span>
                      {(pr.phase || pr.message) && <span className="ui-muted">{[pr.phase, pr.message].filter(Boolean).join(": ")}</span>}
                    </li>
                  );
                })}
              </ul>
            ) : <p className="ui-muted">Nothing is running.</p>}
          </Card>

          <Card title="At a glance" testid="overview-glance">
            <ul className="overview-glance">
              <li><a href={href({ pid, tab: "data", item: "files" })}><b>{st.files.length}</b> files</a></li>
              <li><a href={href({ pid, tab: "data", item: "packages" })}><b>{approvedPkgs}</b> of {st.packages.length} packages approved</a></li>
              <li><a href={href({ pid, tab: "model" })}><b>{st.configs.length}</b> configs</a></li>
              <li><a href={href({ pid, tab: "runs" })}><b>{st.runs.length}</b> runs</a></li>
              <li><a href={href({ pid, tab: "experiments" })}><b>{st.experiments.length}</b> experiments</a></li>
              <li><a href={href({ pid, tab: "brief" })}>Brief: <b>{st.brief ? (st.brief.approved_version ? "approved" : st.brief.status) : "not started"}</b></a></li>
            </ul>
          </Card>
        </div>

        <Card title="Recent runs" flush className="overview-recent" testid="overview-runs"
              actions={st.runs.length > 0 && <a href={href({ pid, tab: "runs" })}>All runs</a>}>
          {byNewest.length
            ? <DataTable caption="Recent runs" captionHidden columns={columns} rows={byNewest.slice(0, 6)} rowKey={(r) => String(r.id)} />
            : <p className="ui-muted overview-none">No runs yet. Fit a config to see results here.</p>}
        </Card>
      </div>
    </div>
  );
}
