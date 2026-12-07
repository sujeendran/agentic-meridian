"""Warm CPU-lane worker: one long-lived process, jobs over stdin.

    python -m meridian_app.jobs.cpu_worker

Started by the dispatcher with the GPU hidden (settings.worker_env("cpu")).
Imports TF and Meridian once at startup (skip with
MERIDIAN_APP_CPU_WORKER_PRELOAD=0, which tests use), then prints
{"type": "ready", "pid": ...} and serves request lines one at a time (format in
jobs/protocol.py). Each job's stdout/stderr noise goes to <workdir>/worker.log.
Loaded models stay cached across jobs (kinds.load_model). Exits on stdin EOF,
and dies with the server even mid-job (worker.die_with_parent).
"""
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from meridian_app.jobs.protocol import emit
from meridian_app.jobs.worker import die_with_parent, protocol_stream, run_job


def preload():
    """Import the heavy stack once so CPU jobs start warm."""
    import tensorflow  # noqa: F401
    import meridian.analysis.analyzer  # noqa: F401
    import meridian.model.model  # noqa: F401
    import meridian.schema.serde.meridian_serde  # noqa: F401


@contextmanager
def job_log(workdir: str | None):
    """Point fds 1 and 2 at <workdir>/worker.log for the duration of one job."""
    if not workdir:
        yield
        return
    path = Path(workdir) / "worker.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(2)
    with open(path, "ab") as f:
        os.dup2(f.fileno(), 1)
        os.dup2(f.fileno(), 2)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(saved, 1)
        os.dup2(saved, 2)
        os.close(saved)


def main() -> int:
    die_with_parent()
    out = protocol_stream()
    if os.environ.get("MERIDIAN_APP_CPU_WORKER_PRELOAD", "1") != "0":
        preload()
    import meridian_app.jobs.kinds  # noqa: F401  registers the kinds
    emit({"type": "ready", "pid": os.getpid()}, out)
    while True:
        line = sys.stdin.readline()
        if not line:
            return 0
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            print(f"cpu_worker: bad request line: {line[:200]}", file=sys.stderr)
            continue
        with job_log(request.get("workdir")):
            run_job(request, out)


if __name__ == "__main__":
    sys.exit(main())
