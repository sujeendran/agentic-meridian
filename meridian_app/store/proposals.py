"""Finishing a prior proposal: store its items, build the candidate config, queue its preview.

Shared by the propose_priors action (instant expectations source) and the
propose_priors job's finalize (LLM source). Docs: docs/S3_SPEC.md §Prior proposals.
"""
from meridian_app.core.config import ModelConfig
from meridian_app.core.priors import ProposalItem, merged_priors
from meridian_app.store.models import Actor, PriorProposalOut


def stage0_job(store, project_id: str, config_id: str) -> dict:
    """{kind, payload} for a stage-0 job on a config (dispatcher follow-up format)."""
    cfg = store.get_config(project_id, config_id)
    pkg = store.get_package(project_id, cfg.package_id)
    return {"kind": "stage0", "payload": {"config": cfg.body.model_dump(mode="json"),
                                          "config_id": cfg.id, "package_path": pkg.path}}


def finish_proposal(store, project_id: str, proposal_id: int, items: list[ProposalItem], summary: str,
                    notes: list[str], *, actor: Actor) -> tuple[PriorProposalOut, dict | None]:
    """Save items + candidate config; returns the proposal and the preview job to queue (or None)."""
    proposal = store.get_proposal(project_id, proposal_id)
    if proposal.status in ("rejected", "approved"):  # decided while the job ran: keep the decision
        return store.update_proposal(proposal_id, items=[i.model_dump(mode="json") for i in items],
                                     summary=summary, notes=notes), None
    base = store.get_config(project_id, proposal.config_id)
    body = base.body.model_dump()
    body["priors"] = merged_priors(base.body, [i.to_prior() for i in items])
    body["name"] = f"{base.name} · priors #{proposal_id}"
    candidate = store.add_config(project_id, ModelConfig.model_validate(body), actor=actor, parent_id=base.id)
    proposal = store.update_proposal(
        proposal_id, status="ready", items=[i.model_dump(mode="json") for i in items], summary=summary,
        notes=notes, candidate_config_id=candidate.id, error=None)
    followup = None if candidate.stage0 is not None else stage0_job(store, project_id, candidate.id)
    return proposal, followup

