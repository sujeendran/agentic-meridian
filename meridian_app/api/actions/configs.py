"""Model config actions. Configs are immutable: every edit creates a child config."""
import typing

from pydantic import BaseModel, Field, ValidationError, create_model

from meridian_app.api.actions.data import require_usable
from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.core import compiler
from meridian_app.core.config import (
    Holdout,
    ModelConfig,
    ParamPrior,
    Sampler,
    TimeEffect,
)
from meridian_app.core.datapkg import DataPackage
from meridian_app.store.models import ConfigOut

_FIXED = {"schema_version", "package_id", "priors", "name"}  # not editable via update_config

ConfigChanges = create_model(
    "ConfigChanges",
    __doc__="ModelConfig fields to change; omitted fields keep their current value.",
    **{n: (f.annotation | None, Field(None, description=f.description))
       for n, f in ModelConfig.model_fields.items() if n not in _FIXED})


class ConfigBrief(BaseModel):
    id: str
    name: str
    parent_id: str | None = None
    package_id: str
    stage0_ok: bool | None = None  # None = stage-0 not run
    priors_approved: str | None = None  # how its priors were approved (None = not approved)


class CreateConfigIn(BaseModel):
    package_id: str
    name: str
    base_config_id: str | None = Field(
        None, description="Copy this config (re-targeted to the package) instead of the defaults")


class ConfigIdIn(BaseModel):
    config_id: str


class UpdateConfigIn(BaseModel):
    config_id: str
    name: str | None = Field(None, description="Name of the new config (default: keep)")
    changes: ConfigChanges = Field(default_factory=ConfigChanges)


class SetPriorsIn(BaseModel):
    config_id: str
    priors: list[ParamPrior]
    replace: bool = Field(False, description="Replace all priors instead of upserting by "
                                             "(parameter, variable)")


class ConfigValidation(BaseModel):
    config_id: str
    ok: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def config_brief(c: ConfigOut) -> ConfigBrief:
    return ConfigBrief(id=c.id, name=c.name, parent_id=c.parent_id, package_id=c.package_id,
                       stage0_ok=c.stage0.get("ok") if c.stage0 else None,
                       priors_approved=c.approval.via if c.approval else None)


def _validation_message(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, x['loc'])) or 'config'}: {x['msg']}" for x in e.errors())


def _model_config(body: dict) -> ModelConfig:
    try:
        return ModelConfig.model_validate(body)
    except ValidationError as e:
        raise ActionError(f"invalid config: {_validation_message(e)}") from e


def _child(ctx: ActionContext, parent: ConfigOut, body: dict, *, inherit: bool = True) -> ConfigOut:
    from meridian_app.api.actions import approvals
    out = ctx.store.add_config(ctx.require_project(), _model_config(body), actor=ctx.actor,
                               parent_id=parent.id)
    if inherit:
        out = approvals.inherit(ctx, parent, out)
    ctx.changed("config", out.id)
    return out


def default_body(pkg: DataPackage, name: str) -> dict:
    """The default config for a package: every variable in its role, Meridian priors."""
    ids = {role: [v.id for v in pkg.by_role(role)]
           for role in ("kpi", "revenue_per_kpi", "media", "non_media", "control")}
    if not ids["kpi"]:
        raise ActionError(f"package {pkg.meta.id} has no kpi variable")
    rpk = ids["revenue_per_kpi"][0] if ids["revenue_per_kpi"] else None
    # revenue only when there is no revenue_per_kpi and the KPI itself is money
    revenue = rpk is None and compiler.is_currency_unit(pkg.var(ids["kpi"][0]).unit)
    return dict(name=name, package_id=pkg.meta.id, kpi=ids["kpi"][0], revenue_per_kpi=rpk,
                kpi_type="revenue" if revenue else "non_revenue", media=ids["media"],
                non_media_treatments=ids["non_media"], controls=ids["control"],
                time_effect=TimeEffect(mode="aks"), max_lag=8, holdout=Holdout(), priors=[],
                sampler=Sampler.preset("quick"), seed=0)


def _retarget(base: ModelConfig, pkg: DataPackage, name: str,
              base_pkg: DataPackage | None = None) -> dict:
    """Base config moved onto another package.

    A variable keeps its id when the target has it in the same role. Otherwise it
    maps by business driver (pooled "LINEAR TV" <-> "LINEAR TV_Year 1/2"), so a
    copy between the pooled and year-split packages keeps its media and promo
    variables; each mapped variable inherits the source variable's priors.
    """
    target = {v.id: v for v in pkg.dictionary}
    by_driver: dict[tuple[str, str], list[str]] = {}
    for v in pkg.dictionary:
        if v.driver:
            by_driver.setdefault((v.role, v.driver), []).append(v.id)
    source = {v.id: v for v in base_pkg.dictionary} if base_pkg else {}
    body = default_body(pkg, name)
    mapped: dict[str, list[str]] = {}  # source id -> target ids

    def remap(ids: list[str], r: str) -> list[str]:
        out: list[str] = []
        for i in ids:
            if i in target and target[i].role == r:
                targets = [i]
            elif i in source and source[i].driver:
                targets = by_driver.get((r, source[i].driver), [])
            else:
                targets = []
            mapped[i] = targets
            out += [t for t in targets if t not in out]
        return out
    media, nm, ctrl = (remap(base.media, "media"), remap(base.non_media_treatments, "non_media"),
                       remap(base.controls, "control"))
    priors, seen = [], set()
    for p in base.model_dump()["priors"]:
        for var in ([None] if p["variable"] is None else mapped.get(p["variable"], [])):
            if (p["parameter"], var) not in seen:  # several sources -> one target: first wins
                seen.add((p["parameter"], var))
                priors.append({**p, "variable": var})
    out = base.model_dump()
    out.update(name=name, package_id=pkg.meta.id, media=media, non_media_treatments=nm,
               controls=ctrl, priors=priors)
    if base.kpi not in target or target[base.kpi].role != "kpi":
        out["kpi"] = body["kpi"]
    if base.revenue_per_kpi and (base.revenue_per_kpi not in target
                                 or target[base.revenue_per_kpi].role != "revenue_per_kpi"):
        out["revenue_per_kpi"] = body["revenue_per_kpi"]
    return out


def check_config(ctx: ActionContext, cfg: ConfigOut) -> ConfigValidation:
    """Package validation errors + compiler.validate_config + stage-0 status warnings."""
    pkg = ctx.store.get_package(ctx.require_project(), cfg.package_id)
    errors = [f"package {pkg.meta.id}: {i.message}" for i in pkg.validation.issues
              if i.severity == "error"]
    warnings = []
    try:
        errors += compiler.validate_config(cfg.body, pkg)
    except NotImplementedError:
        warnings.append("compiler checks unavailable (not implemented yet)")
    if cfg.stage0 is None:
        warnings.append("stage-0 has not run for this config")
    elif not cfg.stage0.get("ok"):
        warnings.append("the last stage-0 report has errors or EDA FAIL findings")
    return ConfigValidation(config_id=cfg.id, ok=not errors, errors=errors, warnings=warnings)


@action()
def create_config(ctx: ActionContext, inp: CreateConfigIn) -> ConfigOut:
    """Create a model config for a data package.

    Defaults: every media, non-media and control variable of the package; AKS
    knots; max_lag 8; no holdout; Meridian's default priors; quick sampler; seed 0;
    kpi_type non_revenue unless there is no revenue_per_kpi and the KPI unit is a currency.
    With base_config_id, copies that config onto the package instead.
    """
    pid = ctx.require_project()
    pkg = ctx.store.get_package(pid, inp.package_id)
    require_usable(ctx, inp.package_id)
    parent = None
    if inp.base_config_id:
        parent = ctx.store.get_config(pid, inp.base_config_id)
        try:
            base_pkg = ctx.store.get_package(pid, parent.body.package_id)
        except KeyError:
            base_pkg = None
        body = _retarget(parent.body, pkg, inp.name, base_pkg)
    else:
        body = default_body(pkg, inp.name)
    out = ctx.store.add_config(pid, _model_config(body), actor=ctx.actor,
                               parent_id=parent.id if parent else None)
    if parent is not None:
        from meridian_app.api.actions import approvals
        out = approvals.inherit(ctx, parent, out, retargeted=parent.package_id != out.package_id)
    ctx.changed("config", out.id)
    return out


@action()
def get_config(ctx: ActionContext, inp: ConfigIdIn) -> ConfigOut:
    """Get a config: full ModelConfig body and the latest stage-0 report."""
    return ctx.store.get_config(ctx.require_project(), inp.config_id)


@action()
def list_configs(ctx: ActionContext) -> list[ConfigOut]:
    """List the project's configs, newest first."""
    return ctx.store.list_configs(ctx.require_project())


@action()
def update_config(ctx: ActionContext, inp: UpdateConfigIn) -> ConfigOut:
    """Change config fields (not priors or package). Creates and returns a new child config.

    Only the fields set in `changes` change; inside sampler, time_effect and holdout,
    only the sub-fields given change. Use set_priors for priors.
    """
    old = ctx.store.get_config(ctx.require_project(), inp.config_id)
    changes = {k: v for k, v in inp.changes.model_dump(exclude_unset=True).items()
               if v is not None or type(None) in typing.get_args(ModelConfig.model_fields[k].annotation)}
    body = old.body.model_dump()
    for k, v in changes.items():  # sub-models (sampler, time_effect, holdout) merge field by field
        body[k] = {**body[k], **v} if isinstance(v, dict) and isinstance(body.get(k), dict) else v
    body["name"] = inp.name or old.name
    return _child(ctx, old, body)


def _new_priors(old: ConfigOut, inp: SetPriorsIn) -> list[ParamPrior]:
    priors = {} if inp.replace else {(p.parameter, p.variable): p for p in old.body.priors}
    for p in inp.priors:
        priors[(p.parameter, p.variable)] = p
    return list(priors.values())


def unused_prior_errors(cfg, priors) -> list[str]:
    """Priors for a parameter the config's prior types make unused (Meridian would ignore them),
    each with the parameter to use instead."""
    out = []
    for param in dict.fromkeys(p.parameter for p in priors):
        if (instead := compiler.used_prior_param(cfg, param)) is not None:
            share = (" (a share of the outcome as a fraction: 0.05 = 5%)"
                     if instead.startswith("contribution") else "")
            out.append(f"{param} is not used by this config: its prior type for these variables makes "
                       f"Meridian read {instead}{share}; set {instead} instead, or change the prior type first")
    return out


def prior_body_error(old: ConfigOut, priors: list[ParamPrior]) -> str | None:
    """Why a config with these priors would be invalid (e.g. mixed families for one parameter)."""
    try:
        ModelConfig.model_validate({**old.body.model_dump(), "priors": [p.model_dump() for p in priors]})
    except ValidationError as e:
        return "; ".join(err["msg"].removeprefix("Value error, ") for err in e.errors())
    return None


def prior_change_gate(ctx: ActionContext, inp: SetPriorsIn) -> bool:
    """Prior changes outside the approved envelope (mean ±25%, sd ×0.5–2 around the last
    approved priors), or on a config whose priors were never approved, need your approval."""
    if ctx.actor != "agent":
        return False
    from meridian_app.api.actions import approvals
    old = ctx.store.get_config(ctx.require_project(), inp.config_id)
    if unused_prior_errors(old.body, inp.priors) or prior_body_error(old, _new_priors(old, inp)):
        return False  # refused at once (set_priors raises), no card for a change that can't apply
    base, violations = approvals.envelope_check(ctx, old.id, _new_priors(old, inp))
    return base is None or bool(violations)


@action(gated=prior_change_gate)
def set_priors(ctx: ActionContext, inp: SetPriorsIn) -> ConfigOut:
    """Set priors on a config, creating and returning a new child config.

    Upserts by (parameter, variable); variable=null sets the default for every
    variable of that parameter. replace=true drops all existing priors first.
    Changes inside the approved envelope run at once; others ask the user first.
    For informative priors from the brief and expectations, use propose_priors.
    """
    from meridian_app.api.actions import approvals
    old = ctx.store.get_config(ctx.require_project(), inp.config_id)
    if errors := unused_prior_errors(old.body, inp.priors):
        raise ActionError("; ".join(errors))
    new = _new_priors(old, inp)
    if error := prior_body_error(old, new):
        raise ActionError(error)
    body = {**old.body.model_dump(), "priors": [p.model_dump() for p in new]}
    out = _child(ctx, old, body, inherit=False)
    if ctx.actor == "user":
        approvals.record(ctx, out.id, "user_edit", base_config_id=old.id, note="priors edited by the user")
    elif ctx.confirmed:
        approvals.record(ctx, out.id, "approval_card", base_config_id=old.id, note="agent change approved on a card")
    else:
        base, violations = approvals.envelope_check(ctx, old.id, new)
        if base is not None and not violations:
            approvals.record(ctx, out.id, "envelope", base_config_id=base.id,
                             note=f"agent change inside the envelope of {base.id}")
    return ctx.store.get_config(ctx.require_project(), out.id)


@action()
def validate_config(ctx: ActionContext, inp: ConfigIdIn) -> ConfigValidation:
    """Check a config against its data package without building the model (instant)."""
    return check_config(ctx, ctx.store.get_config(ctx.require_project(), inp.config_id))


@action(mode="job")
def run_stage0(ctx: ActionContext, inp: ConfigIdIn) -> JobHandle:
    """Run stage-0 (build, EDA, prior sampling; no MCMC) as a background CPU job."""
    pid = ctx.require_project()
    cfg = ctx.store.get_config(pid, inp.config_id)
    pkg = ctx.store.get_package(pid, cfg.package_id)
    return submit_job(ctx, "stage0", {"config": cfg.body.model_dump(mode="json"),
                                      "config_id": cfg.id, "package_path": pkg.path})
