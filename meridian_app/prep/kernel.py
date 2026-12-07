"""run_python kernel: a persistent Python process for the data-prep agent (docs/S4_SPEC.md).

Started by prep.sandbox.Sandbox as `python -m meridian_app.prep.kernel <workdir> <files.json>`
with cwd = the session dir and a scrubbed environment (no credentials). Protocol: one JSON
object per line on stdin, one per line on the protocol fd:
    {"op": "exec", "code": str, "step": n, "record": bool}
        -> {"ok", "stdout", "stderr", "error", "value", "files", "frames", "seconds",
            "record" (record it: ok, asked for, and replayable), "warning"}
    {"op": "ping"}                          -> {"ok": true}
State (variables, DataFrames) persists between steps. The namespace starts with pd, np,
lib (meridian_app.prep.lib), Path and `files` ({upload id: read-only path}).

Guardrails (an audit hook, installed after the imports): writes, deletes and renames only
inside the session dir; no subprocesses, exec or network; no reads of secret files. They
catch an LLM's mistakes; they are not a security boundary (C extensions such as pyarrow
bypass Python's audit hooks). Credentials are absent from the environment.
"""
import ast
import contextlib
import io
import json
import os
import resource
import sys
import time
import traceback
from pathlib import Path

OUT_CAP = 8_000
PREVIEW_ROWS, PREVIEW_COLS = 5, 30
SECRET_PARTS = (".env", ".databrickscfg", ".netrc", ".git-credentials", ".pgpass", "credentials",
                "/.ssh/", "/.aws/", "/.azure/", "/.config/gcloud", "/.kube/", "id_rsa", "id_ed25519")
BLOCKED_EVENTS = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
                  "os.fork", "os.forkpty", "pty.spawn", "socket.connect", "socket.bind",
                  "socket.getaddrinfo", "urllib.Request", "webbrowser.open")
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
PATH_EVENTS = {"os.remove": (0,), "os.unlink": (0,), "os.rmdir": (0,), "os.mkdir": (0,),
               "os.rename": (0, 1), "os.replace": (0, 1), "shutil.rmtree": (0,), "shutil.move": (0, 1),
               "os.chmod": (0,), "os.truncate": (0,), "os.link": (0, 1), "os.symlink": (0, 1),
               "os.utime": (0,), "os.chown": (0,)}


def _cap(text: str, n: int = OUT_CAP) -> str:
    return text if len(text) <= n else text[: n // 2] + f"\n... ({len(text) - n} chars cut) ...\n" + text[-n // 2:]


def install_guardrails(workdir: Path) -> None:
    root = str(workdir.resolve())
    tmp = os.environ.get("TMPDIR", "")

    def inside(path) -> bool:
        if isinstance(path, int):
            return True  # an already-open fd
        try:
            p = os.path.realpath(os.fsdecode(path))
        except (TypeError, ValueError):
            return False
        return p == root or p.startswith(root + os.sep) or bool(tmp and p.startswith(tmp))

    def secret(path) -> bool:
        if isinstance(path, int):
            return False
        p = os.path.realpath(os.fsdecode(path))
        return any(part in p for part in SECRET_PARTS) and not p.endswith((".py", ".pyc", ".so"))

    def hook(event: str, args: tuple):
        if event == "open":
            path, mode, flags = (list(args) + [None, None, 0])[:3]
            writing = (isinstance(mode, str) and any(m in mode for m in "wax+")) or bool(
                isinstance(flags, int) and flags & WRITE_FLAGS)
            if writing and not inside(path):
                raise PermissionError(f"sandbox: writes are allowed only inside {root} (got {path!r})")
            if path is not None and secret(path):
                raise PermissionError(f"sandbox: reading {path!r} is not allowed (secrets)")
        elif event.startswith(BLOCKED_EVENTS):
            raise PermissionError(f"sandbox: {event} is not allowed (no subprocesses or network)")
        elif event in PATH_EVENTS:
            for i in PATH_EVENTS[event]:
                if i < len(args) and args[i] is not None and not inside(args[i]):
                    raise PermissionError(f"sandbox: {event} outside {root} is not allowed")

    sys.addaudithook(hook)


def _limit_memory():
    mb = int(os.environ.get("MERIDIAN_APP_SANDBOX_MEM_MB", "6144"))
    if mb > 0:
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_AS, (mb * 2**20, mb * 2**20))


def _frames(ns: dict, pd) -> dict[str, tuple]:
    return {k: (id(v), v.shape, tuple(map(str, v.columns[:200])))
            for k, v in ns.items() if isinstance(v, pd.DataFrame) and not k.startswith("_")}


def _preview(name: str, df, pd) -> dict:
    cols = list(df.columns[:PREVIEW_COLS])
    head = df[cols].head(PREVIEW_ROWS)
    return {"name": name, "shape": list(df.shape),
            "dtypes": {str(c): str(t) for c, t in df.dtypes.items()} if df.shape[1] <= 60
            else {str(c): str(df[c].dtype) for c in cols},
            "head": json.loads(head.to_json(orient="records", date_format="iso", default_handler=str)),
            "columns_cut": max(0, df.shape[1] - PREVIEW_COLS)}


def _files(workdir: Path) -> dict[str, tuple]:
    out = {}
    for p in workdir.rglob("*"):
        if p.is_file() and not p.name.startswith((".", "kernel.log")) and ".tmp" not in p.parts:
            st = p.stat()
            out[str(p.relative_to(workdir))] = (st.st_size, st.st_mtime_ns)
    return out


def _value_repr(value, pd) -> str | None:
    if value is None:
        return None
    if isinstance(value, pd.DataFrame):
        return value.to_string(max_rows=20, max_cols=20)
    if isinstance(value, pd.Series):
        return value.to_string(max_rows=30)
    return _cap(repr(value), 4000)


PRESET = ("pd", "np", "lib", "Path", "files")


def _names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """(names the code assigns, names it reads) at any depth (an approximation)."""
    assigned, loaded = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            (assigned if isinstance(node.ctx, (ast.Store, ast.Del)) else loaded).add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            assigned.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            assigned |= {(a.asname or a.name).split(".")[0] for a in node.names}
        elif isinstance(node, ast.arg):
            assigned.add(node.arg)
    return assigned, loaded


def run_step(code: str, step: int, ns: dict, workdir: Path, pd, record: bool = False,
             recorded_names: dict | None = None) -> dict:
    """Run one step. With record=True the step is only recorded when it is replayable:
    every name it reads must come from the preset namespace or a recorded step."""
    before_frames, before_files = _frames(ns, pd), _files(workdir)
    out, err = io.StringIO(), io.StringIO()
    t0 = time.monotonic()
    result = {"ok": True, "error": None, "value": None}
    try:
        tree = ast.parse(code, filename=f"<step {step}>")
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exec(compile(tree, f"<step {step}>", "exec"), ns)  # noqa: S102 - the sandbox's purpose
            if last is not None:
                value = eval(compile(ast.Expression(last.value), f"<step {step}>", "eval"), ns)  # noqa: S307
                result["value"] = _value_repr(value, pd)
    except BaseException as e:  # noqa: BLE001 - reported to the agent
        if isinstance(e, KeyboardInterrupt):
            raise
        tb = traceback.format_exception(type(e), e, e.__traceback__)
        tb = [line for line in tb if "meridian_app/prep/kernel.py" not in line]
        result.update(ok=False, error=_cap("".join(tb[-30:]), 4000))
    after_frames, after_files = _frames(ns, pd), _files(workdir)
    changed = [k for k, sig in after_frames.items() if before_frames.get(k) != sig]
    result["record"] = False
    if result["ok"] and recorded_names is not None:
        try:
            assigned, loaded = _names(ast.parse(code))
        except SyntaxError:
            assigned, loaded = set(), set()
        unrecorded = sorted(n for n in loaded - assigned if recorded_names.get(n) is False)
        if record and unrecorded:
            result["warning"] = (f"not recorded: this step reads {', '.join(unrecorded)}, defined only in "
                                 "record=false steps, so steps.py would not replay. Re-run the step(s) that "
                                 "define them with record=true, then this one.")
        else:
            result["record"] = record
        for n in assigned:
            recorded_names[n] = bool(result["record"])
    result.update(
        stdout=_cap(out.getvalue()), stderr=_cap(err.getvalue(), 3000),
        seconds=round(time.monotonic() - t0, 3),
        frames=[_preview(k, ns[k], pd) for k in changed[:6]],
        files=sorted(k for k, sig in after_files.items() if before_files.get(k) != sig))
    return result


def main(argv: list[str]) -> int:
    workdir = Path(argv[1]).resolve()
    files = {int(k): v for k, v in json.loads(Path(argv[2]).read_text()).items()} if len(argv) > 2 else {}
    # Protocol on a private fd; fd 1 goes to stderr so C-level prints can't corrupt it.
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = os.fdopen(1, "w", buffering=1, closefd=False)
    _limit_memory()
    import numpy as np
    import pandas as pd
    from meridian_app.prep import lib
    os.chdir(workdir)
    ns = {"__name__": "__prep__", "pd": pd, "np": np, "lib": lib, "Path": Path,
          "files": {k: Path(v) for k, v in files.items()}}
    recorded_names = {n: True for n in PRESET}  # name -> defined by a recorded step?
    install_guardrails(workdir)
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("op") == "ping":
            reply = {"ok": True}
        elif msg.get("op") == "exec":
            reply = run_step(msg.get("code", ""), int(msg.get("step", 0)), ns, workdir, pd,
                             record=bool(msg.get("record")), recorded_names=recorded_names)
        else:
            reply = {"ok": False, "error": f"unknown op {msg.get('op')!r}"}
        proto.write(json.dumps(reply, default=str) + "\n")
        proto.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
