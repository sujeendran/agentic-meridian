"""Budget optimization: bound conversions, the grid search, the envelope grid, actions and
status mirroring. Fast tests are pure numpy or fake fits; real-model tests (slow) use the
fitted geo fixture with a thinned posterior."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from meridian_app.core import optimize as O
from meridian_app.core.optimize import (ChannelConstraint, GroupConstraint, OptimizationRequest,
                                        OptimizationResult)
from meridian_app.events import EventBus
from meridian_app.jobs.dispatcher import Dispatcher
from meridian_app.store import Store
from meridian_app import settings
from meridian_app.tests.conftest import GEO_FIXTURE_MODEL, require_geo_fixture
from meridian_app.tests.test_api import _compiler_checks, act, client, config, fake_scorecard, project  # noqa: F401

CHANNELS = ["TV", "Search", "Social", "Dormant"]
HIST = np.array([600_000.0, 300_000.0, 100_000.0, 0.0])


def req(**kw) -> OptimizationRequest:
    return OptimizationRequest(run_id=1, **kw)


def plan(**kw) -> O.Plan:
    return O.plan_bounds(CHANNELS, HIST, req(**kw))


# --- request -> bounds ---------------------------------------------------------------------------

def test_default_bounds_are_30pct_around_history_and_zero_spend_is_pinned():
    p = plan()
    assert p.budget == pytest.approx(1_000_000)
    assert p.status == ["optimized", "optimized", "optimized", "no_spend"]
    assert p.lower == pytest.approx([420_000, 210_000, 70_000, 0])
    assert p.upper == pytest.approx([780_000, 390_000, 130_000, 0])
    assert any("Dormant" in n for n in p.notes)


def test_budget_change_scales_centers_and_pct_overrides():
    p = plan(budget_change_pct=10, channel_constraints=[ChannelConstraint(channel="TV", lower_pct=-10,
                                                                          upper_pct=50)])
    assert p.budget == pytest.approx(1_100_000)
    assert p.lower[:3] == pytest.approx([660_000 * 0.9, 330_000 * 0.7, 110_000 * 0.7])
    assert p.upper[:3] == pytest.approx([660_000 * 1.5, 330_000 * 1.3, 110_000 * 1.3])
    assert plan(budget=500_000).budget == 500_000


def test_absolute_min_max_override_the_pct_side_and_lock_exclude_override_all():
    p = plan(channel_constraints=[
        ChannelConstraint(channel="TV", min_spend=500_000, upper_pct=10),  # min wins on its side
        ChannelConstraint(channel="Search", max_spend=350_000, lower_pct=-50, min_spend=200_000),
        ChannelConstraint(channel="Social", locked=True, min_spend=1, max_spend=2)])
    assert (p.lower[0], p.upper[0]) == pytest.approx((500_000, 660_000))
    assert (p.lower[1], p.upper[1]) == pytest.approx((200_000, 350_000))
    assert (p.lower[2], p.upper[2]) == pytest.approx((100_000, 100_000))  # locked = historical
    assert p.status[2] == "locked"


def test_excluded_share_is_redistributed():
    p = plan(channel_constraints=[ChannelConstraint(channel="Social", excluded=True)])
    assert p.status[2] == "excluded" and p.lower[2] == p.upper[2] == 0
    # TV and Search share the whole budget 2:1 -> centers 666,667 / 333,333
    assert p.lower[:2] == pytest.approx([1e6 * 2 / 3 * 0.7, 1e6 / 3 * 0.7])


def test_locked_channel_keeps_history_and_others_share_the_rest():
    p = plan(budget_change_pct=20, channel_constraints=[ChannelConstraint(channel="TV", locked=True)])
    assert p.lower[0] == p.upper[0] == 600_000
    # 1.2M - 600k = 600k split 3:1 between Search and Social
    assert p.lower[1:3] == pytest.approx([450_000 * 0.7, 150_000 * 0.7])


@pytest.mark.parametrize("kw, match", [
    ({"channel_constraints": [ChannelConstraint(channel="Radio", locked=True)]}, "unknown channel"),
    ({"group_constraints": [GroupConstraint(name="g", channels=["Radio"])]}, "unknown channel"),
    ({"channel_constraints": [ChannelConstraint(channel="TV", locked=True, excluded=True)]}, "exclusive"),
    ({"budget": 400_000, "channel_constraints": [ChannelConstraint(channel="TV", min_spend=5e5,
                                                                   max_spend=6e5)]},
     "minimums add up"),
    ({"budget": 2_000_000, "channel_constraints": [ChannelConstraint(channel=c, min_spend=0, max_spend=5e5)
                                                   for c in ("TV", "Search", "Social")]},
     "maximums add up"),
    ({"budget": 400_000, "channel_constraints": [ChannelConstraint(channel="TV", min_spend=5e5)]},
     "give both min_spend and max_spend"),
    ({"budget": 500_000, "channel_constraints": [ChannelConstraint(channel="TV", locked=True)]},
     "the whole budget"),
    ({"channel_constraints": [ChannelConstraint(channel="TV", min_spend=9e5, max_spend=8e5)]}, "above maximum"),
    ({"objective": "target_roi", "target_value": 2, "budget": 5}, "fixed_budget"),
])
def test_bad_requests_raise_clear_errors(kw, match):
    with pytest.raises(ValueError, match=match):
        plan(**kw)


def test_encoding_reproduces_absolute_bounds_and_moves_centers_into_ranges():
    p = plan(channel_constraints=[ChannelConstraint(channel="Social", min_spend=200_000,
                                                    max_spend=250_000)])  # center 100k not inside
    pct, lo, up = p.encode()
    assert pct.sum() == pytest.approx(1.0) and pct[3] == 0
    assert (lo >= 0).all() and (lo <= 1).all() and (up >= 0).all()
    centers = p.budget * pct
    assert 200_000 <= centers[2] <= 250_000
    rf = O.round_factor(p.budget)  # 1M budget -> $1,000 steps
    got_lo, got_hi = O.rounded_bounds(centers, rf, lo, up)
    assert np.abs(got_lo - p.lower).max() <= 10 ** -rf and np.abs(got_hi - p.upper).max() <= 10 ** -rf


def test_flexible_defaults_and_unencodable_bounds():
    r = O.with_objective_defaults(req(objective="target_mroi", target_value=1.0))
    assert (r.default_lower_pct, r.default_upper_pct) == (-100, 100)
    explicit = O.with_objective_defaults(req(objective="target_roi", target_value=2, default_upper_pct=20))
    assert (explicit.default_lower_pct, explicit.default_upper_pct) == (-100, 20)
    again = OptimizationRequest.model_validate(json.loads(explicit.model_dump_json()))
    assert O.with_objective_defaults(again) == again  # idempotent through JSON
    assert O.with_objective_defaults(req()).default_lower_pct == -30
    # Flexible: centers must sum to the historical total; +/-10% around 60% of it cannot.
    p = plan(objective="target_roi", target_value=2, default_lower_pct=-10, default_upper_pct=10,
             channel_constraints=[ChannelConstraint(channel="TV", excluded=True)])
    assert p.encode() is None


# --- grid search -----------------------------------------------------------------------------------

def concave_grid(hist, step, top=2.0, roas=(2.0, 3.0, 1.5), k=(1.0, 2.0, 0.5)):
    """Spend 0..top*hist per channel on a uniform step, outcome roas*h*(1-e^{-k m})/(1-e^{-k})."""
    counts = (np.ceil(top * np.asarray(hist) / step)).astype(int) + 1
    S = np.full((counts.max(), len(hist)), np.nan)
    I = np.full_like(S, np.nan)
    for j, h in enumerate(hist):
        s = np.arange(counts[j]) * step
        S[:counts[j], j] = s
        I[:counts[j], j] = roas[j] * h * -np.expm1(-k[j] * s / h) / -np.expm1(-k[j])
    return S, I


def test_trim_raises_grid_coverage_error_outside_the_grid():
    S, I = concave_grid([100, 50, 20], 10)
    s, i = O.trim(S, I, np.array([60, 0, 10]), np.array([140, 50, 30]))
    assert s[0].tolist() == [60, 0, 10] and np.nanmax(s, axis=0).tolist() == [140, 50, 30]
    with pytest.raises(ValueError, match="grid coverage"):
        O.trim(S, I, np.array([60, 0, 10]), np.array([300, 50, 30]))


def outcome(S, I, spend) -> float:
    return sum(I[int(np.where(S[:, j] == x)[0][0]), j] for j, x in enumerate(spend))


def test_greedy_spends_the_budget_optimally():
    S, I = concave_grid([600, 300, 100], 10)
    lo, hi = np.array([100, 0, 50]), np.array([1200, 600, 200])
    s, i = O.trim(S, I, lo, hi)
    spend = O.greedy_allocate(s, i, budget=1000)
    assert spend.sum() == 1000 and (spend >= lo).all() and (spend <= hi).all()
    best = outcome(S, I, spend)
    for a in range(3):  # no one-step swap between two channels improves the outcome (concave)
        for b in range(3):
            moved = spend.copy()
            moved[a] += 10
            moved[b] -= 10
            if a != b and moved[a] <= hi[a] and moved[b] >= lo[b]:
                assert outcome(S, I, moved) <= best + 1e-9


def test_group_caps_and_minimums_are_respected():
    S, I = concave_grid([600, 300, 100], 10)
    s, i = O.trim(S, I, np.array([0, 0, 0]), np.array([1200, 600, 200]))
    free = O.greedy_allocate(s, i, budget=1000)
    cap = O.Group(name="TV+Search", idx=np.array([0, 1]), max_spend=0.8 * free[:2].sum())
    capped = O.greedy_allocate(s, i, budget=1000, groups=[cap])
    assert capped[:2].sum() <= cap.max_spend and capped.sum() <= 1000
    assert capped[2] == 200  # the rest went to the uncapped channel, up to its bound
    floor = O.Group(name="Social", idx=np.array([2]), min_spend=150)
    low = O.greedy_allocate(s, i, budget=1000, groups=[floor])
    assert low[2] >= 150 and low.sum() == 1000
    with pytest.raises(ValueError, match="cannot be met"):
        O.greedy_allocate(s, i, budget=100, groups=[O.Group(name="g", idx=np.array([2]), min_spend=150)])
    with pytest.raises(ValueError, match="maximum spend"):
        O.greedy_allocate(s, i, budget=1000, groups=[O.Group(name="g", idx=np.array([2]), min_spend=500)])
    s2, i2 = O.trim(S, I, np.array([300, 0, 0]), np.array([1200, 600, 200]))
    with pytest.raises(ValueError, match="above the group maximum"):
        O.greedy_allocate(s2, i2, budget=1000, groups=[O.Group(name="g", idx=np.array([0]), max_spend=200)])


def test_flexible_mroi_target_stops_where_marginal_return_falls_below_it():
    S, I = concave_grid([600, 300, 100], 10)
    s, i = O.trim(S, I, np.array([0, 0, 0]), np.array([1200, 600, 200]))
    spend = O.greedy_allocate(s, i, target_mroi=1.0)
    for j in range(3):
        k = int(np.where(S[:, j] == spend[j])[0][0])
        if k + 1 < S.shape[0] and not np.isnan(S[k + 1, j]):
            assert (I[k + 1, j] - I[k, j]) / 10 < 1.0 + 1e-9  # the next step would not pay back


def test_grid_for_reuses_then_grows_the_envelope():
    built = []

    def build(hi, anchors):
        built.append(hi.copy())
        return {"grid": None, "hi": hi, "rows": int(hi.max()), "anchors": anchors,
                "max_interp_err": 0.0, "seconds": 0.0}
    cache, hist = {}, np.array([100.0, 0.0])
    entry, note = O._grid_for(cache, "k", build, hist, np.array([130.0, 0.0]), 10.0, grow=False)
    assert entry["hi"].tolist() == [200.0, 0.0] and note.startswith("Built")
    entry, note = O._grid_for(cache, "k", build, hist, np.array([130.0, 0.0]), 10.0, grow=False)
    assert note.startswith("Reused") and len(built) == 1
    entry, note = O._grid_for(cache, "k", build, hist, np.array([300.0, 0.0]), 10.0, grow=True)
    assert entry["hi"].tolist() == [450.0, 0.0] and note.startswith("Rebuilt")


# --- fake path ---------------------------------------------------------------------------------------

def fake_card() -> dict:
    card = json.loads((Path(__file__).parent / "fixtures" / "fake_scorecard.json").read_text())
    card["channels"].append({"channel": "Dormant", "spend": 0.0, "roas": None})
    return card


def check_consistent(r: OptimizationResult):
    assert r.totals.optimized_spend == pytest.approx(sum(c.optimized_spend for c in r.channels))
    assert r.totals.current_spend == pytest.approx(sum(c.current_spend for c in r.channels))
    assert r.totals.lift == pytest.approx(r.totals.optimized_incremental - r.totals.current_incremental)
    assert r.totals.lift_pct == pytest.approx(r.totals.lift / r.totals.current_incremental * 100)
    for c in r.channels:
        assert c.lower_bound - 1e-6 <= c.optimized_spend <= c.upper_bound + 1e-6
        if c.current_spend:
            assert c.delta_pct == pytest.approx((c.optimized_spend / c.current_spend - 1) * 100)


def test_fake_optimization_default_forward_plan():
    r = O.fake_optimization(fake_card(), req())
    check_consistent(r)
    assert r.fake and r.method == "meridian" and r.window.n_weeks == 52 and r.totals.lift > 0
    assert {c.channel: c.status for c in r.channels}["Dormant"] == "no_spend"
    assert abs(r.totals.optimized_spend - r.totals.current_spend) <= 5 * 10 ** -O.round_factor(
        r.totals.current_spend)
    assert O.fake_optimization(fake_card(), req()).channels == r.channels  # deterministic


def test_fake_optimization_lock_exclude_and_group_cap():
    base = O.fake_optimization(fake_card(), req())
    tv_olv = sum(c.current_spend for c in base.channels if c.channel in ("TV", "OLV"))
    r = O.fake_optimization(fake_card(), req(
        channel_constraints=[ChannelConstraint(channel="Search", locked=True),
                             ChannelConstraint(channel="Social", excluded=True)],
        group_constraints=[GroupConstraint(name="video", channels=["TV", "OLV"],
                                           max_spend=0.9 * tv_olv)]))
    check_consistent(r)
    by = {c.channel: c for c in r.channels}
    assert by["Social"].optimized_spend == 0 and by["Social"].status == "excluded"
    assert by["Social"].current_spend > 0  # the current side keeps historical spend
    assert abs(by["Search"].optimized_spend - by["Search"].current_spend) <= 10 ** -O.round_factor(
        r.totals.current_spend)
    g = r.groups[0]
    assert r.method == "group_greedy" and g.optimized_spend <= 0.9 * tv_olv and g.binding


def test_fake_flexible_target_roi():
    r = O.fake_optimization(fake_card(), req(objective="target_roi", target_value=1.6))
    check_consistent(r)
    assert r.totals.optimized_roas >= 1.6 - 1e-6 and r.request.default_lower_pct == -100


# --- actions (fake dispatcher) ------------------------------------------------------------------------

def fake_fit_run(client, project, config):
    fit = act(client, "submit_fit", project.id, config_id=config["id"])
    store = client.app.state.store
    store.update_run(fit["run_id"], status="succeeded", scorecard=fake_scorecard())
    run = store.get_run(fit["run_id"])
    Path(run.artifacts_dir, "scorecard.json").write_text(json.dumps(fake_scorecard()))
    return run


def test_run_optimization_action_creates_row_and_job(client, project, config):
    run = fake_fit_run(client, project, config)
    store = client.app.state.store
    h = act(client, "run_optimization", project.id, run_id=run.id, objective="target_mroi",
            target_value=1.0)
    oid = h["result"]["optimization_id"]
    job = store.get_job(h["job_id"])
    assert job.kind == "optimize" and job.lane == "cpu" and job.run_id is None
    assert job.payload["optimization_id"] == oid and job.payload["run_dir"] == run.artifacts_dir
    opt = store.get_optimization(oid)
    assert opt.job_id == job.id and opt.status == "queued" and opt.created_by == "user"
    assert opt.request["default_lower_pct"] == -100  # flexible default stored as applied
    assert "mROI" in opt.name and f"optimization {oid}" in h["message"]
    events = client.get(f"/api/projects/{project.id}/timeline").json()
    assert any(e["data"].get("name") == "run_optimization" for e in events)


@pytest.mark.parametrize("body, status, match", [
    ({"channel_constraints": [{"channel": "Radio", "locked": True}]}, 400, "unknown channel"),
    ({"window": {"mode": "custom", "start": "2030-01-01", "end": "2030-06-01"}}, 400, "outside"),
    ({"objective": "target_roi"}, 422, "needs target_value"),  # body validation (FastAPI)
])
def test_run_optimization_rejects_bad_input(client, project, config, body, status, match):
    run = fake_fit_run(client, project, config)
    r = client.post(f"/api/projects/{project.id}/actions/run_optimization",
                    json={"run_id": run.id, **body})
    assert r.status_code == status and match in str(r.json()["detail"])
    assert client.app.state.store.list_optimizations(project.id) == []


def test_run_optimization_needs_a_finished_run_with_a_model(client, project, config):
    fit = act(client, "submit_fit", project.id, config_id=config["id"])
    r = client.post(f"/api/projects/{project.id}/actions/run_optimization", json={"run_id": fit["run_id"]})
    assert r.status_code == 400 and "queued" in r.json()["detail"]
    client.app.state.store.update_run(fit["run_id"], status="succeeded")
    r = client.post(f"/api/projects/{project.id}/actions/run_optimization", json={"run_id": fit["run_id"]})
    assert r.status_code == 400 and "no saved model" in r.json()["detail"]


def test_list_get_compare_and_other_projects(client, project, config):
    run = fake_fit_run(client, project, config)
    store = client.app.state.store
    ids = [act(client, "run_optimization", project.id, run_id=run.id, **kw)["result"]["optimization_id"]
           for kw in ({}, {"budget_change_pct": 10})]
    result = O.fake_optimization(fake_scorecard(), req(budget_change_pct=10))
    store.update_optimization(ids[1], status="succeeded", result=result.model_dump(mode="json"))
    briefs = act(client, "list_optimizations", project.id)
    assert [b["id"] for b in briefs] == ids[::-1] and briefs[0]["totals"]["lift"] == result.totals.lift
    assert briefs[1]["totals"] is None and briefs[0]["name"] == "Forward · budget +10%"
    detail = act(client, "get_optimization", project.id, optimization_id=ids[1])
    assert detail["result"]["totals"]["lift_pct"] == pytest.approx(result.totals.lift_pct)
    cmp = act(client, "compare_optimizations", project.id, optimization_ids=ids)["scenarios"]
    assert cmp[0]["channels"] == [] and len(cmp[1]["channels"]) == len(result.channels)
    other = act(client, "create_project", name="Other")["id"]
    r = client.post(f"/api/projects/{other}/actions/get_optimization", json={"optimization_id": ids[0]})
    assert r.status_code == 404
    assert act(client, "list_optimizations", other) == []


def test_agent_view_drops_no_spend_rows(client, project, config):
    from meridian_app.api.registry import ActionContext, invoke
    run = fake_fit_run(client, project, config)
    store = client.app.state.store
    oid = act(client, "run_optimization", project.id, run_id=run.id)["result"]["optimization_id"]
    store.update_optimization(oid, status="succeeded",
                              result=O.fake_optimization(fake_card(), req()).model_dump(mode="json"))
    agent_ctx = ActionContext(actor="agent", store=store, dispatcher=client.app.state.dispatcher,
                              bus=client.app.state.bus, project_id=project.id)
    agent = invoke("get_optimization", agent_ctx, {"optimization_id": oid})
    assert "Dormant" not in [c.channel for c in agent.result.channels]
    assert any("Dormant" in n for n in agent.result.notes)
    user = act(client, "get_optimization", project.id, optimization_id=oid)
    assert "Dormant" in [c["channel"] for c in user["result"]["channels"]]


# --- status mirroring through the real dispatcher -------------------------------------------------

def raw_config(store: Store, pid: str) -> str:
    """A config row for runs to hang off (its body is never read here)."""
    from meridian_app.store import db
    with store._session() as s, s.begin():
        s.add(db.ConfigRow(project_id=pid, id="cfg_x", name="c", parent_id=None, package_id="pkg_x",
                           created_at="t", created_by="user", body={}))
    return "cfg_x"


@pytest.fixture
async def jobs_env(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    bus = EventBus()
    bus.bind()
    store = Store(settings.db_path(), settings.projects_dir())
    project = store.create_project("opt jobs")
    run = store.create_run(project.id, raw_config(store, project.id), "quick", actor="user")
    store.update_run(run.id, status="succeeded")
    Path(run.artifacts_dir, "scorecard.json").write_text(json.dumps(fake_scorecard()))
    d = Dispatcher(store, bus)
    await d.start()
    try:
        yield SimpleNamespace(store=store, bus=bus, d=d, pid=project.id, run=run,
                              events=bus.subscribe(project.id))
    finally:
        await d.shutdown()


def submit_opt(env, request: dict) -> tuple[int, int]:
    opt = env.store.create_optimization(env.pid, env.run.id, "t", request, actor="user")
    job = env.d.submit(env.pid, "optimize", {"optimization_id": opt.id, "run_id": env.run.id,
                                             "run_dir": env.run.artifacts_dir, "package_path": "",
                                             "request": request}, actor="user")
    env.store.update_optimization(opt.id, job_id=job.id)
    return opt.id, job.id


async def test_optimization_row_mirrors_success_and_failure(jobs_env):
    env = jobs_env
    ok_id, ok_job = submit_opt(env, {"run_id": env.run.id})
    bad_id, bad_job = submit_opt(env, {"run_id": env.run.id,
                                       "channel_constraints": [{"channel": "Radio", "locked": True}]})
    ok, bad = await asyncio.gather(env.d.wait(ok_job, 30), env.d.wait(bad_job, 30))
    assert ok.status == "succeeded" and bad.status == "failed", (ok.error, bad.error)
    row = env.store.get_optimization(ok_id)
    assert row.status == "succeeded" and row.error is None
    result = OptimizationResult.model_validate(row.result)
    assert result.fake and ok.result["optimization_id"] == ok_id and ok.run_id is None
    failed = env.store.get_optimization(bad_id)
    assert failed.status == "failed" and "unknown channel" in failed.error and failed.result is None
    assert env.store.get_run(env.run.id).status == "succeeded"  # never touched
    seen = []
    while not env.events.empty():
        e = env.events.get_nowait()
        if e["type"] == "entity_changed" and e.get("entity") == "optimization":
            seen.append(e["id"])
    assert seen.count(ok_id) >= 2 and seen.count(bad_id) >= 2  # running + terminal


async def test_optimization_row_mirrors_cancel(jobs_env):
    env = jobs_env
    blocker = env.d.submit(env.pid, "sleep_cpu", {"seconds": 2, "steps": 2}, actor="user")
    oid, jid = submit_opt(env, {"run_id": env.run.id})
    env.d.cancel(jid)
    assert env.store.get_optimization(oid).status == "cancelled"
    await env.d.wait(blocker.id, 30)
    assert env.store.get_job(jid).status == "cancelled"


def test_mark_interrupted_covers_optimizations():
    store = Store(settings.db_path(), settings.projects_dir())
    pid = store.create_project("p").id
    run = store.create_run(pid, raw_config(store, pid), "quick", actor="user")
    a = store.create_optimization(pid, run.id, "a", {"run_id": run.id}, actor="agent")
    b = store.create_optimization(pid, run.id, "b", {"run_id": run.id}, actor="user")
    store.update_optimization(b.id, status="succeeded")
    store.mark_interrupted()
    assert store.get_optimization(a.id).status == "interrupted"
    assert store.get_optimization(b.id).status == "succeeded"
    with pytest.raises(ValueError):
        store.update_optimization(a.id, run_id=2)
    with pytest.raises(KeyError):
        store.get_optimization(999)


def test_optimize_jobs_notify_the_agent():
    from meridian_app.agents.chat import ChatManager
    from meridian_app.store.models import JobOut

    sent = []
    chat = ChatManager.__new__(ChatManager)
    chat.notify_system = lambda pid, text: sent.append(text)
    chat.on_job_finished(JobOut(id=1, project_id="p", kind="optimize", lane="cpu", status="succeeded",
                                payload={}, created_at="t", created_by="user",
                                result={"optimization_id": 3}))
    assert len(sent) == 1 and "optimize" in sent[0]


# --- real model (fitted geo fixture, thinned) -------------------------------------------------------

@pytest.fixture(scope="module")
def geo_mmm():
    from meridian.schema.serde import meridian_serde
    require_geo_fixture()
    mmm = meridian_serde.load_meridian(str(GEO_FIXTURE_MODEL))
    mmm.posterior_thinning(n_draws=40, seed=0)
    return mmm


@pytest.mark.slow
def test_real_optimization_reuses_and_rebuilds_the_envelope(geo_mmm):
    cache = {}
    first = O.run_optimization(geo_mmm, req(), grid_cache=cache)
    check_consistent(first)
    assert first.method == "meridian" and not first.fake and first.window.n_weeks == 52
    assert first.notes[-1].startswith("Built the envelope grid")
    assert first.totals.optimized_incremental >= first.totals.current_incremental * 0.999
    lo, hi = first.totals.optimized_incremental_lo, first.totals.optimized_incremental_hi
    assert lo < first.totals.optimized_incremental < hi
    what_if = O.run_optimization(geo_mmm, req(budget_change_pct=-10, default_upper_pct=60), grid_cache=cache)
    assert what_if.notes[-1].startswith("Reused") and what_if.totals.optimized_spend < first.totals.optimized_spend
    wide = O.run_optimization(geo_mmm, req(default_lower_pct=-80, default_upper_pct=250), grid_cache=cache)
    assert wide.notes[-1].startswith("Rebuilt")
    check_consistent(wide)
    top = first.channels[:2]  # cap between their floor and the free optimum: it must bind
    cap = (sum(c.lower_bound for c in top) + sum(c.optimized_spend for c in top)) / 2
    group = O.run_optimization(geo_mmm, req(group_constraints=[GroupConstraint(
        name="g", channels=[c.channel for c in top], max_spend=cap)]), grid_cache=cache)
    assert group.method == "group_greedy" and group.groups[0].binding
    assert group.groups[0].optimized_spend <= group.groups[0].max_spend


@pytest.mark.slow
def test_real_optimization_matches_meridian(geo_mmm, monkeypatch):
    """Our envelope grid + metrics equal Meridian's exact grid and BudgetOptimizer output.

    gtol 1e-3 on both sides keeps Meridian's exact grid (one posterior pass per row) small.
    """
    from meridian.analysis import optimizer
    monkeypatch.setattr(O, "GTOL", 1e-3)
    cache = {}
    request = req(window={"mode": "custom", "start": "2022-01-01", "end": "2022-06-30"})
    ours = O.run_optimization(geo_mmm, request, grid_cache=cache)
    w = ours.window
    bo = optimizer.BudgetOptimizer(geo_mmm)
    exact = bo.optimize(start_date=w.start, end_date=w.end, gtol=1e-3)
    spend = dict(zip(exact.optimized_data.channel.values, exact.optimized_data.spend.values))
    assert {c.channel: c.optimized_spend for c in ours.channels} == pytest.approx(spend, abs=1e-6)
    od = exact.optimized_data
    for c in ours.channels:
        inc = od.incremental_outcome.sel(channel=c.channel)
        assert c.optimized_incremental == pytest.approx(float(inc.sel(metric="mean")), rel=1e-5)
        assert c.optimized_mroas == pytest.approx(float(od.mroi.sel(channel=c.channel, metric="mean")), rel=1e-5)
    assert ours.totals.optimized_incremental == pytest.approx(od.attrs["total_incremental_outcome"], rel=1e-5)
    # Meridian accepts our cached grid as is (no rebuild) and lands on the same allocation.
    entry = next(iter(cache.values()))
    again = bo.optimize(start_date=w.start, end_date=w.end, gtol=1e-3, optimization_grid=entry["grid"])
    assert again.optimization_grid is entry["grid"]
    assert again.optimized_data.spend.values == pytest.approx(od.spend.values)


def test_budget_change_reports_both_baselines():
    """+20% budget: lift vs actual spend includes the extra budget; vs the scaled mix it doesn't."""
    from meridian_app.core.optimize import OptimizationRequest, fake_optimization
    from meridian_app.jobs.kinds import _fake_scorecard

    same = fake_optimization(_fake_scorecard(), OptimizationRequest(run_id=1))
    assert same.totals.scaled_mix_incremental is None  # unchanged budget: one baseline only
    more = fake_optimization(_fake_scorecard(), OptimizationRequest(run_id=1, budget_change_pct=20))
    t = more.totals
    assert t.scaled_mix_incremental is not None and t.lift_vs_scaled_mix_pct is not None
    assert t.scaled_mix_incremental > t.current_incremental  # the scaled mix already buys more
    assert t.lift_pct > t.lift_vs_scaled_mix_pct  # so reallocation alone is the smaller lift


def test_optimize_notice_summarizes_the_result():
    from meridian_app.agents.chat import job_summary
    from meridian_app.store.models import JobOut

    job = JobOut(id=18, project_id="prj_x", kind="optimize", lane="cpu", status="succeeded",
                 payload={}, created_at="t", created_by="user",
                 result={"optimization_id": 1, "run_id": 2, "current_spend": 21.77e6,
                         "optimized_spend": 21.76e6, "lift": 1.4e6, "lift_pct": 6.79,
                         "optimized_roas": 1.01})
    text = job_summary(job)
    assert "scenario 1 on run 2" in text and "+6.8%" in text and "get_optimization" in text
