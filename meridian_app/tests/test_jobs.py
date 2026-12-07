"""Dispatcher + workers: lanes, cancel, crash recovery, waits, progress, run mirroring.

Uses only the sleep/fail kinds and one fake fit (MERIDIAN_APP_FAKE_FIT=1 from
conftest). The CPU worker skips its TF/Meridian preload here to stay fast.
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from meridian_app import settings
from meridian_app.core.config import ModelConfig
from meridian_app.events import EventBus
from meridian_app.jobs.dispatcher import Dispatcher
from meridian_app.store import Store

TIMEOUT = 30


def alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False
    return state not in ("Z", "X")


async def gone(pid: int, timeout: float = 5.0) -> bool:
    for _ in range(int(timeout / 0.05)):
        if not alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


async def next_event(queue: asyncio.Queue, pred, timeout: float = TIMEOUT) -> dict:
    async def get():
        while True:
            ev = await queue.get()
            if pred(ev):
                return ev
    return await asyncio.wait_for(get(), timeout)


def make_store() -> Store:
    return Store(settings.db_path(), settings.projects_dir())


@pytest.fixture
async def env(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    bus = EventBus()
    bus.bind()
    store = make_store()
    project = store.create_project("jobs test")
    finished = []
    d = Dispatcher(store, bus, on_job_finished=finished.append)
    await d.start()
    pids = set()
    env = SimpleNamespace(store=store, bus=bus, d=d, pid=project.id, finished=finished,
                          pids=pids, events=bus.subscribe(project.id))
    try:
        yield env
    finally:
        pids.update(p for p in d.worker_pids.values() if p)
        await d.shutdown()
        for p in pids:  # no orphans
            assert await gone(p), f"worker {p} survived shutdown"


async def test_gpu_and_cpu_lanes_run_concurrently(env):
    gpu = env.d.submit(env.pid, "sleep_gpu", {"seconds": 1.5, "steps": 3}, actor="user")
    cpu = env.d.submit(env.pid, "sleep_cpu", {"seconds": 1.5, "steps": 3}, actor="user")
    assert gpu.lane == "gpu" and cpu.lane == "cpu" and gpu.status == "queued"
    gpu, cpu = await asyncio.gather(env.d.wait(gpu.id, TIMEOUT), env.d.wait(cpu.id, TIMEOUT))
    assert gpu.status == cpu.status == "succeeded", (gpu.error, cpu.error)
    assert gpu.started_at < cpu.finished_at and cpu.started_at < gpu.finished_at
    assert gpu.result["pid"] != cpu.result["pid"]
    assert (Path(gpu.workdir) / "job.json").exists()


async def test_cancel_running_gpu_job_kills_process_group(env):
    job = env.d.submit(env.pid, "sleep_gpu", {"seconds": 60, "steps": 60, "spawn_child": True},
                       actor="user")
    ev = await next_event(env.events, lambda e: e["type"] == "job_progress"
                          and e["phase"] == "child")
    child, worker = int(ev["message"]), env.d.worker_pids["gpu"]
    assert alive(child) and alive(worker)
    assert env.d.cancel(job.id).status == "running"
    job = await env.d.wait(job.id, TIMEOUT)
    assert job.status == "cancelled" and job.finished_at
    assert await gone(worker) and await gone(child)
    assert env.d.worker_pids["gpu"] is None
    assert [j.status for j in env.finished] == ["cancelled"]


async def test_cancel_queued_job(env):
    blocker = env.d.submit(env.pid, "sleep_gpu", {"seconds": 30, "steps": 30}, actor="user")
    queued = env.d.submit(env.pid, "sleep_gpu", {"seconds": 0.1}, actor="agent")
    await next_event(env.events, lambda e: e["type"] == "job_progress")
    out = env.d.cancel(queued.id)
    assert out.status == "cancelled" and out.started_at is None
    ev = await next_event(env.events, lambda e: e["type"] == "job_finished")
    assert ev["job_id"] == queued.id and ev["status"] == "cancelled"
    assert env.d.cancel(queued.id).status == "cancelled"  # idempotent
    env.d.cancel(blocker.id)
    assert (await env.d.wait(blocker.id, TIMEOUT)).status == "cancelled"
    assert env.store.get_job(queued.id).started_at is None


async def test_cpu_failure_crash_and_recovery(env):
    pid0 = env.d.worker_pids["cpu"]
    failed = env.d.submit(env.pid, "fail_cpu", {"message": "nope"}, actor="user")
    failed = await env.d.wait(failed.id, TIMEOUT)
    assert failed.status == "failed"
    assert failed.error["type"] == "RuntimeError" and failed.error["message"] == "nope"
    assert "Traceback" in failed.error["traceback"]
    assert env.d.worker_pids["cpu"] == pid0  # a raised error keeps the warm worker

    crashed = env.d.submit(env.pid, "fail_cpu", {"exit_code": 3}, actor="user")
    crashed = await env.d.wait(crashed.id, TIMEOUT)
    assert crashed.status == "failed" and crashed.error["type"] == "WorkerCrashed"
    assert "3" in crashed.error["message"]
    assert await gone(pid0)
    env.pids.add(pid0)

    ok = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.2, "steps": 1}, actor="user")
    ok = await env.d.wait(ok.id, TIMEOUT)
    assert ok.status == "succeeded" and ok.result["pid"] not in (pid0, None)


async def test_cancel_running_cpu_job_restarts_worker(env):
    pid0 = env.d.worker_pids["cpu"]
    job = env.d.submit(env.pid, "sleep_cpu", {"seconds": 60, "steps": 60}, actor="user")
    await next_event(env.events, lambda e: e["type"] == "job_progress")
    env.d.cancel(job.id)
    assert (await env.d.wait(job.id, TIMEOUT)).status == "cancelled"
    assert await gone(pid0)
    env.pids.add(pid0)
    again = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.1, "steps": 1}, actor="user")
    assert (await env.d.wait(again.id, TIMEOUT)).status == "succeeded"


async def test_wait_sync_and_wait(env):
    a = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.5, "steps": 1}, actor="user")
    b = env.d.submit(env.pid, "sleep_gpu", {"seconds": 0.5, "steps": 1}, actor="user")
    a = await asyncio.to_thread(env.d.wait_sync, a.id, TIMEOUT)
    assert a.status == "succeeded"
    assert (await env.d.wait(b.id, TIMEOUT)).status == "succeeded"
    with pytest.raises(RuntimeError):  # would block the loop
        env.d.wait_sync(a.id, 1)

    slow = env.d.submit(env.pid, "sleep_cpu", {"seconds": 30, "steps": 30}, actor="user")
    assert (await env.d.wait(slow.id, 0.2)).status in ("queued", "running")  # timeout
    assert (await asyncio.to_thread(env.d.wait_sync, slow.id, 0.2)).status in ("queued", "running")
    env.d.cancel(slow.id)
    assert (await env.d.wait(slow.id, TIMEOUT)).status == "cancelled"


async def test_progress_events_and_job_finished(env):
    job = env.d.submit(env.pid, "sleep_gpu", {"seconds": 0.6, "steps": 3}, actor="agent")
    events = []
    while True:
        ev = await next_event(env.events, lambda e: True)
        events.append(ev)
        if ev["type"] == "job_finished":
            break
    progress = [e for e in events if e["type"] == "job_progress"]
    assert [round(e["fraction"], 2) for e in progress] == [0.33, 0.67, 1.0]
    assert all(e["job_id"] == job.id and e["phase"] == "sleep" for e in progress)
    assert events[-1] == {**events[-1], "job_id": job.id, "kind": "sleep_gpu",
                          "status": "succeeded", "run_id": None}
    assert any(e["type"] == "entity_changed" and e["entity"] == "job" for e in events)
    row = env.store.get_job(job.id)
    assert row.progress["fraction"] == 1.0 and row.status == "succeeded"
    assert [j.id for j in env.finished] == [job.id]


async def test_unknown_kind_rejected(env):
    with pytest.raises(ValueError):
        env.d.submit(env.pid, "nope", {}, actor="user")


async def test_mark_interrupted_at_start(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    store = make_store()
    pid = store.create_project("p").id
    cfg = store.add_config(pid, ModelConfig(package_id="pkg_x", kpi="kpi"), actor="user")
    run = store.create_run(pid, cfg.id, "quick", actor="user")
    queued = store.create_job(pid, "sleep_cpu", "cpu", {}, actor="user")
    running = store.create_job(pid, "fit", "gpu", {}, actor="user", run_id=run.id)
    store.update_job(running.id, status="running")
    store.update_run(run.id, status="running")
    bus = EventBus()
    bus.bind()
    d = Dispatcher(store, bus)
    await d.start()
    try:
        assert store.get_job(queued.id).status == "interrupted"
        assert store.get_job(running.id).status == "interrupted"
        assert store.get_run(run.id).status == "interrupted"
    finally:
        cpu = d.worker_pids["cpu"]
        await d.shutdown()
        assert await gone(cpu)


async def test_fake_fit_run_mirrors_job(env):
    cfg = ModelConfig(package_id="pkg_x", kpi="kpi")
    cid = env.store.add_config(env.pid, cfg, actor="user").id
    run = env.store.create_run(env.pid, cid, "quick", actor="user")
    payload = {"config": cfg.model_dump(mode="json"), "package_path": "unused",
               "run_dir": run.artifacts_dir, "fake_seconds": 0.5}
    job = env.d.submit(env.pid, "fit", payload, actor="user", run_id=run.id)
    assert job.lane == "gpu" and env.store.get_run(run.id).job_id == job.id
    await next_event(env.events, lambda e: e["type"] == "job_progress")
    mid = env.store.get_run(run.id)
    assert mid.status == "running" and mid.started_at and mid.finished_at is None
    job = await env.d.wait(job.id, TIMEOUT)
    assert job.status == "succeeded", job.error
    done = env.store.get_run(run.id)
    assert done.status == "succeeded" and done.finished_at and done.scorecard
    assert done.scorecard["outcome"] in ("kpi", "revenue")
    assert json.loads((Path(run.artifacts_dir) / "scorecard.json").read_text()) == done.scorecard
    assert (Path(run.artifacts_dir) / "config.json").exists()

    run2 = env.store.create_run(env.pid, cid, "quick", actor="user")
    job2 = env.d.submit(env.pid, "fit", {**payload, "run_dir": run2.artifacts_dir,
                                         "fake_seconds": 30}, actor="user", run_id=run2.id)
    await next_event(env.events, lambda e: e["type"] == "job_progress" and e["job_id"] == job2.id)
    env.d.cancel(job2.id)
    assert (await env.d.wait(job2.id, TIMEOUT)).status == "cancelled"
    r2 = env.store.get_run(run2.id)
    assert r2.status == "cancelled" and r2.finished_at and r2.scorecard is None
