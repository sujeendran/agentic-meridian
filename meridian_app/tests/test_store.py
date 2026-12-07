"""Store CRUD, ordering, errors, interruption and thread-safety tests."""
import json
from pathlib import Path
import sqlite3
import threading

import pandas as pd
import pytest

from meridian_app import settings
from meridian_app.core.config import ModelConfig
from meridian_app.core.datapkg import (DataPackage, PackageMeta, ValidationReport, VariableDef)
from meridian_app.store.repo import Store


@pytest.fixture
def store():
    return Store(settings.db_path(), settings.projects_dir())


@pytest.fixture
def prj(store):
    return store.create_project("Demo", client="Example org", brand="Example product", description="d")


def make_cfg(name="m", **kw) -> ModelConfig:
    return ModelConfig(name=name, package_id="pkg_x", kpi="kpi", media=["tv"], **kw)


def make_pkg(root, pid="pkg_abc", project_id="whatever") -> DataPackage:
    path = root / pid
    path.mkdir(parents=True)
    meta = PackageMeta(id=pid, project_id=project_id, name="pooled", n_times=2,
                       start="2024-01-01", end="2024-01-08")
    dictionary = [VariableDef(id="kpi", name="Sales", role="kpi", column="sales")]
    (path / "package.json").write_text(meta.model_dump_json())
    (path / "dictionary.json").write_text(json.dumps([v.model_dump() for v in dictionary]))
    (path / "validation.json").write_text(ValidationReport().model_dump_json())
    pd.DataFrame({"time": ["2024-01-01", "2024-01-08"], "sales": [1.0, 2.0]}).to_parquet(
        path / "data.parquet")
    return DataPackage(meta=meta, dictionary=dictionary, path=str(path))


def test_wal_enabled(store):
    with store._engine.connect() as c:
        assert c.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
    assert sqlite3.connect(settings.db_path()).execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_projects(store):
    a = store.create_project("A")
    b = store.create_project("B", client="c")
    assert a.id.startswith("prj_") and len(a.id) == 12
    assert [p.name for p in store.list_projects()] == ["B", "A"]
    assert store.get_project(b.id).client == "c"
    upd = store.update_project(a.id, name="A2", brand="x")
    assert (upd.name, upd.brand) == ("A2", "x") and upd.updated_at >= a.updated_at
    assert store.get_project(a.id).name == "A2"
    assert (store.project_dir(a.id) / "runs").is_dir()
    with pytest.raises(KeyError):
        store.get_project("prj_nope")
    with pytest.raises(KeyError):
        store.update_project("prj_nope", name="x")
    with pytest.raises(ValueError):
        store.update_project(a.id, id="other")


def test_files(store, prj):
    f1 = store.add_file(prj.id, "../a b.csv", b"abc")
    f2 = store.add_file(prj.id, "b.csv", b"defg")
    assert f1.filename == "a b.csv" and f1.size == 3 and len(f1.sha256) == 64
    assert f1.path.startswith(str(store.project_dir(prj.id) / "files"))
    assert open(f1.path, "rb").read() == b"abc"
    assert [f.id for f in store.list_files(prj.id)] == [f2.id, f1.id]
    assert store.get_file(prj.id, f1.id) == f1
    with pytest.raises(KeyError):
        store.get_file(prj.id, 999)
    with pytest.raises(KeyError):
        store.add_file("prj_nope", "x", b"")


def test_packages(store, prj, tmp_path):
    assert store.packages_dir(prj.id) == store.project_dir(prj.id) / "packages"
    p1 = make_pkg(store.packages_dir(prj.id), "pkg_1")
    p2 = make_pkg(store.packages_dir(prj.id), "pkg_2")
    meta = store.register_package(prj.id, p1)
    assert meta.id == "pkg_1" and meta.project_id == prj.id
    store.register_package(prj.id, p2)
    store.register_package(prj.id, p2)  # idempotent
    assert [m.id for m in store.list_packages(prj.id)] == ["pkg_2", "pkg_1"]
    got = store.get_package(prj.id, "pkg_1")
    assert got.meta.id == "pkg_1" and got.dictionary[0].id == "kpi" and got.path == p1.path
    assert list(got.frame().columns) == ["time", "sales"]
    with pytest.raises(KeyError):
        store.get_package(prj.id, "pkg_nope")


def test_configs(store, prj):
    c1 = store.add_config(prj.id, make_cfg("one"), actor="user")
    again = store.add_config(prj.id, make_cfg("renamed"), actor="agent", parent_id="x")
    # same model: same row, metadata (name) updated, provenance kept
    assert again.id == c1.id and again.name == "renamed" and again.created_by == "user"
    assert again.parent_id is None
    assert len(store.list_configs(prj.id)) == 1
    store.add_config(prj.id, make_cfg("one"), actor="user")
    c2 = store.add_config(prj.id, make_cfg("two", seed=5), actor="agent", parent_id=c1.id)
    assert c2.id != c1.id and c2.parent_id == c1.id and c2.package_id == "pkg_x"
    assert [c.id for c in store.list_configs(prj.id)] == [c2.id, c1.id]
    assert store.get_config(prj.id, c1.id).body == make_cfg("one")
    assert store.get_config(prj.id, c1.id).stage0 is None
    out = store.set_config_stage0(prj.id, c1.id, {"ok": True})
    assert out.stage0 == {"ok": True} and store.get_config(prj.id, c1.id).stage0 == {"ok": True}
    other = store.create_project("other")  # same config in another project is separate
    assert store.add_config(other.id, make_cfg(), actor="user").id == c1.id
    with pytest.raises(KeyError):
        store.get_config(prj.id, "cfg_nope")
    with pytest.raises(KeyError):
        store.get_config(other.id, c2.id)
    with pytest.raises(KeyError):
        store.set_config_stage0(prj.id, "cfg_nope", {})


def test_runs(store, prj):
    cfg = store.add_config(prj.id, make_cfg(), actor="user")
    with pytest.raises(KeyError):
        store.create_run(prj.id, "cfg_nope", "quick", actor="user")
    r1 = store.create_run(prj.id, cfg.id, "quick", actor="user")
    r2 = store.create_run(prj.id, cfg.id, "full", actor="agent")
    assert r1.status == "queued" and r2.id == r1.id + 1
    assert r1.artifacts_dir == str(store.run_dir(prj.id, r1.id))
    assert store.run_dir(prj.id, r1.id).is_dir()
    assert [r.id for r in store.list_runs(prj.id)] == [r2.id, r1.id]
    assert not store.has_successful_fit(prj.id)
    store.update_run(r1.id, status="failed", error="boom")
    assert not store.has_successful_fit(prj.id)
    out = store.update_run(r1.id, status="succeeded", scorecard={"r2": 0.9},
                           finished_at="2025-01-01T00:00:00+00:00")
    assert out.scorecard == {"r2": 0.9} and store.get_run(r1.id).status == "succeeded"
    assert store.has_successful_fit(prj.id)
    other = store.create_project("other")
    assert not store.has_successful_fit(other.id)
    with pytest.raises(KeyError):
        store.get_run(999)
    with pytest.raises(KeyError):
        store.update_run(999, status="failed")
    with pytest.raises(ValueError):
        store.update_run(r1.id, preset="x")


def test_jobs(store, prj):
    j1 = store.create_job(prj.id, "sleep_gpu", "gpu", {"seconds": 1}, actor="user")
    j2 = store.create_job(prj.id, "sleep_cpu", "cpu", {}, actor="agent")
    j3 = store.create_job(prj.id, "sleep_gpu", "gpu", {}, actor="user")
    assert j1.status == "queued" and j1.payload == {"seconds": 1} and j1.workdir
    assert (store.project_dir(prj.id) / "jobs" / str(j1.id)).is_dir()
    assert [j.id for j in store.list_jobs(prj.id)] == [j3.id, j2.id, j1.id]
    assert [j.id for j in store.list_jobs(limit=2)] == [j3.id, j2.id]
    assert store.next_queued_job("gpu").id == j1.id
    assert store.next_queued_job("cpu").id == j2.id
    out = store.update_job(j1.id, status="running", started_at="t", progress={"phase": "p"})
    assert out.status == "running" and out.progress == {"phase": "p"}
    assert store.next_queued_job("gpu").id == j3.id
    store.update_job(j3.id, status="succeeded", result={"a": 1})
    store.update_job(j2.id, status="failed", error={"type": "X"})
    assert [j.id for j in store.list_jobs(prj.id, active_only=True)] == [j1.id]
    assert store.get_job(j3.id).result == {"a": 1}
    assert store.get_job(j2.id).error == {"type": "X"}
    other = store.create_project("other")
    assert store.list_jobs(other.id) == []
    assert len(store.list_jobs()) == 3
    store.update_job(j1.id, status="cancelled")
    assert store.next_queued_job("gpu") is None
    with pytest.raises(KeyError):
        store.get_job(999)
    with pytest.raises(KeyError):
        store.update_job(999, status="failed")
    with pytest.raises(KeyError):
        store.create_job("prj_nope", "k", "cpu", {}, actor="user")


def test_mark_interrupted(store, prj):
    cfg = store.add_config(prj.id, make_cfg(), actor="user")
    run_q = store.create_run(prj.id, cfg.id, "quick", actor="user")
    run_r = store.create_run(prj.id, cfg.id, "quick", actor="user")
    run_ok = store.create_run(prj.id, cfg.id, "quick", actor="user")
    store.update_run(run_r.id, status="running")
    store.update_run(run_ok.id, status="succeeded")
    jq = store.create_job(prj.id, "fit", "gpu", {}, actor="user", run_id=run_q.id)
    jr = store.create_job(prj.id, "fit", "gpu", {}, actor="user", run_id=run_r.id)
    jd = store.create_job(prj.id, "fit", "gpu", {}, actor="user", run_id=run_ok.id)
    store.update_job(jr.id, status="running")
    store.update_job(jd.id, status="succeeded")
    assert store.mark_interrupted() == 2
    assert store.get_job(jq.id).status == "interrupted"
    assert store.get_job(jr.id).status == "interrupted"
    assert store.get_job(jd.id).status == "succeeded"
    assert store.get_run(run_q.id).status == "interrupted"
    assert store.get_run(run_r.id).status == "interrupted"
    assert store.get_run(run_ok.id).status == "succeeded"
    assert store.list_jobs(active_only=True) == []
    assert store.mark_interrupted() == 0


def test_events(store, prj):
    e1 = store.add_event(prj.id, "user", "note", {"a": 1})
    e2 = store.add_event(prj.id, "agent", "note", {"b": 2})
    e3 = store.add_event(prj.id, "system", "other", {})
    assert e1.data == {"a": 1} and e2.actor == "agent"
    assert [e.id for e in store.list_events(prj.id)] == [e3.id, e2.id, e1.id]
    assert [e.id for e in store.list_events(prj.id, limit=2)] == [e3.id, e2.id]
    assert [e.id for e in store.list_events(prj.id, after_id=e1.id)] == [e3.id, e2.id]
    assert store.list_events("prj_other") == []
    with pytest.raises(KeyError):
        store.add_event("prj_nope", "user", "x", {})


def test_concurrent_create_job(store, prj):
    n_threads, per = 8, 10
    errors, ids = [], []

    def work():
        try:
            for _ in range(per):
                ids.append(store.create_job(prj.id, "sleep_cpu", "cpu", {}, actor="user").id)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work) for _ in range(n_threads)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert len(set(ids)) == n_threads * per
    assert len(store.list_jobs(prj.id, limit=1000)) == n_threads * per
    assert all((store.project_dir(prj.id) / "jobs" / str(i)).is_dir() for i in ids)


def test_persists_across_instances(store, prj):
    again = Store(settings.db_path(), settings.projects_dir())
    assert again.get_project(prj.id).name == "Demo"


def test_copied_var_dir_never_points_at_the_original(tmp_path):
    """Stored absolute paths are remapped onto the store's own projects dir (copy/move safe)."""
    import shutil

    from meridian_app.store import Store

    orig = Store(tmp_path / "a" / "app.db", tmp_path / "a" / "projects")
    project = orig.create_project("p")
    f = orig.add_file(project.id, "x.csv", b"1")
    job = orig.create_job(project.id, "sleep_cpu", "cpu", {}, actor="user")
    shutil.copytree(tmp_path / "a", tmp_path / "b")
    copy = Store(tmp_path / "b" / "app.db", tmp_path / "b" / "projects")
    copied_root = tmp_path / "b" / "projects"
    assert Path(copy.get_file(project.id, f.id).path).is_relative_to(copied_root)
    assert Path(copy.get_job(job.id).workdir).is_relative_to(copied_root)
    assert Path(copy.list_files(project.id)[0].path).read_bytes() == b"1"
    assert Path(orig.get_file(project.id, f.id).path).is_relative_to(tmp_path / "a" / "projects")
