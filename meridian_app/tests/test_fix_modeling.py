"""Regression tests for the modeling / config-action review fixes (no Meridian build, no MCMC)."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from meridian_app.api.main import create_app
from meridian_app.core import compiler
from meridian_app.core.config import Holdout, ModelConfig, TimeEffect, config_id
from meridian_app.store import Store
from meridian_app.tests.helpers import make_synthetic_package
from meridian_app.tests.test_api import FakeDispatcher, act, make_package


@pytest.fixture
def client():
    app = create_app(dispatcher_factory=FakeDispatcher, with_agents=False)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def project(client):
    pid = act(client, "create_project", name="Demo")["id"]
    pkg = make_package(client.app.state.store, pid)
    return SimpleNamespace(id=pid, package_id=pkg.meta.id)


@pytest.fixture
def config(client, project):
    return act(client, "create_config", project.id, package_id=project.package_id, name="base")


def register_synthetic(client, pid, tmp_path, kpi_unit: str):
    """A synthetic package without revenue_per_kpi whose KPI has `kpi_unit`."""
    pkg = make_synthetic_package(tmp_path / kpi_unit.replace("$", "d"), with_rpk=False)
    pkg.var("var_volume").unit = kpi_unit
    Path(pkg.path, "dictionary.json").write_text(
        json.dumps([v.model_dump(mode="json") for v in pkg.dictionary]))
    client.app.state.store.register_package(pid, pkg)
    return pkg


# --- (a) update_config deep-merges sub-models -----------------------------------------------------

def test_update_config_merges_nested_sub_models(client, project, config):
    pid = project.id
    c1 = act(client, "update_config", pid, config_id=config["id"],
             changes={"sampler": {"n_chains": 2, "n_keep": 300},
                      "time_effect": {"mode": "n_knots", "n_knots": 5},
                      "holdout": {"mode": "last_n_weeks", "n_weeks": 4}})
    c2 = act(client, "update_config", pid, config_id=c1["id"],
             changes={"sampler": {"n_keep": 1000}, "time_effect": {"n_knots": 6},
                      "holdout": {"n_weeks": 5}})
    body = c2["body"]
    assert body["sampler"]["n_keep"] == 1000
    assert body["sampler"]["n_chains"] == 2  # was reset to the default 4
    assert body["sampler"]["n_adapt"] == c1["body"]["sampler"]["n_adapt"]
    assert body["time_effect"]["mode"] == "n_knots" and body["time_effect"]["n_knots"] == 6
    assert body["holdout"] == {"mode": "last_n_weeks", "n_weeks": 5}


# --- (b) dedup keeps metadata edits ------------------------------------------------------------

def test_rename_notes_and_rationale_persist_on_same_model(client, project, config):
    pid = project.id
    renamed = act(client, "update_config", pid, config_id=config["id"], name="renamed")
    assert renamed["id"] == config["id"] and renamed["name"] == "renamed"
    noted = act(client, "update_config", pid, config_id=config["id"], changes={"notes": "hello"})
    assert noted["id"] == config["id"] and noted["body"]["notes"] == "hello"
    got = act(client, "get_config", pid, config_id=config["id"])
    assert got["name"] == "renamed" and got["body"]["name"] == "renamed"
    assert got["body"]["notes"] == "hello" and got["created_by"] == "user"

    prior = {"parameter": "roi_m", "variable": None, "family": "lognormal", "loc": 0.2,
             "scale": 0.9, "rationale": "v1"}
    p1 = act(client, "set_priors", pid, config_id=config["id"], priors=[prior])
    p2 = act(client, "set_priors", pid, config_id=p1["id"],
             priors=[{**prior, "rationale": "v2", "source": "agent"}])
    assert p2["id"] == p1["id"]
    assert p2["body"]["priors"][0]["rationale"] == "v2"
    assert p2["body"]["priors"][0]["source"] == "agent"
    assert p2["parent_id"] == config["id"]  # provenance of the row is kept

    again = act(client, "create_config", pid, package_id=project.package_id, name="second")
    assert again["id"] == config["id"] and again["name"] == "second"
    assert len(act(client, "list_configs", pid)) == 2


def test_store_add_config_identical_body_is_a_no_op(tmp_path):
    store = Store(tmp_path / "app.db", tmp_path / "projects")
    pid = store.create_project("p").id
    cfg = ModelConfig(name="a", package_id="pkg_x", kpi="kpi", media=["tv"])
    c1 = store.add_config(pid, cfg, actor="user")
    store.set_config_stage0(pid, c1.id, {"ok": True, "config_id": c1.id})
    c2 = store.add_config(pid, cfg.model_copy(update={"name": "b"}), actor="agent", parent_id="x")
    assert c2.id == c1.id and c2.name == "b" and c2.stage0 == {"ok": True, "config_id": c1.id}
    assert c2.created_at == c1.created_at and c2.parent_id is None and c2.created_by == "user"


# --- (c) knots inside the holdout, (d) duplicate knots -----------------------------------------

def test_knot_list_inside_holdout_is_rejected(tmp_path):
    pkg = make_synthetic_package(tmp_path)  # 104 weeks
    base = dict(package_id=pkg.meta.id, kpi="var_volume", revenue_per_kpi="var_price",
                media=[v.id for v in pkg.by_role("media")], holdout=Holdout(mode="last_n_weeks", n_weeks=13))
    aks = [0, 36, 38, 39, 40, 47, 49, 51, 55, 69, 70, 75, 91, 92, 96, 99, 100, 103]
    errors = compiler.validate_config(
        ModelConfig(**base, time_effect=TimeEffect(mode="knot_list", knot_locations=aks)), pkg)
    assert any("inside the holdout" in e and "[91, 92, 96, 99, 100, 103]" in e for e in errors), errors
    ok = ModelConfig(**base, time_effect=TimeEffect(mode="knot_list", knot_locations=[0, 40, 90]))
    assert compiler.validate_config(ok, pkg) == []


def test_duplicate_knot_locations_rejected():
    with pytest.raises(ValidationError, match="duplicate knots: \\[50\\]"):
        TimeEffect(mode="knot_list", knot_locations=[0, 50, 50, 103])
    TimeEffect(mode="knot_list", knot_locations=[0, 50, 103])


def test_update_config_with_duplicate_knots_is_an_error(client, project, config):
    r = client.post(f"/api/projects/{project.id}/actions/update_config",
                    json={"config_id": config["id"],
                          "changes": {"time_effect": {"mode": "knot_list",
                                                      "knot_locations": [0, 10, 10]}}})
    assert 400 <= r.status_code < 500 and "duplicate" in r.text


# --- (e) preset fits are recorded under the config that was fitted ----------------------------

def test_submit_fit_preset_records_child_config(client, project, config):
    store, pid = client.app.state.store, project.id
    custom = act(client, "update_config", pid, config_id=config["id"],
                 changes={"sampler": {"n_chains": 2, "n_keep": 300}})
    store.set_config_stage0(pid, custom["id"], {"ok": True, "config_id": custom["id"]})
    handle = act(client, "submit_fit", pid, config_id=custom["id"], preset="full")
    run, job = store.get_run(handle["run_id"]), store.get_job(handle["job_id"])
    fitted = ModelConfig.model_validate(job.payload["config"])
    assert run.config_id != custom["id"]
    assert run.config_id == config_id(fitted) == job.payload["config_id"]
    child = store.get_config(pid, run.config_id)
    assert child.parent_id == custom["id"] and child.created_by == "user"
    assert child.body.sampler.n_chains == 4 and child.body.sampler.n_keep == 1000
    # stage-0 does not depend on the sampler: copied onto the child
    assert child.stage0["ok"] is True and child.stage0["config_id"] == child.id
    again = act(client, "submit_fit", pid, config_id=custom["id"], preset="full")
    assert store.get_run(again["run_id"]).config_id == child.id  # child reused
    # quick on the custom config is exactly the original quick config: reused, not renamed
    quick = act(client, "submit_fit", pid, config_id=custom["id"], preset="quick")
    assert store.get_run(quick["run_id"]).config_id == config["id"]
    assert store.get_config(pid, config["id"]).name == "base"
    # a preset that does not change the sampler fits the config itself
    same = act(client, "submit_fit", pid, config_id=config["id"], preset="quick")
    assert store.get_run(same["run_id"]).config_id == config["id"]


# --- (f) default kpi_type follows the KPI unit -------------------------------------------------

@pytest.mark.parametrize("unit,kpi_type", [("volume", "non_revenue"), ("units", "non_revenue"),
                                           ("", "non_revenue"), ("USD", "revenue"),
                                           ("$", "revenue"), ("sales value", "revenue")])
def test_default_kpi_type_from_kpi_unit(client, project, tmp_path, unit, kpi_type):
    pkg = register_synthetic(client, project.id, tmp_path, unit)
    out = act(client, "create_config", project.id, package_id=pkg.meta.id, name="d")
    assert out["body"]["kpi_type"] == kpi_type
    assert out["body"]["revenue_per_kpi"] is None


def test_revenue_kpi_with_non_currency_unit_warns(tmp_path):
    pkg = make_synthetic_package(tmp_path, with_rpk=False)  # KPI unit "units"
    cfg = ModelConfig(package_id=pkg.meta.id, kpi="var_volume", kpi_type="revenue",
                      media=[v.id for v in pkg.by_role("media")])
    assert any("kpi_type is revenue" in w and "units" in w for w in compiler.config_warnings(cfg, pkg))
    pkg.var("var_volume").unit = "USD"
    assert not any("kpi_type is revenue" in w for w in compiler.config_warnings(cfg, pkg))


# --- (g) long upload names ---------------------------------------------------------------------

@pytest.mark.parametrize("name", ["a" * 300 + ".xlsx", "数据" * 60 + ".csv", "b." + "x" * 300])
def test_add_file_long_names(tmp_path, name):
    store = Store(tmp_path / "app.db", tmp_path / "projects")
    pid = store.create_project("p").id
    f = store.add_file(pid, name, b"hello")
    on_disk = Path(f.path)
    assert f.filename == name and on_disk.read_bytes() == b"hello"
    assert len(on_disk.name.encode()) <= 140
    if name.endswith((".xlsx", ".csv")):
        assert on_disk.suffix == Path(name).suffix
    short = store.add_file(pid, "model data.xlsx", b"x")
    assert Path(short.path).name == f"{short.id}_model data.xlsx"


