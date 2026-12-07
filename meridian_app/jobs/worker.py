"""GPU-lane worker: runs one job and exits.

    python -m meridian_app.jobs.worker <workdir>/job.json

job.json is {"job_id", "kind", "project_id", "payload", "workdir"} (an inline
JSON object is accepted too). Protocol lines go to the original stdout (see
jobs/protocol.py); fd 1 is pointed at stderr first, so prints from TF, Meridian
or C extensions land in worker.log instead of corrupting the protocol. Exit
code 0 on result, 1 on error. The worker dies with the server
(die_with_parent), so a crashed server never leaves a fit on the GPU.
"""
import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import TextIO

from meridian_app.jobs.protocol import JOB_KINDS, JobContext, emit


PARENT_ENV = "MERIDIAN_APP_PARENT_PID"  # set by the dispatcher to the server's pid
PR_SET_PDEATHSIG = 1


def die_with_parent(poll: float = 1.0):
    """Exit as soon as the server process is gone, even mid-job.

    The kernel SIGKILLs us on parent death (prctl PR_SET_PDEATHSIG, Linux); a
    watchdog thread polling getppid() covers the rest (non-Linux, or a parent
    that died before prctl ran) and also kills our process group (the job's
    children) when we lead it.
    """
    try:
        parent = int(os.environ.get(PARENT_ENV) or 0) or os.getppid()
    except ValueError:
        parent = os.getppid()
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    except (OSError, AttributeError):
        pass

    def watch():
        while os.getppid() == parent:
            time.sleep(poll)
        if os.getpgrp() == os.getpid():  # we lead the job's group (start_new_session)
            try:
                os.killpg(os.getpid(), signal.SIGKILL)
            except OSError:
                pass
        os._exit(1)
    threading.Thread(target=watch, name="parent-watchdog", daemon=True).start()


def protocol_stream() -> TextIO:
    """Return a line-buffered stream on the original stdout; fd 1 now goes to stderr."""
    sys.stdout.flush()
    fd = os.dup(1)
    os.dup2(2, 1)
    return os.fdopen(fd, "w", buffering=1)


def error_dict(e: BaseException) -> dict:
    """Wire form of an exception; Meridian's MCMCOOMError etc. keep their class names."""
    return {"type": type(e).__name__, "message": str(e), "traceback": traceback.format_exc()}


def run_job(request: dict, out: TextIO) -> bool:
    """Run one job request and emit its result or error line; True on success."""
    job_id = request["job_id"]
    workdir = Path(request.get("workdir") or ".")
    workdir.mkdir(parents=True, exist_ok=True)
    ctx = JobContext(job_id=job_id, project_id=request.get("project_id", ""), workdir=workdir,
                     emit=lambda m: emit(m, out))
    try:
        kind = JOB_KINDS[request["kind"]]
        result = kind.fn(request.get("payload") or {}, ctx)
    except Exception as e:
        emit({"job_id": job_id, "type": "error", "error": error_dict(e)}, out)
        return False
    emit({"job_id": job_id, "type": "result", "result": result}, out)
    return True


def main(argv: list[str]) -> int:
    import json
    die_with_parent()
    out = protocol_stream()
    arg = argv[1]
    request = json.loads(arg if arg.lstrip().startswith("{") else Path(arg).read_text())
    import meridian_app.jobs.kinds  # noqa: F401  registers the kinds
    return 0 if run_job(request, out) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
