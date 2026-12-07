"""Approvals of config priors and the approved-prior envelope (docs/S3_SPEC.md).

A config's priors are approved when the user edited or approved them, approved
the agent's change on a card, or the agent's change stayed inside the envelope
around an approved ancestor. Children that keep their parent's priors inherit
the approval.
"""
from meridian_app.api.registry import ActionContext
from meridian_app.core.business import load_company_defaults
from meridian_app.core.config import ParamPrior
from meridian_app.core.priors import changed_priors, envelope_violations
from meridian_app.store.models import ApprovalOut, ConfigOut

MAX_DEPTH = 100


def approved_ancestor(ctx: ActionContext, config_id: str) -> ConfigOut | None:
    """The config itself or its nearest ancestor (by parent_id) with approved priors."""
    pid = ctx.require_project()
    seen: set[str] = set()
    cid: str | None = config_id
    while cid and cid not in seen and len(seen) < MAX_DEPTH:
        seen.add(cid)
        try:
            cfg = ctx.store.get_config(pid, cid)
        except KeyError:
            return None
        if cfg.approval is not None:
            return cfg
        cid = cfg.parent_id
    return None


def envelope_check(ctx: ActionContext, config_id: str, new: list[ParamPrior]) -> tuple[ConfigOut | None, list[str]]:
    """(approved base, violations): violations empty = `new` is inside the envelope."""
    from meridian_app import settings
    base = approved_ancestor(ctx, config_id)
    if base is None:
        return None, ["no approved priors on this config or its ancestors"]
    env = load_company_defaults(settings.var_dir() / "company_defaults.json").envelope
    return base, envelope_violations(base.body.priors, new, env)


def snapshot(ctx: ActionContext) -> tuple[int | None, list[dict]]:
    """(approved or latest brief version, active expectations summary) at approval time."""
    from meridian_app.api.actions.business import project_expectations
    from meridian_app.core.business import describe
    pid = ctx.require_project()
    briefs = ctx.store.list_briefs(pid)
    approved = next((b.version for b in briefs if b.status == "approved"), None)
    version = approved if approved is not None else (briefs[0].version if briefs else None)
    exps = [{"id": e.id, "label": e.statement or describe(e), "source": e.source, "severity": e.severity}
            for e in project_expectations(ctx)]
    return version, exps


def record(ctx: ActionContext, config_id: str, via: str, *, proposal_id: int | None = None,
           base_config_id: str | None = None, note: str = "") -> ApprovalOut:
    brief_version, exps = snapshot(ctx)
    # the user approves directly (UI) or through a card; an envelope approval is the agent's
    actor = "user" if ctx.actor == "user" or ctx.confirmed else ctx.actor
    out = ctx.store.add_approval(ctx.require_project(), config_id, actor=actor, via=via, proposal_id=proposal_id,
                                 base_config_id=base_config_id, brief_version=brief_version,
                                 expectations=exps, note=note)
    ctx.changed("config", config_id)
    return out


def inherit(ctx: ActionContext, parent: ConfigOut, child: ConfigOut, *, retargeted: bool = False) -> ConfigOut:
    """Record an inherited approval when the child keeps the approved parent's priors."""
    if parent.approval is None or child.approval is not None or child.id == parent.id:
        return child
    if not retargeted and changed_priors(parent.body.priors, child.body.priors):
        return child
    note = f"priors carried over from {parent.id}" + (" (re-targeted to another package)" if retargeted else "")
    approval = ctx.store.add_approval(ctx.require_project(), child.id, actor=parent.approval.actor,
                                      via="inherited", proposal_id=parent.approval.proposal_id,
                                      base_config_id=parent.id, brief_version=parent.approval.brief_version,
                                      expectations=parent.approval.expectations, note=note)
    return child.model_copy(update={"approval": approval})
