"""Experiment actions and engine (S5, docs/S5_SPEC.md).

An experiment is a base config, a fit budget and scenarios (a hypothesis + config changes).
The engine (`advance`) moves each scenario through materialize -> stage-0 -> quick screening
fit -> score; confirmation full fits run for the scenarios someone confirms. It is called
from the actions here and from the dispatcher hook when a job tagged with experiment_id
ends; it is idempotent and serialized per experiment. With autopilot, finished batches are
reviewed by the modeler agent (an `experiment_review` agent job); otherwise the user decides.
"""
import logging
import threading
from collections import defaultdict
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import BaseModel, Field

from meridian_app.api.actions.configs import _retarget, check_config
from meridian_app.api.actions.data import require_usable
from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.actions.runs import start_fit
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.core import experiment as xp
from meridian_app.core.config import ModelConfig, config_id
from meridian_app.core.scorecard import Scorecard
from meridian_app.store.models import ExperimentOut, ScenarioOut

log = logging.getLogger(__name__)

ACTIVE = ("queued", "stage0", "screening", "confirming")
TERMINAL = ("done", "stopped", "failed")
Preset = Literal["quick", "full"]
_LOCKS: dict[int, threading.Lock] = defaultdict(threading.Lock)


# ---- views ---------------------------------------------------------------------------------


class ScenarioIn(BaseModel):
    name: str = Field(min_length=1, max_length=80, description="Short label, e.g. 'pooled, 12 knots'")
    hypothesis: str = Field("", description="What you expect and why, e.g. 'knots off the promo spikes "
                            "move the peaks from the time effect to promo'")
    changes: xp.ScenarioChanges = Field(default_factory=xp.ScenarioChanges)


class Budget(BaseModel):
    max_fits: int
    confirm_reserve: int
    fits_used: int
    screen_used: int
    confirm_used: int
    screens_left: int = Field(description="Screening fits still available (reserve excluded, queued scenarios counted)")
    fits_left: int
    minutes_per_fit: float | None = Field(None, description="Average fit time in this project")
    minutes_left: float | None = None


class ScenarioView(BaseModel):
    id: int
    batch: int
    rank: int | None = Field(None, description="Leaderboard position among scored scenarios")
    name: str
    hypothesis: str = ""
    summary: str = Field("", description="The changes in words")
    changes: xp.ScenarioChanges | None = None
    status: str
    reason: str = ""
    notes: list[str] = Field(default_factory=list)
    config_id: str | None = None
    screen_run_id: int | None = None
    confirm_run_id: int | None = None
    score: xp.ScenarioScore | None = Field(None, description="Confirmed result if any, else screening")
    screen_score: xp.ScenarioScore | None = None


class ExperimentView(BaseModel):
    experiment: ExperimentOut
    budget: Budget
    scenarios: list[ScenarioView] = Field(default_factory=list, description="Ranked first, then the rest by id")
    base_config_name: str = ""
    promoted_run_id: int | None = None


def _minutes_per_fit(ctx: ActionContext) -> float | None:
    from datetime import datetime
    secs = []
    for j in ctx.store.list_jobs(ctx.require_project(), limit=200):
        if j.kind == "fit" and j.status == "succeeded" and j.started_at and j.finished_at:
            secs.append((datetime.fromisoformat(j.finished_at) - datetime.fromisoformat(j.started_at)).total_seconds())
        if len(secs) >= 10:
            break
    return round(sum(secs) / len(secs) / 60, 1) if secs else None


def _counts(ctx: ActionContext, run_id: int | None) -> bool:
    """A fit counts against the budget unless it was cancelled before it started."""
    if run_id is None:
        return False
    run = ctx.store.get_run(run_id)
    return not (run.status == "cancelled" and run.started_at is None)


def budget_of(ctx: ActionContext, exp: ExperimentOut, scenarios: list[ScenarioOut]) -> Budget:
    screen = sum(_counts(ctx, s.screen_run_id) for s in scenarios)
    confirm = sum(_counts(ctx, s.confirm_run_id) for s in scenarios)
    planned = sum(s.status in ("queued", "stage0") for s in scenarios)
    used = screen + confirm
    mpf = _minutes_per_fit(ctx)
    left = max(0, exp.max_fits - used)
    return Budget(max_fits=exp.max_fits, confirm_reserve=exp.confirm_reserve, fits_used=used,
                  screen_used=screen, confirm_used=confirm,
                  screens_left=max(0, exp.max_fits - exp.confirm_reserve - screen - planned),
                  fits_left=left, minutes_per_fit=mpf, minutes_left=round(left * mpf, 1) if mpf else None)


def ranked(scenarios: list[ScenarioOut]) -> list[tuple[int | None, ScenarioOut]]:
    scored = sorted([s for s in scenarios if s.best_score is not None], key=lambda s: xp.rank_key(s.best_score))
    rest = [s for s in scenarios if s.best_score is None]
    return [(i + 1, s) for i, s in enumerate(scored)] + [(None, s) for s in rest]


def experiment_view(ctx: ActionContext, exp: ExperimentOut, *, detail: bool = True) -> ExperimentView:
    scenarios = ctx.store.list_scenarios(exp.id)
    try:
        base_name = ctx.store.get_config(exp.project_id, exp.base_config_id).name
    except KeyError:
        base_name = ""
    views = [ScenarioView(id=s.id, batch=s.batch, rank=rank, name=s.name, hypothesis=s.hypothesis,
                          summary=s.changes.describe(), changes=s.changes if detail else None, status=s.status,
                          reason=s.reason, notes=s.notes, config_id=s.config_id, screen_run_id=s.screen_run_id,
                          confirm_run_id=s.confirm_run_id, score=s.best_score,
                          screen_score=s.screen_score if detail and s.confirm_score else None)
             for rank, s in ranked(scenarios)]
    return ExperimentView(experiment=exp, budget=budget_of(ctx, exp, scenarios), scenarios=views,
                          base_config_name=base_name, promoted_run_id=exp.promoted_run_id)


def _experiment(ctx: ActionContext, experiment_id: int) -> ExperimentOut:
    try:
        return ctx.store.get_experiment(ctx.require_project(), experiment_id)
    except KeyError:
        raise ActionError(f"unknown experiment {experiment_id}; see list_experiments", 404) from None


# ---- scenario configs ----------------------------------------------------------------------


def _check_scenario(ctx: ActionContext, exp, changes: xp.ScenarioChanges):
    """Experiment rules every scenario must keep: locked media, and (for the agent) priors
    inside the approved envelope unless the user gave this experiment free priors."""
    base = ctx.store.get_config(exp.project_id, exp.base_config_id)
    if exp.lock_media:
        if changes.package_id and changes.package_id != base.package_id:
            raise ActionError("this experiment keeps every media channel: no package change")
        dropped = [c.variable for c in changes.variables if c.variable in base.body.media and c.role != "media"]
        if dropped:
            raise ActionError(f"this experiment keeps every media channel: can't drop or move {dropped}")
    if ctx.actor != "agent" or exp.prior_freedom == "free":
        return
    if changes.prior_width is not None and not 0.5 <= changes.prior_width <= 2:
        raise ActionError(f"prior_width {changes.prior_width:g} is outside the approved envelope (0.5–2); "
                          "ask the user")
    overrides = xp.prior_overrides(changes, non_media_baseline=base.body.non_media_baseline)
    if overrides or changes.prior_width is not None:
        from meridian_app.api.actions import approvals
        merged = {(p.parameter, p.variable): p for p in base.body.priors}
        for p in overrides:
            merged[(p.parameter, p.variable)] = p
        approved, violations = approvals.envelope_check(ctx, base.id, list(merged.values()))
        if approved is None or violations:
            raise ActionError("prior changes outside the approved envelope need the user's approval (or an "
                              "experiment with free priors): " + "; ".join(violations[:4]))


def scenario_body(ctx: ActionContext, exp: ExperimentOut, sc: ScenarioOut) -> tuple[ModelConfig, dict, list[str], bool]:
    """(base config body, scenario config body, notes, retargeted)."""
    pid = exp.project_id
    base = ctx.store.get_config(pid, exp.base_config_id)
    body = base.body
    pkg_id = sc.changes.package_id or base.package_id
    try:
        pkg = ctx.store.get_package(pid, pkg_id)
    except KeyError:
        raise xp.ChangeError(f"unknown package {pkg_id}") from None
    retargeted = pkg_id != base.package_id
    if retargeted:
        require_usable(ctx, pkg_id)
        base_pkg = ctx.store.get_package(pid, base.package_id)
        body = ModelConfig.model_validate(_retarget(body, pkg, body.name, base_pkg))
    n_times, kpi = xp.kpi_by_week(pkg, body.kpi)
    new, notes = xp.materialize(body, sc.changes, pkg, name=f"{exp.name} · {sc.name}",
                                n_times=n_times, kpi_series=kpi)
    return base, new, notes, retargeted


# ---- engine --------------------------------------------------------------------------------


def engine_context(store, dispatcher, bus, project_id: str, actor: str) -> ActionContext:
    return ActionContext(actor=actor, store=store, dispatcher=dispatcher, bus=bus, project_id=project_id)


def advance(store, dispatcher, bus, project_id: str, experiment_id: int) -> str | None:
    """Move an experiment's scenarios forward (idempotent; safe from any thread).

    Returns a [system] notice for the coordinator when an experiment without autopilot has just
    finished its scenarios (no modeler review runs then, so nothing else would tell it)."""
    notice = None
    with _LOCKS[experiment_id]:
        try:
            exp = store.get_experiment(project_id, experiment_id)
        except KeyError:
            return None
        if exp.status in TERMINAL:
            return None
        ctx = engine_context(store, dispatcher, bus, project_id, exp.created_by)
        finished = False
        for sc in store.list_scenarios(exp.id):
            if sc.status not in ACTIVE:
                continue
            try:
                finished |= _step(ctx, exp, sc)
            except Exception as e:  # noqa: BLE001 - one bad scenario must not stall the rest
                log.exception("experiment %s scenario %s: engine error", exp.id, sc.id)
                store.update_scenario(sc.id, status="failed", reason=f"engine error: {type(e).__name__}: {e}")
                finished = True
        if finished:
            exp = store.update_experiment(exp.id, needs_review=True)
        scenarios = store.list_scenarios(exp.id)
        if not any(s.status in ACTIVE for s in scenarios) and exp.status in ("running", "idle") and exp.needs_review:
            if exp.autopilot and exp.status == "running":
                _queue_review(ctx, exp, reason="batch")
            elif not exp.autopilot:
                exp = store.update_experiment(exp.id, status="idle", needs_review=False)
                notice = idle_notice(ctx, exp, scenarios)
        ctx.changed("experiment", exp.id)
    return notice


def idle_notice(ctx: ActionContext, exp: ExperimentOut, scenarios: list[ScenarioOut]) -> str:
    """What a manual experiment's finished batch showed, for the coordinator to relay."""
    budget = budget_of(ctx, exp, scenarios)
    last = max((s.batch for s in scenarios), default=0)
    lines = []
    for s in (s for s in scenarios if s.batch == last):
        sc = s.best_score
        if sc is None:
            lines.append(f"scenario {s.id} '{s.name}': {s.status}" + (f" ({s.reason[:160]})" if s.reason else ""))
            continue
        bits = [f"run {sc.run_id} ({sc.stage})"]
        if sc.r2 is not None:
            bits.append(f"R² {sc.r2:.3f} ({sc.eval_set or 'all'})")
        if sc.baseline_pct is not None:
            bits.append(f"baseline {sc.baseline_pct:.0f}%")
        if sc.max_rhat is not None:
            bits.append(f"max R-hat {sc.max_rhat:.3f}")
        bits.append("gates passed" if sc.gates_passed else "gates failed: " + "; ".join(sc.gate_failures[:2]))
        lines.append(f"scenario {s.id} '{s.name}': " + ", ".join(bits))
    nxt = ("add_scenarios or confirm_scenarios(experiment_id) go on within the budget"
           if budget.fits_left else "the budget is used up; a new experiment needs the user's approval")
    return (f"[system] Experiment {exp.id} ({exp.name}) finished its scenarios and is idle: autopilot is off, so "
            f"the modeler won't review them ({budget.fits_left} fit(s) left). " + " | ".join(lines)
            + f". Tell the user what this batch showed (get_experiment ranks every scenario); {nxt}.")


def _discard(ctx: ActionContext, sc: ScenarioOut, status: str, reason: str, **fields) -> bool:
    ctx.store.update_scenario(sc.id, status=status, reason=reason[:600], **fields)
    return True


def _tags(exp: ExperimentOut, sc: ScenarioOut) -> dict:
    return {"experiment_id": exp.id, "scenario_id": sc.id}


def _step(ctx: ActionContext, exp: ExperimentOut, sc: ScenarioOut) -> bool:
    """Advance one scenario; True when it reached a terminal state (or a scored stage)."""
    store = ctx.store
    if sc.status == "queued":
        if exp.status not in ("running", "idle", "reviewing", "waiting"):
            return False
        try:
            base, body, notes, retargeted = scenario_body(ctx, exp, sc)
        except (xp.ChangeError, ValueError, ActionError, KeyError) as e:
            return _discard(ctx, sc, "discarded", f"can't apply the changes: {e}")
        from meridian_app.api.actions import approvals
        model = ModelConfig.model_validate(body)
        try:  # an identical config exists (e.g. the base itself): reuse it, never rename it
            cfg = store.get_config(exp.project_id, config_id(model))
            notes = [*notes, f"same model as the existing config {cfg.id} ({cfg.name})"]
        except KeyError:
            cfg = store.add_config(exp.project_id, model, actor=ctx.actor, parent_id=base.id)
            cfg = approvals.inherit(ctx, base, cfg, retargeted=retargeted)
            ctx.changed("config", cfg.id)
        check = check_config(ctx, cfg)
        if not check.ok:
            return _discard(ctx, sc, "discarded", "invalid config: " + "; ".join(check.errors[:4]),
                            config_id=cfg.id, notes=notes)
        if cfg.stage0 is not None:  # the same config ran stage-0 before (dedupe)
            sc = store.update_scenario(sc.id, config_id=cfg.id, notes=notes, status="stage0")
            return _after_stage0(ctx, exp, sc)
        pkg = store.get_package(exp.project_id, cfg.package_id)
        h = submit_job(ctx, "stage0", {"config": cfg.body.model_dump(mode="json"), "config_id": cfg.id,
                                       "package_path": pkg.path, **_tags(exp, sc)})
        store.update_scenario(sc.id, config_id=cfg.id, notes=notes, status="stage0", stage0_job_id=h.job_id)
        return False
    if sc.status == "stage0":
        return _after_stage0(ctx, exp, sc)
    return _after_fit(ctx, exp, sc)


def _after_stage0(ctx: ActionContext, exp: ExperimentOut, sc: ScenarioOut) -> bool:
    store = ctx.store
    if sc.stage0_job_id is not None:
        job = store.get_job(sc.stage0_job_id)
        if job.status in ("queued", "running"):
            return False
        if job.status != "succeeded":
            err = (job.error or {}).get("message", job.status)
            return _discard(ctx, sc, "discarded" if job.status != "cancelled" else "cancelled", f"stage-0 {job.status}: {err}")
    cfg = store.get_config(exp.project_id, sc.config_id)
    report = cfg.stage0
    if report is None:
        return _discard(ctx, sc, "discarded", "stage-0 produced no report")
    if not report.get("ok"):
        why = report.get("errors") or [f"{e.get('check')}: {e.get('message')}" for e in report.get("eda", [])
                                       if e.get("status") == "FAIL"]
        return _discard(ctx, sc, "discarded", "stage-0 failed: " + "; ".join(map(str, why[:3])))
    from meridian_app.api.actions.business import check_config_expectations
    rep = check_config_expectations(ctx, cfg)
    hard = [c for c in rep.checks if c.status == "fail" and c.severity == "hard" and clearly_fails(c)]
    if hard:
        return _discard(ctx, sc, "discarded", "the prior already contradicts a hard expectation: "
                        + "; ".join(f"{c.label} ({c.subject}: {c.message or c.value})" for c in hard[:3]))
    if exp.status not in ("running", "reviewing", "waiting", "idle"):
        return False
    scenarios = store.list_scenarios(exp.id)
    screen_used = sum(_counts(ctx, s.screen_run_id) for s in scenarios)
    if screen_used >= exp.max_fits - exp.confirm_reserve:
        return _discard(ctx, sc, "skipped", f"no screening budget left ({exp.max_fits - exp.confirm_reserve} "
                        f"screening fits; {exp.confirm_reserve} kept for confirmation)")
    try:
        h = start_fit(ctx, cfg, exp.screen_preset, extra=_tags(exp, sc))
    except ActionError as e:
        return _discard(ctx, sc, "discarded", f"fit refused: {e}")
    store.update_scenario(sc.id, status="screening", screen_run_id=h.run_id)
    return False


def clearly_fails(check) -> bool:
    """A prior check that rules a scenario out before fitting: the prior clearly contradicts
    the expectation (P(sign) < 25%, or a 90% interval that misses the band entirely). A
    vague or symmetric prior is left for the fit to decide."""
    if check.type == "coef_sign":
        return check.value is not None and check.value < 0.25
    return check.overlap is False


def score_for(ctx: ActionContext, run, stage: str) -> xp.ScenarioScore:
    from meridian_app.api.actions.business import active_items, check_run_expectations
    rep = check_run_expectations(ctx, run.id)
    try:
        card = Scorecard.model_validate(run.scorecard) if run.scorecard else None
    except Exception:  # noqa: BLE001 - an old or partial scorecard
        card = None
    weights = {eid: e.weight for eid, e in active_items(ctx)}
    return xp.score_run(run.id, stage, rep, card, weights)


def _after_fit(ctx: ActionContext, exp: ExperimentOut, sc: ScenarioOut) -> bool:
    stage = "screen" if sc.status == "screening" else "confirm"
    run_id = sc.screen_run_id if stage == "screen" else sc.confirm_run_id
    run = ctx.store.get_run(run_id)
    if run.status in ("queued", "running"):
        return False
    if run.status != "succeeded":
        status = "cancelled" if run.status == "cancelled" else "failed"
        if stage == "confirm" and sc.screen_score is not None:
            # keep the screening result; the confirmation failed
            return _discard(ctx, sc, "screened", f"confirmation fit {run.status}: {run.error or ''}".strip())
        return _discard(ctx, sc, status, f"{stage} fit {run.status}: {run.error or ''}".strip())
    score = score_for(ctx, run, stage)
    field = "screen_score" if stage == "screen" else "confirm_score"
    ctx.store.update_scenario(sc.id, status="screened" if stage == "screen" else "confirmed",
                              **{field: score.model_dump(mode="json")})
    return True


def _queue_review(ctx: ActionContext, exp: ExperimentOut, *, reason: str, answer: str | None = None) -> JobHandle:
    h = submit_job(ctx, "experiment_review", {"experiment_id": exp.id, "reason": reason, "answer": answer})
    ctx.store.update_experiment(exp.id, status="reviewing", needs_review=False, review_job_id=h.job_id, question="")
    return h


def finish_review(store, job, result: dict) -> None:
    """experiment_review finalize: record the modeler's outcome on the experiment."""
    eid = job.payload.get("experiment_id")
    exp = store.get_experiment(job.project_id, eid)
    if exp.review_job_id != job.id or exp.status in TERMINAL:
        return
    from meridian_app.store.repo import _now
    active = any(s.status in ACTIVE for s in store.list_scenarios(eid))
    fields: dict = {"summary": result.get("summary") or exp.summary}
    if result.get("shortlist") is not None:
        fields["shortlist"] = [int(i) for i in result["shortlist"]]
    if job.payload.get("reason") == "stop":
        fields.update(status="stopped", finished_at=_now())
    elif result.get("question"):
        fields.update(status="waiting", question=result["question"])
    elif result.get("finished") and not active:
        fields.update(status="done", finished_at=_now())
    elif active or exp.needs_review:  # work in flight, or results arrived during the review
        fields.update(status="running")
    else:
        fields.update(status="idle", summary=fields["summary"] or "The modeler ended its review without a decision.")
    store.update_experiment(eid, **fields)


def review_status(store, job, status: str, error: dict | None):
    """experiment_review on_status: a failed or cancelled review leaves the experiment idle."""
    if status not in ("failed", "cancelled", "interrupted"):
        return None
    eid = job.payload.get("experiment_id")
    try:
        exp = store.get_experiment(job.project_id, eid)
    except KeyError:
        return None
    if exp.review_job_id != job.id or exp.status != "reviewing":
        return None
    if job.payload.get("reason") == "stop":
        from meridian_app.store.repo import _now
        store.update_experiment(eid, status="stopped", finished_at=_now())
    else:
        msg = f"{error.get('type')}: {error.get('message')}" if error else status
        store.update_experiment(eid, status="idle", summary=f"The modeler's review {status}: {msg}")
    return ("experiment", eid)


def resume_all(store, dispatcher, bus) -> None:
    """After a restart: advance every open experiment (interrupted jobs fail their scenarios)."""
    for p in store.list_projects():
        for exp in store.list_experiments(p.id):
            if exp.status not in TERMINAL:
                try:
                    advance(store, dispatcher, bus, p.id, exp.id)
                except Exception:  # noqa: BLE001
                    log.exception("resuming experiment %s failed", exp.id)


# ---- actions -------------------------------------------------------------------------------


class StartExperimentIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    goal: str = Field("", description="What a good result looks like, in the user's words")
    base_config_id: str
    max_fits: int = Field(12, ge=1, le=60, description="Fit budget: quick and full fits each count 1")
    confirm_reserve: int = Field(2, ge=0, le=10, description="Fits kept for confirmation full fits")
    screen_preset: Preset = "quick"
    confirm_preset: Preset = "full"
    autopilot: bool = Field(True, description="The modeler agent reviews batches and decides the next step")
    prior_freedom: Literal["envelope", "free"] = Field(
        "envelope", description="free: the modeler may set any priors in this experiment's scenarios (the user "
        "approves this with the budget); envelope: its prior changes stay near the approved priors")
    lock_media: bool = Field(False, description="Keep every media channel of the base: scenarios can't drop media "
                             "or change package")
    scenarios: list[ScenarioIn] = Field(default_factory=list, max_length=12,
                                        description="First batch; empty + autopilot = the modeler plans it")


def start_gate(ctx: ActionContext, inp: StartExperimentIn) -> bool:
    """The agent's experiments need the user's approval of the fit budget."""
    return ctx.actor == "agent"


@action(mutates=True, gated=start_gate)
def start_experiment(ctx: ActionContext, inp: StartExperimentIn) -> ExperimentView:
    """Start an experiment: scenarios (hypothesis + config changes) screened with quick fits
    within a fit budget, then the best confirmed with full fits. With autopilot the modeler
    agent plans and reviews batches in the background; a [system] notice follows when it
    finishes or has a question."""
    pid = ctx.require_project()
    try:
        base = ctx.store.get_config(pid, inp.base_config_id)
    except KeyError:
        raise ActionError(f"unknown config {inp.base_config_id}", 404) from None
    require_usable(ctx, base.package_id)
    if inp.confirm_reserve >= inp.max_fits:
        raise ActionError("confirm_reserve must be smaller than max_fits")
    if len(inp.scenarios) > inp.max_fits - inp.confirm_reserve:
        raise ActionError(f"{len(inp.scenarios)} scenarios but only {inp.max_fits - inp.confirm_reserve} "
                          "screening fits in the budget")
    if not inp.scenarios and not inp.autopilot:
        raise ActionError("give at least one scenario (or turn autopilot on to let the modeler plan)")
    rules = SimpleNamespace(project_id=pid, base_config_id=base.id, lock_media=inp.lock_media,
                            prior_freedom=inp.prior_freedom)
    for s in inp.scenarios:  # check them all before creating anything
        _check_scenario(ctx, rules, s.changes)
    exp = ctx.store.add_experiment(pid, name=inp.name, goal=inp.goal, base_config_id=base.id,
                                   max_fits=inp.max_fits, confirm_reserve=inp.confirm_reserve,
                                   screen_preset=inp.screen_preset, confirm_preset=inp.confirm_preset,
                                   autopilot=inp.autopilot, actor=ctx.actor, prior_freedom=inp.prior_freedom,
                                   lock_media=inp.lock_media)
    for s in inp.scenarios:
        ctx.store.add_scenario(exp.id, batch=1, name=s.name, hypothesis=s.hypothesis,
                               changes=s.changes.model_dump(mode="json"), actor=ctx.actor)
    if not inp.scenarios:
        _queue_review(ctx, exp, reason="plan")
    advance(ctx.store, ctx.dispatcher, ctx.bus, pid, exp.id)
    ctx.changed("experiment", exp.id)
    return experiment_view(ctx, ctx.store.get_experiment(pid, exp.id))


@action()
def list_experiments(ctx: ActionContext) -> list[ExperimentOut]:
    """The project's experiments, newest first."""
    return ctx.store.list_experiments(ctx.require_project())


class GetExperimentIn(BaseModel):
    experiment_id: int
    detail: bool = Field(True, description="Include each scenario's full changes")


@action()
def get_experiment(ctx: ActionContext, inp: GetExperimentIn) -> ExperimentView:
    """An experiment with its budget and scenarios, ranked: gates (hard expectations, and
    convergence for confirmed runs), then score (weighted share of expectations met), then wMAPE."""
    return experiment_view(ctx, _experiment(ctx, inp.experiment_id), detail=inp.detail)


class AddScenariosIn(BaseModel):
    experiment_id: int
    scenarios: list[ScenarioIn] = Field(min_length=1, max_length=12)


@action(mutates=True)
def add_scenarios(ctx: ActionContext, inp: AddScenariosIn) -> ExperimentView:
    """Queue a new batch of scenarios (each gets stage-0, then a screening fit if the budget
    allows). Refused beyond the screening budget."""
    exp = _experiment(ctx, inp.experiment_id)
    if exp.status in ("stopped", "failed"):
        raise ActionError(f"experiment {exp.id} is {exp.status}")
    scenarios = ctx.store.list_scenarios(exp.id)
    budget = budget_of(ctx, exp, scenarios)
    if len(inp.scenarios) > budget.screens_left:
        raise ActionError(f"only {budget.screens_left} screening fit(s) left in the budget "
                          f"({budget.fits_left} fits left, {exp.confirm_reserve} kept for confirmation)")
    for s in inp.scenarios:
        _check_scenario(ctx, exp, s.changes)
    batch = max((s.batch for s in scenarios), default=0) + 1
    for s in inp.scenarios:
        ctx.store.add_scenario(exp.id, batch=batch, name=s.name, hypothesis=s.hypothesis,
                               changes=s.changes.model_dump(mode="json"), actor=ctx.actor)
    if exp.status in ("idle", "done"):
        ctx.store.update_experiment(exp.id, status="running", finished_at=None)
    advance(ctx.store, ctx.dispatcher, ctx.bus, exp.project_id, exp.id)
    return experiment_view(ctx, ctx.store.get_experiment(exp.project_id, exp.id), detail=False)


class ConfirmScenariosIn(BaseModel):
    experiment_id: int
    scenario_ids: list[int] = Field(min_length=1, max_length=5)


@action(mutates=True)
def confirm_scenarios(ctx: ActionContext, inp: ConfirmScenariosIn) -> ExperimentView:
    """Re-fit screened scenarios with the confirm preset (full fits): convergence and the
    full gates apply to the result. Each confirmation uses one fit of the budget."""
    exp = _experiment(ctx, inp.experiment_id)
    if exp.status in ("stopped", "failed"):
        raise ActionError(f"experiment {exp.id} is {exp.status}")
    by_id = {s.id: s for s in ctx.store.list_scenarios(exp.id)}
    budget = budget_of(ctx, exp, list(by_id.values()))
    if len(inp.scenario_ids) > budget.fits_left:
        raise ActionError(f"only {budget.fits_left} fit(s) left in the budget")
    todo = []
    for sid in inp.scenario_ids:
        sc = by_id.get(sid)
        if sc is None:
            raise ActionError(f"scenario {sid} is not in experiment {exp.id}")
        if sc.status != "screened":
            raise ActionError(f"scenario {sid} is {sc.status}; only screened scenarios can be confirmed")
        todo.append(sc)
    with _LOCKS[exp.id]:
        for sc in todo:
            cfg = ctx.store.get_config(exp.project_id, sc.config_id)
            h = start_fit(ctx, cfg, exp.confirm_preset, extra=_tags(exp, sc))
            ctx.store.update_scenario(sc.id, status="confirming", confirm_run_id=h.run_id)
        if exp.status in ("idle", "done"):
            ctx.store.update_experiment(exp.id, status="running", finished_at=None)
    ctx.changed("experiment", exp.id)
    return experiment_view(ctx, ctx.store.get_experiment(exp.project_id, exp.id), detail=False)


def _cancel_scenario_jobs(ctx: ActionContext, sc: ScenarioOut):
    ids = [sc.stage0_job_id] + [ctx.store.get_run(r).job_id for r in (sc.screen_run_id, sc.confirm_run_id) if r]
    for jid in ids:
        if jid is None:
            continue
        job = ctx.store.get_job(jid)
        if job.status in ("queued", "running") and ctx.dispatcher is not None:
            ctx.dispatcher.cancel(jid)


class CancelScenarioIn(BaseModel):
    experiment_id: int
    scenario_id: int


@action(mutates=True)
def cancel_scenario(ctx: ActionContext, inp: CancelScenarioIn) -> ExperimentView:
    """Cancel one queued or running scenario (its stage-0 or fit job is cancelled)."""
    exp = _experiment(ctx, inp.experiment_id)
    with _LOCKS[exp.id]:
        sc = next((s for s in ctx.store.list_scenarios(exp.id) if s.id == inp.scenario_id), None)
        if sc is None:
            raise ActionError(f"scenario {inp.scenario_id} is not in experiment {exp.id}")
        if sc.status not in ACTIVE:
            raise ActionError(f"scenario {sc.id} is {sc.status}")
        _cancel_scenario_jobs(ctx, sc)
        if sc.status == "confirming" and sc.screen_score is not None:
            ctx.store.update_scenario(sc.id, status="screened", reason="confirmation cancelled")
        else:
            ctx.store.update_scenario(sc.id, status="cancelled", reason=f"cancelled by the {ctx.actor}")
    advance(ctx.store, ctx.dispatcher, ctx.bus, exp.project_id, exp.id)
    return experiment_view(ctx, ctx.store.get_experiment(exp.project_id, exp.id), detail=False)


class StopExperimentIn(BaseModel):
    experiment_id: int
    summarize: bool = Field(True, description="With autopilot: let the modeler write a shortlist from "
                            "what was screened")


@action(mutates=True)
def stop_experiment(ctx: ActionContext, inp: StopExperimentIn) -> ExperimentView:
    """Stop an experiment: queued and running scenarios are cancelled."""
    exp = _experiment(ctx, inp.experiment_id)
    if exp.status in TERMINAL:
        raise ActionError(f"experiment {exp.id} is already {exp.status}")
    from meridian_app.store.repo import _now
    with _LOCKS[exp.id]:
        for sc in ctx.store.list_scenarios(exp.id):
            if sc.status in ACTIVE:
                _cancel_scenario_jobs(ctx, sc)
                if sc.status == "confirming" and sc.screen_score is not None:
                    ctx.store.update_scenario(sc.id, status="screened", reason="confirmation cancelled (stopped)")
                else:
                    ctx.store.update_scenario(sc.id, status="cancelled", reason="experiment stopped")
        if exp.review_job_id and exp.status == "reviewing" and ctx.dispatcher is not None:
            if ctx.store.get_job(exp.review_job_id).status in ("queued", "running"):
                ctx.dispatcher.cancel(exp.review_job_id)
        screened = any(s.best_score is not None for s in ctx.store.list_scenarios(exp.id))
        if inp.summarize and exp.autopilot and screened:
            _queue_review(ctx, ctx.store.get_experiment(exp.project_id, exp.id), reason="stop")
        else:
            ctx.store.update_experiment(exp.id, status="stopped", finished_at=_now())
    ctx.changed("experiment", exp.id)
    return experiment_view(ctx, ctx.store.get_experiment(exp.project_id, exp.id), detail=False)


class ContinueExperimentIn(BaseModel):
    experiment_id: int
    answer: str = Field(min_length=1, description="The user's answer or instruction for the modeler")


@action(mode="job")
def continue_experiment(ctx: ActionContext, inp: ContinueExperimentIn) -> JobHandle:
    """Pass the user's answer (or a new instruction) to the modeler agent; it reviews the
    experiment again in the background."""
    exp = _experiment(ctx, inp.experiment_id)
    if exp.status in ("stopped", "failed"):
        raise ActionError(f"experiment {exp.id} is {exp.status}")
    if exp.status == "reviewing":
        raise ActionError("the modeler is reviewing right now; try again when it finishes")
    with _LOCKS[exp.id]:
        if exp.status in ("done", "idle"):
            ctx.store.update_experiment(exp.id, finished_at=None)
        if not exp.autopilot:
            ctx.store.update_experiment(exp.id, autopilot=True)
        return _queue_review(ctx, exp, reason="answer", answer=inp.answer)


class PromoteRunIn(BaseModel):
    experiment_id: int
    run_id: int


@action(mutates=True)
def promote_run(ctx: ActionContext, inp: PromoteRunIn) -> ExperimentView:
    """Make one of the experiment's runs the project's reference run (Curves and Optimize
    open it by default)."""
    exp = _experiment(ctx, inp.experiment_id)
    runs = {r for s in ctx.store.list_scenarios(exp.id) for r in (s.screen_run_id, s.confirm_run_id) if r}
    if inp.run_id not in runs:
        raise ActionError(f"run {inp.run_id} is not part of experiment {exp.id}")
    if ctx.store.get_run(inp.run_id).status != "succeeded":
        raise ActionError(f"run {inp.run_id} did not succeed")
    from meridian_app.store.repo import _now
    ctx.store.update_experiment(exp.id, promoted_run_id=inp.run_id, promoted_at=_now())
    ctx.changed("experiment", exp.id)
    ctx.changed("run", inp.run_id)
    return experiment_view(ctx, ctx.store.get_experiment(exp.project_id, exp.id), detail=False)


def promoted_run_id(store, project_id: str) -> int | None:
    """The project's reference run: the most recently promoted experiment run."""
    best = None
    for e in store.list_experiments(project_id):
        if e.promoted_run_id and (best is None or (e.promoted_at or "") > (best.promoted_at or "")):
            best = e
    return best.promoted_run_id if best else None


class SuggestKnotsIn(BaseModel):
    config_id: str
    n_knots: int = Field(ge=1, le=100)
    holdout_weeks: int | None = Field(None, ge=0, description="Default: the config's holdout")
    avoid_spikes: bool = True


class KnotSuggestion(BaseModel):
    knot_locations: list[int]
    n_times: int
    training_weeks: int
    spike_weeks: list[int] = Field(default_factory=list, description="KPI spike weeks the knots avoid")


@action()
def suggest_knots(ctx: ActionContext, inp: SuggestKnotsIn) -> KnotSuggestion:
    """Knot locations spaced evenly over the training weeks, moved off KPI spike weeks, so
    the time effect does not absorb promo and seasonal peaks (use as time_effect knot_list)."""
    pid = ctx.require_project()
    try:
        cfg = ctx.store.get_config(pid, inp.config_id)
    except KeyError:
        raise ActionError(f"unknown config {inp.config_id}", 404) from None
    pkg = ctx.store.get_package(pid, cfg.package_id)
    n_times, kpi = xp.kpi_by_week(pkg, cfg.body.kpi)
    hold = inp.holdout_weeks if inp.holdout_weeks is not None else (
        cfg.body.holdout.n_weeks if cfg.body.holdout.mode == "last_n_weeks" else 0)
    try:
        knots = xp.suggest_knots(n_times, inp.n_knots, kpi, holdout_weeks=hold, avoid_spikes=inp.avoid_spikes)
    except ValueError as e:
        raise ActionError(str(e)) from None
    spikes = sorted(xp.spike_weeks(kpi[:n_times - hold])) if inp.avoid_spikes else []
    return KnotSuggestion(knot_locations=knots, n_times=n_times, training_weeks=n_times - hold, spike_weeks=spikes)


class ExperimentLogIn(BaseModel):
    experiment_id: int
    entries: int = Field(200, ge=0, le=2000, description="Last N transcript entries")


class ReviewJob(BaseModel):
    job_id: int
    status: str
    reason: str = ""
    answer: str | None = None
    summary: str = ""
    question: str = ""
    shortlist: list[int] | None = None
    stopped: str | None = None


class ExperimentLog(BaseModel):
    experiment_id: int
    session_id: str
    reviews: list[ReviewJob] = Field(default_factory=list)
    reviewing: bool = False
    transcript: list[dict[str, Any]] = Field(default_factory=list, description="kind user|text|call|result|finish")
    n_entries: int = 0


@action(agent=False)
def get_experiment_log(ctx: ActionContext, inp: ExperimentLogIn) -> ExperimentLog:
    """The modeler's reviews of an experiment and its latest transcript entries (for the UI)."""
    from meridian_app.agents.background import read_transcript
    exp = _experiment(ctx, inp.experiment_id)
    jobs = sorted((j for j in ctx.store.list_jobs(exp.project_id, limit=500)
                   if j.kind == "experiment_review" and (j.payload or {}).get("experiment_id") == exp.id),
                  key=lambda j: j.id)
    session = f"ex-{exp.id}"
    rows = read_transcript(ctx.store.project_dir(exp.project_id) / "experiments" / session)
    reviews = [ReviewJob(job_id=j.id, status=j.status, reason=(j.payload or {}).get("reason") or "",
                         answer=(j.payload or {}).get("answer"), summary=(j.result or {}).get("summary", ""),
                         question=(j.result or {}).get("question", ""), shortlist=(j.result or {}).get("shortlist"),
                         stopped=(j.result or {}).get("stopped"))
               for j in jobs]
    return ExperimentLog(experiment_id=exp.id, session_id=session, reviews=reviews,
                         reviewing=any(j.status in ("queued", "running") for j in jobs),
                         transcript=rows[-inp.entries:] if inp.entries else [], n_entries=len(rows))


class LeaderBrief(BaseModel):
    scenario_id: int
    name: str
    stage: str
    gates_passed: bool
    score: float | None = None
    r2: float | None = None
    baseline_pct: float | None = None


class ExperimentBrief(BaseModel):
    id: int
    name: str
    status: str
    fits: str = Field(description="fits used / budget")
    question: str = ""
    top: list[LeaderBrief] = Field(default_factory=list, description="Top 3 of the leaderboard")
    promoted_run_id: int | None = None


def experiment_briefs(ctx: ActionContext, limit: int = 3) -> list[ExperimentBrief]:
    """Open experiments plus the latest finished ones, for the coordinator's state summary."""
    out = []
    for exp in ctx.store.list_experiments(ctx.require_project())[:limit]:
        scenarios = ctx.store.list_scenarios(exp.id)
        b = budget_of(ctx, exp, scenarios)
        top = [LeaderBrief(scenario_id=s.id, name=s.name, stage=s.best_score.stage,
                           gates_passed=s.best_score.gates_passed, score=s.best_score.score,
                           r2=s.best_score.r2, baseline_pct=s.best_score.baseline_pct)
               for rank, s in ranked(scenarios) if rank is not None and rank <= 3]
        out.append(ExperimentBrief(id=exp.id, name=exp.name, status=exp.status, fits=f"{b.fits_used}/{b.max_fits}",
                                   question=exp.question, top=top, promoted_run_id=exp.promoted_run_id))
    return out
