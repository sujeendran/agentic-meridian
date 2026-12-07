"""The dispatcher's io lane (jobs in a server thread) and finalize follow-up jobs."""
import asyncio
import threading
import time

from meridian_app.jobs.protocol import job_kind
from meridian_app.tests.test_jobs import TIMEOUT, env, next_event  # noqa: F401

_release = threading.Event()


@job_kind("t_io_echo", "io")
def _io_echo(payload: dict, ctx) -> dict:
    ctx.progress("work", "halfway", 0.5)
    if payload.get("fail"):
        raise ValueError("boom")
    if payload.get("block"):
        _release.wait(payload["block"])
    return {"echo": payload.get("x"), "thread": threading.current_thread().name}


def _follow(store, job, result):
    return [{"kind": "sleep_cpu", "payload": {"seconds": 0.1, "steps": 1}}]


@job_kind("t_io_follow", "io", finalize=_follow)
def _io_follow(payload: dict, ctx) -> dict:
    return {"ok": True}


async def test_io_job_runs_in_a_thread_with_progress(env):
    job = env.d.submit(env.pid, "t_io_echo", {"x": 7}, actor="agent")
    assert job.lane == "io"
    ev = await next_event(env.events, lambda e: e["type"] == "job_progress" and e["job_id"] == job.id)
    assert ev["phase"] == "work" and ev["fraction"] == 0.5
    job = await env.d.wait(job.id, TIMEOUT)
    assert job.status == "succeeded" and job.result["echo"] == 7
    assert job.result["thread"] != threading.current_thread().name
    assert env.finished[-1].id == job.id  # on_job_finished -> the agent's [system] notice


async def test_io_job_failure_is_recorded(env):
    job = env.d.submit(env.pid, "t_io_echo", {"fail": True}, actor="user")
    job = await env.d.wait(job.id, TIMEOUT)
    assert job.status == "failed" and job.error["type"] == "ValueError" and "boom" in job.error["message"]
    assert "Traceback" in job.error["traceback"]


async def test_cancel_running_io_job_returns_at_once(env):
    _release.clear()
    job = env.d.submit(env.pid, "t_io_echo", {"block": 30}, actor="user")
    await next_event(env.events, lambda e: e["type"] == "job_progress" and e["job_id"] == job.id)
    t0 = time.monotonic()
    env.d.cancel(job.id)
    job = await env.d.wait(job.id, TIMEOUT)
    assert job.status == "cancelled" and time.monotonic() - t0 < 5
    _release.set()  # let the orphaned thread finish; its result is dropped
    other = await env.d.wait(env.d.submit(env.pid, "t_io_echo", {"x": 1}, actor="user").id, TIMEOUT)
    assert other.status == "succeeded"  # the lane moved on


async def test_io_and_cpu_lanes_run_concurrently(env):
    _release.clear()
    io = env.d.submit(env.pid, "t_io_echo", {"block": 30}, actor="user")
    cpu = await env.d.wait(env.d.submit(env.pid, "sleep_cpu", {"seconds": 0.2, "steps": 1},
                                        actor="user").id, TIMEOUT)
    assert cpu.status == "succeeded" and env.store.get_job(io.id).status == "running"
    _release.set()
    assert (await env.d.wait(io.id, TIMEOUT)).status == "succeeded"


async def test_finalize_follow_ups_are_submitted(env):
    job = await env.d.wait(env.d.submit(env.pid, "t_io_follow", {}, actor="agent").id, TIMEOUT)
    assert job.status == "succeeded"
    for _ in range(100):
        follow = [j for j in env.store.list_jobs(env.pid) if j.kind == "sleep_cpu"]
        if follow:
            break
        await asyncio.sleep(0.05)
    assert follow and follow[0].created_by == "agent" and follow[0].id > job.id
    assert (await env.d.wait(follow[0].id, TIMEOUT)).status == "succeeded"


_agent_seen = threading.Event()


@job_kind("t_agent_wait", "agent")
def _agent_wait(payload: dict, ctx) -> dict:
    """Waits for its cancel event, like the data-prep agent between steps."""
    _agent_seen.set()
    stopped = ctx.cancelled.wait(payload.get("wait", 30))
    return {"stopped": stopped}


async def test_agent_lane_runs_beside_io_and_cancel_sets_the_event(env):
    _agent_seen.clear()
    job = env.d.submit(env.pid, "t_agent_wait", {}, actor="agent")
    assert job.lane == "agent"
    for _ in range(100):
        if _agent_seen.is_set():
            break
        await asyncio.sleep(0.05)
    io_job = await env.d.wait(env.d.submit(env.pid, "t_io_echo", {"x": 3}, actor="user").id, TIMEOUT)
    assert io_job.status == "succeeded"  # a long agent job never holds up the io lane
    env.d.cancel(job.id)
    job = await env.d.wait(job.id, TIMEOUT)
    assert job.status == "cancelled"
