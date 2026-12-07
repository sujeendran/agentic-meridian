"""Job dispatcher: queues jobs per lane and runs them in worker processes.

Lanes (docs/ENHANCEMENT_PLAN.md §3.5):
  gpu  one job at a time; each job gets a fresh subprocess
       (`python -m meridian_app.jobs.worker <job.json>`); cancel kills its
       process group; memory is freed when it exits.
  cpu  a long-lived warm worker (`python -m meridian_app.jobs.cpu_worker`)
       with the GPU hidden; jobs are sent over stdin; cancel kills and restarts
       the worker. Runs alongside a GPU job.
  io   in the server process, in a thread (asyncio.to_thread): I/O-bound work
       such as LLM calls. Never imports Meridian. Cancel resolves the job at once
       and sets JobContext.cancelled; the thread's late result is dropped (a running
       thread can't be killed; LLM calls time out on their own).
  agent like io, for background agents (the data-prep agent): a lane of its own so
       a long agent job never holds up the io lane's short LLM calls.
Worker env comes from settings.worker_env(lane). Progress lines update the job
row and are published as `job_progress`; the end of a job publishes
`job_finished` and calls on_job_finished (the chat layer turns that into a
[system] notice for the agent). A kind's finalize may return follow-up jobs
([{kind, payload}]), submitted after the job is announced (e.g. a prior
proposal queues the stage-0 preview of its candidate config).

The queue is the store: each lane loop takes `store.next_queued_job(lane)`.
Store calls from the loop go through `asyncio.to_thread`, so a busy SQLite
never stalls the event loop. A run row linked by `run_id` mirrors its job's
status (running -> started_at; terminal -> finished_at). Kinds whose own record
mirrors the job without a run_id (e.g. optimization scenarios) get the same
transitions through their KindDef.on_status hook (_mirror).

Failure handling: a failed progress/log write never fails a job; a read-loop
error kills and reaps the worker before the lane moves on, so there is never a
second GPU worker. Workers die with the server (jobs/worker.die_with_parent);
each records its pid in `worker.pid` (GPU job workdir) or `cpu_worker.pid`
(var dir), and start() kills any leftover group before marking jobs
interrupted. shutdown() lets in-flight finalizations finish (FINALIZE_GRACE).
"""
import asyncio
import inspect
import json
import logging
import os
import signal
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable

from meridian_app import settings
from meridian_app.events import EventBus
from meridian_app.jobs import kinds  # noqa: F401  registers the job kinds
from meridian_app.jobs.protocol import ACTIVE_STATUSES, JOB_KINDS
from meridian_app.store import Store
from meridian_app.store.models import Actor, JobOut

log = logging.getLogger(__name__)

LANES = ("gpu", "cpu", "io", "agent")
KILL_GRACE = 5.0  # seconds between SIGTERM and SIGKILL
LINE_LIMIT = 64 * 1024 * 1024  # a result line carries a whole scorecard
FINALIZE_GRACE = 30.0  # shutdown waits this long for in-flight finalizations
PID_FILE = "worker.pid"  # in a GPU job's workdir; the CPU worker's is var_dir()/cpu_worker.pid
PARENT_ENV = "MERIDIAN_APP_PARENT_PID"  # workers exit when this process is gone
OVERLONG = "_overlong"  # marks the synthetic error for a protocol line over LINE_LIMIT
Outcome = tuple[str, object]  # ("result", dict) | ("error", dict) | ("exit", returncode)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _killpg(pid: int, sig: int):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _log_tail(workdir: str, n: int = 4000) -> str:
    try:
        return (Path(workdir) / "worker.log").read_text(errors="replace")[-n:]
    except OSError:
        return ""


async def _lines(stream: asyncio.StreamReader) -> AsyncIterator[dict]:
    """Protocol messages from a worker's stdout; non-JSON lines are ignored.

    A line over LINE_LIMIT is dropped by readline; it becomes an error message
    marked OVERLONG (it belongs to whichever job is current).
    """
    while True:
        try:
            line = await stream.readline()
        except ValueError:
            log.warning("worker sent a protocol line over %d bytes; dropped", LINE_LIMIT)
            yield {"type": "error", OVERLONG: True,
                   "error": {"type": "ProtocolError",
                             "message": f"worker output line exceeds {LINE_LIMIT} bytes"}}
            continue
        if not line:
            return
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            yield msg


def _worker_env(lane: str) -> dict[str, str]:
    return {**settings.worker_env(lane), PARENT_ENV: str(os.getpid())}


def _write_pid_file(path: Path, proc: asyncio.subprocess.Process):
    try:
        path.write_text(json.dumps({"pid": proc.pid, "pgid": proc.pid,
                                    "server_pid": os.getpid()}))
    except OSError:
        log.warning("could not write %s", path, exc_info=True)


def _is_worker(pid: int) -> bool:
    """True if pid is alive and runs one of our worker modules (not a recycled pid)."""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"meridian_app.jobs.worker" in cmdline or b"meridian_app.jobs.cpu_worker" in cmdline


def _kill_leftover(path: Path) -> bool:
    """SIGKILL the process group recorded in a pid file from an earlier server."""
    try:
        info = json.loads(path.read_text())
        pgid = int(info.get("pgid") or info["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    killed = False
    if pgid > 1 and pgid != os.getpgrp() and _is_worker(pgid):
        log.warning("killing leftover worker group %d (%s)", pgid, path)
        _killpg(pgid, signal.SIGKILL)
        killed = True
    try:
        path.unlink()
    except OSError:
        pass
    return killed


class Dispatcher:
    def __init__(self, store: Store, bus: EventBus, *,
                 on_job_finished: Callable[[JobOut], Awaitable[None] | None] | None = None):
        self.store = store
        self.bus = bus
        self.on_job_finished = on_job_finished
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()  # queued -> running vs cancel
        self._finished = threading.Condition()  # wakes wait_sync callers
        self._waiters: dict[int, set[asyncio.Future]] = {}  # wakes wait() callers
        self._wake: dict[str, asyncio.Event] = {}
        self._tasks: list[asyncio.Task] = []
        self._background: set[asyncio.Task] = set()
        self._running: dict[str, int | None] = {lane: None for lane in LANES}
        self._cancel_requested: set[int] = set()
        self._gpu_proc: asyncio.subprocess.Process | None = None
        self._cpu_proc: asyncio.subprocess.Process | None = None
        self._cpu_reader: asyncio.Task | None = None
        self._cpu_job: JobOut | None = None
        self._cpu_job_id: int | None = None
        self._cpu_pending: asyncio.Future | None = None
        self._finalizing: dict[int, asyncio.Task] = {}  # job id -> _finish task
        self._io_cancel: dict[int, asyncio.Future] = {}  # running io job -> its cancel future
        self._io_events: dict[int, threading.Event] = {}  # running io job -> JobContext.cancelled
        self._stopping = False

    # lifecycle ---------------------------------------------------------------

    async def start(self):
        """Bind to the running loop, mark leftover jobs interrupted, start lane loops."""
        self._loop = asyncio.get_running_loop()
        self._stopping = False
        await asyncio.to_thread(self._kill_leftovers)
        n = await asyncio.to_thread(self.store.mark_interrupted)
        if n:
            log.info("marked %d leftover jobs interrupted", n)
        self._wake = {lane: asyncio.Event() for lane in LANES}
        await self._start_cpu_worker()
        self._tasks = [asyncio.create_task(self._lane_loop(lane), name=f"jobs-{lane}")
                       for lane in LANES]

    def _kill_leftovers(self) -> int:
        """Kill worker groups left by a server that died without shutdown()."""
        paths = [Path(j.workdir) / PID_FILE
                 for j in self.store.list_jobs(active_only=True, limit=1_000_000) if j.workdir]
        paths.append(settings.var_dir() / "cpu_worker.pid")
        return sum(_kill_leftover(p) for p in paths)

    async def shutdown(self):
        """Cancel running jobs, stop the warm worker, stop lane loops.

        A job that already ended and is being finalized gets FINALIZE_GRACE
        seconds to record its outcome; whatever is still unfinished is marked
        interrupted.
        """
        self._stopping = True
        running = [jid for jid in self._running.values() if jid is not None]
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        procs = [p for p in (self._gpu_proc, self._cpu_proc) if p is not None]
        for proc in procs:
            if proc.returncode is None:
                _killpg(proc.pid, signal.SIGTERM)
        for proc in procs:
            try:
                await asyncio.wait_for(proc.wait(), KILL_GRACE)
            except asyncio.TimeoutError:
                pass
            _killpg(proc.pid, signal.SIGKILL)  # stragglers in the group, too
            await proc.wait()
        if self._cpu_reader:
            self._cpu_reader.cancel()
            await asyncio.gather(self._cpu_reader, return_exceptions=True)
        pending = {jid: t for jid, t in self._finalizing.items() if not t.done()}
        if pending:
            await asyncio.wait(pending.values(), timeout=FINALIZE_GRACE)
            for jid, task in pending.items():
                if not task.done():
                    log.warning("finalize of job %s did not finish before shutdown", jid)
                    task.cancel()
                    running.append(jid)
                elif not task.cancelled() and task.exception() is not None:
                    running.append(jid)
        self._finalizing.clear()
        for task in list(self._background):
            task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)
        self._gpu_proc = self._cpu_proc = self._cpu_reader = None
        try:
            (settings.var_dir() / "cpu_worker.pid").unlink()
        except OSError:
            pass
        if running:
            await asyncio.to_thread(self._mark_ended, running, "interrupted")

    def _mark_ended(self, job_ids: list[int], status: str):
        now = _now()
        for jid in job_ids:
            job = self.store.get_job(jid)
            if job.status in ACTIVE_STATUSES:
                self.store.update_job(jid, status=status, finished_at=now)
                if job.run_id is not None:
                    self.store.update_run(job.run_id, status=status, finished_at=now)
                self._mirror(job, status)

    def _mirror(self, job: JobOut, status: str, error: dict | None = None):
        """Call the kind's on_status hook (best-effort; any thread) and announce the
        (entity, id) it returns as entity_changed."""
        defn = JOB_KINDS.get(job.kind)
        if defn is None or defn.on_status is None:
            return
        try:
            changed = defn.on_status(self.store, job, status, error)
        except Exception:
            log.warning("on_status hook failed for job %s (%s)", job.id, status, exc_info=True)
            return
        if changed:
            entity, entity_id = changed
            self.bus.publish(job.project_id, "entity_changed", entity=entity, id=entity_id)

    @property
    def worker_pids(self) -> dict[str, int | None]:
        """Live worker pids per lane (None when no process is up)."""
        def pid(p):
            return p.pid if p is not None and p.returncode is None else None
        return {"gpu": pid(self._gpu_proc), "cpu": pid(self._cpu_proc)}

    # public API (thread-safe) ---------------------------------------------------

    def submit(self, project_id: str, kind: str, payload: dict, *, actor: Actor,
               run_id: int | None = None) -> JobOut:
        """Queue a job of a registered kind (thread-safe, returns immediately)."""
        defn = JOB_KINDS.get(kind)
        if defn is None:
            raise ValueError(f"unknown job kind {kind!r}")
        if self._loop is None or self._stopping:
            raise RuntimeError("dispatcher is not running")
        payload = json.loads(json.dumps(payload, default=str))  # Paths etc. -> str
        job = self.store.create_job(project_id, kind, defn.lane, payload, actor=actor,
                                    run_id=run_id)
        (Path(job.workdir) / "job.json").write_text(json.dumps(self._request(job), indent=2))
        if run_id is not None:
            self.store.update_run(run_id, job_id=job.id)
        self.bus.publish(project_id, "entity_changed", actor=actor, entity="job", id=job.id)
        self._loop.call_soon_threadsafe(self._wake[defn.lane].set)
        return job

    def cancel(self, job_id: int) -> JobOut:
        """Cancel a queued or running job (thread-safe).

        A queued job is cancelled at once. A running job is killed; the returned
        row may still say "running" until the worker is gone.
        """
        with self._lock:
            job = self.store.get_job(job_id)
            if job.status == "queued":
                now = _now()
                job = self.store.update_job(job_id, status="cancelled", finished_at=now,
                                            error={"type": "Cancelled", "message": "cancelled"})
                if job.run_id is not None:
                    self.store.update_run(job.run_id, status="cancelled", finished_at=now,
                                          error="cancelled")
                self._mirror(job, "cancelled", job.error)
                queued = True
            elif job.status == "running":
                self._cancel_requested.add(job_id)
                queued = False
            else:
                return job
        if self._loop is not None and not self._loop.is_closed():
            if queued:
                self._loop.call_soon_threadsafe(self._announce, job)
            else:
                self._loop.call_soon_threadsafe(self._kill_running, job_id)
        return job

    def wait_sync(self, job_id: int, timeout: float) -> JobOut:
        """Block the calling *worker thread* up to timeout; return the latest job row."""
        if self._loop is not None and self._on_loop_thread():
            raise RuntimeError("wait_sync would block the event loop; use await wait()")
        deadline = time.monotonic() + timeout
        while True:
            job = self.store.get_job(job_id)
            remaining = deadline - time.monotonic()
            if job.status not in ACTIVE_STATUSES or remaining <= 0:
                return job
            with self._finished:
                self._finished.wait(min(remaining, 0.25))

    async def wait(self, job_id: int, timeout: float) -> JobOut:
        fut = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(job_id, set()).add(fut)
        try:
            job = await asyncio.to_thread(self.store.get_job, job_id)
            if job.status not in ACTIVE_STATUSES:
                return job
            try:
                await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                pass
            return await asyncio.to_thread(self.store.get_job, job_id)
        finally:
            waiters = self._waiters.get(job_id)
            if waiters is not None:
                waiters.discard(fut)
                if not waiters:
                    self._waiters.pop(job_id, None)

    def _on_loop_thread(self) -> bool:
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    # lane loops -----------------------------------------------------------------

    async def _lane_loop(self, lane: str):
        wake = self._wake[lane]
        while True:
            wake.clear()
            while (job := await asyncio.to_thread(self.store.next_queued_job, lane)) is not None:
                try:
                    await self._run(job)
                except asyncio.CancelledError:
                    raise
                except Exception:  # never let one job kill the lane
                    log.exception("dispatcher error on job %s", job.id)
                    err = {"type": "DispatcherError", "message": "internal dispatcher error",
                           "traceback": traceback.format_exc()}
                    await self._finish(job, ("error", err))
            await wake.wait()

    async def _run(self, job: JobOut):
        claimed = await asyncio.to_thread(self._claim, job.id)
        if claimed is None:  # cancelled while queued
            return
        job = claimed
        lane = job.lane
        self._running[lane] = job.id
        self.bus.publish(job.project_id, "entity_changed", entity="job", id=job.id)
        if job.run_id is not None:
            self.bus.publish(job.project_id, "entity_changed", entity="run", id=job.run_id)
        try:
            if job.id in self._cancel_requested:
                outcome: Outcome = ("exit", None)
            elif lane == "gpu":
                outcome = await self._run_gpu(job)
            elif lane in ("io", "agent"):
                outcome = await self._run_io(job)
            else:
                outcome = await self._run_cpu(job)
        finally:
            self._running[lane] = None
        await self._finish(job, outcome)

    def _claim(self, job_id: int) -> JobOut | None:
        with self._lock:
            job = self.store.get_job(job_id)
            if job.status != "queued":
                return None
            now = _now()
            job = self.store.update_job(job_id, status="running", started_at=now)
            if job.run_id is not None:
                self.store.update_run(job.run_id, status="running", started_at=now)
            self._mirror(job, "running")
            return job

    @staticmethod
    def _request(job: JobOut) -> dict:
        return {"job_id": job.id, "kind": job.kind, "project_id": job.project_id,
                "payload": job.payload, "workdir": job.workdir}

    async def _handle(self, job: JobOut, msg: dict) -> Outcome | None:
        """Apply a progress/log line; return the outcome for result/error lines."""
        kind = msg.get("type")
        if kind == "progress":  # best-effort: a failed write never fails the job
            progress = {k: msg.get(k) for k in ("phase", "message", "fraction")}
            try:
                await asyncio.to_thread(self.store.update_job, job.id, progress=progress)
            except Exception:
                log.warning("could not record progress for job %s", job.id, exc_info=True)
            self.bus.publish(job.project_id, "job_progress", job_id=job.id, **progress)
        elif kind == "log":
            try:
                await asyncio.to_thread(self._append_log, job.workdir,
                                        str(msg.get("message", "")))
            except Exception:
                log.warning("could not append to the log of job %s", job.id, exc_info=True)
        elif kind == "result":
            return "result", msg.get("result") or {}
        elif kind == "error":
            return "error", msg.get("error") or {"type": "Error", "message": "unknown error"}
        return None

    @staticmethod
    def _append_log(workdir: str, text: str):
        with open(Path(workdir) / "worker.log", "a", encoding="utf-8", errors="replace") as f:
            f.write(text.rstrip("\n") + "\n")

    # gpu lane -------------------------------------------------------------------

    async def _run_gpu(self, job: JobOut) -> Outcome:
        workdir = Path(job.workdir)
        job_json = workdir / "job.json"
        if not job_json.exists():
            job_json.write_text(json.dumps(self._request(job), indent=2))
        with open(workdir / "worker.log", "ab") as stderr:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "meridian_app.jobs.worker", str(job_json),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=stderr,
                start_new_session=True, env=_worker_env("gpu"),
                cwd=str(settings.REPO_DIR), limit=LINE_LIMIT)
        self._gpu_proc = proc
        pid_file = workdir / PID_FILE
        _write_pid_file(pid_file, proc)
        if job.id in self._cancel_requested:  # cancel arrived during spawn
            self._kill_group(proc)
        outcome = None
        try:
            async for msg in _lines(proc.stdout):
                if msg.get("job_id") == job.id or msg.get(OVERLONG):
                    outcome = await self._handle(job, msg) or outcome
            rc = await proc.wait()
        except asyncio.CancelledError:
            raise  # shutdown: it kills self._gpu_proc itself
        except BaseException:
            # Never leave a live worker behind: the next GPU job must not start
            # alongside it.
            log.exception("gpu read loop failed for job %s; killing its worker", job.id)
            if proc.returncode is None:
                _killpg(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), KILL_GRACE)
                except asyncio.TimeoutError:
                    pass
            _killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise
        finally:
            if proc.returncode is not None:
                _killpg(proc.pid, signal.SIGKILL)  # leftover children of the job
                self._gpu_proc = None
                try:
                    pid_file.unlink()
                except OSError:
                    pass
        return outcome or ("exit", rc)

    def _kill_running(self, job_id: int):
        if self._running["gpu"] == job_id and self._gpu_proc is not None:
            self._kill_group(self._gpu_proc)
        elif self._running["cpu"] == job_id and self._cpu_proc is not None:
            self._kill_group(self._cpu_proc)
        elif (fut := self._io_cancel.get(job_id)) is not None and not fut.done():
            if (event := self._io_events.get(job_id)) is not None:
                event.set()
            fut.set_result(("exit", None))

    # io lane --------------------------------------------------------------------

    async def _run_io(self, job: JobOut) -> Outcome:
        """Run the kind in a server thread; progress/log lines go through _handle."""
        from meridian_app.jobs.protocol import JobContext
        loop = asyncio.get_running_loop()
        cancelled = loop.create_future()
        self._io_cancel[job.id] = cancelled

        def emit(msg: dict):  # called from the job's thread
            if msg.get("type") in ("progress", "log"):
                loop.call_soon_threadsafe(lambda: self._spawn(self._handle(job, msg)))

        ctx = JobContext(job_id=job.id, project_id=job.project_id, workdir=Path(job.workdir), emit=emit)
        self._io_events[job.id] = ctx.cancelled
        fn = JOB_KINDS[job.kind].fn

        def call():
            try:
                return "result", fn(job.payload, ctx)
            except BaseException as e:  # noqa: BLE001 - reported as the job's error
                return "error", {"type": type(e).__name__, "message": str(e),
                                 "traceback": traceback.format_exc()}

        work = asyncio.ensure_future(asyncio.to_thread(call))
        try:
            done, _ = await asyncio.wait({work, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            return work.result() if work in done else cancelled.result()
        finally:
            self._io_cancel.pop(job.id, None)
            self._io_events.pop(job.id, None)

    def _kill_group(self, proc: asyncio.subprocess.Process):
        """SIGTERM the worker's process group, SIGKILL after KILL_GRACE."""
        _killpg(proc.pid, signal.SIGTERM)

        async def escalate():
            try:
                await asyncio.wait_for(proc.wait(), KILL_GRACE)
            except asyncio.TimeoutError:
                _killpg(proc.pid, signal.SIGKILL)
        self._spawn(escalate())

    # cpu lane -------------------------------------------------------------------

    async def _start_cpu_worker(self):
        with open(settings.var_dir() / "cpu_worker.log", "ab") as stderr:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "meridian_app.jobs.cpu_worker",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr,
                start_new_session=True, env=_worker_env("cpu"),
                cwd=str(settings.REPO_DIR), limit=LINE_LIMIT)
        self._cpu_proc = proc
        _write_pid_file(settings.var_dir() / "cpu_worker.pid", proc)
        self._cpu_reader = asyncio.create_task(self._read_cpu(proc), name="jobs-cpu-reader")

    async def _read_cpu(self, proc: asyncio.subprocess.Process):
        """Feed the warm worker's lines to the current job; always resolve its future.

        On any reader error the worker is killed and reaped (the lane restarts
        it), so a pending job never waits forever.
        """
        final: Outcome | None = None
        try:
            async for msg in _lines(proc.stdout):
                if msg.get("type") == "ready":
                    log.info("cpu worker %s ready", msg.get("pid"))
                    continue
                jid = self._cpu_job_id if msg.get(OVERLONG) else msg.get("job_id")
                fut = self._cpu_pending
                if jid is None or jid != self._cpu_job_id or fut is None or fut.done():
                    continue
                job = self._cpu_job
                outcome = await self._handle(job, msg)
                if outcome is not None and not fut.done():
                    fut.set_result(outcome)
            final = ("exit", await proc.wait())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("cpu worker reader failed; killing the worker")
            final = ("error", {"type": "DispatcherError",
                               "message": "internal dispatcher error reading the cpu worker",
                               "traceback": traceback.format_exc()})
            _killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
        finally:
            _killpg(proc.pid, signal.SIGKILL)
            if self._cpu_proc is proc:
                fut = self._cpu_pending
                if fut is not None and not fut.done():
                    fut.set_result(final or ("exit", proc.returncode))

    async def _run_cpu(self, job: JobOut) -> Outcome:
        proc = self._cpu_proc
        if proc is None or proc.returncode is not None or proc.stdout.at_eof():
            await self._start_cpu_worker()
            proc = self._cpu_proc
        fut = asyncio.get_running_loop().create_future()
        self._cpu_job, self._cpu_job_id, self._cpu_pending = job, job.id, fut
        try:
            try:
                proc.stdin.write((json.dumps(self._request(job)) + "\n").encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the reader reports the exit
            outcome = await fut
        finally:
            self._cpu_job = self._cpu_job_id = self._cpu_pending = None
        if (outcome[0] == "exit" or proc.returncode is not None) and not self._stopping:
            log.warning("cpu worker exited (%s) during job %s; restarting",
                        proc.returncode, job.id)
            await self._start_cpu_worker()
        return outcome

    # completion -------------------------------------------------------------------

    async def _finish(self, job: JobOut, outcome: Outcome):
        """Record a job's end. Shielded: a shutdown arriving mid-finalize lets it
        complete (shutdown waits up to FINALIZE_GRACE for it)."""
        task = asyncio.ensure_future(self._complete(job, outcome))
        self._finalizing[job.id] = task

        def done(t: asyncio.Task):
            if self._finalizing.get(job.id) is t:
                del self._finalizing[job.id]
        task.add_done_callback(done)
        await asyncio.shield(task)

    async def _complete(self, job: JobOut, outcome: Outcome):
        tag, value = outcome
        result = error = None
        if job.id in self._cancel_requested:
            status, error = "cancelled", {"type": "Cancelled", "message": "cancelled"}
        elif tag == "result":
            status, result = "succeeded", value
        elif tag == "error":
            status, error = "failed", value
        else:
            status = "failed"
            error = {"type": "WorkerCrashed", "message": f"worker exited with code {value}",
                     "traceback": await asyncio.to_thread(_log_tail, job.workdir)}
        self._cancel_requested.discard(job.id)
        finalize = JOB_KINDS[job.kind].finalize if job.kind in JOB_KINDS else None
        followups: list = []
        if status == "succeeded" and finalize is not None:
            try:
                ret = await asyncio.to_thread(finalize, self.store, job, result)
                followups = ret if isinstance(ret, list) else []
            except Exception as e:
                log.exception("finalize failed for job %s", job.id)
                status = "failed"
                error = {"type": type(e).__name__, "message": f"finalize failed: {e}",
                         "traceback": traceback.format_exc()}
        job = await asyncio.to_thread(self._write_terminal, job, status, result, error)
        self._announce(job)
        for f in followups:
            if self._stopping:
                break
            try:
                await asyncio.to_thread(self.submit, job.project_id, f["kind"], f["payload"],
                                        actor=job.created_by)
            except Exception:
                log.exception("follow-up %s of job %s could not be submitted", f.get("kind"), job.id)

    def _write_terminal(self, job: JobOut, status: str, result, error) -> JobOut:
        now = _now()
        job = self.store.update_job(job.id, status=status, result=result, error=error,
                                    finished_at=now)
        if job.run_id is not None:
            msg = None if error is None else f"{error.get('type')}: {error.get('message')}"
            self.store.update_run(job.run_id, status=status, finished_at=now, error=msg)
        self._mirror(job, status, error)
        return job

    def _announce(self, job: JobOut):
        """On the loop: publish the end of a job, wake waiters, call on_job_finished."""
        self.bus.publish(job.project_id, "entity_changed", entity="job", id=job.id)
        if job.run_id is not None:
            self.bus.publish(job.project_id, "entity_changed", entity="run", id=job.run_id)
        self.bus.publish(job.project_id, "job_finished", persist=True, job_id=job.id,
                         kind=job.kind, status=job.status, run_id=job.run_id)
        with self._finished:
            self._finished.notify_all()
        for fut in self._waiters.get(job.id, ()):
            if not fut.done():
                fut.set_result(None)
        if self.on_job_finished is not None:
            try:
                ret = self.on_job_finished(job)
                if inspect.isawaitable(ret):
                    self._spawn(ret)
            except Exception:
                log.exception("on_job_finished failed for job %s", job.id)

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._background.add(task)

        def done(t: asyncio.Task):
            self._background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("background task failed", exc_info=t.exception())
        task.add_done_callback(done)
