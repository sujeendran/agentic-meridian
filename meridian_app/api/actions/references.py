"""Reference models: import, edit and compare with a run (docs/S6_SPEC.md).

A reference holds headline numbers from a model built outside the app. It is context for
reading a run, never a target: compare_reference describes differences without verdicts.
"""
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from meridian_app.api.actions.runs import _scorecard, project_run
from meridian_app.api.registry import ActionContext, ActionError, action
from meridian_app.core import reference as rf
from meridian_app.store.models import ReferenceOut


class ReferenceBrief(BaseModel):
    id: int
    name: str
    layout: str
    source: str = ""
    outcome: str = ""
    n_channels: int = 0
    n_non_media: int = 0
    created_at: str
    updated_at: str


class ReferenceList(BaseModel):
    references: list[ReferenceBrief]


class ReferenceView(BaseModel):
    id: int
    name: str
    layout: str
    reference: rf.ReferenceModel
    created_at: str
    created_by: str
    updated_at: str


def _view(out: ReferenceOut) -> ReferenceView:
    return ReferenceView(id=out.id, name=out.name, layout=out.layout, reference=rf.ReferenceModel.model_validate(out.body),
                         created_at=out.created_at, created_by=out.created_by, updated_at=out.updated_at)


def _get(ctx: ActionContext, reference_id: int) -> ReferenceOut:
    try:
        return ctx.store.get_reference(ctx.require_project(), reference_id)
    except KeyError:
        raise ActionError(f"unknown reference {reference_id}; see list_references", 404) from None


@action()
def list_references(ctx: ActionContext) -> ReferenceList:
    """The project's reference models: headline numbers from models built outside the app."""
    out = []
    for r in ctx.store.list_references(ctx.require_project()):
        body = r.body or {}
        out.append(ReferenceBrief(id=r.id, name=r.name, layout=r.layout, source=body.get("source", ""),
                                  outcome=body.get("outcome", ""), n_channels=len(body.get("channels") or []),
                                  n_non_media=len(body.get("non_media") or []), created_at=r.created_at,
                                  updated_at=r.updated_at))
    return ReferenceList(references=out)


class GetReferenceIn(BaseModel):
    reference_id: int


@action()
def get_reference(ctx: ActionContext, inp: GetReferenceIn) -> ReferenceView:
    """One reference model with every number it holds."""
    return _view(_get(ctx, inp.reference_id))


class ImportReferenceIn(BaseModel):
    file_id: int | None = Field(None, description="An uploaded file: a Meridian results workbook (.xlsx), a run "
                                "export, or the JSON template")
    prep_output: str | None = Field(None, description="Or a JSON file written by run_python, relative to the "
                                    "project's prep dir, e.g. 'dp-12/reference.json'")
    name: str = Field("", description="Defaults to the name the file gives")
    source: str = Field("", description="Where it comes from, e.g. 'team report, Oct 2026'")
    notes: str = Field("", description="Caveats, e.g. 'not the team's final model'")


@action()
def import_reference(ctx: ActionContext, inp: ImportReferenceIn) -> ReferenceView:
    """Read a reference model from a file: a Meridian results workbook (read directly, summary
    sheets only), a run export, or the JSON template. Other layouts: ask data prep to extract
    the headline numbers into the template (reference.json), then import its prep_output.
    A reference is context for reading runs, never a target."""
    pid = ctx.require_project()
    if (inp.file_id is None) == (inp.prep_output is None):
        raise ActionError("give exactly one of file_id / prep_output")
    if inp.file_id is not None:
        try:
            f = ctx.store.get_file(pid, inp.file_id)
        except KeyError:
            raise ActionError(f"unknown file {inp.file_id}; see list_files", 404) from None
        path, origin = Path(f.path), f.filename
    else:
        prep_dir = (ctx.store.project_dir(pid) / "prep").resolve()
        path, origin = (prep_dir / inp.prep_output).resolve(), inp.prep_output
        if not path.is_relative_to(prep_dir):
            raise ActionError("prep_output must stay inside the project's prep dir")
        if not path.exists():
            raise ActionError(f"prep output {inp.prep_output!r} does not exist", 404)
    try:
        ref, layout = rf.read_reference(path)
    except rf.UnknownLayout as e:
        raise ActionError(str(e)) from None
    except (ValidationError, ValueError) as e:
        raise ActionError(f"{origin}: {e}") from None
    ref.name = inp.name or ref.name or Path(origin).stem
    ref.source = inp.source or ref.source or origin
    ref.notes = inp.notes or ref.notes
    out = ctx.store.add_reference(pid, ref.name, ref.model_dump(mode="json"), layout=layout, actor=ctx.actor)
    ctx.changed("reference", out.id)
    return _view(out)


class SaveReferenceIn(BaseModel):
    reference_id: int | None = Field(None, description="Omit to create a new reference")
    reference: rf.ReferenceModel


@action(agent=False)
def save_reference(ctx: ActionContext, inp: SaveReferenceIn) -> ReferenceView:
    """Create a reference from the template, or save edits to one."""
    pid = ctx.require_project()
    body = inp.reference.model_dump(mode="json")
    if inp.reference_id is None:
        out = ctx.store.add_reference(pid, inp.reference.name or "reference", body, layout="entered",
                                      actor=ctx.actor)
    else:
        _get(ctx, inp.reference_id)
        out = ctx.store.update_reference(pid, inp.reference_id, name=inp.reference.name or None, body=body)
    ctx.changed("reference", out.id)
    return _view(out)


@action(agent=False)
def delete_reference(ctx: ActionContext, inp: GetReferenceIn) -> ReferenceList:
    """Delete a reference model."""
    _get(ctx, inp.reference_id)
    ctx.store.delete_reference(ctx.require_project(), inp.reference_id)
    ctx.changed("reference", inp.reference_id)
    return list_references(ctx)


@action(agent=False, scope="global")
def reference_template(ctx: ActionContext) -> rf.ReferenceModel:
    """An example reference in the JSON template's shape (every number is optional)."""
    return rf.ReferenceModel(
        name="Example model", source="agency report, March 2026", notes="draft model; reference only",
        outcome="revenue", weeks=104, start="2024-01-07", end="2025-12-28",
        fit=rf.RefFit(r2=0.9, mape=0.07, wmape=0.065, max_rhat=1.01),
        contributions=rf.RefContributions(baseline_pct=65.0, media_pct=15.0, non_media_pct=20.0),
        channels=[rf.RefChannel(name="TV_Year 2", driver="TV", period="Y2", spend=1_000_000,
                                roas=2.0, roas_lo=1.2, roas_hi=2.9, mroas=1.5, pct_of_outcome=4.0)],
        non_media=[rf.RefNonMedia(name="promo_discount", driver="TPR", pct_of_outcome=8.0)],
        optimization=rf.RefOptimization(budget=5_000_000, spend_constraint=0.3, incremental_before=10_000_000,
                                        incremental_after=10_500_000, lift_pct=5.0),
        spec={"max_lag": "8", "media_prior_type": "roi", "enable_aks": "TRUE"})


def outcome_note(cfg, pkg, outcome: str) -> str:
    """What a run's outcome measures, e.g. 'units (KPI), in revenue via priu per unit'."""
    known = {v.id: v for v in pkg.dictionary}
    kpi = known.get(cfg.kpi)
    name = f"{kpi.name}" + (f" ({kpi.unit})" if kpi is not None and kpi.unit and kpi.unit != kpi.name else "") if kpi \
        else cfg.kpi
    if cfg.kpi_type == "revenue":
        return f"revenue ({name})"
    if outcome == "revenue" and cfg.revenue_per_kpi:
        rpk = known.get(cfg.revenue_per_kpi)
        return f"{name} as the KPI; ROAS and contributions in revenue ({name} x {rpk.name if rpk else cfg.revenue_per_kpi})"
    return f"{name} as the KPI; ROAS and contributions in KPI units"


def run_spec(cfg, n_weeks: int | None, start: str | None, end: str | None, preset: str = "") -> dict[str, str]:
    """A run's setup under the labels Meridian results workbooks use, so the rows line up."""
    te = cfg.time_effect
    spec = {"Time": f"{n_weeks} weeks ({start} - {end})" if n_weeks else "",
            "media_prior_type": repr(cfg.media_prior_type), "non_media_treatments_prior_type":
            repr(cfg.non_media_treatments_prior_type), "hill_before_adstock": str(cfg.hill_before_adstock),
            "max_lag": str(cfg.max_lag), "adstock_decay": cfg.adstock_decay,
            "enable_aks": "TRUE" if te.mode == "aks" else "FALSE",
            "knots": "" if te.mode == "aks" else (str(te.n_knots) if te.mode == "n_knots"
                                                  else f"{len(te.knot_locations)} at weeks "
                                                       + ", ".join(map(str, te.knot_locations))),
            "holdout_id": "None" if cfg.holdout.mode == "none" else f"last {cfg.holdout.n_weeks} weeks",
            "Media variables": str(len(cfg.media)), "Non-media variables": str(len(cfg.non_media_treatments)),
            "Controls": str(len(cfg.controls)), "Sampler": preset}
    return {k: v for k, v in spec.items() if v}


def run_side(ctx: ActionContext, run_id: int) -> rf.RunSide:
    pid = ctx.require_project()
    run = project_run(ctx, run_id)
    sc = _scorecard(run)
    if run.status != "succeeded" or sc is None:
        raise ActionError(f"run {run_id} has no results to compare (status {run.status})")
    cfg = ctx.store.get_config(pid, run.config_id).body
    pkg = ctx.store.get_package(pid, cfg.package_id)
    known = {v.id: v for v in pkg.dictionary}
    frame = pkg.frame()
    weeks = sorted(str(t)[:10] for t in frame["time"].unique()) if "time" in frame else []
    fits = {f.eval_set: f for f in sc.fit}
    fit = fits.get("test") if cfg.holdout.mode != "none" and "test" in fits else fits.get("all")
    channels = []
    for ch in sc.channels:
        v = known.get(ch.variable or "")
        channels.append({**ch.model_dump(), "name": v.name if v else ch.channel,
                         "driver": v.driver if v else None, "period": v.period if v else None})
    non_media = []
    for nm in sc.non_media:
        v = known.get(nm.variable or "")
        non_media.append({**nm.model_dump(), "label": v.name if v else nm.name, "driver": v.driver if v else None})
    opts = [dict(o.result, id=o.id) for o in ctx.store.list_optimizations(pid, run_id)
            if o.status == "succeeded" and o.result]
    return rf.RunSide(run_id=run_id, outcome=sc.outcome, outcome_note=outcome_note(cfg, pkg, sc.outcome),
                      fit=fit.model_dump() if fit else None, max_rhat=sc.convergence.max_rhat,
                      contributions=sc.contributions.model_dump(), channels=channels, non_media=non_media,
                      weeks=len(weeks) or None, start=weeks[0] if weeks else None, end=weeks[-1] if weeks else None,
                      spec=run_spec(cfg, len(weeks) or None, weeks[0] if weeks else None, weeks[-1] if weeks else None,
                                    run.preset),
                      optimizations=opts)


class CompareReferenceIn(BaseModel):
    run_id: int
    reference_id: int


@action()
def compare_reference(ctx: ActionContext, inp: CompareReferenceIn) -> rf.ReferenceComparison:
    """A run side by side with a reference model: fit, contribution split, ROAS per driver and per
    channel, non-media contributions, optimization lift, setup. Banners flag what isn't like for
    like. A reference is context, not a target: explain differences (KPI, weeks, method), don't
    call either side wrong, and don't tune a model to close the gap."""
    ref = _get(ctx, inp.reference_id)
    return rf.compare(run_side(ctx, inp.run_id), rf.ReferenceModel.model_validate(ref.body),
                      reference_id=ref.id)
