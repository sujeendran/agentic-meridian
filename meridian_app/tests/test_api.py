"""API tests: typed action routes, errors, upload, SSE, config edits, fit submission.

Runs with the real Store and a FakeDispatcher (no worker processes, no Meridian).
"""
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
import uvicorn
from fastapi.testclient import TestClient

from meridian_app import recipes
from meridian_app.api.actions.runs import SubmitFitIn
from meridian_app.api.main import create_app
from meridian_app.api.registry import REGISTRY, ActionContext
from meridian_app.core import compiler
from meridian_app.core.datapkg import (
    DataPackage,
    PackageMeta,
    ValidationReport,
    VariableDef,
)
from meridian_app.core.scorecard import ChannelResult, Convergence, FitMetric, Scorecard
from meridian_app.events import EventBus
from meridian_app.jobs.protocol import JOB_KINDS

OUR_ACTIONS = {name for name, d in REGISTRY.items()
               if d.fn.__module__.startswith("meridian_app.api.actions")}


class FakeDispatcher:
    """Creates job rows through the store; never runs anything."""

    def __init__(self, store, bus, *, on_job_finished=None):
        self.store, self.bus, self.submitted = store, bus, []
        self.on_job_finished = on_job_finished  # tests call it to play a job's end

    async def start(self):
        pass

    async def shutdown(self):
        pass

    def submit(self, project_id, kind, payload, *, actor, run_id=None):
        lane = JOB_KINDS[kind].lane if kind in JOB_KINDS else ("gpu" if kind == "fit" else "cpu")
        job = self.store.create_job(project_id, kind, lane, payload, actor=actor, run_id=run_id)
        self.submitted.append(job)
        return job

    def cancel(self, job_id):
        return self.store.update_job(job_id, status="cancelled")

    def wait_sync(self, job_id, timeout):
        return self.store.get_job(job_id)

    async def wait(self, job_id, timeout):
        return self.store.get_job(job_id)


class FakeChat:
    def __init__(self):
        self.notices = []

    def notify_system(self, pid, text):
        self.notices.append((pid, text))


@pytest.fixture(autouse=True)
def _compiler_checks(monkeypatch):
    """Use the real compiler checks once they exist; until then, no errors."""
    real = compiler.validate_config

    def validate(cfg, pkg):
        try:
            return real(cfg, pkg)
        except NotImplementedError:
            return []
    monkeypatch.setattr(compiler, "validate_config", validate)


@pytest.fixture
def client():
    app = create_app(dispatcher_factory=FakeDispatcher, with_agents=False)
    with TestClient(app) as c:
        yield c


def act(http, action_name, pid=None, /, **body):
    path = (f"/api/projects/{pid}/actions/{action_name}" if pid
            else f"/api/actions/{action_name}")
    r = http.post(path, json=body) if body else http.post(path)
    assert r.status_code == 200, r.text
    return r.json()


def make_package(store, pid, name="pooled") -> DataPackage:
    """A small national package folder registered directly in the store."""
    n = 30
    frame = pd.DataFrame({
        "time": pd.date_range("2023-01-01", periods=n, freq="7D").strftime("%Y-%m-%d"),
        "sales": [100.0 + i for i in range(n)], "price": [2.0] * n,
        "tv_imp": [10.0 + i % 5 for i in range(n)], "tv_spend": [5.0 + i % 3 for i in range(n)],
        "srch_imp": [3.0 + i % 4 for i in range(n)], "srch_spend": [1.0 + i % 2 for i in range(n)],
        "tpr": [float(i % 2) for i in range(n)], "acv": [50.0 + i % 7 for i in range(n)]})
    dictionary = [
        VariableDef(id="kpi", name="Volume", role="kpi", column="sales"),
        VariableDef(id="rpk", name="Price", role="revenue_per_kpi", column="price"),
        VariableDef(id="tv", name="TV", role="media", exposure_column="tv_imp",
                    spend_column="tv_spend", unit="GRPs"),
        VariableDef(id="search", name="Search", role="media", exposure_column="srch_imp",
                    spend_column="srch_spend", unit="clicks"),
        VariableDef(id="tpr", name="TPR", role="non_media", column="tpr"),
        VariableDef(id="acv", name="ACV", role="control", column="acv"),
    ]
    pkg_id = f"pkg_{name}"
    path = store.packages_dir(pid) / pkg_id
    path.mkdir(parents=True)
    meta = PackageMeta(id=pkg_id, project_id=pid, name=name, variant=name, n_times=n,
                       start=frame.time.iloc[0], end=frame.time.iloc[-1])
    frame.to_parquet(path / "data.parquet")
    (path / "dictionary.json").write_text(json.dumps([v.model_dump() for v in dictionary]))
    (path / "validation.json").write_text(ValidationReport().model_dump_json())
    (path / "package.json").write_text(meta.model_dump_json())
    (path / "prep.py").write_text("# test package\n")
    pkg = DataPackage(meta=meta, dictionary=dictionary, path=str(path))
    store.register_package(pid, pkg)
    return pkg


@pytest.fixture
def project(client):
    pid = act(client, "create_project", name="Demo", client="Example org", brand="Example product")["id"]
    pkg = make_package(client.app.state.store, pid)
    return SimpleNamespace(id=pid, package_id=pkg.meta.id)


@pytest.fixture
def config(client, project):
    return act(client, "create_config", project.id, package_id=project.package_id, name="base")


def fake_scorecard() -> dict:
    return Scorecard(
        outcome="revenue", fit=[FitMetric(eval_set="all", r2=0.91, mape=0.05)],
        convergence=Convergence(max_rhat=1.03),
        channels=[ChannelResult(channel="TV", variable="tv", spend=500.0, roas=1.4),
                  ChannelResult(channel="Search", variable="search", spend=80.0, roas=2.1)],
    ).model_dump(mode="json")


def test_every_action_reachable(client, project, monkeypatch):
    calls = {"create_project"}  # via the project fixture

    def call(action_name, pid=None, /, **body):
        calls.add(action_name)
        return act(client, action_name, pid, **body)

    pid, store = project.id, client.app.state.store
    assert any(p["id"] == pid for p in call("list_projects"))
    meta = call("get_meta")
    assert meta["presets"] and meta["param_role"] and meta["family_fields"]
    up = client.post(f"/api/projects/{pid}/files",
                     files=[("files", ("a.xlsx", b"aaa")), ("files", ("b.xlsx", b"bb"))]).json()
    assert len(call("list_files", pid)) == 2

    monkeypatch.setattr(recipes, "RECIPES", {"fake": SimpleNamespace(
        name="fake", description="d", inputs=["model_data", "dictionary"], fn=None)},
        raising=False)
    assert call("list_recipes", pid)[0]["inputs"] == ["model_data", "dictionary"]
    handle = call("run_recipe", pid, recipe="fake",
                  files=[{"role": "model_data", "file_id": up[0]["id"]},
                         {"role": "dictionary", "file_id": up[1]["id"]}])
    job = store.get_job(handle["job_id"])
    assert job.kind == "recipe" and job.payload["files"]["model_data"] == up[0]["path"]

    pkgs = call("list_packages", pid)
    assert pkgs[0]["roles"] == {"kpi": 1, "revenue_per_kpi": 1, "media": 2, "non_media": 1,
                                "control": 1}
    detail = call("get_package", pid, package_id=project.package_id, include_dictionary=False)
    assert detail["dictionary"] is None and detail["validation_ok"]

    cfg = call("create_config", pid, package_id=project.package_id, name="base")
    body = cfg["body"]
    assert body["media"] == ["tv", "search"] and body["non_media_treatments"] == ["tpr"]
    assert body["controls"] == ["acv"] and body["revenue_per_kpi"] == "rpk"
    assert body["kpi_type"] == "non_revenue" and body["time_effect"]["mode"] == "aks"
    assert body["priors"] == [] and body["sampler"]["n_keep"] == 500
    assert call("get_config", pid, config_id=cfg["id"])["id"] == cfg["id"]
    child = call("update_config", pid, config_id=cfg["id"], changes={"max_lag": 4})
    child = call("set_priors", pid, config_id=child["id"], priors=[
        {"parameter": "roi_m", "family": "lognormal", "loc": 0.2, "scale": 0.9}])
    assert {c["id"] for c in call("list_configs", pid)} >= {cfg["id"], child["id"]}
    assert call("validate_config", pid, config_id=child["id"])["ok"]
    assert call("run_stage0", pid, config_id=child["id"])["kind"] == "stage0"

    fit = call("submit_fit", pid, config_id=child["id"])
    store.update_run(fit["run_id"], status="succeeded", scorecard=fake_scorecard())
    runs = call("list_runs", pid)
    assert runs[0]["r2"] == 0.91 and runs[0]["eval_set"] == "all" and runs[0]["max_rhat"] == 1.03
    run = call("get_run", pid, run_id=fit["run_id"], top_n_channels=1)
    assert [c["channel"] for c in run["scorecard"]["channels"]] == ["TV"]
    cmp = call("compare_runs", pid, run_ids=[fit["run_id"]])["runs"][0]
    assert cmp["config_name"] == "base" and cmp["channels"][1]["roas"] == 2.1
    ts = call("get_run_timeseries", pid, run_id=fit["run_id"])
    assert ts["status"] == "unavailable" and ts["data"] is None  # fake dispatcher: no saved model

    assert len(call("list_jobs", pid, active_only=False)) == 3  # recipe, stage0, fit
    assert call("get_job", pid, job_id=fit["job_id"])["run_id"] == fit["run_id"]
    assert call("cancel_job", pid, job_id=handle["job_id"])["status"] == "cancelled"

    state = call("get_project_state", pid)
    assert state["project"]["id"] == pid and len(state["files"]) == 2
    assert state["packages"][0]["n_errors"] == 0 and state["runs"][0]["r2"] == 0.91
    assert {j["kind"] for j in state["active_jobs"]} == {"stage0", "fit"}

    # S2 planning on a fake-fit run (scorecard.json, no model.binpb; the jobs never run here)
    run_id = fit["run_id"]
    Path(store.get_run(run_id).artifacts_dir, "scorecard.json").write_text(json.dumps(fake_scorecard()))
    curves = call("get_run_curves", pid, run_id=run_id)
    assert curves["status"] == "computing" and store.get_job(curves["job_id"]).kind == "run_curves"
    summary = call("get_curve_summary", pid, run_id=run_id)
    assert summary["status"] == "computing" and summary["job_id"] == curves["job_id"]  # one shared job
    assert len(call("get_run_weeks", pid, run_id=run_id)["weeks"]) == 30
    spend = call("get_window_spend", pid, run_id=run_id, window={"mode": "all"})
    assert [(c["channel"], c["spend"]) for c in spend["channels"]] == [("TV", 180.0), ("Search", 45.0)]
    opt = call("run_optimization", pid, run_id=run_id,
               channel_constraints=[{"channel": "TV", "locked": True}])
    oid = opt["result"]["optimization_id"]
    assert opt["kind"] == "optimize" and store.get_job(opt["job_id"]).payload["optimization_id"] == oid
    assert store.get_job(opt["job_id"]).run_id is None  # never mirrors onto the run
    brief = call("list_optimizations", pid, run_id=run_id)[0]
    assert brief["id"] == oid and brief["job_id"] == opt["job_id"] and brief["status"] == "queued"
    detail = call("get_optimization", pid, optimization_id=oid)
    assert detail["request"]["channel_constraints"][0]["locked"] and detail["result"] is None
    assert call("compare_optimizations", pid, optimization_ids=[oid])["scenarios"][0]["id"] == oid

    # S3 business knowledge and priors (detail in test_s3_api.py)
    defaults = call("get_company_defaults")
    assert call("save_company_defaults", **defaults)["envelope"] == defaults["envelope"]
    assert call("get_brief", pid)["brief"] is None
    assert call("save_brief", pid, brief={"client": "Example org"})["version"] == 1
    assert call("approve_brief", pid)["status"] == "approved"
    assert len(call("list_expectations", pid)) == 6
    new = call("add_expectations", pid, items=[{"type": "roas_range", "target": "tv", "low": 1, "high": 3}])
    assert call("update_expectation", pid, id=new[0]["id"],
                expectation={"type": "roas_range", "target": "tv", "low": 1, "high": 4})["high"] == 4
    assert call("remove_expectations", pid, ids=[new[0]["id"]])[0]["active"] is False
    assert len(call("restore_company_defaults", pid)) == 6
    assert call("get_taxonomy", pid)["package_id"] == project.package_id
    assert call("set_channel_types", pid, items=[{"key": "tv", "channel_type": "linear_tv"}])["overrides"]
    assert call("check_expectations", pid, run_id=run_id)["basis"] == "posterior"
    call("add_expectations", pid, items=[{"type": "roas_range", "target": "tv", "low": 1, "high": 3}])
    prop = call("propose_priors", pid, config_id=child["id"], source="expectations")["result"]["proposal_id"]
    assert call("list_prior_proposals", pid)[0]["id"] == prop
    assert call("get_prior_proposal", pid, proposal_id=prop)["proposal"]["status"] == "ready"
    assert call("approve_prior_proposal", pid, proposal_id=prop)["approval"]["via"] == "proposal"
    prop2 = call("propose_priors", pid, config_id=cfg["id"], source="expectations")["result"]["proposal_id"]
    assert call("reject_prior_proposal", pid, proposal_id=prop2)["status"] == "rejected"
    assert call("approve_config_priors", pid, config_id=cfg["id"])["approval"]["via"] == "user_edit"
    # S4 data import
    from meridian_app.tests.test_importspec import _table
    toy = client.post(f"/api/projects/{pid}/files",
                      files=[("files", ("toy.csv", _table().to_csv(index=False).encode()))]).json()[0]
    assert call("inspect_file", pid, file_id=toy["id"])["n_rows"] == 20
    spec = call("suggest_import", pid, file_id=toy["id"])
    assert spec["time"]["kind"] == "date" and spec["problems"] == []
    assert call("get_import_spec", pid, spec_id=spec["spec_id"], full=True)["spec"]["variables"]
    edited = call("edit_import_spec", pid, spec_id=spec["spec_id"], edits=[{"id": "basevol", "role": "control"}])
    full = call("get_import_spec", pid, spec_id=edited["spec_id"], full=True)["spec"]
    saved = call("save_import_spec", pid, spec=full, parent_id=edited["spec_id"])
    assert len(call("list_import_specs", pid)) == 3 and saved["parent_id"] == edited["spec_id"]
    assert call("preview_import", pid, spec_id=saved["spec_id"])["problems"] == []
    from meridian_app.tests.test_importspec import next_delivery
    q2 = client.post(f"/api/projects/{pid}/files",
                     files=[("files", ("toy_q2.csv", next_delivery().to_csv(index=False).encode()))]).json()[0]
    applied = call("apply_spec_to_file", pid, spec_id=saved["spec_id"], file_id=q2["id"])
    assert applied["parent_id"] == saved["spec_id"] and applied["source"]["file_id"] == q2["id"]
    assert store.get_job(call("build_package", pid, spec_id=saved["spec_id"])["job_id"]).kind == "build_package"
    pkg_id = project.package_id
    assert call("approve_package", pid, package_id=pkg_id)["status"] == "approved"
    new = call("edit_package_dictionary", pid, package_id=pkg_id, edits=[{"id": "tv", "channel_type": "olv"}])
    assert call("compare_packages", pid, a=pkg_id, b=new["package_id"])["equivalent"]
    assert call("reject_package", pid, package_id=new["package_id"])["status"] == "rejected"
    dp = call("start_data_prep", pid, task="build packages", file_ids=[toy["id"]])
    store.update_job(dp["job_id"], status="succeeded", result={"summary": "s", "question": "q?"})
    assert call("get_data_prep", pid, job_id=dp["job_id"])["jobs"][0]["question"] == "q?"
    assert store.get_job(call("continue_data_prep", pid, job_id=dp["job_id"], answer="a")["job_id"]).payload[
        "root_job_id"] == dp["job_id"]
    # S5 experiments
    exp = call("start_experiment", pid, name="e", base_config_id=cfg["id"], max_fits=4, confirm_reserve=1,
               autopilot=False, scenarios=[{"name": "lag4", "changes": {"max_lag": 4}}])["experiment"]
    assert call("list_experiments", pid)[0]["id"] == exp["id"]
    view = call("add_scenarios", pid, experiment_id=exp["id"], scenarios=[{"name": "lag2", "changes": {"max_lag": 2}}])
    assert call("get_experiment", pid, experiment_id=exp["id"])["budget"]["screens_left"] == 1
    sid = next(s["id"] for s in view["scenarios"] if s["name"] == "lag2")
    assert call("cancel_scenario", pid, experiment_id=exp["id"], scenario_id=sid)
    r = client.post(f"/api/projects/{pid}/actions/confirm_scenarios",
                    json={"experiment_id": exp["id"], "scenario_ids": [sid]})
    assert r.status_code == 400 and "only screened" in r.text
    calls.add("confirm_scenarios")
    r = client.post(f"/api/projects/{pid}/actions/promote_run", json={"experiment_id": exp["id"], "run_id": 99999})
    assert r.status_code == 400
    calls.add("promote_run")
    assert len(call("suggest_knots", pid, config_id=cfg["id"], n_knots=3)["knot_locations"]) == 3
    assert call("get_experiment_log", pid, experiment_id=exp["id"])["session_id"] == f"ex-{exp['id']}"
    assert store.get_job(call("continue_experiment", pid, experiment_id=exp["id"], answer="go")["job_id"]).kind == \
        "experiment_review"
    store.update_experiment(exp["id"], status="idle")
    assert call("stop_experiment", pid, experiment_id=exp["id"], summarize=False)["experiment"]["status"] == "stopped"
    # S6 reference models and export (detail in test_reference.py)
    template = call("reference_template")
    ref = call("save_reference", pid, reference=template)
    up_ref = client.post(f"/api/projects/{pid}/files", files=[("files", ("ref.json", json.dumps(template).encode()))])
    ref2 = call("import_reference", pid, file_id=up_ref.json()[0]["id"])
    assert len(call("list_references", pid)["references"]) == 2
    assert call("get_reference", pid, reference_id=ref["id"])["layout"] == "entered"
    assert call("compare_reference", pid, run_id=run_id, reference_id=ref2["id"])["reference_id"] == ref2["id"]
    call("delete_reference", pid, reference_id=ref["id"])
    assert store.get_job(call("export_run", pid, run_id=run_id)["job_id"]).kind == "export_run"
    # S7 derived variables and holidays (detail in test_derived.py)
    us = next(c for c in call("list_holiday_countries", query="united states") if c["code"] == "US")
    assert us["subdivisions"]["CA"] == "California"
    hols = call("list_holidays", pid, country="US")  # default range: the newest package's weeks
    assert hols["range_from"].startswith("package ") and hols["week_ending"] == "Sunday"
    july4 = next(h for h in hols["holidays"] if h["name"] == "Independence Day")
    assert july4["dates"] == ["2023-07-04"] and july4["weeks"] == ["2023-07-09"]
    derived = call("edit_import_spec", pid, spec_id=saved["spec_id"], derived=[
        {"name": "thanksgiving", "kind": "holiday_weeks", "holidays": ["Thanksgiving Day"]}])
    assert derived["derived"][0]["role"] == "control" and derived["problems"] == []
    removed = call("edit_import_spec", pid, spec_id=derived["spec_id"], remove_derived=["thanksgiving"])
    assert removed["derived"] == []
    # S7 public data (detail in test_research.py; the FakeDispatcher doesn't run the fetch)
    public = call("list_public_sources", pid)
    assert {s["id"] for s in public["sources"]} == {"fred", "noaa", "open_meteo"} and public["default_start"]
    catalog = call("list_public_source_catalog")  # the same sources without a project (Settings)
    assert [s["id"] for s in catalog] == [s["id"] for s in public["sources"]]
    assert {s["id"] for s in catalog if s["disabled"]} == {"open_meteo"} and not any(s["approved"] for s in catalog)
    assert call("get_public_fetch_plan", pid, source="fred", series_id="CPIAUCSL")["sends"]["id"] == "CPIAUCSL"
    fetch = call("fetch_public_series", pid, source="fred", series_id="CPIAUCSL")
    assert store.get_job(fetch["job_id"]).kind == "fetch_public_series"
    assert OUR_ACTIONS - calls == set()


def test_job_action_input_defaults_are_optional(client, project):
    assert act(client, "list_jobs", project.id) == []  # no body: ListJobsIn defaults


def test_openapi_has_typed_schemas(client):
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]
    for name in OUR_ACTIONS:
        d = REGISTRY[name]
        path = (f"/api/projects/{{project_id}}/actions/{name}" if d.scope == "project"
                else f"/api/actions/{name}")
        op = spec["paths"][path]["post"]
        assert op["operationId"] == name
        assert op["responses"]["200"]["content"]["application/json"]["schema"]
        assert "400" in op["responses"] and "404" in op["responses"]
        if not d.takes_input:
            assert "requestBody" not in op
            continue
        ref = json.dumps(op["requestBody"]["content"]["application/json"]["schema"])
        assert d.input_model.__name__ in ref
        props = schemas[d.input_model.__name__].get("properties", {})
        assert set(props) == set(d.input_model.model_fields), name
    changes = schemas["ConfigChanges"]["properties"]
    assert "max_lag" in changes and "priors" not in changes and "package_id" not in changes


def test_action_error_is_400_with_detail(client, project, config):
    r = client.post(f"/api/projects/{project.id}/actions/set_priors", json={
        "config_id": config["id"], "priors": [
            {"parameter": "roi_m", "family": "lognormal", "loc": 0.2, "scale": 0.9},
            {"parameter": "roi_m", "variable": "tv", "family": "normal", "loc": 1, "scale": 1}]})
    assert r.status_code == 400 and "share one family" in r.json()["detail"]
    r = client.post(f"/api/projects/{project.id}/actions/run_recipe",
                    json={"recipe": "nope", "files": []})
    assert r.status_code == 404 and "unknown recipe" in r.json()["detail"]


def test_unknown_ids_are_404(client, project):
    pid = project.id
    for name, body in [("get_config", {"config_id": "cfg_nope"}),
                       ("get_package", {"package_id": "pkg_nope"}),
                       ("get_run", {"run_id": 999}), ("get_job", {"job_id": 999}),
                       ("cancel_job", {"job_id": 999}), ("compare_runs", {"run_ids": [999]}),
                       ("create_config", {"package_id": "pkg_nope", "name": "x"})]:
        r = client.post(f"/api/projects/{pid}/actions/{name}", json=body)
        assert r.status_code == 404, (name, r.text)
        assert "unknown" in r.json()["detail"]
    assert client.post("/api/projects/prj_nope/actions/get_project_state").status_code == 404
    assert client.get("/api/projects/prj_nope/timeline").status_code == 404
    assert client.get("/api/projects/prj_nope/events").status_code == 404
    assert client.post("/api/projects/prj_nope/files",
                       files=[("files", ("a.csv", b"x"))]).status_code == 404


def test_other_projects_entities_are_404(client, project, config):
    fit = act(client, "submit_fit", project.id, config_id=config["id"])
    other = act(client, "create_project", name="Other")["id"]
    assert client.post(f"/api/projects/{other}/actions/get_run",
                       json={"run_id": fit["run_id"]}).status_code == 404
    assert client.post(f"/api/projects/{other}/actions/get_job",
                       json={"job_id": fit["job_id"]}).status_code == 404


def test_upload_two_files_notifies_chat(client, project):
    chat = client.app.state.chat = FakeChat()
    r = client.post(f"/api/projects/{project.id}/files",
                    files=[("files", ("model.xlsx", b"12345")), ("files", ("dict.xlsx", b"67"))])
    assert r.status_code == 200, r.text
    out = r.json()
    assert [f["filename"] for f in out] == ["model.xlsx", "dict.xlsx"]
    assert [f["size"] for f in out] == [5, 2]
    assert Path(out[0]["path"]).read_bytes() == b"12345"
    assert len(chat.notices) == 1 and chat.notices[0][0] == project.id
    assert "model.xlsx" in chat.notices[0][1] and chat.notices[0][1].startswith("[system]")
    events = client.get(f"/api/projects/{project.id}/timeline").json()
    upload = next(e for e in events if e["data"].get("name") == "upload_files")
    assert upload["actor"] == "user" and len(upload["data"]["args"]["files"]) == 2
    newer = client.get(f"/api/projects/{project.id}/timeline",
                       params={"after_id": upload["id"]}).json()
    assert all(e["id"] > upload["id"] for e in newer)


def test_actions_are_recorded_on_the_timeline(client, project, config):
    events = client.get(f"/api/projects/{project.id}/timeline").json()
    assert events[0]["type"] == "action" and events[0]["data"]["name"] == "create_config"
    assert events[0]["actor"] == "user"


def test_update_config_creates_child(client, project, config):
    child = act(client, "update_config", project.id, config_id=config["id"], name="lag4",
                changes={"max_lag": 4, "holdout": {"mode": "last_n_weeks", "n_weeks": 4},
                         "revenue_per_kpi": None})
    assert child["id"] != config["id"] and child["parent_id"] == config["id"]
    assert child["name"] == "lag4"
    body = child["body"]
    assert body["max_lag"] == 4 and body["holdout"] == {"mode": "last_n_weeks", "n_weeks": 4}
    assert body["revenue_per_kpi"] is None  # nullable field cleared explicitly
    assert body["media"] == config["body"]["media"]  # untouched fields kept
    parent = act(client, "get_config", project.id, config_id=config["id"])
    assert parent["body"]["max_lag"] == 8  # configs are immutable
    bad = client.post(f"/api/projects/{project.id}/actions/update_config",
                      json={"config_id": config["id"], "changes": {"media": ["tv", "tpr"],
                                                                   "non_media_treatments": ["tpr"]}})
    assert bad.status_code == 400 and "both" in bad.json()["detail"]


def test_set_priors_upsert_and_replace(client, project, config):
    pid = project.id
    roi = lambda variable=None, loc=0.2: {"parameter": "roi_m", "variable": variable,
                                          "family": "lognormal", "loc": loc, "scale": 0.9}
    c1 = act(client, "set_priors", pid, config_id=config["id"], priors=[roi(), roi("tv", 0.5)])
    assert c1["parent_id"] == config["id"] and len(c1["body"]["priors"]) == 2
    c2 = act(client, "set_priors", pid, config_id=c1["id"], priors=[roi("tv", 0.7),
                                                                   roi("search", 0.1)])
    got = {(p["variable"], p["loc"]) for p in c2["body"]["priors"]}
    assert got == {(None, 0.2), ("tv", 0.7), ("search", 0.1)}
    c3 = act(client, "set_priors", pid, config_id=c2["id"], replace=True, priors=[roi("tv", 0.3)])
    assert [(p["variable"], p["loc"]) for p in c3["body"]["priors"]] == [("tv", 0.3)]


def test_validate_config_reports_compiler_and_package_errors(client, project, config,
                                                             monkeypatch):
    monkeypatch.setattr(compiler, "validate_config", lambda cfg, pkg: ["knots >= n_times"])
    out = act(client, "validate_config", project.id, config_id=config["id"])
    assert not out["ok"] and out["errors"] == ["knots >= n_times"]
    assert any("stage-0" in w for w in out["warnings"])
    r = client.post(f"/api/projects/{project.id}/actions/submit_fit",
                    json={"config_id": config["id"]})
    assert r.status_code == 400 and "knots >= n_times" in r.json()["detail"]
    assert client.app.state.store.list_runs(project.id) == []

    def not_ready(cfg, pkg):
        raise NotImplementedError
    monkeypatch.setattr(compiler, "validate_config", not_ready)
    out = act(client, "validate_config", project.id, config_id=config["id"])
    assert out["ok"] and any("unavailable" in w for w in out["warnings"])


def test_submit_fit_creates_run_linked_to_job(client, project, config):
    store = client.app.state.store
    handle = act(client, "submit_fit", project.id, config_id=config["id"], preset="full")
    assert handle["kind"] == "fit" and handle["status"] == "queued"
    run, job = store.get_run(handle["run_id"]), store.get_job(handle["job_id"])
    assert run.job_id == job.id and job.run_id == run.id and job.lane == "gpu"
    # full preset changes the sampler: the run is recorded under a child config with it
    fitted = store.get_config(project.id, run.config_id)
    assert fitted.parent_id == config["id"] and fitted.body.sampler.n_keep == 1000
    assert run.preset == "full" and run.created_by == "user"
    assert job.payload["config_id"] == run.config_id
    assert job.payload["run_dir"] == run.artifacts_dir
    assert job.payload["config"]["sampler"]["n_keep"] == 1000  # full preset applied
    assert job.payload["package_path"].endswith(project.package_id)
    custom = act(client, "submit_fit", project.id, config_id=config["id"], preset="custom")
    assert store.get_job(custom["job_id"]).payload["config"]["sampler"]["n_keep"] == 500


def test_submit_fit_gated_only_for_agent_first_fit(client, project, config):
    store = client.app.state.store
    gated = REGISTRY["submit_fit"].gated
    inp = SubmitFitIn(config_id=config["id"])
    ctx = lambda actor: ActionContext(actor=actor, store=store, dispatcher=None,
                                      bus=EventBus(), project_id=project.id)
    assert gated(ctx("agent"), inp) is True
    assert gated(ctx("user"), inp) is False
    run = store.create_run(project.id, config["id"], "quick", actor="user")
    store.update_run(run.id, status="failed")
    assert gated(ctx("agent"), inp) is True  # only a *successful* fit lifts the gate
    store.update_run(run.id, status="succeeded")
    assert gated(ctx("agent"), inp) is False
    gated_actions = {n for n, d in REGISTRY.items() if n in OUR_ACTIONS and d.gated is not None}
    assert gated_actions == {"submit_fit", "set_priors", "save_brief", "approve_brief", "add_expectations",
                             "update_expectation", "remove_expectations", "approve_prior_proposal",
                             "approve_config_priors", "approve_package", "start_experiment",
                             "fetch_public_series"}


def test_health_and_root(client):
    health = client.get("/api/health").json()
    assert health["status"] == "ok" and health["dispatcher"] and not health["chat"]
    assert client.get("/").status_code == 200
    assert client.get("/api/nope").status_code == 404


def test_sse_stream_hello_then_event():
    app = create_app(dispatcher_factory=FakeDispatcher, with_agents=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 10
        while not server.started and time.time() < deadline:
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as http:
            pid = http.post("/api/actions/create_project", json={"name": "sse"}).json()["id"]
            with http.stream("GET", f"/api/projects/{pid}/events") as r:
                assert r.headers["content-type"].startswith("text/event-stream")
                lines = (line for line in r.iter_lines() if line.startswith("data: "))
                hello = json.loads(next(lines)[6:])
                assert hello["type"] == "hello" and hello["project_id"] == pid
                app.state.bus.publish(pid, "entity_changed", actor="user", entity="config",
                                      id="cfg_x")
                event = json.loads(next(lines)[6:])
                assert event["type"] == "entity_changed" and event["id"] == "cfg_x"
                assert event["actor"] == "user"
            deadline = time.time() + 5  # disconnect -> unsubscribed
            while app.state.bus._subscribers[pid] and time.time() < deadline:
                time.sleep(0.05)
            assert not app.state.bus._subscribers[pid]
    finally:
        server.should_exit = True
        thread.join(10)


def test_frontend_cache_headers(client, tmp_path, monkeypatch):
    """index.html must revalidate (it names the current bundles); hashed bundles can be cached for good."""
    import meridian_app.api.main as main
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>Meridian</title>")
    (dist / "assets" / "index-abc123.js").write_text("console.log(1)")
    monkeypatch.setattr(main, "FRONTEND_DIST", dist)
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/p/x/data").headers["cache-control"] == "no-cache"  # SPA routes get index.html
    assert "immutable" in client.get("/assets/index-abc123.js").headers["cache-control"]
