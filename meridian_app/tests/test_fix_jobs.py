"""Regression tests for the jobs & store review fixes.

1. CPU reader errors never kill the CPU lane.
2. A GPU read-loop error kills and reaps the worker before the next GPU job.
3. Workers die with the server; start() kills leftover worker groups.
4. No synchronous SQLite write on the event loop; reads do not wait on writers.
5. Shutdown during finalize records the job's real outcome.

Only sleep/fail kinds and the fake fit run here; nothing samples.
"""
import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from meridian_app import settings
from meridian_app.core.config import ModelConfig
from meridian_app.events import EventBus
from meridian_app.jobs import dispatcher as dm
from meridian_app.jobs.dispatcher import Dispatcher
from meridian_app.jobs.protocol import JOB_KINDS
from meridian_app.store import Store

TIMEOUT = 30
REPO = Path(__file__).resolve().parents[2]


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


def gpu_workers() -> list[int]:
    """Pids of GPU-lane workers running jobs from this test's var dir."""
    out = subprocess.run(["pgrep", "-f", f"meridian_app.jobs.worker {settings.var_dir()}"],
                         capture_output=True, text=True).stdout
    return [int(p) for p in out.split() if alive(int(p))]


def make_store() -> Store:
    return Store(settings.db_path(), settings.projects_dir())


@pytest.fixture
async def env(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    bus = EventBus()
    bus.bind()
    store = make_store()
    project = store.create_project("fix jobs")
    d = Dispatcher(store, bus)
    await d.start()
    env = SimpleNamespace(store=store, bus=bus, d=d, pid=project.id, pids=set())
    try:
        yield env
    finally:
        env.pids.update(p for p in d.worker_pids.values() if p)
        await asyncio.wait_for(d.shutdown(), TIMEOUT)
        for p in env.pids:
            assert await gone(p), f"worker {p} survived shutdown"


def flaky_progress(store: Store, monkeypatch, phase: str | None = None):
    """store.update_job raises 'database is locked' on the first matching progress write."""
    real = store.update_job
    state = {"raised": 0}

    def update_job(job_id, **fields):
        prog = fields.get("progress")
        if prog is not None and not state["raised"] and (phase is None or prog["phase"] == phase):
            state["raised"] += 1
            raise sqlite3.OperationalError("database is locked")
        return real(job_id, **fields)
    monkeypatch.setattr(store, "update_job", update_job)
    return state


# 1. CPU reader ------------------------------------------------------------------

async def test_cpu_progress_write_failure_does_not_fail_or_hang_the_job(env, monkeypatch):
    state = flaky_progress(env.store, monkeypatch)
    a = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.4, "steps": 2}, actor="user")
    a = await env.d.wait(a.id, 10)
    assert state["raised"] == 1
    assert a.status == "succeeded", a.error
    assert not env.d._cpu_reader.done()
    b = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.1, "steps": 1}, actor="user")
    assert (await env.d.wait(b.id, 10)).status == "succeeded"


async def test_cpu_reader_error_fails_the_job_and_lane_recovers(env, monkeypatch):
    real = env.d._handle
    state = {"raised": 0}

    async def handle(job, msg):
        if msg.get("type") == "progress" and not state["raised"]:
            state["raised"] += 1
            raise RuntimeError("boom in the reader")
        return await real(job, msg)
    monkeypatch.setattr(env.d, "_handle", handle)
    old_cpu = env.d.worker_pids["cpu"]
    env.pids.add(old_cpu)
    a = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.4, "steps": 2}, actor="user")
    a = await env.d.wait(a.id, 10)
    assert a.status == "failed" and a.error["type"] == "DispatcherError", a.error
    assert await gone(old_cpu)  # the reader killed the worker it could no longer read
    b = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.1, "steps": 1}, actor="user")
    b = await env.d.wait(b.id, 10)
    assert b.status == "succeeded", b.error
    assert b.result["pid"] != old_cpu  # restarted warm worker


async def test_overlong_cpu_line_fails_the_job_not_the_lane(monkeypatch):
    monkeypatch.setattr(dm, "LINE_LIMIT", 4096)
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    bus = EventBus()
    bus.bind()
    store = make_store()
    pid = store.create_project("p").id
    d = Dispatcher(store, bus)
    await d.start()
    try:
        a = d.submit(pid, "fail_cpu", {"message": "x" * 10000}, actor="user")
        a = await d.wait(a.id, 10)
        assert a.status == "failed" and a.error["type"] == "ProtocolError", a.error
        b = d.submit(pid, "sleep_cpu", {"seconds": 0.1, "steps": 1}, actor="user")
        assert (await d.wait(b.id, 10)).status == "succeeded"
    finally:
        await asyncio.wait_for(d.shutdown(), TIMEOUT)


async def test_cancel_recovers_cpu_job_even_if_reader_task_dies(env, monkeypatch):
    """The pending future is resolved in a finally, whatever stops the reader."""
    real = env.d._handle

    async def handle(job, msg):
        raise ValueError("unexpected")
    monkeypatch.setattr(env.d, "_handle", handle)
    a = env.d.submit(env.pid, "sleep_cpu", {"seconds": 30, "steps": 30}, actor="user")
    a = await env.d.wait(a.id, 10)
    assert a.status == "failed", a.status
    monkeypatch.setattr(env.d, "_handle", real)
    b = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.1, "steps": 1}, actor="user")
    assert (await env.d.wait(b.id, 10)).status == "succeeded"


# 2. GPU read loop -------------------------------------------------------------------

async def test_gpu_progress_write_failure_is_not_fatal(env, monkeypatch):
    state = flaky_progress(env.store, monkeypatch, phase="sleep")
    a = env.d.submit(env.pid, "sleep_gpu", {"seconds": 0.6, "steps": 3}, actor="user")
    a = await env.d.wait(a.id, TIMEOUT)
    assert state["raised"] == 1 and a.status == "succeeded", a.error


async def test_gpu_read_loop_error_reaps_worker_before_next_job(env, monkeypatch):
    real = env.d._handle
    state = {"raised": 0, "a_pid": None}

    async def handle(job, msg):
        if msg.get("type") == "progress" and msg.get("phase") == "sleep" and not state["raised"]:
            state["raised"] += 1
            state["a_pid"] = env.d.worker_pids["gpu"]
            raise RuntimeError("boom in the gpu read loop")
        return await real(job, msg)
    monkeypatch.setattr(env.d, "_handle", handle)
    a = env.d.submit(env.pid, "sleep_gpu", {"seconds": 30, "steps": 30}, actor="user")
    b = env.d.submit(env.pid, "sleep_gpu", {"seconds": 6, "steps": 6}, actor="user")
    max_workers = 0
    deadline = time.monotonic() + TIMEOUT
    while env.store.get_job(b.id).status != "running" and time.monotonic() < deadline:
        max_workers = max(max_workers, len(gpu_workers()))
        await asyncio.sleep(0.05)
    for _ in range(10):  # B is up; A's worker must not be alongside it
        max_workers = max(max_workers, len(gpu_workers()))
        await asyncio.sleep(0.1)
    ja = env.store.get_job(a.id)
    assert ja.status == "failed" and ja.error["type"] == "DispatcherError", ja.error
    assert state["a_pid"] and not alive(state["a_pid"])
    assert max_workers <= 1, f"{max_workers} GPU workers at once"
    assert not (Path(ja.workdir) / dm.PID_FILE).exists()


# 3. workers die with the server ---------------------------------------------------

SERVER = r"""
import asyncio, sys
from meridian_app import settings
from meridian_app.events import EventBus
from meridian_app.jobs.dispatcher import Dispatcher
from meridian_app.store import Store

async def main():
    bus = EventBus(); bus.bind()
    store = Store(settings.db_path(), settings.projects_dir())
    pid = store.create_project("t").id
    d = Dispatcher(store, bus)
    await d.start()
    gpu = d.submit(pid, "sleep_gpu", {"seconds": 60, "steps": 1}, actor="user")  # silent
    cpu = d.submit(pid, "sleep_cpu", {"seconds": 60, "steps": 1}, actor="user")  # mid-job
    while not (d.worker_pids["gpu"] and store.get_job(cpu.id).status == "running"):
        await asyncio.sleep(0.05)
    await asyncio.sleep(1.0)
    print("PIDS", d.worker_pids["gpu"], d.worker_pids["cpu"], flush=True)
    await asyncio.sleep(3600)
asyncio.run(main())
"""


async def test_workers_die_when_server_is_killed(_var_dir):
    env = {**os.environ, "MERIDIAN_APP_VAR": str(_var_dir),
           "MERIDIAN_APP_CPU_WORKER_PRELOAD": "0"}
    server = subprocess.Popen([sys.executable, "-c", SERVER], stdout=subprocess.PIPE, text=True,
                              cwd=str(REPO), env=env)
    gpu = cpu = None
    try:
        line = await asyncio.wait_for(asyncio.to_thread(server.stdout.readline), TIMEOUT)
        gpu, cpu = (int(x) for x in line.split()[1:])
        assert alive(gpu) and alive(cpu)
        server.kill()  # no lifespan shutdown
        server.wait()
        assert await gone(gpu, 5), "GPU worker outlived the server"
        assert await gone(cpu, 5), "CPU worker outlived the server"
    finally:
        server.kill()
        server.wait()
        for p in (gpu, cpu):
            if alive(p):
                os.killpg(p, signal.SIGKILL)


async def test_start_kills_leftover_worker_groups(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    store = make_store()
    pid = store.create_project("p").id
    job = store.create_job(pid, "sleep_gpu", "gpu", {"seconds": 60, "steps": 1}, actor="user")
    store.update_job(job.id, status="running")
    req = {"job_id": job.id, "kind": "sleep_gpu", "project_id": pid,
           "payload": {"seconds": 60, "steps": 1, "spawn_child": True}, "workdir": job.workdir}
    (Path(job.workdir) / "job.json").write_text(json.dumps(req))
    # A worker "left over" from a dead server (its parent here is this test process).
    orphan = subprocess.Popen([sys.executable, "-m", "meridian_app.jobs.worker",
                               str(Path(job.workdir) / "job.json")],
                              stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                              start_new_session=True, cwd=str(REPO),
                              env=settings.worker_env("gpu"))
    child = None
    try:
        for _ in range(200):  # wait for its child to be up
            line = await asyncio.to_thread(orphan.stdout.readline)
            msg = json.loads(line)
            if msg.get("phase") == "child":
                child = int(msg["message"])
                break
        assert child and alive(child)
        (Path(job.workdir) / dm.PID_FILE).write_text(
            json.dumps({"pid": orphan.pid, "pgid": orphan.pid, "server_pid": 1}))
        bus = EventBus()
        bus.bind()
        d = Dispatcher(store, bus)
        await d.start()
        try:
            assert await asyncio.to_thread(orphan.wait, 5) is not None
            assert await gone(child), "leftover worker's child survived"
            assert store.get_job(job.id).status == "interrupted"
            assert not (Path(job.workdir) / dm.PID_FILE).exists()
        finally:
            await asyncio.wait_for(d.shutdown(), TIMEOUT)
    finally:
        for p in (orphan.pid, child):
            if p and alive(p):
                os.killpg(p, signal.SIGKILL)
        orphan.wait()


def test_leftover_pid_file_never_kills_an_unrelated_process(tmp_path):
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        f = tmp_path / dm.PID_FILE
        f.write_text(json.dumps({"pid": other.pid, "pgid": other.pid}))
        assert dm._kill_leftover(f) is False
        assert alive(other.pid) and not f.exists()
    finally:
        other.kill()
        other.wait()


# 4. no blocking SQLite on the loop ----------------------------------------------------

async def test_publish_persist_on_loop_does_not_block_and_keeps_order():
    bus = EventBus()
    bus.bind()
    gate = threading.Event()
    persisted = []

    def hook(pid, actor, type, data):
        gate.wait(5)
        persisted.append(data["n"])
    bus.persist_hook = hook
    q = bus.subscribe("p")
    t0 = time.monotonic()
    for n in range(3):
        bus.publish("p", "action", persist=True, n=n)
        bus.publish("p", "entity_changed", n=f"x{n}")
    assert time.monotonic() - t0 < 0.5, "publish waited for the persist hook on the loop"
    delivered = [q.get_nowait()["n"] for _ in range(6)]
    assert delivered == [0, "x0", 1, "x1", 2, "x2"]  # delivery order kept, not delayed
    gate.set()
    await asyncio.to_thread(bus.publish, "p", "action", persist=True, n=3)  # off-loop: waits
    assert persisted == [0, 1, 2, 3]


async def test_job_finished_does_not_stall_loop_behind_sqlite_writer(env):
    env.bus.persist_hook = env.store.add_event  # as api.main's lifespan does
    held = threading.Event()
    release = threading.Event()

    def hold_write_lock():
        c = sqlite3.connect(str(settings.db_path()), isolation_level=None)
        c.execute("BEGIN IMMEDIATE")
        held.set()
        release.wait(5)
        c.execute("COMMIT")
        c.close()
    real = env.d._write_terminal

    def write_terminal(*a):
        out = real(*a)
        threading.Thread(target=hold_write_lock, daemon=True).start()
        held.wait(5)
        return out
    env.d._write_terminal = write_terminal
    gaps = []

    async def beat():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now
    beater = asyncio.create_task(beat())
    try:
        job = env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.0, "steps": 1}, actor="user")
        for _ in range(500):
            if held.is_set():
                break
            await asyncio.sleep(0.01)
        assert held.is_set()
        await asyncio.sleep(1.5)  # job_finished is announced while the lock is held
    finally:
        release.set()
        beater.cancel()
    assert max(gaps) < 0.75, f"event loop stalled {max(gaps):.2f}s"
    for _ in range(100):  # the timeline still gets it once the lock is free
        events = await asyncio.to_thread(env.store.list_events, env.pid)
        if any(e.type == "job_finished" and e.data["job_id"] == job.id for e in events):
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("job_finished never persisted")


def test_reads_do_not_wait_behind_a_writer():
    store = make_store()
    pid = store.create_project("p").id
    c = sqlite3.connect(str(settings.db_path()), isolation_level=None)
    c.execute("BEGIN IMMEDIATE")
    try:
        t0 = time.monotonic()
        assert store.get_project(pid).id == pid
        assert store.next_queued_job("gpu") is None
        assert time.monotonic() - t0 < 1.0
    finally:
        c.execute("COMMIT")
        c.close()
    store.update_project(pid, name="still writable")
    assert store.get_project(pid).name == "still writable"


def test_write_sessions_begin_immediate_reads_deferred():
    from sqlalchemy import event
    store = make_store()
    stmts = []
    event.listen(store._engine, "before_cursor_execute",
                 lambda conn, cur, stmt, *a: stmts.append(stmt.strip()))
    pid = store.create_project("p").id
    store.get_project(pid)
    begins = [s for s in stmts if s.startswith("BEGIN")]
    assert begins == ["BEGIN IMMEDIATE", "BEGIN"], stmts


# 5. shutdown during finalize --------------------------------------------------------

async def test_shutdown_during_finalize_records_success(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    store = make_store()
    pid = store.create_project("p").id
    in_finalize = threading.Event()
    orig = JOB_KINDS["fit"].finalize

    def slow_finalize(store_, job, result):
        in_finalize.set()
        time.sleep(1.5)
        orig(store_, job, result)
    monkeypatch.setattr(JOB_KINDS["fit"], "finalize", slow_finalize)
    cfg = ModelConfig(package_id="pkg_x", kpi="kpi")
    cid = store.add_config(pid, cfg, actor="user").id
    run = store.create_run(pid, cid, "quick", actor="user")
    bus = EventBus()
    bus.bind()
    finished = []
    d = Dispatcher(store, bus, on_job_finished=finished.append)
    await d.start()
    job = d.submit(pid, "fit", {"config": cfg.model_dump(mode="json"), "package_path": "unused",
                                "run_dir": run.artifacts_dir, "fake_seconds": 0.3},
                   actor="user", run_id=run.id)
    assert await asyncio.to_thread(in_finalize.wait, TIMEOUT)
    await asyncio.wait_for(d.shutdown(), TIMEOUT)
    j, r = store.get_job(job.id), store.get_run(run.id)
    assert j.status == "succeeded" and r.status == "succeeded" and r.scorecard
    assert [f.id for f in finished] == [job.id]


async def test_shutdown_finalize_grace_is_bounded(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_CPU_WORKER_PRELOAD", "0")
    monkeypatch.setattr(dm, "FINALIZE_GRACE", 0.3)
    store = make_store()
    pid = store.create_project("p").id
    in_finalize, release = threading.Event(), threading.Event()

    def stuck_finalize(store_, job, result):
        in_finalize.set()
        release.wait(10)
    monkeypatch.setattr(JOB_KINDS["fit"], "finalize", stuck_finalize)
    cfg = ModelConfig(package_id="pkg_x", kpi="kpi")
    cid = store.add_config(pid, cfg, actor="user").id
    run = store.create_run(pid, cid, "quick", actor="user")
    bus = EventBus()
    bus.bind()
    d = Dispatcher(store, bus)
    await d.start()
    job = d.submit(pid, "fit", {"config": cfg.model_dump(mode="json"), "package_path": "unused",
                                "run_dir": run.artifacts_dir, "fake_seconds": 0.3},
                   actor="user", run_id=run.id)
    try:
        assert await asyncio.to_thread(in_finalize.wait, TIMEOUT)
        t0 = time.monotonic()
        await asyncio.wait_for(d.shutdown(), TIMEOUT)
        assert time.monotonic() - t0 < 10
        assert store.get_job(job.id).status == "interrupted"
        assert store.get_run(run.id).status == "interrupted"
    finally:
        release.set()
