"""Business knowledge actions: company defaults, client brief, expectations, taxonomy, checks.

Docs: docs/S3_SPEC.md. Agent writes to expectations and brief approvals are
gated (an approval card); the user's UI calls run directly.
"""
from typing import Literal

from pydantic import BaseModel, Field

from meridian_app import settings
from meridian_app.api.actions.runs import project_run
from meridian_app.api.registry import ActionContext, ActionError, action
from meridian_app.core import business
from meridian_app.core.business import (ChannelTypeDef, ClientBrief, CompanyDefaults, Expectation,
                                        TaxonomyEntry, effective_types)
from meridian_app.core.config import ModelConfig
from meridian_app.core.datapkg import DataPackage
from meridian_app.core.expectations import (ExpectationReport, VarInfo, evaluate, evidence_from_scorecard,
                                            evidence_from_stage0)
from meridian_app.store.models import BriefOut, ConfigOut, ExpectationOut


def defaults_path():
    return settings.var_dir() / "company_defaults.json"


def company_defaults() -> CompanyDefaults:
    return business.load_company_defaults(defaults_path())


# -------------------------------------------------------------------- company defaults


@action(scope="global")
def get_company_defaults(ctx: ActionContext) -> CompanyDefaults:
    """Company-wide defaults: default expectations (copied into new projects), the channel-type
    vocabulary and the prior envelope (how far the agent may move approved priors unasked)."""
    return company_defaults()


@action(scope="global", agent=False)
def save_company_defaults(ctx: ActionContext, inp: CompanyDefaults) -> CompanyDefaults:
    """Replace the company defaults (Settings page). Existing projects keep their copies."""
    from datetime import datetime, timezone
    out = inp.model_copy(update={"updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    business.save_company_defaults(defaults_path(), out)
    return out


# ----------------------------------------------------------------------------- brief


class BriefState(BaseModel):
    brief: BriefOut | None = Field(None, description="Current (latest) version; null = none yet")
    approved_version: int | None = Field(None, description="Latest approved version, if any")
    versions: int = 0
    suggested: ClientBrief | None = Field(None, description="Prefill from the project and data "
                                                            "when there is no brief yet")


class SaveBriefIn(BaseModel):
    brief: ClientBrief
    approve: bool = Field(False, description="Save as approved (the agent's approval needs the user)")


class ApproveBriefIn(BaseModel):
    version: int | None = Field(None, description="Version to approve; default the latest")


def latest_package(ctx: ActionContext) -> DataPackage | None:
    pid = ctx.require_project()
    statuses = ctx.store.package_statuses(pid)
    metas = [m for m in ctx.store.list_packages(pid)
             if statuses.get(m.id) is None or statuses[m.id].status == "approved"]
    return ctx.store.get_package(pid, metas[0].id) if metas else None


def _suggested_brief(ctx: ActionContext) -> ClientBrief:
    pid = ctx.require_project()
    project = ctx.store.get_project(pid)
    b = ClientBrief(client=project.client, brand=project.brand, notes=project.description)
    pkg = latest_package(ctx)
    if pkg is not None:
        m = pkg.meta
        b.modeling_window = f"{m.start} to {m.end} ({m.n_times} weeks)" if m.start else ""
        kpi = pkg.by_role("kpi")
        rpk = pkg.by_role("revenue_per_kpi")
        if kpi:
            b.kpi_definition = f"{kpi[0].name} ({kpi[0].unit or 'units'})" + (
                f"; revenue = KPI × {rpk[0].name} ({rpk[0].unit})" if rpk else "")
    return b


def brief_state(ctx: ActionContext) -> BriefState:
    pid = ctx.require_project()
    versions = ctx.store.list_briefs(pid)
    approved = next((b.version for b in versions if b.status == "approved"), None)
    return BriefState(brief=versions[0] if versions else None, approved_version=approved,
                      versions=len(versions), suggested=None if versions else _suggested_brief(ctx))


@action()
def get_brief(ctx: ActionContext) -> BriefState:
    """The client brief: current version, its status (draft/approved) and the approved version."""
    return brief_state(ctx)


def _agent_approves_brief(ctx: ActionContext, inp: SaveBriefIn) -> bool:
    """Approving the client brief is the user's call."""
    return ctx.actor == "agent" and inp.approve


@action(gated=_agent_approves_brief)
def save_brief(ctx: ActionContext, inp: SaveBriefIn) -> BriefOut:
    """Save the client brief as a new version (a draft unless approve=true).

    Always send the whole brief (fields left out are cleared). Fill it from the
    chat, the data and general knowledge; mark guesses as such in notes. The user
    reviews and approves it in the Brief view.
    """
    out = ctx.store.save_brief(ctx.require_project(), inp.brief, actor=ctx.actor, approve=inp.approve)
    ctx.changed("brief", out.version)
    return out


def _agent_confirms_brief(ctx: ActionContext, inp: ApproveBriefIn) -> bool:
    """Approving the client brief is the user's call."""
    return ctx.actor == "agent"


@action(gated=_agent_confirms_brief)
def approve_brief(ctx: ActionContext, inp: ApproveBriefIn) -> BriefOut:
    """Approve a brief version (default the latest)."""
    pid = ctx.require_project()
    version = inp.version
    if version is None:
        cur = ctx.store.get_brief(pid)
        if cur is None:
            raise ActionError("there is no brief to approve yet")
        version = cur.version
    out = ctx.store.approve_brief(pid, version, actor=ctx.actor)
    ctx.changed("brief", out.version)
    return out


# ---------------------------------------------------------------------- expectations


class ListExpectationsIn(BaseModel):
    include_inactive: bool = Field(False, description="Also list removed (archived) expectations")


class AddExpectationsIn(BaseModel):
    items: list[Expectation] = Field(min_length=1)


class UpdateExpectationIn(BaseModel):
    id: int
    expectation: Expectation = Field(description="The full new expectation (replaces the old one)")
    active: bool | None = Field(None, description="Set to true to restore a removed expectation")


class RemoveExpectationsIn(BaseModel):
    ids: list[int] = Field(min_length=1)


def project_expectations(ctx: ActionContext, include_inactive: bool = False) -> list[ExpectationOut]:
    """The project's expectations; company defaults are copied in on first use."""
    pid = ctx.require_project()
    if ctx.store.seed_expectations(pid, company_defaults().expectations):
        ctx.changed("expectations")
    return ctx.store.list_expectations(pid, include_inactive=include_inactive)


@action()
def list_expectations(ctx: ActionContext, inp: ListExpectationsIn) -> list[ExpectationOut]:
    """The project's expectations: testable statements about fit and business results
    (ROAS ranges and order, contribution bands, effect signs, fit and convergence targets)."""
    return project_expectations(ctx, inp.include_inactive)


def _agent_writes_expectations(ctx: ActionContext, inp: BaseModel) -> bool:
    """Expectations the agent writes need your confirmation: check the rows read your words right
    (edit them if not)."""
    return ctx.actor == "agent"


@action(gated=_agent_writes_expectations)
def add_expectations(ctx: ActionContext, inp: AddExpectationsIn) -> list[ExpectationOut]:
    """Add expectations, e.g. from what the user said ("TV ROAS 1.5-4 and above display",
    "baseline around 60%"). Keep the user's words in `statement`; source "user" for what the
    user said, "brief" for brief facts, "llm" for your own suggestions. Targets: variable ids,
    drivers or channel types from get_taxonomy. The user confirms the rows on a card; don't
    also ask in text."""
    project_expectations(ctx)  # seed defaults first, so ids stay in creation order
    out = ctx.store.add_expectations(ctx.require_project(), inp.items, actor=ctx.actor)
    ctx.changed("expectations")
    return out


@action(gated=_agent_writes_expectations)
def update_expectation(ctx: ActionContext, inp: UpdateExpectationIn) -> ExpectationOut:
    """Replace one expectation (send the full expectation)."""
    out = ctx.store.update_expectation(ctx.require_project(), inp.id, inp.expectation, active=inp.active)
    ctx.changed("expectations")
    return out


@action(gated=_agent_writes_expectations)
def remove_expectations(ctx: ActionContext, inp: RemoveExpectationsIn) -> list[ExpectationOut]:
    """Remove (archive) expectations; they stop counting in checks and proposals."""
    out = ctx.store.set_expectations_active(ctx.require_project(), inp.ids, False)
    ctx.changed("expectations")
    return out


@action(agent=False)
def restore_company_defaults(ctx: ActionContext) -> list[ExpectationOut]:
    """Re-add company-default expectations missing from the project (restores archived ones)."""
    pid = ctx.require_project()
    existing = project_expectations(ctx, include_inactive=True)
    by_identity = {e.identity(): e for e in existing}
    restore, add = [], []
    for d in company_defaults().expectations:
        hit = by_identity.get(d.identity())
        if hit is None:
            add.append(d)
        elif not hit.active:
            restore.append(hit.id)
    if restore:
        ctx.store.set_expectations_active(pid, restore, True)
    if add:
        ctx.store.add_expectations(pid, add, actor=ctx.actor)
    ctx.changed("expectations")
    return ctx.store.list_expectations(pid)


# -------------------------------------------------------------------------- taxonomy


class TaxonomyRow(BaseModel):
    variable: str
    name: str
    role: str
    driver: str | None = None
    dictionary_type: str | None = None
    channel_type: str | None = Field(None, description="Effective type (overrides applied)")
    override: Literal["variable", "driver"] | None = None


class TaxonomyOut(BaseModel):
    package_id: str | None = None
    rows: list[TaxonomyRow] = Field(default_factory=list)
    overrides: list[TaxonomyEntry] = Field(default_factory=list)
    channel_types: list[ChannelTypeDef] = Field(default_factory=list)


class GetTaxonomyIn(BaseModel):
    package_id: str | None = Field(None, description="Default: the newest package")


class SetChannelTypesIn(BaseModel):
    items: list[TaxonomyEntry] = Field(min_length=1, description="key = variable id or driver; "
                                       "channel_type '' removes the override")


def taxonomy_overrides(ctx: ActionContext) -> list[TaxonomyEntry]:
    data = ctx.store.get_project_settings(ctx.require_project())
    return [TaxonomyEntry.model_validate(t) for t in data.get("taxonomy", [])]


MODEL_ROLES = ("media", "non_media", "control")


@action()
def get_taxonomy(ctx: ActionContext, inp: GetTaxonomyIn) -> TaxonomyOut:
    """Channel type per media, non-media and control variable (dictionary type plus the
    project's overrides), and the channel-type vocabulary."""
    pid = ctx.require_project()
    pkg = ctx.store.get_package(pid, inp.package_id) if inp.package_id else latest_package(ctx)
    overrides = taxonomy_overrides(ctx)
    out = TaxonomyOut(overrides=overrides, channel_types=company_defaults().channel_types)
    if pkg is None:
        return out
    eff = effective_types(pkg.dictionary, overrides)
    by_key = {o.key for o in overrides if o.channel_type}
    out.package_id = pkg.meta.id
    out.rows = [TaxonomyRow(variable=v.id, name=v.name, role=v.role, driver=v.driver,
                            dictionary_type=v.channel_type, channel_type=eff[v.id],
                            override="variable" if v.id in by_key else
                            ("driver" if v.driver and v.driver in by_key else None))
                for v in pkg.dictionary if v.role in MODEL_ROLES]
    return out


@action()
def set_channel_types(ctx: ActionContext, inp: SetChannelTypesIn) -> TaxonomyOut:
    """Override channel types (by variable id or by driver, which covers every year split).
    Types are used by type-level expectations and prior proposals; packages don't change."""
    known = {t.id for t in company_defaults().channel_types}
    current = {o.key: o.channel_type for o in taxonomy_overrides(ctx)}
    for item in inp.items:
        if item.channel_type and item.channel_type not in known:
            raise ActionError(f"unknown channel type {item.channel_type!r}; known: {', '.join(sorted(known))}")
        if item.channel_type:
            current[item.key] = item.channel_type
        else:
            current.pop(item.key, None)
    ctx.store.update_project_settings(ctx.require_project(),
                                      taxonomy=[{"key": k, "channel_type": v} for k, v in current.items()])
    ctx.changed("taxonomy")
    return get_taxonomy(ctx, GetTaxonomyIn())


# ----------------------------------------------------------------------------- checks


class CheckExpectationsIn(BaseModel):
    config_id: str | None = Field(None, description="Check the prior (the config's stage-0 report)")
    run_id: int | None = Field(None, description="Check the posterior (the run's scorecard)")


def var_infos(ctx: ActionContext, cfg: ModelConfig, pkg: DataPackage) -> list[VarInfo]:
    eff = effective_types(pkg.dictionary, taxonomy_overrides(ctx))
    out = []
    for role, ids in (("media", cfg.media), ("non_media", cfg.non_media_treatments), ("control", cfg.controls),
                      ("organic_media", cfg.organic_media)):
        for vid in ids:
            v = pkg.var(vid)
            out.append(VarInfo(id=vid, name=v.name, role=role, driver=v.driver, channel_type=eff.get(vid)))
    return out


def active_items(ctx: ActionContext) -> list[tuple[int, Expectation]]:
    return [(e.id, Expectation.model_validate(e.model_dump(include=set(Expectation.model_fields))))
            for e in project_expectations(ctx)]


def check_config_expectations(ctx: ActionContext, cfg: ConfigOut) -> ExpectationReport:
    pid = ctx.require_project()
    pkg = ctx.store.get_package(pid, cfg.package_id)
    if cfg.stage0 is None:
        return ExpectationReport(basis="prior", config_id=cfg.id,
                                 note="stage-0 has not run for this config: run it for the prior preview")
    rep = evaluate(active_items(ctx), evidence_from_stage0(cfg.stage0.model_dump(mode="json")
                                                           if hasattr(cfg.stage0, "model_dump") else cfg.stage0),
                   var_infos(ctx, cfg.body, pkg), non_media_baseline=cfg.body.non_media_baseline)
    rep.config_id = cfg.id
    return rep


def check_run_expectations(ctx: ActionContext, run_id: int) -> ExpectationReport:
    pid = ctx.require_project()
    run = project_run(ctx, run_id)
    cfg = ctx.store.get_config(pid, run.config_id)
    if run.scorecard is None:
        return ExpectationReport(basis="posterior", run_id=run.id, config_id=cfg.id,
                                 note=f"run {run.id} has no scorecard (status {run.status})")
    pkg = ctx.store.get_package(pid, cfg.package_id)
    sc = run.scorecard.model_dump(mode="json") if hasattr(run.scorecard, "model_dump") else run.scorecard
    rep = evaluate(active_items(ctx), evidence_from_scorecard(sc), var_infos(ctx, cfg.body, pkg),
                   non_media_baseline=cfg.body.non_media_baseline)
    rep.run_id, rep.config_id = run.id, cfg.id
    return rep


@action()
def check_expectations(ctx: ActionContext, inp: CheckExpectationsIn) -> ExpectationReport:
    """Check the active expectations against a config's prior (stage-0) or a run's posterior.

    Pass = the mean lies in the expected range; checks that need a fit are "na" on a prior.
    """
    if (inp.config_id is None) == (inp.run_id is None):
        raise ActionError("give exactly one of config_id or run_id")
    if inp.run_id is not None:
        return check_run_expectations(ctx, inp.run_id)
    return check_config_expectations(ctx, ctx.store.get_config(ctx.require_project(), inp.config_id))
