"""Run chart series: computation, the get_run_timeseries action, silent backfill jobs."""
import json
from pathlib import Path

import pytest

from meridian_app.core.timeseries import FILENAME, RunTimeseries, fake_timeseries
from meridian_app.tests.conftest import GEO_FIXTURE_MODEL, require_geo_fixture
from meridian_app.tests.test_api import _compiler_checks, act, client, config, fake_scorecard, project  # noqa: F401


def _fit_run(client, project, config) -> dict:
    fit = act(client, "submit_fit", project.id, config_id=config["id"])
    client.app.state.store.update_run(fit["run_id"], status="succeeded", scorecard=fake_scorecard())
    return client.app.state.store.get_run(fit["run_id"])


def test_fake_series_decompose_exactly():
    from meridian_app.jobs.kinds import _fake_scorecard  # what the fake fit uses
    ts = fake_timeseries(_fake_scorecard())
    for i, e in enumerate(ts.expected):
        assert ts.baseline[i] + sum(c.values[i] for c in ts.components) == pytest.approx(e)
    assert len(ts.times) == 104 and {c.kind for c in ts.components} == {"media", "non_media"}


def test_ready_when_the_fit_wrote_series(client, project, config):
    run = _fit_run(client, project, config)
    Path(run.artifacts_dir, FILENAME).write_text(fake_timeseries(fake_scorecard()).model_dump_json())
    out = act(client, "get_run_timeseries", project.id, run_id=run.id)
    assert out["status"] == "ready" and len(out["data"]["actual"]) == 104


def test_older_run_starts_one_backfill_job_not_linked_to_the_run(client, project, config):
    run = _fit_run(client, project, config)
    Path(run.artifacts_dir, "model.binpb").write_bytes(b"stub")
    first = act(client, "get_run_timeseries", project.id, run_id=run.id)
    again = act(client, "get_run_timeseries", project.id, run_id=run.id)
    assert first["status"] == again["status"] == "computing" and first["job_id"] == again["job_id"]
    store = client.app.state.store
    job = store.get_job(first["job_id"])
    assert job.kind == "run_timeseries" and job.run_id is None and job.payload["run_id"] == run.id
    assert store.get_run(run.id).status == "succeeded"  # the backfill never touches run status


def test_unfinished_run_is_unavailable(client, project, config):
    fit = act(client, "submit_fit", project.id, config_id=config["id"])
    out = act(client, "get_run_timeseries", project.id, run_id=fit["run_id"])
    assert out["status"] == "unavailable" and "queued" in out["message"]


def test_backfill_jobs_do_not_notify_the_agent():
    from meridian_app.agents.chat import ChatManager
    from meridian_app.store.models import JobOut

    sent = []
    chat = ChatManager.__new__(ChatManager)  # only on_job_finished is exercised
    chat.notify_system = lambda pid, text: sent.append(text)
    base = dict(id=1, project_id="prj_x", lane="cpu", payload={}, created_at="t", created_by="user")
    chat.on_job_finished(JobOut(kind="run_timeseries", status="succeeded", **base))
    assert sent == []
    chat.on_job_finished(JobOut(kind="run_timeseries", status="failed", **base))
    assert len(sent) == 1  # failures still reach the agent


@pytest.mark.slow
def test_compute_on_fitted_model_decomposes_expected():
    from meridian.schema.serde import meridian_serde

    from meridian_app.core.timeseries import compute_timeseries

    require_geo_fixture()

    mmm = meridian_serde.load_meridian(str(GEO_FIXTURE_MODEL))
    mmm.posterior_thinning(n_draws=20, seed=0)
    ts = compute_timeseries(mmm)
    n = len(ts.times)
    assert n == len(ts.actual) == len(ts.expected) == len(ts.baseline) > 50
    assert all(len(c.values) == n for c in ts.components)
    assert len(ts.components) == len(mmm.input_data.get_all_channels())
    assert ts.max_decomposition_error < 1e-3
    assert RunTimeseries.model_validate(json.loads(ts.model_dump_json())) == ts
