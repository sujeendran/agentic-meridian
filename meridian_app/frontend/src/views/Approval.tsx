/** Approval of a config's priors: list badge and the provenance line in the config detail. */
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { fmtTime, href } from "../lib";
import { ErrorBox } from "../ui";
import { Banner, Button, StatusBadge } from "../components";

type Approval = S["ApprovalOut"];

const VIA: Record<Approval["via"], string> = {
  user_edit: "user edit", proposal: "proposal", approval_card: "approval card", envelope: "envelope", inherited: "inherited",
};

export const approvalTitle = (a: Approval) =>
  `Priors approved by ${a.actor} via ${VIA[a.via] ?? a.via} · ${fmtTime(a.at)}${a.note ? ` · ${a.note}` : ""}`;

export function ApprovalBadge({ approval }: { approval?: Approval | null }) {
  if (!approval) return null;
  return <span className="badge ok" title={approvalTitle(approval)} data-testid="approval-badge">priors ✓</span>;
}

export function ApprovalLine({ pid, config }: { pid: string; config: S["ConfigOut"] }) {
  const qc = useQueryClient();
  const approve = useMutation({
    mutationFn: () => api.approveConfigPriors(pid, { config_id: config.id, note: "" }),
    onSuccess: (c) => {
      qc.setQueryData(["config", pid, c.id], c);
      qc.invalidateQueries({ queryKey: ["configs", pid] });
    },
  });
  const a = config.approval;
  if (!a) {
    return (
      <Banner tone="warn" testid="approval-line" actions={
        <Button size="sm" onClick={() => approve.mutate()} disabled={approve.isPending}
                title="Record your approval of this config's priors (Meridian defaults or the ones in the Priors tab) as they are">
          Approve priors as they are
        </Button>
      }>
        <b>Priors not approved.</b> Review them in the Priors tab, or approve them as they are.
        <ErrorBox error={approve.error} />
      </Banner>
    );
  }
  const exps = a.expectations.map((e) => String((e as { label?: unknown }).label ?? "")).filter(Boolean);
  return (
    <div className="kv-row small" data-testid="approval-line">
      <StatusBadge status="approved">priors approved</StatusBadge>
      <span>Priors approved by <b>{a.actor}</b> via <b>{VIA[a.via] ?? a.via}</b> · {fmtTime(a.at)}</span>
      {a.brief_version != null && <a href={href({ pid, tab: "brief" })}>brief v{a.brief_version}</a>}
      {a.proposal_id != null && (
        <a href={href({ pid, tab: "model", item: a.base_config_id ?? config.id, q: { proposal: String(a.proposal_id) } })}>proposal #{a.proposal_id}</a>
      )}
      {a.base_config_id && <span>base <a className="mono" href={href({ pid, tab: "model", item: a.base_config_id })}>{a.base_config_id}</a></span>}
      {exps.length > 0 && <span className="muted" title={exps.join("\n")}>{exps.length} expectation{exps.length > 1 ? "s" : ""} at approval</span>}
      {a.note && <span className="muted">“{a.note}”</span>}
    </div>
  );
}
