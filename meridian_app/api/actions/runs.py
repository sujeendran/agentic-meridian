"""Run actions: submit a fit, inspect and compare runs."""
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from meridian_app.api.actions.configs import check_config
from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.core.config import PRESETS, Sampler, SamplerPreset, config_id
from meridian_app.core.scorecard import Contributions, FitMetric, Scorecard
from meridian_app.core.timeseries import FILENAME as TIMESERIES_FILE, RunTimeseries
from meridian_app.store.models import ConfigOut, RunOut


class RunBrief(BaseModel):
    id: int
    config_id: str
    preset: str
    status: str
    job_id: int | None = None
    created_at: str
    finished_at: str | None = None
    eval_set: str | None = Field(None, description="Which fit metrics r2/mape are: test if "
                                                   "there is a holdout, else all")
    r2: float | None = None
    mape: float | None = None
    max_rhat: float | None = None
    error: str | None = None
    promoted: bool = Field(False, description="The project's reference run (promoted from an experiment)")


class SubmitFitIn(BaseModel):
    config_id: str
    preset: SamplerPreset = Field("quick", description="quick/full override the config's "
                                                       "sampler (the run is recorded under a child "
                                                       "config with that sampler); custom keeps it")


class GetRunIn(BaseModel):
    run_id: int
    top_n_channels: int | None = Field(None, ge=1, description="Keep only the top N channels "
                                                                "by spend in the scorecard")


class CompareRunsIn(BaseModel):
    run_ids: list[int] = Field(min_length=1, max_length=20)


class ChannelBrief(BaseModel):
    channel: str
    spend: float | None = None
    roas: float | None = None
    roas_lo: float | None = None
    roas_hi: float | None = None
    mroas: float | None = None
    pct_of_outcome: float | None = None


class RunComparison(BaseModel):
    run_id: int
    config_id: str
    config_name: str
    preset: str
    status: str
    outcome: Literal["revenue", "kpi"] | None = None
    fit: list[FitMetric] = Field(default_factory=list)
    max_rhat: float | None = None
    contributions: Contributions | None = None
    negative_baseline_probability: float | None = None
    channels: list[ChannelBrief] = Field(default_factory=list)


class RunsComparison(BaseModel):
    runs: list[RunComparison]


def _scorecard(run: RunOut) -> Scorecard | None:
    try:
        return Scorecard.model_validate(run.scorecard) if run.scorecard else None
    except ValidationError:
        return None


def run_brief(run: RunOut) -> RunBrief:
    brief = RunBrief(**run.model_dump(include=set(RunBrief.model_fields)))
    sc = _scorecard(run)
    if sc:
        fit = sc.fit_for("test") or sc.fit_for("all") or sc.fit_for("train")
        if fit:
            brief.eval_set, brief.r2, brief.mape = fit.eval_set, fit.r2, fit.mape
        brief.max_rhat = sc.convergence.max_rhat
    return brief


def project_run(ctx: ActionContext, run_id: int) -> RunOut:
    """The run, if it belongs to the context's project (KeyError otherwise)."""
    run = ctx.store.get_run(run_id)
    if run.project_id != ctx.require_project():
        raise KeyError(f"unknown run {run_id!r}")
    return run


def _preset_child(ctx: ActionContext, cfg: ConfigOut, sampler: Sampler, preset: str) -> ConfigOut:
    """The config with a preset's sampler, as a child config, so run.config_id is what was fitted."""
    pid = ctx.require_project()
    body = cfg.body.model_copy(update={"sampler": sampler, "name": f"{cfg.name} ({preset})"})
    try:  # already exists (e.g. an earlier fit with this preset): reuse it, keep its metadata
        return ctx.store.get_config(pid, config_id(body))
    except KeyError:
        pass
    child = ctx.store.add_config(pid, body, actor=ctx.actor, parent_id=cfg.id)
    if cfg.stage0 is not None:  # stage-0 does not depend on the sampler
        child = ctx.store.set_config_stage0(pid, child.id, {**cfg.stage0, "config_id": child.id})
    ctx.changed("config", child.id)
    return child


def first_fit_gate(ctx: ActionContext, inp: SubmitFitIn) -> bool:
    """The agent's first fit in a project needs the user's approval."""
    return ctx.actor == "agent" and not ctx.store.has_successful_fit(ctx.require_project())


@action(mode="job", gated=first_fit_gate)
def submit_fit(ctx: ActionContext, inp: SubmitFitIn) -> JobHandle:
    """Fit a config with MCMC as a background GPU job; returns the job and run ids at once.

    Fits queue one at a time on the GPU. Run validate_config / run_stage0 first.
    """
    cfg = ctx.store.get_config(ctx.require_project(), inp.config_id)
    return start_fit(ctx, cfg, inp.preset)


def start_fit(ctx: ActionContext, cfg: ConfigOut, preset: str, extra: dict | None = None) -> JobHandle:
    """Validate and queue a fit of `cfg` with a sampler preset; `extra` goes into the job
    payload (e.g. the experiment engine's experiment_id / scenario_id tags)."""
    pid = ctx.require_project()
    check = check_config(ctx, cfg)
    if not check.ok:
        raise ActionError("config is not valid: " + "; ".join(check.errors))
    if preset in PRESETS:
        sampler = cfg.body.sampler.model_copy(update=PRESETS[preset])
        if sampler != cfg.body.sampler:
            cfg = _preset_child(ctx, cfg, sampler, preset)
    body = cfg.body
    pkg = ctx.store.get_package(pid, cfg.package_id)
    run = ctx.store.create_run(pid, cfg.id, preset, actor=ctx.actor)
    try:
        handle = submit_job(ctx, "fit", {"config": body.model_dump(mode="json"),
                                         "config_id": cfg.id, "package_path": pkg.path,
                                         "run_dir": run.artifacts_dir, **(extra or {})}, run_id=run.id)
    except Exception as e:
        ctx.store.update_run(run.id, status="failed", error=f"submit failed: {e}")
        raise
    ctx.store.update_run(run.id, job_id=handle.job_id)
    ctx.changed("run", run.id)
    return handle.model_copy(update={"run_id": run.id})


@action()
def list_runs(ctx: ActionContext) -> list[RunBrief]:
    """List the project's runs, newest first, with headline fit and convergence."""
    from meridian_app.api.actions.experiments import promoted_run_id
    pid = ctx.require_project()
    promoted = promoted_run_id(ctx.store, pid)
    return [run_brief(r).model_copy(update={"promoted": r.id == promoted}) for r in ctx.store.list_runs(pid)]


@action()
def get_run(ctx: ActionContext, inp: GetRunIn) -> RunOut:
    """Get one run with its full scorecard (optionally only the top N channels by spend)."""
    run = project_run(ctx, inp.run_id)
    if inp.top_n_channels and run.scorecard and run.scorecard.get("channels"):
        channels = sorted(run.scorecard["channels"], key=lambda c: c.get("spend") or 0,
                          reverse=True)[:inp.top_n_channels]
        run = run.model_copy(update={"scorecard": {**run.scorecard, "channels": channels}})
    return run


@action()
def compare_runs(ctx: ActionContext, inp: CompareRunsIn) -> RunsComparison:
    """Compare runs side by side: fit per eval set, max R-hat, contributions, channel ROAS."""
    pid = ctx.require_project()
    rows = []
    for run_id in inp.run_ids:
        run = project_run(ctx, run_id)
        row = RunComparison(run_id=run.id, config_id=run.config_id, preset=run.preset,
                            status=run.status,
                            config_name=ctx.store.get_config(pid, run.config_id).name)
        sc = _scorecard(run)
        if sc:
            row.outcome, row.fit, row.max_rhat = sc.outcome, sc.fit, sc.convergence.max_rhat
            row.contributions = sc.contributions
            row.negative_baseline_probability = sc.negative_baseline_probability
            row.channels = [ChannelBrief(**c.model_dump(include=set(ChannelBrief.model_fields)))
                            for c in sc.channels]
        rows.append(row)
    return RunsComparison(runs=rows)


class GetRunTimeseriesIn(BaseModel):
    run_id: int


class RunTimeseriesOut(BaseModel):
    status: Literal["ready", "computing", "unavailable"]
    job_id: int | None = Field(None, description="The run_timeseries job while computing")
    message: str = ""
    data: RunTimeseries | None = None


@action(agent=False)
def get_run_timeseries(ctx: ActionContext, inp: GetRunTimeseriesIn) -> RunTimeseriesOut:
    """Weekly model-fit and decomposition series for a run's charts.

    Ready when the fit wrote them; for older runs this starts a quick CPU job
    (status "computing") and the client refetches when it finishes. UI-only:
    raw weekly series are too large to be useful as agent context, and the
    scorecard already carries the totals.
    """
    from pathlib import Path

    run = project_run(ctx, inp.run_id)
    run_dir = Path(run.artifacts_dir)
    path = run_dir / TIMESERIES_FILE
    if path.exists():
        return RunTimeseriesOut(status="ready", data=RunTimeseries.model_validate_json(path.read_text()))
    if run.status != "succeeded":
        return RunTimeseriesOut(status="unavailable", message=f"run is {run.status}")
    if not (run_dir / "model.binpb").exists():
        return RunTimeseriesOut(status="unavailable", message="no saved model for this run")
    for job in ctx.store.list_jobs(run.project_id, active_only=True):
        if job.kind == "run_timeseries" and job.payload.get("run_id") == run.id:
            return RunTimeseriesOut(status="computing", job_id=job.id)
    cfg = ctx.store.get_config(run.project_id, run.config_id)
    pkg = ctx.store.get_package(run.project_id, cfg.package_id)
    # run_id goes in the payload, not as the job's run_id: that would mirror this
    # job's status onto the (already finished) run.
    handle = submit_job(ctx, "run_timeseries", {"run_id": run.id, "run_dir": str(run_dir),
                                                "package_path": pkg.path})
    return RunTimeseriesOut(status="computing", job_id=handle.job_id,
                            message="computing chart series from the saved model")


class ExportRunIn(BaseModel):
    run_id: int
    kind: Literal["workbook", "bundle"] = Field(
        "workbook", description="workbook: an Excel file of the results; bundle: a zip with the workbook, the "
        "config, the package's data and the Meridian model file")


@action(mode="job", wait_up_to=20.0)
def export_run(ctx: ActionContext, inp: ExportRunIn) -> JobHandle:
    """Export a run's results as an Excel workbook (summary, model spec, priors, convergence, channels,
    contributions, weekly decomposition, response curves, optimizations, expectation checks, config)
    or as a bundle that also holds the data and the model file. Background job (CPU, seconds); its
    result has the download url."""
    import json
    from datetime import datetime, timezone
    from pathlib import Path

    from meridian_app.api.actions.business import check_run_expectations
    from meridian_app.api.actions.experiments import promoted_run_id
    from meridian_app.api.actions.references import outcome_note, run_spec
    from meridian_app.core.export import ExportInput

    pid = ctx.require_project()
    run = project_run(ctx, inp.run_id)
    sc = _scorecard(run)
    if run.status != "succeeded" or sc is None:
        raise ActionError(f"run {inp.run_id} has no results to export (status {run.status})")
    cfg_row = ctx.store.get_config(pid, run.config_id)
    cfg = cfg_row.body
    pkg = ctx.store.get_package(pid, cfg.package_id)
    frame = pkg.frame()
    weeks = sorted(str(t)[:10] for t in frame["time"].unique()) if "time" in frame else []
    try:
        checks = check_run_expectations(ctx, run.id).model_dump(mode="json")
    except Exception:  # noqa: BLE001 - checks are a nice-to-have in an export
        checks = None
    stage0 = cfg_row.stage0 if isinstance(cfg_row.stage0, dict) else (
        cfg_row.stage0.model_dump(mode="json") if cfg_row.stage0 is not None else {})
    data = ExportInput(
        project=ctx.store.get_project(pid).name, run_id=run.id, config_id=cfg_row.id, config_name=cfg_row.name,
        package_id=cfg.package_id, preset=run.preset, finished_at=run.finished_at,
        promoted=promoted_run_id(ctx.store, pid) == run.id, outcome=sc.outcome,
        outcome_note=outcome_note(cfg, pkg, sc.outcome), weeks=len(weeks) or None,
        start=weeks[0] if weeks else None, end=weeks[-1] if weeks else None,
        scorecard=sc.model_dump(mode="json"), config=cfg.model_dump(mode="json"),
        dictionary=[v.model_dump(mode="json") for v in pkg.dictionary],
        prior_channels=(stage0 or {}).get("prior_channels") or [],
        optimizations=[dict(o.result, id=o.id) for o in ctx.store.list_optimizations(pid, run.id)
                       if o.status == "succeeded" and o.result],
        checks=checks, spec=run_spec(cfg, len(weeks) or None, weeks[0] if weeks else None,
                                     weeks[-1] if weeks else None, run.preset),
        exported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    out_dir = Path(run.artifacts_dir) / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    input_path = out_dir / "export_input.json"
    input_path.write_text(json.dumps(data.model_dump(mode="json")))
    return submit_job(ctx, "export_run", {
        "run_id": run.id, "run_dir": run.artifacts_dir, "package_path": pkg.path, "kind": inp.kind,
        "input_path": str(input_path), "url_base": f"/api/projects/{pid}/runs/{run.id}/exports"})
