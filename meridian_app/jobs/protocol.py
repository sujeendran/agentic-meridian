"""Job kinds and the worker wire protocol (shared by dispatcher and workers).

A job kind is a plain function `fn(payload: dict, ctx: JobContext) -> dict`
registered with @job_kind. GPU-lane jobs get a fresh subprocess each, CPU-lane
jobs run in the warm CPU worker, and io-lane jobs (LLM calls; no Meridian) run
in a thread of the server itself.

Wire protocol: workers write one JSON object per line to stdout:
    {"job_id": 7, "type": "progress", "phase": "sampling", "message": "...", "fraction": 0.4}
    {"job_id": 7, "type": "log", "message": "..."}
    {"job_id": 7, "type": "result", "result": {...}}
    {"job_id": 7, "type": "error", "error": {"type": "MCMCOOMError", "message": "...", "traceback": "..."}}
Anything else on stdout is ignored; stderr is captured to the job's log file.
The CPU worker reads requests from stdin, one per line:
    {"job_id": 7, "kind": "stage0", "project_id": "...", "payload": {...}, "workdir": "..."}
"""
import json
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

Lane = Literal["gpu", "cpu", "io", "agent"]
JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled", "interrupted")
ACTIVE_STATUSES = ("queued", "running")


@dataclass
class KindDef:
    name: str
    lane: Lane
    fn: Callable[[dict, "JobContext"], dict]  # runs in the worker process
    description: str = ""
    # Runs in the *server* after success: apply the result to the store (workers
    # never write app.db). Signature: finalize(store, job: JobOut, result: dict).
    # It may return follow-up jobs, [{"kind": ..., "payload": {...}}], which the
    # dispatcher submits (same project and actor) after announcing this job.
    finalize: Callable | None = None
    # Runs in the server on every status change the dispatcher records (running,
    # succeeded, failed, cancelled, interrupted), for kinds whose own record
    # mirrors the job (like a run linked by run_id, but keyed by the payload).
    # Signature: on_status(store, job: JobOut, status: str, error: dict | None)
    # -> (entity, id) | None; a returned pair is published as entity_changed.
    # Best-effort: an exception is logged, never fails the job.
    on_status: Callable | None = None


JOB_KINDS: dict[str, KindDef] = {}


def job_kind(name: str, lane: Lane, finalize: Callable | None = None,
             on_status: Callable | None = None):
    def register(fn):
        JOB_KINDS[name] = KindDef(name=name, lane=lane, fn=fn, description=(fn.__doc__ or "").strip(),
                                  finalize=finalize, on_status=on_status)
        return fn
    return register


_stdout_lock = threading.Lock()


def emit(message: dict, stream=None):
    """Write one protocol line (thread-safe)."""
    stream = stream or sys.stdout
    with _stdout_lock:
        stream.write(json.dumps(message, default=str) + "\n")
        stream.flush()


@dataclass
class JobContext:
    job_id: int
    project_id: str
    workdir: Path  # per-job scratch/artifact dir, created by the dispatcher
    emit: Callable[[dict], None] = field(default=emit)
    # io / agent lanes: set when the job is cancelled. A thread can't be killed, so long
    # kinds (the data-prep agent) check it between steps and stop.
    cancelled: threading.Event = field(default_factory=threading.Event)

    def progress(self, phase: str, message: str = "", fraction: float | None = None):
        self.emit({"job_id": self.job_id, "type": "progress", "phase": phase,
                   "message": message, "fraction": fraction})

    def log(self, message: str):
        self.emit({"job_id": self.job_id, "type": "log", "message": message})
