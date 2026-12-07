"""Modeler agent: reviews an experiment's batches as a background agent job (docs/S5_SPEC.md).

`run_job(payload, ctx)` is the `experiment_review` job kind. It runs in an agent-lane
thread with its own ADK app (`meridian_modeler`) and one session per experiment
(`ex-<experiment id>`), so its history carries across reviews. The engine wakes it to plan
the first batch, after each finished batch or confirmation, on the user's answer
(`continue_experiment`) and when the user stops the experiment. It acts through the
registry tools (add_scenarios, confirm_scenarios, ...) and ends each review with
finish(summary, shortlist, question), or by ending its turn while scenarios run.
"""
import asyncio
import logging
import time

from google.adk.agents import Agent
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.adk.tools import FunctionTool

from meridian_app import settings
from meridian_app.agents.background import USER_ID, TranscriptJob, drive, read_transcript  # noqa: F401
from meridian_app.agents.models import model_for
from meridian_app.agents.tools import action_context, agent_tools, services

log = logging.getLogger(__name__)

APP_NAME = "meridian_modeler"
MAX_STEPS = 30  # tool calls per review
MAX_SECONDS = 10 * 60
WRAP_UP_STEPS = 3
REGISTRY_TOOLS = ["get_experiment", "add_scenarios", "confirm_scenarios", "cancel_scenario", "suggest_knots",
                  "get_config", "get_run", "compare_runs", "check_expectations", "list_packages",
                  "get_package", "list_expectations", "get_brief", "get_taxonomy", "list_references",
                  "compare_reference"]

INSTRUCTION = """\
You are the modeler of a marketing-mix-modeling app (Google Meridian). You run an
experiment: scenarios (a hypothesis + changes to a base config) are screened with quick
MCMC fits and scored against the user's expectations, within a fit budget the user
approved. You run as a background job and are woken when a batch finishes; the user is
not watching live. Your goal: a model that fits AND meets the business expectations.

How to work:
1. get_experiment shows the budget and the ranked scenarios: gates (the run meets the fit
   targets and no hard expectation failed; confirmed runs must also converge), score
   (weighted share of expectations met),
   fit (test set if there is a holdout, else all data), baseline share, failed checks,
   prior echo (variables whose posterior barely moved from the prior). Read the evidence
   (get_run, check_expectations, compare_runs, the stage-0 report in get_config) before
   proposing more. Scenario ids, leaderboard ranks and run ids are different numbers:
   take a scenario's runs from its screen_run_id / confirm_run_id (the wake-up message names
   them), and never look up a run by a scenario id or rank. Runs outside this experiment
   (e.g. the reference runs) are not scenario results.
2. add_scenarios proposes a batch of 2-5 scenarios. Each has a short name, a hypothesis
   (what you expect to change and why) and changes from the BASE config: package_id,
   variables [{variable, role: media|non_media|control|organic_media|out}], media_input, max_lag,
   adstock_decay, hill_before_adstock, time_effect / spaced_knots (+ avoid_spikes),
   holdout {mode: last_n_weeks, n_weeks}, prior_width, s_curve, roi_priors [{variable, lo,
   hi}] (a media channel's ROI as a 90% interval), contribution_priors [{variable, effect:
   positive|negative|either, pct, lo, hi}] (a non-media treatment's or organic medium's effect
   sign and size in % of outcome; organic effects are positive), organic_media_prior_type. package_id must be an approved package (list_packages shows status).
   The experiment's rules (in the wake-up message) bind: with locked media, every media
   channel stays in and the package can't change; prior changes are free only when the
   user allowed it, otherwise they must stay near the approved priors. Change one or two things at a time from the current best, so the
   effect of each change is readable. Don't repeat a scenario that already ran.
3. What to try, in this order (it is what usually separates a model that is right from one
   that only fits):
   a. The time effect. If the base uses AKS and its stage-0 report warns that knots sit on
      KPI spike weeks, or a fit shows a high baseline share with promotion near zero or price
      with the wrong sign, the trend is absorbing the peaks the drivers should explain. Test
      spaced_knots with avoid_spikes at two counts (about one knot per 7-10 weeks), with the
      AKS base as the reference. Expect in-sample R² to drop: a lower fit with a plausible
      decomposition beats a higher fit from a trend that follows the spikes.
   b. Business signs. With a smooth trend, give the non-media treatments their known direction
      so they can take the peaks: contribution_priors with effect positive for promotion,
      feature/display and distribution, negative for price; sign only (no pct, lo, hi) unless
      the brief or the expectations give a size. Only within the experiment's prior rules; if
      they don't allow it, say so in the summary.
   c. If the fit plateaus well below the target with spaced knots, it isn't structural yet. First
      try (one change each, against the best spaced-knot run): looser non-media priors (sign only,
      no size; a tight size such as 0.03 ± 0.03 caps how much of the peaks a promotion can take,
      and a non-media variable in the prior echo is held by its prior); more spaced knots (about
      one per 4-6 weeks, still avoiding spikes). A reference model on the same data with a much
      higher fit means the specification limits the fit: say so, never that the data can't do better.
   d. If the fit still stays well below the target and the misses fall in weeks no driver
      explains, the KPI itself may carry them (e.g. a volume KPI jumps when the pack-size mix
      shifts, while units don't). You can't change the KPI: finish with a question that names
      those weeks, the likely cause and the alternative measure in the package.
   e. Other levers: dropping variables that overlap others (high VIF or correlation in
      stage-0; of two price variables keep the shelf or base price and drop the average price
      computed from sales, whatever their VIFs); pooled vs year-split package (fewer, longer media series identify better);
      event dummies active only a few weeks as controls (stage-0 warns about these); a
      holdout (e.g. the last 8-13 weeks) to test whether a good in-sample fit generalizes;
      promo/price as controls instead of treatments; prior width to see if results are
      prior-driven (prior echo). A run warning that a channel's ROAS lies below (or above) its
      prior's 90% range means the prior is holding it: test an ROI prior centred where the data
      pull, not only a wider one with the same centre, and don't call the channel data-driven
      while that warning remains. max_lag and adstock for carry-over. S-curves only if the
      brief suggests thresholds (they converge worse). The experiment's rules come first:
      with locked media, don't drop or pool media.
   f. Extra variables, when the brief or the user asks for them: organic media (synergy terms,
      competitor activity, PR) with role organic_media, one scenario at a time against the best
      model. They have no spend, so no ROAS. Read the stage-0 report first: the implied organic
      share (keep the contribution prior type; Meridian's default coefficient prior can imply very
      large shares), the sparse and overlap warnings. A synergy term that only moves contribution
      between itself and its parent channels is not evidence of synergy. Public series (CPI,
      weather, holidays) enter as controls. Organic changes are allowed when media are locked.
   Be suspicious when one change lifts R² far above every other scenario: check that the
   variable it adds isn't computed from the KPI (e.g. a price per KPI unit that moves with
   the pack mix). That is leakage, not a driver.
4. When a candidate meets the targets, or the screening budget runs low, confirm_scenarios
   the best one or two (full fits; convergence then counts). Don't finish before the best
   candidate is confirmed, unless no fits are left.
5. Stop when: a confirmed scenario passes the gates and meets the targets; the budget is
   used up; or two batches in a row brought no improvement. Then finish.
6. finish(summary, shortlist, question): shortlist = up to 3 scenario ids, best first. The
   summary gives, for each shortlisted scenario, its key numbers (fit, baseline share,
   expectations met / failed) and why it ranks there, what the experiment showed (which
   changes helped or hurt), and open risks. Ask a question only if the user must decide
   something (e.g. a trade-off between fit and plausibility, or more budget).
   While scenarios are still running you can't finish: end your turn and you will be
   woken when they are done.

Evidence rules: never invent numbers; quote get_experiment / get_run. Anchor every claim
in a comparison with the base config's own fit (listed as reference runs; if there is none,
put the base config unchanged in your first batch as the reference) or with another
scenario that differs in one change. A prior is not a result: don't compare a prior
(stage-0) number with a fitted one to claim an improvement. When scenarios tie (same score,
fit within ~0.01 R², baseline within ~2 points), say they tie and that the evidence
doesn't separate them; never invent a cause for a difference the numbers don't show.
Prior echo: compare only the "prior echo" counts on these lines (one measure for every
run); get_run's review checks count differently. A run whose sampler diverged (max R-hat
in the tens or more, R² far below 0) is a failed fit: report it as such. Its posterior
numbers (coefficients, contributions, prior shifts) are starting values, not estimates:
never build a diagnosis on them. If every run fails, look for a cause the scenarios
share (stage-0 warnings of the base) and say what you can't tell.
Reference models (list_references, compare_reference) are another team's numbers: context for
your summary, never a goal, unless the experiment's goal says so.
Units: ROAS is outcome per unit of spend; contribution and baseline are percent of total
outcome. Be economical: at most {max_steps} tool calls per review.
"""


class _Job(TranscriptJob):
    def __init__(self, payload: dict, ctx):
        store = services().store
        self.store = store
        self.project_id: str = ctx.project_id
        self.experiment_id = int(payload["experiment_id"])
        self.session_id = f"ex-{self.experiment_id}"
        self.workdir = store.project_dir(self.project_id) / "experiments" / self.session_id
        super().__init__(ctx, self.workdir / "transcript.jsonl")


def _tools(job: _Job) -> list:
    def finish(summary: str, shortlist: list[int], question: str = "") -> dict:
        """End this review: the summary, shortlist and question go to the coordinator and the user.

        Args:
            summary: Results of the shortlisted scenarios, what the experiment showed, open risks.
            shortlist: Up to 3 scenario ids, best first (may be empty if nothing worked).
            question: Only if the user must decide something before you can continue.
        """
        from meridian_app.api.actions.experiments import ACTIVE
        scenarios = job.store.list_scenarios(job.experiment_id)
        ids = {s.id for s in scenarios}
        bad = [i for i in shortlist if i not in ids]
        if bad:
            return {"error": f"not scenarios of this experiment: {bad}"}
        running = [s.id for s in scenarios if s.status in ACTIVE]
        if running and not question:
            return {"error": f"scenarios {running} are still running: end your turn without finish; "
                             "you'll be woken when they are done"}
        job.finished = {"summary": summary, "shortlist": list(shortlist)[:3], "question": question}
        return {"ok": True, "note": "the review ends now"}

    return [*agent_tools(REGISTRY_TOOLS), FunctionTool(finish)]


def _situation(job: _Job) -> str:
    """A compact text view of the experiment for the wake-up message."""
    from meridian_app.api.actions.experiments import experiment_view
    view = experiment_view(action_context(job.project_id), job.store.get_experiment(job.project_id, job.experiment_id),
                           detail=False)
    e, b = view.experiment, view.budget
    lines = [f"Experiment {e.id} '{e.name}' (status {e.status}). Goal: {e.goal or '(none given)'}",
             f"Base config {e.base_config_id} ({view.base_config_name}). Screening preset {e.screen_preset}, "
             f"confirmation preset {e.confirm_preset}.",
             "Rules: " + ("prior changes are free (the user allowed any priors)" if e.prior_freedom == "free"
                          else "prior changes must stay near the approved priors (mean ±25%, sd ×0.5–2); "
                               "none approved means no prior changes")
             + "; " + ("media locked: keep every media channel, no package change" if e.lock_media
                       else "media can change") + ".",
             "Reference runs of the base config: " + (_reference_runs(job, e.base_config_id) or
                                                      "none (add the base unchanged as a reference scenario)"),
             f"Budget: {b.fits_used}/{b.max_fits} fits used; {b.screens_left} screening fits left, "
             f"{b.fits_left} fits left in all ({b.confirm_reserve} kept for confirmation)"
             + (f"; ~{b.minutes_per_fit} min per fit." if b.minutes_per_fit else "."),
             "Scenarios, best first (scenario ids, leaderboard ranks and run ids are different numbers):"]
    for s in view.scenarios[:20]:
        lines.append(_scenario_line(s))
    if len(view.scenarios) > 20:
        lines.append(f"- ... {len(view.scenarios) - 20} more (get_experiment)")
    return "\n".join(lines)


def _scenario_line(s) -> str:
    """One scenario, with every id named, e.g. 'rank 1 · scenario 3 [screened] ... runs: screening 7'."""
    runs = [f"screening run {s.screen_run_id}" if s.screen_run_id else "",
            f"confirmation run {s.confirm_run_id}" if s.confirm_run_id else ""]
    runs = ", ".join(r for r in runs if r) or "no run yet"
    head = (f"- {'rank ' + str(s.rank) if s.rank else 'unranked'} · scenario {s.id} [{s.status}] "
            f"'{s.name}' (config {s.config_id or '-'}; {runs}): {s.summary}")
    sc = s.score
    if sc is None:
        return head + (f" -> {s.reason[:200]}" if s.reason else "")
    parts = [f"{sc.stage} result from run {sc.run_id}", f"gates {'ok' if sc.gates_passed else 'FAIL'}",
             f"score {sc.score if sc.score is not None else 'n/a'}"]
    if sc.r2 is not None and sc.wmape is not None:
        parts.append(f"{sc.eval_set} R² {sc.r2:.3f}, wMAPE {sc.wmape:.1%}")
    if sc.baseline_pct is not None:
        parts.append(f"baseline {sc.baseline_pct:.0f}%")
    if sc.prior_echo is not None:
        parts.append(f"prior echo {sc.prior_echo}")
    if sc.max_rhat is not None:
        parts.append(f"max R-hat {sc.max_rhat:.2f}"
                     + (" (the sampler diverged: a failed fit, not evidence about the change)"
                        if sc.max_rhat > 10 else ""))
    line = head + " -> " + ", ".join(parts)
    if sc.gate_failures:
        line += f"; gate failures: {'; '.join(sc.gate_failures[:3])}"
    other = [f for f in sc.failed if not any(f.split(':')[0] in g for g in sc.gate_failures)]
    if other:
        line += f"; other failed checks: {'; '.join(other[:3])}"
    if s.reason:
        line += f" ({s.reason[:160]})"
    return line


def _reference_runs(job: _Job, base_id: str) -> str:
    """Successful fits of the base model (any sampler preset), newest first, in one line."""
    from meridian_app.api.actions.runs import run_brief
    from meridian_app.core.config import config_id
    from meridian_app.core.experiment import prior_echo
    store, pid = job.store, job.project_id
    try:
        base = store.get_config(pid, base_id).body
    except KeyError:
        return ""
    same = config_id(base.model_copy(update={"sampler": base.sampler.__class__()}))
    out = []
    for r in store.list_runs(pid):
        if r.status != "succeeded":
            continue
        try:
            body = store.get_config(pid, r.config_id).body
        except KeyError:
            continue
        if config_id(body.model_copy(update={"sampler": base.sampler.__class__()})) != same:
            continue
        b = run_brief(r)
        card = r.scorecard or {}
        baseline = (card.get("contributions") or {}).get("baseline_pct")
        echo = prior_echo(card.get("prior_shift") or [])
        out.append(f"run {r.id} ({r.preset}): {b.eval_set} R² {b.r2:.3f}, MAPE {b.mape:.1%}"
                   + (f", baseline {baseline:.0f}%" if baseline is not None else "")
                   + (f", prior echo {echo}" if echo is not None else "")
                   + (f", max R-hat {b.max_rhat:.2f}" if b.max_rhat is not None else "")
                   if b.r2 is not None and b.mape is not None else f"run {r.id} ({r.preset})")
        if len(out) >= 3:
            break
    return "; ".join(out)


def _other_runs(job: _Job, limit: int = 3) -> str:
    """The best successful runs in the project outside this experiment (other configs or
    experiments), scored like scenarios, so a better starting point can't go unnoticed."""
    from meridian_app.api.actions.experiments import score_for
    from meridian_app.core.experiment import rank_key
    store, pid = job.store, job.project_id
    mine = {r for s in store.list_scenarios(job.experiment_id) for r in (s.screen_run_id, s.confirm_run_id) if r}
    ctx = action_context(pid)
    scored = []
    for r in store.list_runs(pid)[:40]:
        if r.status != "succeeded" or r.id in mine or not r.scorecard:
            continue
        try:
            scored.append((score_for(ctx, r, "confirm" if r.preset == "full" else "screen"), r))
        except Exception:  # noqa: BLE001 - an old scorecard the checks can't read
            continue
    scored.sort(key=lambda x: rank_key(x[0]))
    lines = []
    for sc, r in scored[:limit]:
        cfg = store.get_config(pid, r.config_id)
        fit = f"{sc.eval_set} R² {sc.r2:.3f}" if sc.r2 is not None else ""
        lines.append(f"- run {r.id} ({r.preset}) of config {cfg.id} '{cfg.name}' (package {cfg.package_id}, "
                     f"{len(cfg.body.priors)} explicit priors): gates {'ok' if sc.gates_passed else 'FAIL'}, "
                     f"score {sc.score}, {fit}"
                     + (f", baseline {sc.baseline_pct:.0f}%" if sc.baseline_pct is not None else "")
                     + (f"; gate failures: {'; '.join(sc.gate_failures[:2])}" if sc.gate_failures else ""))
    return "\n".join(lines)


def _first_message(payload: dict, job: _Job) -> str:
    reason = payload.get("reason") or "batch"
    situation = _situation(job)
    if reason == "answer":
        return f"[user answer] {payload.get('answer') or ''}\n\n[system] Current state:\n{situation}"
    if reason == "plan":
        others = _other_runs(job)
        return (f"[system] A new experiment started; plan its first batch with add_scenarios.\n\n{situation}\n\n"
                + (f"Best runs elsewhere in this project (not part of this experiment):\n{others}\nIf one of "
                   "them already meets the goal better than the base, say so: scenarios change the base, so "
                   "a better starting point may mean asking the user (finish with a question) to restart "
                   "the experiment from that config.\n\n" if others else "")
                + "Look at the base config (get_config, including its stage-0 report), the brief and the "
                "expectations first.")
    if reason == "stop":
        return (f"[system] The user stopped the experiment. Don't add or confirm scenarios: call finish now "
                f"with a shortlist from what was screened.\n\n{situation}")
    return (f"[system] Scenarios finished since your last review. Decide the next step: add_scenarios, "
            f"confirm_scenarios, or finish.\n\n{situation}")


async def _run(payload: dict, job: _Job) -> str:
    svc = DatabaseSessionService(f"sqlite+aiosqlite:///{settings.sessions_db_path()}",
                                 connect_args={"timeout": 30})
    try:
        agent = Agent(name="modeler", model=model_for("modeler"),
                      description="Runs Meridian model experiments within a fit budget.",
                      instruction=INSTRUCTION.replace("{max_steps}", str(MAX_STEPS)), tools=_tools(job))
        runner = Runner(app=App(name=APP_NAME, root_agent=agent), session_service=svc)
        if await svc.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=job.session_id) is None:
            await svc.create_session(app_name=APP_NAME, user_id=USER_ID, session_id=job.session_id,
                                     state={"project_id": job.project_id, "experiment_id": job.experiment_id})
        message = _first_message(payload, job)
        job.record("user", text=message)
        why = await drive(job, runner, session_id=job.session_id, message=message, max_calls=MAX_STEPS,
                          deadline=time.monotonic() + MAX_SECONDS)
        if why == "budget" or (why == "done" and payload.get("reason") == "stop"):
            nudge = ("[system] Step or time budget for this review reached." if why == "budget"
                     else "[system] You stopped without calling finish.")
            nudge += " Call finish now (or end your turn if scenarios are still running)."
            job.record("user", text=nudge)
            why = await drive(job, runner, session_id=job.session_id, message=nudge,
                              max_calls=job.calls + WRAP_UP_STEPS, deadline=time.monotonic() + 120)
        return why
    finally:
        await svc.close()


def run_job(payload: dict, ctx) -> dict:
    job = _Job(payload, ctx)
    ctx.progress("start", f"modeler review of experiment {job.experiment_id} ({payload.get('reason')})")
    why = asyncio.run(_run(payload, job))
    finished = job.finished or {}
    summary = finished.get("summary") or {
        "cancelled": "review cancelled", "budget": "stopped at the review's step budget",
    }.get(why, "")
    job.record("finish", summary=summary, question=finished.get("question", ""),
               shortlist=finished.get("shortlist"), why=why)
    return {"summary": summary, "shortlist": finished.get("shortlist"), "question": finished.get("question", ""),
            "finished": bool(job.finished), "experiment_id": job.experiment_id, "session_id": job.session_id,
            "tool_calls": job.calls, "stopped": why}
