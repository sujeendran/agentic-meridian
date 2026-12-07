/**
 * One prior proposal: summary, editable rows (roi_m by its 90% interval, contribution_n by
 * loc/scale), approve (as proposed or with edits) / reject, and the candidate's prior preview.
 */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type Raw, type S } from "../api/client";
import { fmt, fmtFrac, fmtTime, href, navigate, useJobs, useProposal } from "../lib";
import { lognormalFromInterval, naturalStats } from "../priors";
import { Badge, Collapsible, ErrorBox, Spinner } from "../ui";
import { ExpectationChecks } from "./ExpectationChecks";
import { ProposalChart } from "./ProposalChart";

type Item = S["ProposalItem"];
interface Edit { lo?: number | null; hi?: number | null; loc?: number | null; scale?: number | null }

const editKind = (it: Item): "interval" | "locscale" | null =>
  it.parameter === "roi_m" && it.family === "lognormal" ? "interval"
    : it.parameter === "contribution_n" && it.family === "truncated_normal" ? "locscale" : null;

/** The item with the user's edit applied (loc/scale recomputed); ok=false while the edit is invalid. */
function applyEdit(it: Item, ed?: Edit): { item: Item; ok: boolean } {
  if (!ed) return { item: it, ok: true };
  if (editKind(it) === "interval") {
    const lo = ed.lo !== undefined ? ed.lo : it.lo90;
    const hi = ed.hi !== undefined ? ed.hi : it.hi90;
    const ln = lo != null && hi != null ? lognormalFromInterval(lo, hi) : null;
    if (!ln) return { item: { ...it, lo90: lo, hi90: hi }, ok: false };
    return { item: { ...it, ...ln, mean: Math.exp(ln.loc + (ln.scale * ln.scale) / 2), lo90: lo, hi90: hi, source: "user" }, ok: true };
  }
  if (editKind(it) === "locscale") {
    const loc = ed.loc !== undefined ? ed.loc : it.loc;
    const scale = ed.scale !== undefined ? ed.scale : it.scale;
    if (loc == null || scale == null || !(scale > 0)) return { item: { ...it, loc, scale }, ok: false };
    const st = naturalStats({ ...it, loc, scale });
    return { item: { ...it, loc, scale, mean: st?.mean ?? null, lo90: st?.lo ?? null, hi90: st?.hi ?? null, source: "user" }, ok: true };
  }
  return { item: it, ok: true };
}

/** A ProposalItem as a ParamPrior (display-only fields dropped). */
const toPrior = (it: Item): Raw["ParamPrior"] => ({
  parameter: it.parameter, variable: it.variable, family: it.family, loc: it.loc, scale: it.scale, low: it.low, high: it.high,
  value: it.value, source: it.source, rationale: it.rationale,
});

const isFraction = (param: string) => param.startsWith("contribution_");
const nat = (param: string, x?: number | null) => (isFraction(param) ? fmtFrac(x, 2) : fmt(x, 2));
const CONF_TONE: Record<string, string> = { high: "ok", medium: "run", low: "warn" };
const num = (v: string) => (v === "" ? null : Number(v));
/** Input value: the user's raw entry once edited, else the proposed value rounded for display. */
const shown = (ed: Edit | undefined, k: keyof Edit, orig?: number | null) =>
  ed?.[k] !== undefined ? ed[k] ?? "" : orig == null ? "" : +orig.toPrecision(4);

export function ProposalDetailView({ pid, id }: { pid: string; id: number }) {
  const qc = useQueryClient();
  const q = useProposal(pid, id);
  const jobs = useJobs(pid, false).data ?? [];
  const [edits, setEdits] = useState<Record<number, Edit>>({});
  const [note, setNote] = useState("");
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const refresh = () => {
    for (const k of ["proposals", "proposal", "configs", "config", "state"]) qc.invalidateQueries({ queryKey: [k, pid] });
  };
  const approve = useMutation({
    mutationFn: (items: Raw["ParamPrior"][] | null) => api.approvePriorProposal(pid, { proposal_id: id, items, note }),
    onSuccess: (c) => { refresh(); navigate({ pid, tab: "model", item: c.id }); },
  });
  const cancel = useMutation({ mutationFn: (jobId: number) => api.cancelJob(pid, { job_id: jobId }), onSuccess: refresh });
  const reject = useMutation({
    mutationFn: () => api.rejectPriorProposal(pid, { proposal_id: id, reason }),
    onSuccess: () => { refresh(); setRejecting(false); },
  });

  if (q.error) return <ErrorBox error={q.error} />;
  if (!q.data) return <div className="muted small">Loading proposal #{id}…</div>;
  const d = q.data;
  const p = d.proposal;
  const ready = p.status === "ready";
  const rows = (d.rows ?? []).map((r, i) => ({ r, i, ...applyEdit(r.proposed, edits[i]) }));
  const edited = Object.keys(edits).length > 0;
  const invalid = rows.some((x) => !x.ok);
  const job = p.job_id != null ? jobs.find((j) => j.id === p.job_id) : undefined;
  const pr = (job?.progress ?? {}) as { phase?: string; message?: string };
  const setEdit = (i: number, patch: Edit) => setEdits((e) => ({ ...e, [i]: { ...e[i], ...patch } }));
  const cfgLink = (cid: string) => <a className="mono" href={href({ pid, tab: "model", item: cid })}>{cid}</a>;

  return (
    <div className="stack tight" data-testid="proposal-detail">
      <div className="kv-row small">
        <b>Proposal #{p.id}</b> <Badge status={p.status} />
        <span>{p.source === "llm" ? "LLM + brief + expectations" : "from expectations"}</span>
        <span>by {p.created_by} · {fmtTime(p.created_at)}</span>
        {p.brief_version != null && <a href={href({ pid, tab: "brief" })}>brief v{p.brief_version}</a>}
        <span>base {cfgLink(p.config_id)}</span>
        {p.candidate_config_id && <span>candidate {cfgLink(p.candidate_config_id)}</span>}
        {p.approved_config_id && <span>approved as {cfgLink(p.approved_config_id)}</span>}
      </div>
      {p.instructions && <div className="small">Instructions: <i>{p.instructions}</i></div>}
      {p.status === "pending" && (
        <div className="computing"><Spinner /> Drafting the proposal (background job{p.job_id != null ? ` #${p.job_id}` : ""}, about a minute)…
          {pr.message && <span className="small">{pr.phase ? `${pr.phase}: ` : ""}{pr.message}</span>}
          {p.job_id != null && <button className="ghost small danger" disabled={cancel.isPending} onClick={() => cancel.mutate(p.job_id!)}>Cancel job</button>}</div>
      )}
      {p.status === "failed" && <div className="error-box">Proposal failed: {p.error ?? "unknown error"}</div>}
      {p.status === "rejected" && <div className="small muted">Rejected{p.error ? `: ${p.error}` : ""}.</div>}
      {p.summary && <div className="wrap-text">{p.summary}</div>}
      {p.notes.length > 0 && <ul className="notes small">{p.notes.map((n, i) => <li key={i}>{n}</li>)}</ul>}

      {rows.length > 0 && (
        <div className="scroll-x">
          <table className="grid dense priors" data-testid="proposal-rows">
            <thead>
              <tr>
                <th>Variable</th><th>Parameter</th><th>Proposed prior</th><th>90% interval / loc, scale</th><th className="num">Mean</th>
                <th>Confidence</th><th>Source</th><th>Rationale</th><th>Current prior</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(({ r, i, item, ok }) => {
                const kind = editKind(item);
                const isEdited = edits[i] !== undefined;
                return (
                  <tr key={i} className={isEdited ? "hl-warn" : ""}>
                    <td>{r.variable_name ?? r.variable ?? <span className="muted">all</span>}</td>
                    <td className="mono">{r.parameter}</td>
                    <td className="small nowrap">
                      {item.family === "lognormal" && <>LogNormal <span className="muted mono">μ {fmt(item.loc, 3)}, σ {fmt(item.scale, 3)}</span></>}
                      {item.family === "truncated_normal" && <>TruncNormal <span className="muted mono">[{item.low ?? "−∞"}, {item.high ?? "∞"}]</span></>}
                      {item.family !== "lognormal" && item.family !== "truncated_normal" && item.family}
                    </td>
                    <td className="nowrap">
                      {kind === "interval" && ready ? (
                        <span className="row gap">
                          <input type="number" step="any" className={`num-input ${ok ? "" : "invalid"}`} aria-label="5th percentile" value={shown(edits[i], "lo", r.proposed.lo90)}
                                 onChange={(e) => setEdit(i, { lo: num(e.target.value) })} />–
                          <input type="number" step="any" className={`num-input ${ok ? "" : "invalid"}`} aria-label="95th percentile" value={shown(edits[i], "hi", r.proposed.hi90)}
                                 onChange={(e) => setEdit(i, { hi: num(e.target.value) })} />
                        </span>
                      ) : kind === "locscale" && ready ? (
                        <span className="row gap small">
                          loc <input type="number" step="any" className={`num-input ${ok ? "" : "invalid"}`} value={shown(edits[i], "loc", r.proposed.loc)}
                                     onChange={(e) => setEdit(i, { loc: num(e.target.value) })} />
                          scale <input type="number" step="any" className={`num-input ${ok ? "" : "invalid"}`} value={shown(edits[i], "scale", r.proposed.scale)}
                                       onChange={(e) => setEdit(i, { scale: num(e.target.value) })} />
                        </span>
                      ) : (
                        <span className="small">{item.lo90 != null ? `${nat(r.parameter, item.lo90)}–${nat(r.parameter, item.hi90)}` : "—"}</span>
                      )}
                      {kind === "locscale" && ready && <div className="small muted">90%: {nat(r.parameter, item.lo90)}–{nat(r.parameter, item.hi90)}</div>}
                      {!ok && <div className="small bad-text">{kind === "interval" ? "need 0 < low < high" : "need scale > 0"}</div>}
                    </td>
                    <td className="num">{nat(r.parameter, item.mean)}</td>
                    <td><span className={`badge ${CONF_TONE[item.confidence] ?? "muted"}`}>{item.confidence}</span></td>
                    <td className="small">{item.source}{isEdited && <Badge status="review">edited</Badge>}</td>
                    <td className="small" style={{ minWidth: 220 }}>{item.rationale}</td>
                    <td className="small">{r.current || <span className="muted">Meridian default</span>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {ready && (
        <div className="stack tight">
          <div className="row gap wrap">
            {edited && <Badge status="review">edited: approving creates a new config with your values</Badge>}
            {edited && <button className="small" onClick={() => setEdits({})}>Reset edits</button>}
            <input className="grow" placeholder="Approval note (optional)" value={note} onChange={(e) => setNote(e.target.value)} />
            <button className="primary" disabled={invalid || approve.isPending} data-testid="approve-proposal"
                    onClick={() => approve.mutate(edited ? rows.map((x) => toPrior(x.item)) : null)}>
              {edited ? "Approve with edits" : "Approve"}
            </button>
            <button className="danger" onClick={() => setRejecting(!rejecting)}>Reject…</button>
          </div>
          {edited && <div className="small muted">The preview below shows the proposal as drafted; your edits are not previewed until approved.</div>}
        </div>
      )}
      {p.status === "failed" && (
        <div className="row gap"><button className="danger small" onClick={() => setRejecting(!rejecting)}>Reject…</button></div>
      )}
      {rejecting && (
        <form className="row gap" onSubmit={(e) => { e.preventDefault(); reject.mutate(); }}>
          <input className="grow" placeholder="Reason (optional)" value={reason} onChange={(e) => setReason(e.target.value)} />
          <button className="danger" type="submit" disabled={reject.isPending}>Reject proposal</button>
          <button type="button" onClick={() => setRejecting(false)}>Cancel</button>
        </form>
      )}
      <ErrorBox error={approve.error || reject.error || cancel.error} />

      {p.candidate_config_id && (
        <>
          <h4>Prior preview (stage-0 on the candidate)</h4>
          {d.candidate_stage0 === "running" && <div className="computing"><Spinner /> stage-0 prior preview running…</div>}
          {d.candidate_stage0 === "failed" && (
            <div className="error-box">The stage-0 prior preview failed: open the candidate config ({p.candidate_config_id}) to see the error and re-run it.</div>
          )}
          {d.candidate_stage0 === "none" && <div className="small muted">No prior preview yet (it is queued after the proposal is drafted).</div>}
          {d.candidate_stage0 === "ready" && (
            <>
              <ProposalChart pid={pid} proposal={p} />
              {d.checks && <ExpectationChecks report={d.checks} />}
              {d.base_checks && (
                <Collapsible title={<span className="small">Base config's prior vs expectations (for comparison)</span>}>
                  <ExpectationChecks report={d.base_checks} />
                </Collapsible>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}
