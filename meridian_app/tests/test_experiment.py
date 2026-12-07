"""S5 experiment engine: scenario changes, knots, ranking, the engine with fake jobs, and the
modeler agent with a scripted FakeLlm (docs/S5_SPEC.md)."""
import json
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from meridian_app.agents.chat import _experiment_notice, job_summary
from meridian_app.agents.tools import bind_services
from meridian_app.api.actions import experiments as ex
from meridian_app.api.registry import REGISTRY, ActionContext
from meridian_app.core import experiment as xp
from meridian_app.core.config import ModelConfig, ParamPrior
from meridian_app.core.expectations import ExpectationCheck, ExpectationReport
from meridian_app.core.scorecard import Contributions, Convergence, FitMetric, PriorShift, Scorecard
from meridian_app.events import EventBus
from meridian_app.jobs import kinds
from meridian_app.jobs.protocol import JobContext
from meridian_app.tests.test_api import act, client, config, make_package, project  # noqa: F401


# ---- knots ---------------------------------------------------------------------------------


def test_suggest_knots_spacing_and_spikes():
    assert xp.suggest_knots(100, 5) == [0, 25, 50, 74, 99]
    assert xp.suggest_knots(100, 5, holdout_weeks=20) == [0, 20, 40, 59, 79]
    kpi = np.full(60, 100.0) + np.sin(np.arange(60))
    kpi[[29, 30]] = 400.0  # a promo spike where the middle knot would go
    knots = xp.suggest_knots(60, 3, kpi)
    assert 29 not in knots and 30 not in knots and len(knots) == 3 and knots[0] == 0
    assert xp.spike_weeks(kpi) >= {29, 30}
    assert xp.suggest_knots(60, 3, kpi, avoid_spikes=False) == [0, 30, 59]
    with pytest.raises(ValueError):
        xp.suggest_knots(10, 10)


def test_aks_knots_on_spikes_warning():
    kpi = np.full(104, 100.0) + 3 * np.sin(np.arange(104))
    spikes = [20, 45, 60, 81, 95]
    kpi[spikes] = 300.0
    assert xp.spike_weeks(kpi) == set(spikes)
    # 12 knots, 4 of them on spikes: chance would put about 0.6 there.
    on = sorted({0, 10, 30, 40, 55, 70, 90, 103, *spikes[:4]})
    note = xp.knots_on_spikes_warning(on, kpi)
    assert note and "4 of the 5 KPI spike weeks (weeks 20, 45, 60, 81)" in note and "suggest_knots" in note
    assert xp.knots_on_spikes_warning(xp.suggest_knots(104, 12, kpi), kpi) is None
    assert xp.knots_on_spikes_warning([0, 20, 50, 103], kpi) is None  # one hit is not a pattern
    # Dense knots hit spikes by chance: 80 of 104 weeks, all 5 spikes -> P ~ 0.27, no warning.
    dense = [w for w in range(104) if w % 5 != 2][:80]
    assert set(spikes) <= set(dense) and xp.knots_on_spikes_warning(dense, kpi) is None


# ---- materialize ---------------------------------------------------------------------------


def _pkg(client, pid, name="m"):  # noqa: F811
    return make_package(client.app.state.store, pid, name=name)


def test_materialize_changes(client, project):  # noqa: F811
    store = client.app.state.store
    pkg = store.get_package(project.id, project.package_id)
    base = ModelConfig(package_id=pkg.meta.id, kpi="kpi", revenue_per_kpi="rpk", media=["tv", "search"],
                       non_media_treatments=["tpr"], controls=["acv"],
                       priors=[ParamPrior.lognormal("roi_m", 2.0, 1.0, variable="tv"),
                               ParamPrior(parameter="contribution_n", variable="tpr", family="truncated_normal",
                                          loc=0.05, scale=0.05, low=-1, high=1)])
    n, kpi = xp.kpi_by_week(pkg, "kpi")
    ch = xp.ScenarioChanges(variables=[xp.VariableChange(variable="tv", role="out"),
                                       xp.VariableChange(variable="tpr", role="control")],
                            max_lag=4, holdout={"mode": "last_n_weeks", "n_weeks": 6}, prior_width=2.0,
                            s_curve=True)
    body, notes = xp.materialize(base, ch, pkg, name="x", n_times=n, kpi_series=kpi)
    cfg = ModelConfig.model_validate(body)
    assert cfg.media == ["search"] and cfg.non_media_treatments == [] and cfg.controls == ["acv", "tpr"]
    assert cfg.max_lag == 4 and cfg.holdout.n_weeks == 6
    assert cfg.time_effect.mode == "knot_list" and max(cfg.time_effect.knot_locations) < n - 6
    assert any("AKS sees holdout weeks" in t for t in notes)
    # tv's roi prior and tpr's contribution prior left with their roles; the roi default got widened
    keys = {(p.parameter, p.variable) for p in cfg.priors}
    assert ("roi_m", "tv") not in keys and ("contribution_n", "tpr") not in keys
    roi = next(p for p in cfg.priors if p.parameter == "roi_m")
    assert roi.variable is None and roi.scale == pytest.approx(0.9 * 2)
    assert next(p for p in cfg.priors if p.parameter == "slope_m").family == "lognormal"
    assert "tv out" in ch.describe() and "holdout 6w" in ch.describe()
    # spaced knots + explicit priors; a package 'excluded' variable can't come in
    body, _ = xp.materialize(base, xp.ScenarioChanges(spaced_knots=4, priors=[
        ParamPrior.lognormal("roi_m", 3.0, 1.0, variable="search")]), pkg, name="y", n_times=n, kpi_series=kpi)
    cfg = ModelConfig.model_validate(body)
    assert len(cfg.time_effect.knot_locations) == 4 and any(p.variable == "search" for p in cfg.priors)
    with pytest.raises(xp.ChangeError, match="not in package"):
        xp.materialize(base, xp.ScenarioChanges(variables=[xp.VariableChange(variable="nope", role="out")]),
                       pkg, name="z")
    with pytest.raises(xp.ChangeError, match="can't be media"):
        xp.materialize(base, xp.ScenarioChanges(variables=[xp.VariableChange(variable="acv", role="media")]),
                       pkg, name="z")
    with pytest.raises(ValueError, match="not both"):
        xp.ScenarioChanges(time_effect={"mode": "aks"}, spaced_knots=3)


# ---- scoring -------------------------------------------------------------------------------


def _check(eid, typ, status, severity="soft", label="x", value=None):
    return ExpectationCheck(expectation_id=eid, type=typ, label=label, subject="s", status=status,
                            severity=severity, value=value)


def _card(r2=0.9, wmape=0.05, baseline=70.0, rhat=1.02, test=False):
    fit = [FitMetric(eval_set="all", r2=r2, mape=wmape, wmape=wmape)]
    if test:
        fit.append(FitMetric(eval_set="test", r2=r2 - 0.2, mape=wmape * 2, wmape=wmape * 2))
    return Scorecard(outcome="revenue", fit=fit, convergence=Convergence(max_rhat=rhat),
                     contributions=Contributions(baseline_pct=baseline),
                     prior_shift=[PriorShift(parameter="roi_m", variable="TV", sd_ratio=0.95, shift_sd=0.1),
                                  PriorShift(parameter="roi_m", variable="S", sd_ratio=0.4, shift_sd=1.0)])


def test_score_and_rank():
    rep = ExpectationReport(basis="posterior", checks=[
        _check(1, "fit_target", "pass"), _check(2, "mroas_floor", "pass"), _check(2, "mroas_floor", "fail"),
        _check(3, "convergence_target", "fail", value=1.3), _check(4, "coef_sign", "na")])
    s = xp.score_run(7, "screen", rep, _card(), {1: 1.0, 2: 1.0, 3: 1.0})
    assert s.gates_passed and s.score == pytest.approx(0.75)  # convergence ignored on a screen
    assert s.n_na == 1 and s.prior_echo == 1 and s.baseline_pct == 70.0 and s.eval_set == "all"
    c = xp.score_run(8, "confirm", rep, _card(), {1: 1.0, 2: 1.0, 3: 1.0})
    assert not c.gates_passed and "convergence target missed" in c.gate_failures[0]
    hard = ExpectationReport(basis="posterior", checks=[_check(5, "coef_sign", "fail", severity="hard", label="price<0")])
    h = xp.score_run(9, "screen", hard, _card(test=True), {})
    assert not h.gates_passed and h.eval_set == "test" and h.score == 0.0
    a = s.model_copy(update={"score": 0.9, "wmape": 0.08})
    b = s.model_copy(update={"score": 0.9, "wmape": 0.05})
    order = sorted([h, a, None, b], key=xp.rank_key)
    assert order == [b, a, h, None]
    # missing a fit target fails the gates; among failures a sane fit beats more business passes
    fits = ExpectationReport(basis="posterior", checks=[
        _check(1, "fit_target", "fail", label="R² ≥ 0.80", value=-55.1), _check(2, "contribution_band", "pass"),
        _check(3, "mroas_floor", "pass")])
    awful = xp.score_run(10, "screen", fits, _card(r2=-55.1, wmape=0.92), {})
    assert not awful.gates_passed and awful.gate_failures == ["fit target missed: R² ≥ 0.80 (got -55.1)"]
    weak = xp.score_run(11, "screen", ExpectationReport(basis="posterior", checks=[
        _check(1, "fit_target", "fail", label="R² ≥ 0.80", value=0.33), _check(2, "contribution_band", "fail")]),
        _card(r2=0.33, wmape=0.16), {})
    assert awful.score > weak.score and sorted([awful, weak], key=xp.rank_key) == [weak, awful]
    bare = xp.score_run(12, "screen", ExpectationReport(basis="posterior"), _card(r2=-2.0), {})
    assert bare.gate_failures == ["fit worse than the mean: all R² -2"]


# ---- engine with fake jobs ---------------------------------------------------------------------


def _ok_stage0(store, pid, sc, **extra):
    store.set_config_stage0(pid, sc.config_id, {"config_id": sc.config_id, "ok": True, "errors": [], **extra})
    store.update_job(sc.stage0_job_id, status="succeeded")


def _fit_done(store, run_id, card: Scorecard, status="succeeded"):
    run = store.update_run(run_id, status=status, scorecard=card.model_dump(mode="json"),
                           started_at="2026-12-02T10:00:00+00:00", finished_at="2026-12-02T10:03:00+00:00")
    store.update_job(run.job_id, status=status, started_at=run.started_at, finished_at=run.finished_at)


def _advance(client, pid, eid):  # noqa: F811
    st = client.app.state
    return ex.advance(st.store, st.dispatcher, st.bus, pid, eid)


def _scen(store, eid):
    return {s.name: s for s in store.list_scenarios(eid)}


def test_engine_screens_ranks_confirms(client, project, config):  # noqa: F811
    store, pid = client.app.state.store, project.id
    view = act(client, "start_experiment", pid, name="search", base_config_id=config["id"], max_fits=6,
               confirm_reserve=1, autopilot=False, scenarios=[
                   {"name": "base", "hypothesis": "reference"},
                   {"name": "tpr control", "changes": {"variables": [{"variable": "tpr", "role": "control"}]}},
                   {"name": "no tv", "changes": {"variables": [{"variable": "tv", "role": "out"}]}},
                   {"name": "bad", "changes": {"variables": [{"variable": "nope", "role": "out"}]}}])
    eid = view["experiment"]["id"]
    sc = _scen(store, eid)
    assert sc["bad"].status == "discarded" and "not in package" in sc["bad"].reason
    # the no-change scenario reuses the base config without renaming it
    assert sc["base"].config_id == config["id"] and act(client, "get_config", pid, config_id=config["id"])["name"] == "base"
    assert any("same model as the existing config" in n for n in sc["base"].notes)
    assert {sc[n].status for n in ("base", "tpr control", "no tv")} == {"stage0"}
    assert view["budget"]["screens_left"] == 2  # 6 - 1 reserve - 3 planned
    jobs = client.app.state.dispatcher.submitted
    assert [j.kind for j in jobs] == ["stage0"] * 3 and all(j.payload["experiment_id"] == eid for j in jobs)
    # stage-0: two pass, one fails
    _ok_stage0(store, pid, sc["base"])
    _ok_stage0(store, pid, sc["tpr control"])
    store.set_config_stage0(pid, sc["no tv"].config_id, {"config_id": sc["no tv"].config_id, "ok": False,
                                                         "errors": ["EDA: something"]})
    store.update_job(sc["no tv"].stage0_job_id, status="succeeded")
    _advance(client, pid, eid)
    sc = _scen(store, eid)
    assert sc["no tv"].status == "discarded" and "stage-0 failed: EDA: something" in sc["no tv"].reason
    assert sc["base"].status == sc["tpr control"].status == "screening"
    fits = [j for j in client.app.state.dispatcher.submitted if j.kind == "fit"]
    assert len(fits) == 2 and {j.payload["scenario_id"] for j in fits} == {sc["base"].id, sc["tpr control"].id}
    assert store.get_run(sc["base"].screen_run_id).preset == "quick"
    # screening results: tpr-control fits better
    _fit_done(store, sc["base"].screen_run_id, _card(r2=0.7, wmape=0.12))
    assert _advance(client, pid, eid) is None
    assert store.get_experiment(pid, eid).status == "running"  # one still screening
    _fit_done(store, sc["tpr control"].screen_run_id, _card(r2=0.92, wmape=0.04))
    notice = _advance(client, pid, eid)
    exp = store.get_experiment(pid, eid)
    assert exp.status == "idle"  # autopilot off: waits for the user
    # ... and the coordinator is told (rehearsal 2: nothing reported a manual batch's end)
    assert notice.startswith(f"[system] Experiment {eid} ") and "autopilot is off" in notice
    assert "'tpr control': run" in notice and "R² 0.920" in notice and "'no tv': discarded" in notice
    assert "add_scenarios or confirm_scenarios" in notice
    assert _advance(client, pid, eid) is None  # once
    view = act(client, "get_experiment", pid, experiment_id=eid)
    ranked = [s["name"] for s in view["scenarios"] if s["rank"]]
    assert ranked == ["tpr control", "base"] and view["budget"]["fits_used"] == 2
    top = view["scenarios"][0]
    assert top["score"]["stage"] == "screen" and top["score"]["r2"] == pytest.approx(0.92)
    # budget: 2 screens used, reserve 1 -> 3 screening fits left; 4 is refused
    r = client.post(f"/api/projects/{pid}/actions/add_scenarios", json={
        "experiment_id": eid, "scenarios": [{"name": f"s{i}"} for i in range(4)]})
    assert r.status_code == 400 and "only 3 screening fit(s) left" in r.text
    # confirm the best: a full fit
    view = act(client, "confirm_scenarios", pid, experiment_id=eid, scenario_ids=[top["id"]])
    sc = _scen(store, eid)
    assert sc["tpr control"].status == "confirming" and store.get_run(sc["tpr control"].confirm_run_id).preset == "full"
    _fit_done(store, sc["tpr control"].confirm_run_id, _card(r2=0.93, wmape=0.04, rhat=1.01))
    _advance(client, pid, eid)
    view = act(client, "get_experiment", pid, experiment_id=eid)
    assert view["scenarios"][0]["score"]["stage"] == "confirm" and view["scenarios"][0]["status"] == "confirmed"
    assert view["budget"]["fits_used"] == 3
    # the scenario's config is an ordinary config the user can open
    cfg = act(client, "get_config", pid, config_id=sc["tpr control"].config_id)
    assert cfg["parent_id"] == config["id"] and cfg["body"]["controls"] == ["acv", "tpr"]
    assert cfg["name"] == "search · tpr control"
    # promote
    run_id = sc["tpr control"].confirm_run_id
    act(client, "promote_run", pid, experiment_id=eid, run_id=run_id)
    assert ex.promoted_run_id(store, pid) == run_id
    assert next(r for r in act(client, "list_runs", pid) if r["id"] == run_id)["promoted"] is True
    # stop: nothing active -> stopped at once (autopilot off)
    view = act(client, "stop_experiment", pid, experiment_id=eid)
    assert view["experiment"]["status"] == "stopped"


def test_stop_cancels_and_skips_beyond_budget(client, project, config):  # noqa: F811
    store, pid = client.app.state.store, project.id
    view = act(client, "start_experiment", pid, name="small", base_config_id=config["id"], max_fits=2,
               confirm_reserve=1, autopilot=False, scenarios=[{"name": "a", "changes": {"max_lag": 4}}])
    eid = view["experiment"]["id"]
    # the reserve keeps one fit for confirmation: only one screening fit fits the budget
    r = client.post(f"/api/projects/{pid}/actions/add_scenarios", json={
        "experiment_id": eid, "scenarios": [{"name": "b", "changes": {"max_lag": 2}}]})
    assert r.status_code == 400
    sc = _scen(store, eid)["a"]
    _ok_stage0(store, pid, sc)
    _advance(client, pid, eid)
    sc = _scen(store, eid)["a"]
    assert sc.status == "screening"
    view = act(client, "stop_experiment", pid, experiment_id=eid)
    sc = _scen(store, eid)["a"]
    assert view["experiment"]["status"] == "stopped" and sc.status == "cancelled"
    assert store.get_job(store.get_run(sc.screen_run_id).job_id).status == "cancelled"
    r = client.post(f"/api/projects/{pid}/actions/add_scenarios", json={"experiment_id": eid, "scenarios": [{"name": "c"}]})
    assert r.status_code == 400 and "stopped" in r.text


def test_autopilot_reviews_and_notices(client, project, config):  # noqa: F811
    store, pid = client.app.state.store, project.id
    view = act(client, "start_experiment", pid, name="auto", base_config_id=config["id"], goal="fit well")
    eid = view["experiment"]["id"]
    exp = store.get_experiment(pid, eid)
    review = store.get_job(exp.review_job_id)
    assert exp.status == "reviewing" and review.kind == "experiment_review" and review.payload["reason"] == "plan"
    # the review adds a batch (as the modeler would), then ends without finishing
    agent = ActionContext(actor="agent", store=store, dispatcher=client.app.state.dispatcher, bus=EventBus(),
                          project_id=pid)
    REGISTRY["add_scenarios"].fn(agent, REGISTRY["add_scenarios"].input_model(
        experiment_id=eid, scenarios=[{"name": "lag4", "changes": {"max_lag": 4}}]))
    with pytest.raises(Exception, match="envelope"):  # the agent can't widen priors past the envelope
        REGISTRY["add_scenarios"].fn(agent, REGISTRY["add_scenarios"].input_model(
            experiment_id=eid, scenarios=[{"name": "wide", "changes": {"prior_width": 3}}]))
    review = store.update_job(review.id, status="succeeded", result={"summary": "", "finished": False})
    ex.finish_review(store, review, review.result)
    assert store.get_experiment(pid, eid).status == "running"
    assert not _experiment_notice(review)  # no coordinator turn for a plain batch review
    sc = _scen(store, eid)["lag4"]
    _ok_stage0(store, pid, sc)
    _advance(client, pid, eid)
    _fit_done(store, _scen(store, eid)["lag4"].screen_run_id, _card())
    _advance(client, pid, eid)
    exp = store.get_experiment(pid, eid)
    assert exp.status == "reviewing" and store.get_job(exp.review_job_id).payload["reason"] == "batch"
    # the modeler finishes with a shortlist: done, and one notice for the coordinator
    review = store.update_job(exp.review_job_id, status="succeeded", result={
        "summary": "lag4 fits", "shortlist": [sc.id], "finished": True, "question": ""})
    ex.finish_review(store, review, review.result)
    exp = store.get_experiment(pid, eid)
    assert exp.status == "done" and exp.shortlist == [sc.id] and exp.summary == "lag4 fits"
    assert _experiment_notice(review) and "experiment" in job_summary(review) and "lag4 fits" in job_summary(review)
    fit_job = store.get_job(store.get_run(_scen(store, eid)["lag4"].screen_run_id).job_id)
    assert not _experiment_notice(fit_job)
    # a question waits for the user; continue_experiment queues a review with the answer
    act(client, "add_scenarios", pid, experiment_id=eid, scenarios=[{"name": "lag2", "changes": {"max_lag": 2}}])
    store.update_experiment(eid, status="waiting", question="more budget?")
    h = act(client, "continue_experiment", pid, experiment_id=eid, answer="yes, 4 more fits")
    assert store.get_job(h["job_id"]).payload == {"experiment_id": eid, "reason": "answer", "answer": "yes, 4 more fits"}
    log = act(client, "get_experiment_log", pid, experiment_id=eid)
    assert [r["reason"] for r in log["reviews"]] == ["plan", "batch", "answer"] and log["reviewing"]


def test_prior_discard_needs_clear_contradiction():
    def chk(typ, value=None, overlap=None):
        return ExpectationCheck(type=typ, label="x", subject="s", status="fail", severity="hard", value=value,
                                overlap=overlap)
    assert not ex.clearly_fails(chk("coef_sign", 0.46))  # a symmetric prior is noise, not evidence
    assert ex.clearly_fails(chk("coef_sign", 0.1))
    assert ex.clearly_fails(chk("roas_range", 5.0, overlap=False))
    assert not ex.clearly_fails(chk("roas_range", 5.0, overlap=True))
    assert not ex.clearly_fails(chk("contribution_band", 90.0))


def test_suggest_knots_action_and_gate(client, project, config):  # noqa: F811
    out = act(client, "suggest_knots", project.id, config_id=config["id"], n_knots=4, holdout_weeks=6)
    assert out["n_times"] == 30 and out["training_weeks"] == 24 and len(out["knot_locations"]) == 4
    gate = REGISTRY["start_experiment"].gated
    inp = REGISTRY["start_experiment"].input_model(name="x", base_config_id=config["id"])
    ctx = SimpleNamespace(actor="agent")
    assert gate(ctx, inp) is True and gate(SimpleNamespace(actor="user"), inp) is False


# ---- modeler agent ---------------------------------------------------------------------------


@pytest.fixture
def modeler_env(client, project, tmp_path, monkeypatch):  # noqa: F811
    app = client.app
    bind_services(app.state.store, app.state.dispatcher, app.state.bus)
    monkeypatch.setenv("MERIDIAN_APP_FAKE_LLM", "1")
    rules = tmp_path / "rules.json"
    monkeypatch.setenv("MERIDIAN_APP_FAKE_RULES", str(rules))

    def run(payload: dict, script: list[dict]):
        store = app.state.store
        job = store.create_job(project.id, "experiment_review", "agent", payload, actor="agent")
        rules.write_text(json.dumps(script))
        ctx = JobContext(job_id=job.id, project_id=project.id, workdir=tmp_path / f"job{job.id}",
                         emit=lambda m: None, cancelled=threading.Event())
        result = kinds.experiment_review(payload, ctx)
        return store.update_job(job.id, status="succeeded", result=result), result
    return run


def test_modeler_plans_then_finishes(client, project, config, modeler_env):  # noqa: F811
    store, pid = client.app.state.store, project.id
    exp = store.add_experiment(pid, name="m", goal="", base_config_id=config["id"], max_fits=6, confirm_reserve=1,
                               screen_preset="quick", confirm_preset="full", autopilot=True, actor="agent",
                               status="reviewing")
    script = [{"pattern": r"plan its first batch", "calls": [
        {"name": "get_experiment", "args": {"experiment_id": exp.id}},
        {"name": "add_scenarios", "args": {"experiment_id": exp.id, "scenarios": [
            {"name": "lag4", "hypothesis": "shorter carry-over", "changes": {"max_lag": 4}}]}},
        {"name": "finish", "args": {"summary": "too early", "shortlist": []}}],
        "summary": "Batch queued; I'll wait."}]
    job, result = modeler_env({"experiment_id": exp.id, "reason": "plan"}, script)
    assert not result["finished"]  # finish was refused: a scenario is running
    sc = store.list_scenarios(exp.id)
    assert [s.name for s in sc] == ["lag4"] and sc[0].created_by == "agent"
    tr = act(client, "get_experiment_log", pid, experiment_id=exp.id)["transcript"]
    refused = [e for e in tr if e["kind"] == "result" and e["tool"] == "finish"]
    assert "still running" in refused[0]["result"]["error"]
    # the scenario ends; the next review finishes with a shortlist
    store.update_scenario(sc[0].id, status="screened")
    script = [{"pattern": r"Scenarios finished", "calls": [
        {"name": "finish", "args": {"summary": "lag4 is best", "shortlist": [sc[0].id]}}]}]
    job, result = modeler_env({"experiment_id": exp.id, "reason": "batch"}, script)
    assert result["finished"] and result["shortlist"] == [sc[0].id] and result["summary"] == "lag4 is best"


def test_modeler_status_line_names_every_id():
    from meridian_app.agents.modeler import _scenario_line
    score = xp.ScenarioScore(run_id=11, stage="confirm", gates_passed=False, score=0.5, eval_set="all", r2=0.97,
                             wmape=0.04, baseline_pct=79.0, max_rhat=1.5,
                             gate_failures=["convergence target missed: max R-hat ≤ 1.1 (got 1.50)"],
                             failed=["max R-hat ≤ 1.1: max R-hat", "Baseline share 50–85%: baseline"])
    view = ex.ScenarioView(id=4, batch=1, rank=2, name="year split", summary="package pkg_x", status="confirmed",
                           config_id="cfg_abc", screen_run_id=10, confirm_run_id=11, score=score)
    line = _scenario_line(view)
    assert line.startswith("- rank 2 · scenario 4 [confirmed] 'year split' (config cfg_abc; screening run 10, "
                           "confirmation run 11)")
    assert "confirm result from run 11" in line and "gate failures: convergence target missed" in line
    assert "other failed checks: Baseline share" in line
    assert "no run yet" in _scenario_line(ex.ScenarioView(id=5, batch=2, name="n", status="queued"))
    # prior echo on the app's one measure; a diverged sampler is labelled a failed fit
    blown = score.model_copy(update={"max_rhat": 8e14, "prior_echo": 4})
    line = _scenario_line(view.model_copy(update={"score": blown}))
    assert "prior echo 4" in line and "sampler diverged" in line
    shifts = [{"sd_ratio": 0.95, "shift_sd": 0.1}, {"sd_ratio": 0.5, "shift_sd": 0.1}, {"sd_ratio": None}]
    assert xp.prior_echo(shifts) == 1 and xp.prior_echo([]) is None


# ---- experiment rules: natural-scale priors, prior freedom, media lock ----------------------


def test_materialize_natural_scale_priors(client, project):  # noqa: F811
    store = client.app.state.store
    pkg = store.get_package(project.id, project.package_id)
    base = ModelConfig(package_id=pkg.meta.id, kpi="kpi", revenue_per_kpi="rpk", media=["tv", "search"],
                       non_media_treatments=["tpr"], controls=["acv"])
    ch = xp.ScenarioChanges(roi_priors=[xp.RoiPrior(variable="tv", lo=0.5, hi=4.0)],
                            contribution_priors=[xp.ContributionPrior(variable="tpr", effect="positive", pct=5.0)])
    body, _ = xp.materialize(base, ch, pkg, name="x")
    cfg = ModelConfig.model_validate(body)
    tv = next(p for p in cfg.priors if (p.parameter, p.variable) == ("roi_m", "tv"))
    assert tv.family == "lognormal" and tv.source == "agent"
    assert np.exp(tv.loc) == pytest.approx(np.sqrt(0.5 * 4.0), rel=1e-3)  # median = geometric mid of the 90% interval
    tpr = next(p for p in cfg.priors if (p.parameter, p.variable) == ("contribution_n", "tpr"))
    assert tpr.low is not None and tpr.low >= 0  # positive effect, min baseline: no negative mass
    assert "ROI priors: tv 0.5–4" in ch.describe()
    # a range alone centres on its midpoint (search 6: ranges without a size were silently sign-only)
    ranged = xp.ScenarioChanges(contribution_priors=[xp.ContributionPrior(variable="tpr", effect="positive", lo=5, hi=40)])
    tpr = next(p for p in ModelConfig.model_validate(xp.materialize(base, ranged, pkg, name="r")[0]).priors
               if p.parameter == "contribution_n")
    assert tpr.loc == pytest.approx(0.225) and tpr.scale == pytest.approx(0.35 / (2 * 1.6449), rel=1e-3)
    assert "(5–40%)" in ranged.describe()
    with pytest.raises(ValueError, match="both lo and hi"):
        xp.ContributionPrior(variable="tpr", effect="positive", lo=5)
    with pytest.raises(xp.ChangeError, match="not a media variable"):
        xp.materialize(base, xp.ScenarioChanges(roi_priors=[xp.RoiPrior(variable="tpr", lo=1, hi=2)]), pkg, name="y")
    with pytest.raises(xp.ChangeError, match="not a non-media treatment"):
        xp.materialize(base, xp.ScenarioChanges(contribution_priors=[
            xp.ContributionPrior(variable="tv", effect="either")]), pkg, name="z")
    with pytest.raises(ValueError, match="lo must be < hi"):
        xp.RoiPrior(variable="tv", lo=3, hi=2)


def test_scenario_rules_media_lock_and_prior_freedom(client, project, config):  # noqa: F811
    app, pid = client.app, project.id
    base = app.state.store.get_config(pid, config["id"])
    media = base.body.media[0]

    def ctx(actor="agent"):
        return ActionContext(actor=actor, store=app.state.store, dispatcher=app.state.dispatcher,
                             bus=app.state.bus, project_id=pid)

    def rules(**kw):
        return SimpleNamespace(project_id=pid, base_config_id=base.id, **{"lock_media": False,
                                                                           "prior_freedom": "envelope", **kw})

    drop = xp.ScenarioChanges(variables=[xp.VariableChange(variable=media, role="out")])
    move = xp.ScenarioChanges(variables=[xp.VariableChange(variable=media, role="control")])
    for ch in (drop, move, xp.ScenarioChanges(package_id="pkg_other")):
        with pytest.raises(ex.ActionError, match="keeps every media channel"):
            ex._check_scenario(ctx("user"), rules(lock_media=True), ch)  # the lock binds the user too
    ex._check_scenario(ctx("user"), rules(), drop)  # unlocked: fine
    priors = xp.ScenarioChanges(roi_priors=[xp.RoiPrior(variable=media, lo=0.2, hi=9.0)])
    # no approved priors on the base: the agent's prior changes need free priors; the user's never do
    for ch in (priors, xp.ScenarioChanges(prior_width=1.5)):
        with pytest.raises(ex.ActionError, match="approved envelope"):
            ex._check_scenario(ctx(), rules(), ch)
        ex._check_scenario(ctx(), rules(prior_freedom="free"), ch)
        ex._check_scenario(ctx("user"), rules(), ch)
    with pytest.raises(ex.ActionError, match="outside the approved envelope"):
        ex._check_scenario(ctx(), rules(), xp.ScenarioChanges(prior_width=3.0))
    ex._check_scenario(ctx(), rules(), drop)  # no prior change: nothing to check
    # start_experiment checks every scenario before creating anything, and stores the rules
    before = len(app.state.store.list_experiments(pid))
    r = client.post(f"/api/projects/{pid}/actions/start_experiment", json={
        "name": "locked", "base_config_id": base.id, "lock_media": True, "autopilot": False,
        "scenarios": [{"name": "ok"}, {"name": "drop", "changes": drop.model_dump(mode="json")}]})
    assert r.status_code == 400 and "keeps every media channel" in r.text
    assert len(app.state.store.list_experiments(pid)) == before
    view = act(client, "start_experiment", pid, name="free", base_config_id=base.id, prior_freedom="free",
               lock_media=True, autopilot=False, scenarios=[{"name": "ok"}])
    assert view["experiment"]["prior_freedom"] == "free" and view["experiment"]["lock_media"] is True


def test_missing_columns_are_added(tmp_path):
    import sqlite3

    from meridian_app.store.db import make_engine
    db = tmp_path / "old.db"
    make_engine(db).dispose()
    con = sqlite3.connect(db)  # make it an S5-preview database: experiments without the rule columns
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("ALTER TABLE experiments DROP COLUMN prior_freedom")
    con.execute("ALTER TABLE experiments DROP COLUMN lock_media")
    info = list(con.execute("PRAGMA table_info(experiments)"))  # (cid, name, type, notnull, default, pk)
    row = {r[1]: (0 if any(t in r[2].upper() for t in ("INT", "BOOL", "FLOAT", "NUM")) else "x")
           for r in info if r[3] or r[5]}
    con.execute(f"INSERT INTO experiments ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
    con.commit()
    con.close()
    make_engine(db).dispose()
    con = sqlite3.connect(db)
    cols = {r[1] for r in con.execute("PRAGMA table_info(experiments)")}
    assert {"prior_freedom", "lock_media"} <= cols
    assert con.execute("SELECT prior_freedom, lock_media FROM experiments").fetchone() == ("envelope", 0)
    con.close()


def test_sparse_treatment_with_contribution_prior_is_flagged():
    import pandas as pd

    from meridian_app.core.compiler import sparse_treatments
    n = 60
    frame = pd.DataFrame({"time": [f"2024-01-{i:02d}" for i in range(n)], "dummy": [0.0] * n, "promo": [0.0, 1.0] * (n // 2)})
    frame.loc[[10, 11, 12], "dummy"] = 1.0
    pkg = SimpleNamespace(dictionary=[SimpleNamespace(id="d", name="EVENT", column="dummy"),
                                      SimpleNamespace(id="p", name="PROMO", column="promo")], frame=lambda: frame)
    cfg = SimpleNamespace(non_media_treatments=["d", "p"], non_media_treatments_prior_type="contribution",
                          non_media_baseline="min")
    assert sparse_treatments(cfg, pkg) == {"d": 3}
    cfg.non_media_treatments_prior_type = "coefficient"  # a coefficient prior doesn't concentrate a share
    assert sparse_treatments(cfg, pkg) == {}


def test_manual_experiment_end_reaches_the_chat(client, project, config):  # noqa: F811
    """The job hook passes a manual experiment's idle notice to the chat (rehearsal 2)."""
    import asyncio
    store, pid, st = client.app.state.store, project.id, client.app.state
    sent = []
    st.chat = type("Chat", (), {"notify_system": lambda self, p, text: sent.append((p, text)),
                                "on_job_finished": lambda self, job: None})()
    try:
        view = act(client, "start_experiment", pid, name="manual", base_config_id=config["id"], max_fits=2,
                   confirm_reserve=0, autopilot=False, scenarios=[
                       {"name": "tpr control", "changes": {"variables": [{"variable": "tpr", "role": "control"}]}}])
        eid = view["experiment"]["id"]
        _ok_stage0(store, pid, _scen(store, eid)["tpr control"])
        _advance(client, pid, eid)
        sc = _scen(store, eid)["tpr control"]
        _fit_done(store, sc.screen_run_id, _card(r2=0.81, wmape=0.05))
        job = store.get_job(store.get_run(sc.screen_run_id).job_id)
        asyncio.run(st.dispatcher.on_job_finished(job))
        assert store.get_experiment(pid, eid).status == "idle"
        assert len(sent) == 1 and sent[0][0] == pid and f"Experiment {eid} (manual) finished" in sent[0][1]
        assert "1 fit(s) left" in sent[0][1]
    finally:
        st.chat = None
