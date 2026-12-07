"""The run_python sandbox: persistent state, guardrails, timeouts, recording and replay."""
import pandas as pd
import pytest

from meridian_app.prep.sandbox import Sandbox, replay


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABRICKS_TOKEN", "do-not-leak")
    data = tmp_path / "data.csv"
    pd.DataFrame({"a": [1, 2, 3], "b": [4.0, 5.0, 6.0]}).to_csv(data, index=False)
    b = Sandbox(tmp_path / "prep" / "dp-1", {7: str(data)}, step_timeout=5)
    b.start()
    yield b
    b.close()


def last_line(res) -> str:
    return (res.error or "").strip().splitlines()[-1]


def test_state_frames_values_and_env(box):
    r = box.run("df = pd.read_csv(files[7])\ndf['c'] = df.a * 2\ndf.shape", purpose="load")
    assert r.ok and r.value == "(3, 3)" and r.recorded and r.step == 1
    assert r.frames[0].name == "df" and r.frames[0].shape == [3, 3] and r.frames[0].head[0]["c"] == 2
    r = box.run("import os\nprint(os.environ.get('DATABRICKS_TOKEN'))", record=False)
    assert r.stdout.strip() == "None" and not r.recorded
    assert box.run("int(df.c.sum())").value == "12"
    assert "lib" in box.run("sorted(k for k in globals() if not k.startswith('_'))").value


def test_guardrails(box, tmp_path):
    assert box.run("pd.DataFrame({'x': [1]}).to_csv('ok.csv')").files == ["ok.csv"]
    outside = tmp_path / "outside.txt"
    r = box.run(f"open({str(outside)!r}, 'w').write('x')", record=False)
    assert not r.ok and "writes are allowed only inside" in last_line(r) and not outside.exists()
    assert "not allowed" in last_line(box.run("import subprocess; subprocess.run(['true'])", record=False))
    assert "not allowed" in last_line(box.run("import os; os.system('true')", record=False))
    assert "not allowed" in last_line(box.run(
        "import socket; socket.create_connection(('127.0.0.1', 9), timeout=1)", record=False))
    env_file = tmp_path / ".env"
    env_file.write_text("TOKEN=x")
    assert "secrets" in last_line(box.run(f"open({str(env_file)!r}).read()", record=False))
    assert "outside" in last_line(box.run(f"import os; os.remove({str(env_file)!r})", record=False))


def test_errors_are_reported_and_not_recorded(box):
    r = box.run("1/0")
    assert not r.ok and "ZeroDivisionError" in r.error and not r.recorded and box.step == 0
    assert "kernel.py" not in r.error


def test_timeout_restarts_and_replays(box):
    box.run("x = 41")
    r = box.run("import time; time.sleep(30)")
    assert not r.ok and "timed out" in r.error and "replayed 1" in r.error
    assert box.run("x + 1").value == "42"


def test_steps_replay_in_a_fresh_dir(box, tmp_path):
    box.run("df = pd.read_csv(files[7])", purpose="read")
    box.run("df.assign(d=df.a + df.b).to_parquet('clean.parquet', index=False)", purpose="write")
    steps = box.recorded_steps()
    assert "# --- step 1: read" in steps and "# --- step 2: write" in steps
    out = tmp_path / "replay" / "dp-1"
    replay(steps, workdir=out, files=box.files)
    assert pd.read_parquet(out / "clean.parquet")["d"].tolist() == [5.0, 7.0, 9.0]
    with pytest.raises(RuntimeError, match="replay failed"):
        replay("raise ValueError('nope')", workdir=tmp_path / "bad", files={})


def test_resumed_session_replays_on_start(box, tmp_path):
    box.run("y = 5")
    box.close()
    again = Sandbox(box.workdir, box.files, step_timeout=5)
    assert again.start().startswith("replayed 1") and again.step == 1
    assert again.run("y * 2").value == "10"
    again.close()


def test_recording_refuses_steps_that_read_unrecorded_names(box, tmp_path):
    box.run("raw = pd.read_csv(files[7])", record=False)
    r = box.run("clean = raw.assign(z=1)")
    assert r.ok and not r.recorded and "raw" in r.warning and box.step == 0
    assert box.run("raw = pd.read_csv(files[7])", purpose="read").recorded
    r = box.run("clean = raw.assign(z=1)\nclean.to_parquet('clean.parquet')", purpose="clean")
    assert r.recorded and r.warning is None
    assert box.run("def f(x):\n    return x + 1\nf(1)").recorded  # params and defs are not reads
    out = tmp_path / "rep" / "dp-1"
    replay(box.recorded_steps(), workdir=out, files=box.files)
    assert (out / "clean.parquet").exists()


def test_restart_replay_keeps_names_recorded(box):
    box.run("a = 1")
    assert "timed out" in box.run("import time; time.sleep(30)", record=False).error
    r = box.run("b = a + 1")
    assert r.recorded and r.warning is None
