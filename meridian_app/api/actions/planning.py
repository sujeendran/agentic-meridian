"""Planning actions (S2): response curves and budget optimization scenarios.

Curves are UI data (get_run_curves, agent=False) plus a compact agent read-out
(get_curve_summary). Both serve the cached `<run_dir>/curves/<window>.json` or
start the silent `run_curves` CPU job and report status "computing"; they share
one job per (run, window), and after a failed job they report "unavailable"
with its error until called with retry=true (no job loops).
run_optimization stores an optimization row and starts an `optimize` CPU job;
with the run's envelope grid already cached a what-if returns within wait_up_to.
The row mirrors its job's status (jobs/kinds.py: _optimize_status); the job's
payload and result, and the returned handle's result, carry optimization_id.
get_run_weeks / get_window_spend are instant UI helpers read from the package
(no model load).
"""
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.actions.runs import project_run
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.core import curves
from meridian_app.core.curves import CurveSummary, RunCurves
from meridian_app.core.optimize import (Objective, OptimizationRequest, OptimizationResult,
                                        OptimizationTotals, with_objective_defaults)
from meridian_app.core.window import ResolvedWindow, Window
from meridian_app.store.models import OptimizationOut, RunOut

Status = Literal["ready", "computing", "unavailable"]
ACTIVE = ("queued", "running")
_CURVES_SUBMIT = threading.Lock()  # UI and agent calls run in parallel threads: one job per key


class RunCurvesIn(BaseModel):
    run_id: int
    window: Window = Field(default_factory=Window)
    retry: bool = Field(False, description="start a new job even if the last one for this "
                                           "run and window failed")


class RunCurvesOut(BaseModel):
    status: Status
    job_id: int | None = None
    message: str = ""
    data: RunCurves | None = None


class CurveSummaryOut(BaseModel):
    status: Status
    job_id: int | None = None
    message: str = ""
    window: ResolvedWindow | None = None
    outcome: Literal["revenue", "kpi"] | None = None
    channels: list[CurveSummary] = Field(default_factory=list)


class OptimizationBrief(BaseModel):
    id: int
    run_id: int
    name: str
    status: str
    job_id: int | None = None
    objective: Objective
    mode: str
    created_at: str
    created_by: str
    totals: OptimizationTotals | None = None
    error: str | None = None


class OptimizationDetail(BaseModel):
    id: int
    run_id: int
    name: str
    status: str
    job_id: int | None = None
    created_at: str
    created_by: str
    request: OptimizationRequest
    result: OptimizationResult | None = None
    error: str | None = None


class ListOptimizationsIn(BaseModel):
    run_id: int | None = Field(None, description="only scenarios for this run")


class GetOptimizationIn(BaseModel):
    optimization_id: int


class CompareOptimizationsIn(BaseModel):
    optimization_ids: list[int] = Field(min_length=1, max_length=10)


class ScenarioChannel(BaseModel):
    channel: str
    current_spend: float
    optimized_spend: float
    delta_pct: float | None = None
    optimized_roas: float | None = None


class ScenarioComparison(BaseModel):
    id: int
    name: str
    run_id: int
    objective: Objective
    window: ResolvedWindow | None = None
    totals: OptimizationTotals | None = None
    channels: list[ScenarioChannel] = Field(default_factory=list)


class OptimizationsComparison(BaseModel):
    scenarios: list[ScenarioComparison]


class RunWeeksIn(BaseModel):
    run_id: int


class RunWeeksOut(BaseModel):
    weeks: list[str] = Field(description="the model's weeks (YYYY-MM-DD), ascending")


class WindowSpendIn(BaseModel):
    run_id: int
    window: Window = Field(default_factory=Window)


class ChannelSpend(BaseModel):
    channel: str
    variable: str | None = None
    spend: float


class WindowSpendOut(BaseModel):
    window: ResolvedWindow
    channels: list[ChannelSpend] = Field(description="paid channels in model order")


# --- helpers -----------------------------------------------------------------------------------

def _fake_fit_enabled() -> bool:
    from meridian_app.jobs.kinds import fake_fit_enabled  # light module, no Meridian
    return fake_fit_enabled()


def _run_package(ctx: ActionContext, run: RunOut):
    cfg = ctx.store.get_config(run.project_id, run.config_id)
    return cfg, ctx.store.get_package(run.project_id, cfg.package_id)


def _optimizable(run: RunOut) -> str | None:
    """Why a run cannot serve curves/optimizations (None if it can)."""
    if run.status != "succeeded":
        return f"run {run.id} is {run.status}"
    run_dir = Path(run.artifacts_dir)
    if (run_dir / "model.binpb").exists():
        return None
    if _fake_fit_enabled() and (run_dir / "scorecard.json").exists():
        return None  # fake-fit run: the jobs synthesize results from the scorecard
    return "no saved model for this run"


def _window_outside(window: Window, meta) -> str | None:
    if window.mode == "custom" and (window.end < meta.start or window.start > meta.end):
        return (f"window {window.start}..{window.end} is outside the modeled weeks "
                f"{meta.start}..{meta.end}")
    return None


def _latest_curves_job(ctx: ActionContext, run_id: int, key: str):
    for job in ctx.store.list_jobs(ctx.require_project(), limit=500):
        if job.kind != "run_curves" or job.payload.get("run_id") != run_id:
            continue
        try:
            if Window.model_validate(job.payload.get("window") or {}).key == key:
                return job
        except ValidationError:
            continue
    return None


def _curves(ctx: ActionContext, inp: RunCurvesIn) -> tuple[Status, int | None, str, RunCurves | None]:
    """Cached curves, or the state of the (single) job computing them."""
    run = project_run(ctx, inp.run_id)
    run_dir = Path(run.artifacts_dir)
    path = curves.cache_path(run_dir, inp.window)
    if path.exists():
        return "ready", None, "", RunCurves.model_validate_json(path.read_text())
    if (why := _optimizable(run)) is not None:
        return "unavailable", None, why, None
    _, pkg = _run_package(ctx, run)
    if (why := _window_outside(inp.window, pkg.meta)) is not None:
        return "unavailable", None, why, None
    with _CURVES_SUBMIT:
        if path.exists():  # finished while we were checking
            return "ready", None, "", RunCurves.model_validate_json(path.read_text())
        last = _latest_curves_job(ctx, run.id, inp.window.key)
        if last is not None and last.status in ACTIVE:
            return "computing", last.id, "computing response curves", None
        if last is not None and last.status == "failed" and not inp.retry:
            err = last.error or {}
            return ("unavailable", last.id,
                    f"curves job {last.id} failed: {err.get('type', 'Error')}: "
                    f"{str(err.get('message', ''))[:300]} (call again with retry=true to rerun)",
                    None)
        # run_id goes in the payload, not on the job row: that would mirror this job's
        # status onto the (finished) run.
        handle = submit_job(ctx, "run_curves", {"run_id": run.id, "run_dir": str(run_dir),
                                                "package_path": pkg.path,
                                                "window": inp.window.model_dump(mode="json")})
    return "computing", handle.job_id, f"computing response curves ({inp.window.key})", None


def _project_optimization(ctx: ActionContext, optimization_id: int) -> OptimizationOut:
    opt = ctx.store.get_optimization(optimization_id)
    if opt.project_id != ctx.require_project():
        raise KeyError(f"unknown optimization {optimization_id!r}")
    return opt


def _result(opt: OptimizationOut, ctx: ActionContext | None = None) -> OptimizationResult | None:
    """The stored result; for the agent without the all-zero no_spend rows (the notes name
    those channels), which keeps 26-34 channel results well inside the tool-result cap."""
    try:
        res = OptimizationResult.model_validate(opt.result) if opt.result else None
    except ValidationError:
        return None
    if res is not None and ctx is not None and ctx.actor == "agent":
        res.channels = [c for c in res.channels if c.status != "no_spend"]
    return res


def _scenario_name(req: OptimizationRequest) -> str:
    mode = "Forward" if req.mode == "forward" else "Historical"
    if req.objective == "fixed_budget":
        if req.budget is not None:
            what = f"budget {req.budget:,.0f}"
        elif req.budget_change_pct:
            what = f"budget {req.budget_change_pct:+g}%"
        else:
            what = "same budget"
    else:
        what = f"{'ROI' if req.objective == 'target_roi' else 'mROI'} >= {req.target_value:g}"
    extras = []
    if req.channel_constraints:
        extras.append(f"{len(req.channel_constraints)} channel rules")
    if req.group_constraints:
        extras.append(f"{len(req.group_constraints)} group caps")
    return f"{mode} · {what}" + (f" · {', '.join(extras)}" if extras else "")


# --- actions ---------------------------------------------------------------------------------------

@action(agent=False)
def get_run_curves(ctx: ActionContext, inp: RunCurvesIn) -> RunCurvesOut:
    """Response curves (all points) for a fitted run over a window, for the charts.

    Ready when cached (the fit writes latest_52); otherwise starts a silent CPU
    job and returns status "computing"; the client refetches on job_finished.
    After a failed job: "unavailable" with its error until retry=true.
    """
    status, job_id, message, data = _curves(ctx, inp)
    return RunCurvesOut(status=status, job_id=job_id, message=message, data=data)


@action()
def get_curve_summary(ctx: ActionContext, inp: RunCurvesIn) -> CurveSummaryOut:
    """Per-channel response-curve read-out: current spend, ROAS and mROAS now and at +20%
    spend, peak-ROAS and saturation multipliers, curve shape. If status is "computing",
    call again in a few seconds."""
    status, job_id, message, data = _curves(ctx, inp)
    if data is None:
        return CurveSummaryOut(status=status, job_id=job_id, message=message)
    excluded = [e.channel for e in data.excluded]
    if excluded:
        message = f"no spend in this window (hidden): {', '.join(excluded)}"
    return CurveSummaryOut(status=status, message=message, window=data.window,
                           outcome=data.outcome, channels=curves.summarize(data))


@action(mode="job", wait_up_to=5.0)
def run_optimization(ctx: ActionContext, inp: OptimizationRequest) -> JobHandle:
    """Optimize the budget allocation on a fitted run and save it as a scenario.

    Forward (default) plans the latest 52 weeks' flighting; historical reallocates over
    the whole modeled period. Objectives: fixed_budget (default budget = historical spend
    in the window, or budget / budget_change_pct), target_roi, target_mroi. Bounds:
    default_lower_pct/default_upper_pct (default ±30%; ±100% for target objectives),
    per-channel overrides (pct, absolute min/max, locked, excluded) and group caps.
    Percent fields are in percent (10 = +10%). result.optimization_id identifies the
    scenario; read it with get_optimization.
    """
    pid = ctx.require_project()
    run = project_run(ctx, inp.run_id)
    if (why := _optimizable(run)) is not None:
        raise ActionError(f"cannot optimize: {why}")
    request = with_objective_defaults(inp)
    if run.scorecard and run.scorecard.get("channels"):  # fail fast on unknown channel names
        known = {c["channel"] for c in run.scorecard["channels"]}
        asked = {c.channel for c in request.channel_constraints} | {
            ch for g in request.group_constraints for ch in g.channels}
        if unknown := sorted(asked - known):
            raise ActionError(f"unknown channel(s) {unknown}; the run's channels are {sorted(known)}")
    _, pkg = _run_package(ctx, run)
    if (why := _window_outside(request.resolved_window(), pkg.meta)) is not None:
        raise ActionError(why)
    if not request.name:
        request = request.model_copy(update={"name": _scenario_name(request)})
    opt = ctx.store.create_optimization(pid, run.id, request.name,
                                        request.model_dump(mode="json"), actor=ctx.actor)
    ctx.changed("optimization", opt.id)
    try:
        handle = submit_job(ctx, "optimize", {"optimization_id": opt.id, "run_id": run.id,
                                              "run_dir": run.artifacts_dir,
                                              "package_path": pkg.path,
                                              "request": request.model_dump(mode="json")})
    except Exception as e:
        ctx.store.update_optimization(opt.id, status="failed", error=f"submit failed: {e}")
        ctx.changed("optimization", opt.id)
        raise
    ctx.store.update_optimization(opt.id, job_id=handle.job_id)
    ctx.changed("optimization", opt.id)
    return handle.model_copy(update={
        "result": {"optimization_id": opt.id},
        "message": f"optimization {opt.id} ({request.name}) is running as job {handle.job_id}; "
                   "read it with get_optimization when the [system] notice arrives"})


@action()
def list_optimizations(ctx: ActionContext, inp: ListOptimizationsIn) -> list[OptimizationBrief]:
    """Saved optimization scenarios (newest first) with headline totals."""
    out = []
    for opt in ctx.store.list_optimizations(ctx.require_project(), run_id=inp.run_id):
        res = _result(opt)
        req = opt.request
        out.append(OptimizationBrief(
            id=opt.id, run_id=opt.run_id, name=opt.name, status=opt.status, job_id=opt.job_id,
            objective=req.get("objective", "fixed_budget"), mode=req.get("mode", "forward"),
            created_at=opt.created_at, created_by=opt.created_by,
            totals=res.totals if res else None, error=opt.error))
    return out


@action()
def get_optimization(ctx: ActionContext, inp: GetOptimizationIn) -> OptimizationDetail:
    """One optimization scenario: request, per-channel allocation, totals, notes."""
    opt = _project_optimization(ctx, inp.optimization_id)
    return OptimizationDetail(
        id=opt.id, run_id=opt.run_id, name=opt.name, status=opt.status, job_id=opt.job_id,
        created_at=opt.created_at, created_by=opt.created_by,
        request=OptimizationRequest.model_validate(opt.request), result=_result(opt, ctx),
        error=opt.error)


@action()
def compare_optimizations(ctx: ActionContext, inp: CompareOptimizationsIn) -> OptimizationsComparison:
    """Scenarios side by side: totals and per-channel optimized spend."""
    rows = []
    for oid in inp.optimization_ids:
        opt = _project_optimization(ctx, oid)
        res = _result(opt, ctx)
        row = ScenarioComparison(id=opt.id, name=opt.name, run_id=opt.run_id,
                                 objective=opt.request.get("objective", "fixed_budget"))
        if res is not None:
            row.window, row.totals = res.window, res.totals
            row.channels = [ScenarioChannel(channel=c.channel, current_spend=c.current_spend,
                                            optimized_spend=c.optimized_spend,
                                            delta_pct=c.delta_pct, optimized_roas=c.optimized_roas)
                            for c in res.channels]
        rows.append(row)
    return OptimizationsComparison(scenarios=rows)


def _times(pkg) -> list[str]:
    import pandas as pd
    frame = pd.read_parquet(Path(pkg.path) / "data.parquet", columns=["time"])
    return sorted({str(t) for t in frame["time"]})


@action(agent=False)
def get_run_weeks(ctx: ActionContext, inp: RunWeeksIn) -> RunWeeksOut:
    """The run's modeled weeks, for custom-window pickers (read from the package; instant)."""
    run = project_run(ctx, inp.run_id)
    _, pkg = _run_package(ctx, run)
    return RunWeeksOut(weeks=_times(pkg))


@action(agent=False)
def get_window_spend(ctx: ActionContext, inp: WindowSpendIn) -> WindowSpendOut:
    """Historical spend per paid channel in a window (read from the package; instant)."""
    import pandas as pd

    run = project_run(ctx, inp.run_id)
    cfg, pkg = _run_package(ctx, run)
    media = [pkg.var(vid) for vid in cfg.body.media]
    frame = pd.read_parquet(Path(pkg.path) / "data.parquet",
                            columns=["time", *{v.spend_column for v in media}])
    frame["time"] = frame["time"].astype(str)
    try:
        resolved = inp.window.resolve(sorted(set(frame["time"])))
    except ValueError as e:
        raise ActionError(str(e)) from e
    in_window = frame[frame["time"].isin(set(resolved.times))]
    return WindowSpendOut(window=resolved, channels=[
        ChannelSpend(channel=v.name, variable=v.id,
                     spend=float(pd.to_numeric(in_window[v.spend_column], errors="coerce").sum()))
        for v in media])
