"""Sandbox: the parent side of the run_python kernel (docs/S4_SPEC.md).

One Sandbox per data-prep session, rooted at `<project>/prep/<session>/`. `run(code)`
sends one step to the kernel and waits up to `step_timeout` seconds; on a timeout or a
crash the kernel is killed, restarted and the recorded steps are replayed, so the
session's state comes back. Steps that succeed with record=True are appended to
`steps.py`, which replays top to bottom in a fresh kernel (`replay`) — that is how a
package's prep.py and the reproducibility check rebuild the prep outputs.

A container executor can implement the same interface if the app is ever hosted.
"""
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from pydantic import BaseModel, Field

from meridian_app import settings

STEP_TIMEOUT = float(os.environ.get("MERIDIAN_APP_SANDBOX_STEP_S", "120"))
START_TIMEOUT = 60.0
REPO_ROOT = Path(__file__).resolve().parents[2]


class FramePreview(BaseModel):
    name: str
    shape: list[int]
    dtypes: dict[str, str] = Field(default_factory=dict)
    head: list[dict] = Field(default_factory=list)
    columns_cut: int = 0


class StepResult(BaseModel):
    step: int
    ok: bool
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    value: str | None = Field(None, description="repr of the last expression, if any")
    files: list[str] = Field(default_factory=list, description="New or changed files in the session dir")
    frames: list[FramePreview] = Field(default_factory=list, description="New or changed DataFrames")
    seconds: float = 0.0
    recorded: bool = False
    warning: str | None = None
    note: str = ""


def kernel_env(workdir: Path) -> dict[str, str]:
    env = settings.scrubbed_env("cpu")
    tmp = workdir / ".tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env.update(PYTHONPATH=str(REPO_ROOT), PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1",
               TMPDIR=str(tmp), MPLBACKEND="Agg", HOME=str(workdir))
    return env


class KernelDied(RuntimeError):
    pass


class _Kernel:
    def __init__(self, workdir: Path, files: dict[int, str]):
        self.workdir = workdir
        (workdir / ".files.json").write_text(json.dumps({str(k): str(v) for k, v in files.items()}))
        log = open(workdir / "kernel.log", "ab")  # noqa: SIM115 - closed with the process
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "meridian_app.prep.kernel", str(workdir), str(workdir / ".files.json")],
            cwd=workdir, env=kernel_env(workdir), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=log, start_new_session=True, text=True, bufsize=1)
        log.close()
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)  # EOF

    def call(self, msg: dict, timeout: float) -> dict:
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise KernelDied(f"kernel is gone ({e})") from None
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError from None
            if line is None:
                raise KernelDied(f"kernel exited (code {self.proc.poll()})")
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue

    def kill(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


class Sandbox:
    def __init__(self, workdir: Path, files: dict[int, str], *, step_timeout: float = STEP_TIMEOUT):
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.files = {int(k): str(v) for k, v in files.items()}
        self.step_timeout = step_timeout
        self.steps_path = self.workdir / "steps.py"
        self._kernel: _Kernel | None = None
        self.step = self._count_steps()

    # ---- lifecycle
    def _count_steps(self) -> int:
        if not self.steps_path.exists():
            return 0
        return sum(line.startswith("# --- step ") for line in self.steps_path.read_text().splitlines())

    def start(self, replay_steps: bool = True) -> str:
        """Start the kernel; replays steps.py (a resumed session) unless told not to."""
        self.close()
        self._kernel = _Kernel(self.workdir, self.files)
        try:
            self._kernel.call({"op": "ping"}, START_TIMEOUT)
        except (TimeoutError, KernelDied) as e:
            self.close()
            raise RuntimeError(f"run_python kernel failed to start: {e}; see {self.workdir / 'kernel.log'}") from None
        if replay_steps and self.recorded_steps().strip():
            # record=True: the names steps.py defines count as recorded (nothing is appended here)
            res = self._kernel.call({"op": "exec", "code": self.recorded_steps(), "step": 0, "record": True},
                                    max(self.step_timeout, 300))
            if not res.get("ok"):
                return f"replaying the recorded steps failed: {res.get('error', '')[-500:]}"
            return f"replayed {self.step} recorded step(s)"
        return ""

    def close(self):
        if self._kernel is not None:
            self._kernel.kill()
            self._kernel = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.close()

    def recorded_steps(self) -> str:
        return self.steps_path.read_text() if self.steps_path.exists() else ""

    # ---- steps
    def run(self, code: str, *, record: bool = True, purpose: str = "") -> StepResult:
        if self._kernel is None:
            self.start()
        n = self.step + 1
        try:
            res = self._kernel.call({"op": "exec", "code": code, "step": n, "record": record},
                                    self.step_timeout)
        except TimeoutError:
            note = self.start()
            return StepResult(step=n, ok=False, error=f"step timed out after {self.step_timeout:.0f} s; "
                              f"the kernel was restarted ({note or 'no recorded steps'})")
        except KernelDied as e:
            note = self.start()
            return StepResult(step=n, ok=False, error=f"{e} (memory limit?); the kernel was restarted "
                              f"({note or 'no recorded steps'})")
        out = StepResult(step=n, **{k: v for k, v in res.items() if k in StepResult.model_fields})
        if out.ok and record and res.get("record"):
            header = f"# --- step {n}" + (f": {purpose.strip()}" if purpose.strip() else "") + "\n"
            with self.steps_path.open("a") as f:
                f.write(header + code.rstrip() + "\n\n")
            self.step = n
            out.recorded = True
        return out


def replay(steps: str, *, workdir: Path, files: dict[int, str], timeout: float = 600) -> StepResult:
    """Run recorded steps in a fresh kernel in `workdir` (raises RuntimeError on failure)."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    box = Sandbox(workdir, files, step_timeout=timeout)
    box.steps_path = workdir / ".replay-steps.py"  # never append to the session's own record
    try:
        box.start(replay_steps=False)
        res = box.run(steps, record=False, purpose="replay")
    finally:
        box.close()
    if not res.ok:
        raise RuntimeError(f"replay failed: {res.error}")
    return res
