"""Prior proposal actions: propose (LLM or expectations), preview, approve, reject.

Flow (docs/S3_SPEC.md §Prior proposals): propose_priors creates a proposal; its
items are upserted onto the base config as a *candidate* config, and stage-0 runs
on the candidate (the prior preview). approve_prior_proposal turns the (possibly
edited) items into an approved config.
"""
from typing import Literal

from pydantic import BaseModel, Field

from meridian_app.api.actions import approvals
from meridian_app.api.actions.business import (active_items, brief_state, check_config_expectations,
                                               taxonomy_overrides)
from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.core.business import effective_types
from meridian_app.core.config import ModelConfig, ParamPrior
from meridian_app.core.datapkg import DataPackage
from meridian_app.core.expectations import ExpectationReport
from meridian_app.core.priors import (ExpectationsPriorSource, PriorContext, ProposalItem, VariableContext,
                                      apply_precedence, budget_note, merged_priors, natural_stats)
from meridian_app.store.models import ConfigOut, PriorProposalOut
from meridian_app.store.proposals import finish_proposal


class ProposePriorsIn(BaseModel):
    config_id: str = Field(description="Base config the proposal starts from")
    source: Literal["llm", "expectations"] = Field(
        "llm", description="llm: model knowledge + brief + expectations (background, ~30-60 s); "
                           "expectations: priors straight from ROAS bands and sign expectations (instant)")
    instructions: str = Field("", description="Extra guidance for the LLM, e.g. 'TV is the hero channel'")


class ProposalIdIn(BaseModel):
    proposal_id: int


class ListProposalsIn(BaseModel):
    config_id: str | None = Field(None, description="Only proposals based on (or candidate of) this config")


class ApproveProposalIn(BaseModel):
    proposal_id: int
    items: list[ParamPrior] | None = Field(
        None, description="Edited priors to approve instead of the proposal's items (omit to approve as proposed)")
    name: str | None = Field(None, description="Name of the approved config (default: the candidate's)")
    note: str = ""


class RejectProposalIn(BaseModel):
    proposal_id: int
    reason: str = ""


class ApproveConfigPriorsIn(BaseModel):
    config_id: str
    note: str = ""


class ProposalRow(BaseModel):
    """One proposed prior next to the base config's prior on the same (parameter, variable)."""
    parameter: str
    variable: str | None = None
    variable_name: str | None = None
    proposed: ProposalItem
    current: str = Field("", description="The base config's prior here, summarized ('' = Meridian default)")


class ProposalDetail(BaseModel):
    proposal: PriorProposalOut
    rows: list[ProposalRow] = Field(default_factory=list)
    candidate_stage0: Literal["none", "running", "ready", "failed"] = "none"
    checks: ExpectationReport | None = Field(None, description="Candidate's prior vs expectations")
    base_checks: ExpectationReport | None = Field(None, description="Base config's prior vs expectations")


# -------------------------------------------------------------------------- context


def describe_prior(p: ParamPrior) -> str:
    mean, _, lo, hi = natural_stats(p)
    fam = {"lognormal": "LogNormal", "truncated_normal": "TruncNormal", "normal": "Normal",
           "half_normal": "HalfNormal", "deterministic": "fixed"}[p.family]
    if mean is None:
        return fam
    rng = f" [{p.low:g}, {p.high:g}]" if p.family == "truncated_normal" else ""
    return f"{fam} mean {mean:.3g} (90%: {lo:.3g}–{hi:.3g}){rng}"


def prior_context(ctx: ActionContext, cfg: ConfigOut, pkg: DataPackage, instructions: str = "") -> PriorContext:
    import numpy as np
    body = cfg.body
    df = pkg.frame()
    eff = effective_types(pkg.dictionary, taxonomy_overrides(ctx))
    priors = {(p.parameter, p.variable): p for p in body.priors}
    media_param = {"roi": "roi_m", "mroi": "mroi_m", "contribution": "contribution_m",
                   "coefficient": "beta_m"}[body.media_prior_type]
    nm_param = "contribution_n" if body.non_media_treatments_prior_type == "contribution" else "gamma_n"

    def current(param: str, vid: str) -> str:
        p = priors.get((param, vid)) or priors.get((param, None))
        return describe_prior(p) if p else ""

    spends = {vid: float(df[pkg.var(vid).spend_column].sum()) for vid in body.media}
    total_spend = sum(spends.values())
    variables = []
    for vid in body.media:
        v = pkg.var(vid)
        s = df[v.spend_column].to_numpy(dtype=float)
        variables.append(VariableContext(
            id=vid, name=v.name, role="media", driver=v.driver, channel_type=eff.get(vid), unit=v.unit,
            spend=spends[vid], spend_share_pct=spends[vid] / total_spend * 100 if total_spend else None,
            active_weeks=int((s > 0).sum()), current_prior=current(media_param, vid)))
    for role, ids, param in (("non_media", body.non_media_treatments, nm_param), ("control", body.controls, "gamma_c")):
        for vid in ids:
            v = pkg.var(vid)
            x = df[v.column].to_numpy(dtype=float)
            variables.append(VariableContext(
                id=vid, name=v.name, role=role, driver=v.driver, channel_type=eff.get(vid), unit=v.unit,
                mean=float(np.nanmean(x)), min=float(np.nanmin(x)), max=float(np.nanmax(x)),
                current_prior=current(param, vid)))
    organic = list(body.organic_media)
    kpi = pkg.var(body.kpi)
    kpi_x = df[kpi.column].to_numpy(dtype=float)
    if body.revenue_per_kpi:
        rpk = pkg.var(body.revenue_per_kpi)
        total = float(np.nansum(kpi_x * df[rpk.column].to_numpy(dtype=float)))
        outcome_unit = f"revenue (KPI × {rpk.name}, {rpk.unit or 'currency'})"
    else:
        total = float(np.nansum(kpi_x))
        outcome_unit = "revenue" if body.kpi_type == "revenue" else f"KPI units ({kpi.unit or kpi.name})"
    state = brief_state(ctx)
    return PriorContext(
        config_id=cfg.id, media_prior_type=body.media_prior_type,
        non_media_prior_type=body.non_media_treatments_prior_type, non_media_baseline=body.non_media_baseline,
        kpi=kpi.name, kpi_unit=kpi.unit, outcome_unit=outcome_unit, n_weeks=int(len(df)), total_outcome=total,
        total_media_spend=total_spend, variables=variables,
        brief=state.brief.body if state.brief else None, brief_status=state.brief.status if state.brief else None,
        expectations=active_items(ctx), instructions=instructions, existing_priors=body.priors,
        organic_media=organic, organic_prior_type=body.organic_media_prior_type)


# ---------------------------------------------------------------------------- actions


@action(mode="job")
def propose_priors(ctx: ActionContext, inp: ProposePriorsIn) -> JobHandle:
    """Propose informative priors for a config, with rationale and provenance per variable.

    source=llm (default) runs in the background and weighs the client brief, the
    expectations, the data summary and model knowledge; source=expectations maps
    ROAS-band and sign expectations straight to priors. Either way the user's own
    priors and their (or the brief's) expectations win, a candidate config is
    created and its stage-0 prior preview is queued. Then ask the user to review
    the proposal (Model view) and approve it, or call approve_prior_proposal.
    Media proposals need media_prior_type roi.
    """
    pid = ctx.require_project()
    cfg = ctx.store.get_config(pid, inp.config_id)
    if cfg.body.media_prior_type != "roi":
        raise ActionError(f"prior proposals need media_prior_type 'roi' (this config uses "
                          f"{cfg.body.media_prior_type!r}); change it with update_config first")
    pkg = ctx.store.get_package(pid, cfg.package_id)
    pctx = prior_context(ctx, cfg, pkg, inp.instructions)
    state = brief_state(ctx)
    proposal = ctx.store.create_proposal(pid, cfg.id, inp.source, actor=ctx.actor, instructions=inp.instructions,
                                         brief_version=state.brief.version if state.brief else None)
    ctx.changed("proposal", proposal.id)
    if inp.source == "expectations":
        items, summary = ExpectationsPriorSource().propose(pctx)
        items, notes = apply_precedence(pctx, items)
        budget = budget_note(pctx, items)
        notes = ([budget] if budget else []) + notes
        if not items:
            ctx.store.update_proposal(proposal.id, status="failed",
                                      error="no ROAS-band or sign expectation matches this config's variables")
            raise ActionError("no ROAS-band or sign expectation matches this config's variables; "
                              "add expectations first or use source=llm")
        proposal, followup = finish_proposal(ctx.store, pid, proposal.id, items, summary, notes, actor=ctx.actor)
        ctx.changed("config", proposal.candidate_config_id)
        if followup is None:  # the candidate already has a stage-0 report
            return JobHandle(job_id=0, kind="stage0", status="succeeded",
                             result={"proposal_id": proposal.id, "candidate_config_id": proposal.candidate_config_id},
                             message=f"proposal {proposal.id} is ready; its candidate config already has a "
                                     "prior preview")
        handle = submit_job(ctx, followup["kind"], followup["payload"])
        handle.result = {"proposal_id": proposal.id, "candidate_config_id": proposal.candidate_config_id}
        handle.message = (f"proposal {proposal.id} is ready ({len(items)} priors); the stage-0 prior preview "
                          f"of candidate {proposal.candidate_config_id} runs as job {handle.job_id}")
        return handle
    handle = submit_job(ctx, "propose_priors", {"proposal_id": proposal.id,
                                                "context": pctx.model_dump(mode="json")})
    ctx.store.update_proposal(proposal.id, job_id=handle.job_id)
    handle.result = {"proposal_id": proposal.id}
    handle.message = (f"prior proposal {proposal.id} is being drafted (job {handle.job_id}); a [system] notice "
                      "follows, then the stage-0 prior preview runs on its candidate config")
    return handle


@action()
def list_prior_proposals(ctx: ActionContext, inp: ListProposalsIn) -> list[PriorProposalOut]:
    """Prior proposals, newest first (items included)."""
    return ctx.store.list_proposals(ctx.require_project(), inp.config_id)


@action()
def get_prior_proposal(ctx: ActionContext, inp: ProposalIdIn) -> ProposalDetail:
    """One proposal: each proposed prior next to the current one, and the candidate's prior
    preview checked against the expectations (once its stage-0 has run)."""
    pid = ctx.require_project()
    p = ctx.store.get_proposal(pid, inp.proposal_id)
    base = ctx.store.get_config(pid, p.config_id)
    pkg = ctx.store.get_package(pid, base.package_id)
    names = {v.id: v.name for v in pkg.dictionary}
    current = {(q.parameter, q.variable): q for q in base.body.priors}
    rows = []
    for it in p.items:
        q = current.get((it.parameter, it.variable)) or current.get((it.parameter, None))
        rows.append(ProposalRow(parameter=it.parameter, variable=it.variable,
                                variable_name=names.get(it.variable or "", it.variable), proposed=it,
                                current=describe_prior(q) if q else ""))
    detail = ProposalDetail(proposal=p, rows=rows,
                            base_checks=check_config_expectations(ctx, base) if base.stage0 else None)
    if p.candidate_config_id:
        cand = ctx.store.get_config(pid, p.candidate_config_id)
        if cand.stage0 is not None:
            detail.candidate_stage0 = "ready"
            detail.checks = check_config_expectations(ctx, cand)
        else:
            jobs = [j for j in ctx.store.list_jobs(pid, limit=200)
                    if j.kind == "stage0" and j.payload.get("config_id") == cand.id]
            if jobs:
                detail.candidate_stage0 = ("running" if jobs[0].status in ("queued", "running")
                                           else "failed" if jobs[0].status != "succeeded" else "ready")
    return detail


def _agent_approves_priors(ctx: ActionContext, inp: BaseModel) -> bool:
    """Approving priors is the user's call: check the proposal (Model view) before approving."""
    return ctx.actor == "agent"


@action(gated=_agent_approves_priors)
def approve_prior_proposal(ctx: ActionContext, inp: ApproveProposalIn) -> ConfigOut:
    """Approve a prior proposal (optionally with edited items): creates the approved config
    (base config + proposal priors) and records who approved it, with the brief version and
    expectations as provenance."""
    pid = ctx.require_project()
    p = ctx.store.get_proposal(pid, inp.proposal_id)
    if p.status not in ("ready", "approved"):
        raise ActionError(f"proposal {p.id} is {p.status}; only a ready proposal can be approved")
    base = ctx.store.get_config(pid, p.config_id)
    items = inp.items if inp.items is not None else [i.to_prior() for i in p.items]
    from meridian_app.api.actions.configs import unused_prior_errors
    if errors := unused_prior_errors(base.body, items):
        raise ActionError("; ".join(errors))
    body = base.body.model_dump()
    body["priors"] = merged_priors(base.body, items)
    edited = inp.items is not None
    cand = ctx.store.get_config(pid, p.candidate_config_id) if p.candidate_config_id else None
    body["name"] = inp.name or (cand.name if cand else f"{base.name} · priors #{p.id}") + (" (edited)" if edited else "")
    try:
        cfg = ModelConfig.model_validate(body)
    except Exception as e:  # noqa: BLE001 - a bad edit is the caller's error
        raise ActionError(f"invalid priors: {e}") from e
    out = ctx.store.add_config(pid, cfg, actor=ctx.actor, parent_id=base.id)
    approvals.record(ctx, out.id, "proposal", proposal_id=p.id, base_config_id=base.id,
                     note=inp.note or ("approved with edits" if edited else "approved as proposed"))
    ctx.store.update_proposal(p.id, status="approved", approved_config_id=out.id)
    ctx.changed("proposal", p.id)
    ctx.changed("config", out.id)
    return ctx.store.get_config(pid, out.id)


@action()
def reject_prior_proposal(ctx: ActionContext, inp: RejectProposalIn) -> PriorProposalOut:
    """Reject a proposal (it stays listed; its candidate config stays unapproved). A pending
    proposal's job is cancelled."""
    pid = ctx.require_project()
    p = ctx.store.get_proposal(pid, inp.proposal_id)
    if p.status == "approved":
        raise ActionError(f"proposal {p.id} is already approved")
    out = ctx.store.update_proposal(p.id, status="rejected", error=inp.reason or None)
    if p.status == "pending" and p.job_id and ctx.dispatcher is not None:
        ctx.dispatcher.cancel(p.job_id)  # the job's late result can't revive it (finish_proposal)
    ctx.changed("proposal", p.id)
    return out


@action(gated=_agent_approves_priors)
def approve_config_priors(ctx: ActionContext, inp: ApproveConfigPriorsIn) -> ConfigOut:
    """Approve a config's priors as they are (e.g. Meridian defaults, or the user's own edits)."""
    pid = ctx.require_project()
    cfg = ctx.store.get_config(pid, inp.config_id)
    approvals.record(ctx, cfg.id, "approval_card" if ctx.actor == "agent" else "user_edit",
                     note=inp.note or "approved as is")
    return ctx.store.get_config(pid, cfg.id)
