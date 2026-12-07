/** Model tab: propose priors for a config (LLM or expectations), list proposals, open one. */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { fmtTime, useProposals } from "../lib";
import { Badge, ErrorBox, Panel } from "../ui";
import { JobNotice } from "./Jobs";
import { ProposalDetailView } from "./ProposalDetail";

type Source = S["ProposePriorsIn"]["source"];
const SOURCES: { id: Source; label: string }[] = [
  { id: "llm", label: "LLM + brief + expectations (~1 min, background)" },
  { id: "expectations", label: "From ROAS-band and sign expectations (instant)" },
];

export function ProposalsPanel({ pid, config, selected, onSelect }: {
  pid: string; config: S["ConfigOut"]; selected?: number; onSelect: (id: number) => void;
}) {
  const qc = useQueryClient();
  const list = useProposals(pid, config.id);
  const [source, setSource] = useState<Source>("llm");
  const [instructions, setInstructions] = useState("");
  const [handle, setHandle] = useState<S["JobHandle"] | null>(null);
  const propose = useMutation({
    mutationFn: () => api.proposePriors(pid, { config_id: config.id, source, instructions }),
    onSuccess: (h) => {
      setHandle(h);
      qc.invalidateQueries({ queryKey: ["proposals", pid] });
      const id = (h.result as { proposal_id?: number } | null)?.proposal_id;
      if (id != null) onSelect(id);
    },
    // a failed proposal is still recorded
    onError: () => qc.invalidateQueries({ queryKey: ["proposals", pid] }),
  });
  const proposals = list.data ?? [];
  const open = selected ?? proposals.find((p) => p.status === "pending" || p.status === "ready")?.id;
  const roi = config.body.media_prior_type === "roi";

  return (
    <Panel title="Prior proposals" className="proposals">
      <form className="stack tight" onSubmit={(e) => { e.preventDefault(); propose.mutate(); }}>
        <div className="row gap wrap">
          <label className="inline small">Source
            <select value={source} onChange={(e) => setSource(e.target.value as Source)}>
              {SOURCES.map((s) => <option key={s.id} value={s.id}>{s.label}</option>)}
            </select>
          </label>
          <span className="grow" />
          <button className="primary" type="submit" disabled={propose.isPending || !roi}
                  title={roi ? "Propose informative priors for this config" : "Proposals need media_prior_type roi"}>
            {propose.isPending ? "Proposing…" : "Propose priors"}
          </button>
        </div>
        {source === "llm" && (
          <textarea rows={2} value={instructions} onChange={(e) => setInstructions(e.target.value)}
                    placeholder="Instructions for the LLM (optional), e.g. “TV is the hero channel; search ROAS is inflated by brand terms”" />
        )}
        {!roi && <div className="small warn-text">Prior proposals need media prior type “roi” (this config uses “{config.body.media_prior_type}”). Change it in the config editor first.</div>}
        <div className="small muted">
          Your own priors on this config are kept; your and the brief's ROAS-band and sign expectations override the source. The proposal
          becomes a candidate config with a stage-0 prior preview; nothing changes until you approve.
        </div>
      </form>
      <ErrorBox error={propose.error || list.error} />
      {handle && (handle.job_id > 0
        ? <JobNotice pid={pid} handle={handle} onClose={() => setHandle(null)} />
        : <div className="flash small">{handle.message} <button className="link" onClick={() => setHandle(null)}>dismiss</button></div>)}
      {handle?.message && handle.job_id > 0 && <div className="small muted">{handle.message}</div>}
      {proposals.length > 0 && (
        <table className="grid dense clickable" data-testid="proposal-list">
          <thead><tr><th>#</th><th>Status</th><th>Source</th><th>By</th><th className="num">Items</th><th>Created</th><th>Role</th></tr></thead>
          <tbody>
            {proposals.map((p) => (
              <tr key={p.id} className={p.id === open ? "selected" : ""} onClick={() => onSelect(p.id)}>
                <td><button type="button" className="link mono" onClick={(e) => { e.stopPropagation(); onSelect(p.id); }}
                            aria-current={p.id === open ? "true" : undefined}>#{p.id}</button></td>
                <td><Badge status={p.status} /></td>
                <td>{p.source === "llm" ? "LLM" : "expectations"}</td>
                <td>{p.created_by}</td>
                <td className="num">{p.items.length}</td>
                <td>{fmtTime(p.created_at)}</td>
                <td className="small muted">{p.config_id === config.id ? "based on this config" : "this config is its candidate"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {open != null && <div className="proposal-open"><ProposalDetailView key={open} pid={pid} id={open} /></div>}
    </Panel>
  );
}
