"""Response curves: derived metrics, fake curves, the actions' ready/computing/unavailable
states, the run_curves job kind and the fit's default curves. The real computation (slow)
runs on the fitted geo fixture with a thinned posterior."""
import json
from pathlib import Path

import pytest

from meridian_app.core import curves as C
from meridian_app.core.curves import RunCurves
from meridian_app.core.window import Window
from meridian_app.jobs import kinds
from meridian_app.jobs.protocol import JobContext
from meridian_app.tests.conftest import GEO_FIXTURE_MODEL, require_geo_fixture
from meridian_app.tests.test_api import _compiler_checks, act, client, config, fake_scorecard, project  # noqa: F401
from meridian_app.tests.test_optimize import fake_card, fake_fit_run


def ctx(tmp_path) -> JobContext:
    return JobContext(job_id=1, project_id="prj_x", workdir=tmp_path, emit=lambda m: None)


def test_shape_classification():
    assert C._shape([0.5, 1.5, 2.0, 1.0, 0.5]) == "s_shaped"
    assert C._shape([1.0, 0.99, 0.97, 0.95]) == "linear"
    assert C._shape([2.0, 1.4, 0.9, 0.5]) == "concave"


def test_channel_curve_derivations():
    mults = [0.0, 0.5, 1.0, 1.5, 2.0]
    spend = [100 * m for m in mults]
    mean = [0.0, 80.0, 120.0, 140.0, 150.0]
    c = C._channel_curve("TV", "tv", mults, spend, mean, mean, mean, revenue=True, adstock=[])
    assert c.current_spend == 100 and c.current_roas == pytest.approx(1.2)
    assert c.current_mroas == pytest.approx((140 - 80) / 100)  # central difference at 1.0
    assert c.points[0].roas is None and c.points[1].roas == pytest.approx(1.6)
    # mROAS by central differences: 1.6, 1.2, 0.6, 0.3, 0.2 -> breakeven at 0.5x (below current)
    assert c.peak_roas_multiplier == 0.5 and c.saturation_multiplier == 0.5
    assert c.shape == "concave"
    kpi = C._channel_curve("TV", "tv", mults, spend, mean, mean, mean, revenue=False, adstock=[])
    assert kpi.saturation_multiplier is None  # "pays back" needs a revenue outcome
    flat = C._channel_curve("TV", "tv", mults, spend, [0, 40, 60, 70, 75], [0] * 5, [0] * 5,
                            revenue=True, adstock=[])
    assert flat.saturation_multiplier == 0.0  # mROAS < 1 at every spend level
    steep = C._channel_curve("TV", "tv", mults, spend, [0, 200, 400, 600, 800], [0] * 5, [0] * 5,
                             revenue=True, adstock=[])
    assert steep.saturation_multiplier is None  # still pays back at 2x


def test_fake_curves_and_summary():
    curves = C.fake_curves(fake_card(), run_id=7, window=Window())
    assert curves.run_id == 7 and curves.window.n_weeks == 52 and curves.window.mode == "latest_52"
    assert [e.channel for e in curves.excluded] == ["Dormant"]
    card = {c["channel"]: c for c in fake_card()["channels"]}
    for c in curves.channels:
        assert c.current_roas == pytest.approx(card[c.channel]["roas"])
        assert c.current_spend == pytest.approx(card[c.channel]["spend"] * 52 / 104)
        means = [p.incremental for p in c.points]
        assert means == sorted(means) and c.points[0].incremental == 0
        assert all(p.incremental_lo <= p.incremental <= p.incremental_hi for p in c.points)
        assert c.shape == "concave" and len(c.adstock) == 8
    summary = C.summarize(curves)
    assert [s.channel for s in summary] == [c.channel for c in sorted(curves.channels,
                                                                      key=lambda c: -c.current_spend)]
    tv = next(s for s in summary if s.channel == "TV")
    assert tv.roas_at_plus_20pct < tv.current_roas and tv.mroas_at_plus_20pct < tv.current_mroas
    whole = C.fake_curves(fake_card(), run_id=7, window=Window(mode="all"))
    assert whole.window.n_weeks == 104


def test_cache_path_per_window(tmp_path):
    assert C.cache_path(tmp_path, Window()) == tmp_path / "curves" / f"v{C.CURVES_VERSION}_latest_52.json"
    w = Window(mode="custom", start="2023-01-01", end="2023-06-30")
    assert C.cache_path(tmp_path, w).name == f"v{C.CURVES_VERSION}_custom_2023-01-01_2023-06-30.json"


def test_fake_fit_writes_default_curves(tmp_path):
    run_dir = tmp_path / "runs" / "12"
    kinds.fit({"run_dir": str(run_dir), "config": {}, "fake_seconds": 0}, ctx(tmp_path))
    curves = RunCurves.model_validate_json(C.cache_path(run_dir, Window()).read_text())
    assert curves.run_id == 12 and curves.channels


def test_run_curves_job_fake_path(tmp_path):
    (tmp_path / "scorecard.json").write_text(json.dumps(fake_card()))
    window = {"mode": "custom", "start": "2023-01-01", "end": "2023-03-31"}
    out = kinds.run_curves({"run_id": 3, "run_dir": str(tmp_path), "window": window}, ctx(tmp_path))
    data = RunCurves.model_validate_json(Path(out["path"]).read_text())
    assert out["fake"] and data.window.start == "2023-01-01" and data.window.n_weeks == 13


# --- actions ---------------------------------------------------------------------------------------

def test_ready_when_cached(client, project, config):
    run = fake_fit_run(client, project, config)
    path = C.cache_path(run.artifacts_dir, Window())
    path.parent.mkdir(parents=True)
    path.write_text(C.fake_curves(fake_scorecard(), run_id=run.id, window=Window()).model_dump_json())
    out = act(client, "get_run_curves", project.id, run_id=run.id)
    assert out["status"] == "ready" and len(out["data"]["channels"]) == 2
    summary = act(client, "get_curve_summary", project.id, run_id=run.id)
    assert summary["status"] == "ready" and summary["outcome"] == "revenue"
    assert [c["channel"] for c in summary["channels"]] == ["TV", "Search"]
    assert "points" not in summary["channels"][0]  # compact for the agent
    assert client.app.state.store.list_jobs(project.id)[0].kind == "fit"  # no job started


def test_computing_shares_one_job_per_run_and_window(client, project, config):
    run = fake_fit_run(client, project, config)
    store = client.app.state.store
    a = act(client, "get_run_curves", project.id, run_id=run.id)
    b = act(client, "get_curve_summary", project.id, run_id=run.id)
    assert a["status"] == b["status"] == "computing" and a["job_id"] == b["job_id"]
    other = act(client, "get_run_curves", project.id, run_id=run.id, window={"mode": "all"})
    assert other["status"] == "computing" and other["job_id"] != a["job_id"]
    job = store.get_job(a["job_id"])
    assert job.kind == "run_curves" and job.run_id is None and job.payload["run_id"] == run.id
    assert job.payload["window"]["mode"] == "latest_52"
    assert store.get_run(run.id).status == "succeeded"


def test_failed_job_is_reported_until_retry(client, project, config):
    run = fake_fit_run(client, project, config)
    store = client.app.state.store
    first = act(client, "get_run_curves", project.id, run_id=run.id)
    store.update_job(first["job_id"], status="failed", error={"type": "ValueError", "message": "boom"})
    again = act(client, "get_curve_summary", project.id, run_id=run.id)
    assert again["status"] == "unavailable" and "boom" in again["message"]
    assert again["job_id"] == first["job_id"]
    retry = act(client, "get_run_curves", project.id, run_id=run.id, retry=True)
    assert retry["status"] == "computing" and retry["job_id"] != first["job_id"]


def test_unavailable_states(client, project, config):
    fit = act(client, "submit_fit", project.id, config_id=config["id"])
    out = act(client, "get_run_curves", project.id, run_id=fit["run_id"])
    assert out["status"] == "unavailable" and "queued" in out["message"]
    store = client.app.state.store
    store.update_run(fit["run_id"], status="succeeded")
    out = act(client, "get_curve_summary", project.id, run_id=fit["run_id"])
    assert out["status"] == "unavailable" and "no saved model" in out["message"]
    run = fake_fit_run(client, project, config)
    out = act(client, "get_run_curves", project.id, run_id=run.id,
              window={"mode": "custom", "start": "2030-01-01", "end": "2030-12-31"})
    assert out["status"] == "unavailable" and "outside the modeled weeks" in out["message"]
    assert [j.kind for j in store.list_jobs(project.id)] == ["fit", "fit"]  # no curves jobs


def test_curves_jobs_are_silent_on_success_only():
    from meridian_app.agents.chat import ChatManager
    from meridian_app.store.models import JobOut

    sent = []
    chat = ChatManager.__new__(ChatManager)
    chat.notify_system = lambda pid, text: sent.append(text)
    base = dict(id=1, project_id="p", lane="cpu", payload={}, created_at="t", created_by="user")
    chat.on_job_finished(JobOut(kind="run_curves", status="succeeded", **base))
    assert sent == []
    chat.on_job_finished(JobOut(kind="run_curves", status="failed", **base))
    assert len(sent) == 1


def test_run_weeks_and_window_spend(client, project, config):
    run = fake_fit_run(client, project, config)
    weeks = act(client, "get_run_weeks", project.id, run_id=run.id)["weeks"]
    assert len(weeks) == 30 and weeks == sorted(weeks) and weeks[0] == "2023-01-01"
    out = act(client, "get_window_spend", project.id, run_id=run.id,
              window={"mode": "custom", "start": weeks[0], "end": weeks[3]})
    assert out["window"]["times"] == weeks[:4]
    assert {c["channel"]: c["spend"] for c in out["channels"]} == {"TV": 5 + 6 + 7 + 5, "Search": 1 + 2 + 1 + 2}
    r = client.post(f"/api/projects/{project.id}/actions/get_window_spend",
                    json={"run_id": run.id, "window": {"mode": "custom", "start": "2030-01-01",
                                                       "end": "2030-02-01"}})
    assert r.status_code == 400 and "no model weeks" in r.json()["detail"]


# --- real model ----------------------------------------------------------------------------------------

@pytest.mark.slow
def test_compute_curves_on_fitted_model():
    from meridian.schema.serde import meridian_serde

    require_geo_fixture()

    mmm = meridian_serde.load_meridian(str(GEO_FIXTURE_MODEL))
    mmm.posterior_thinning(n_draws=30, seed=0)
    curves = C.compute_curves(mmm, run_id=5, window=Window(), name_to_variable={"Channel0": "c0"})
    assert curves.window.n_weeks == 52 and curves.window.times[-1] == str(mmm.input_data.time.values[-1])
    assert {c.channel for c in curves.channels} | {e.channel for e in curves.excluded} == set(
        mmm.input_data.get_all_paid_channels())
    for c in curves.channels:
        assert [p.multiplier for p in c.points] == C.DEFAULT_MULTIPLIERS
        assert c.points[0].incremental == 0 and c.points[20].multiplier == 1.0
        assert c.current_spend == pytest.approx(c.points[20].spend) and c.current_spend > 0
        assert all(p.incremental_lo <= p.incremental <= p.incremental_hi for p in c.points[1:])
        assert len(c.adstock) == mmm.model_spec.max_lag and c.adstock[0].weight == pytest.approx(1)
    assert curves.channels[0].variable == "c0"
    # the curve at multiplier 1 is the channel's incremental outcome in the window (Analyzer)
    from meridian.analysis import analyzer
    an = analyzer.Analyzer(model_context=mmm.model_context, inference_data=mmm.inference_data)
    inc = an.incremental_outcome(selected_times=curves.window.times, include_non_paid_channels=False)
    means = inc.numpy().mean(axis=(0, 1)) if hasattr(inc, "numpy") else inc.mean(axis=(0, 1))
    assert [c.current_incremental for c in curves.channels] == pytest.approx(list(means), rel=1e-4)
    assert RunCurves.model_validate_json(curves.model_dump_json()) == curves
