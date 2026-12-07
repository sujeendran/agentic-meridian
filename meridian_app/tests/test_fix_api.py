"""Regression tests for the API / registry / security / UI-parity review fixes."""
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import httpx
import pytest

from meridian_app.api.registry import REGISTRY, default_mutates
from meridian_app.api.sse import event_stream
from meridian_app.core.compiler import MERIDIAN_DEFAULT_FAMILY, PARAM_ROLE
from meridian_app.core.config import PRESETS
from meridian_app.events import EventBus
from meridian_app.store.models import ConfigOut, RunOut, Scorecard, Stage0Report
from meridian_app.tests.test_api import (  # noqa: F401  (fixtures)
    _compiler_checks,
    act,
    client,
    config,
    fake_scorecard,
    project,
)

APP_DIR = Path(__file__).resolve().parents[1]
FRONTEND = APP_DIR / "frontend"


# ---------------------------------------------------------------- (1) timeline: reads not persisted

def test_mutates_default_rule():
    for name, d in REGISTRY.items():
        expected = d.mode == "job" or default_mutates(name)
        assert d.mutates == expected, name
    assert not REGISTRY["list_jobs"].mutates and not REGISTRY["get_config"].mutates
    assert not REGISTRY["validate_config"].mutates and not REGISTRY["compare_runs"].mutates
    assert REGISTRY["update_config"].mutates and REGISTRY["submit_fit"].mutates


def test_reads_do_not_flood_user_actions(client, project, config):
    from meridian_app.agents import coordinator
    from meridian_app.agents.tools import bind_services
    pid, st = project.id, client.app.state
    act(client, "update_config", pid, config_id=config["id"], changes={"max_lag": 4})
    for _ in range(4):  # what an SSE-driven Model-view refresh does
        act(client, "get_project_state", pid)
        act(client, "list_jobs", pid, active_only=False)
        act(client, "list_configs", pid)
        act(client, "get_config", pid, config_id=config["id"])
        act(client, "list_packages", pid)
        act(client, "get_package", pid, package_id=project.package_id)
    names = [e.data.get("name") for e in st.store.list_events(pid, limit=1000)
             if e.type == "action"]
    assert names == ["update_config", "create_config"]
    bind_services(st.store, st.dispatcher, st.bus)
    assert "update_config" in coordinator._user_actions(pid, None)


# ---------------------------------------------------------------- (2) upload hardening

def test_upload_oserror_is_400_json(client, project, monkeypatch):
    store = client.app.state.store
    real, saved = store.add_file, []

    def add_file(pid, name, data):
        if name.startswith("bad"):  # e.g. ENAMETOOLONG / ENOSPC on disk
            raise OSError(36, "File name too long")
        saved.append(real(pid, name, data))
        return saved[-1]
    monkeypatch.setattr(store, "add_file", add_file)
    events = []
    monkeypatch.setattr(client.app.state.bus, "publish",
                        lambda pid, type, **kw: events.append((type, kw.get("id"))))
    r = client.post(f"/api/projects/{project.id}/files",
                    files=[("files", ("good.csv", b"x")), ("files", ("bad.csv", b"y"))])
    assert r.status_code == 400 and "File name too long" in r.json()["detail"]
    assert ("entity_changed", saved[0].id) in events  # the file saved before the failure


def test_upload_size_cap_413(client, project, monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_MAX_UPLOAD_MB", "0.01")  # ~10 KB
    url = f"/api/projects/{project.id}/files"
    assert client.post(url, files=[("files", ("ok.csv", b"x" * 1000))]).status_code == 200
    r = client.post(url, files=[("files", ("big.csv", b"x" * 20_000))])
    assert r.status_code == 413 and "MERIDIAN_APP_MAX_UPLOAD_MB" in r.json()["detail"]
    assert [f["filename"] for f in act(client, "list_files", project.id)] == ["ok.csv"]


async def test_upload_per_file_cap_without_content_length(client, project, monkeypatch):
    """A chunked body (no Content-Length) still hits the per-file cap while reading."""
    monkeypatch.setenv("MERIDIAN_APP_MAX_UPLOAD_MB", "0.01")
    boundary = "XyZ"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
            f"filename=\"big.csv\"\r\nContent-Type: text/csv\r\n\r\n").encode() \
        + b"x" * 20_000 + f"\r\n--{boundary}--\r\n".encode()

    async def chunks():
        for i in range(0, len(body), 4096):
            yield body[i:i + 4096]
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        r = await http.post(f"/api/projects/{project.id}/files", content=chunks(),
                            headers={"content-type": f"multipart/form-data; boundary={boundary}"})
    assert r.status_code == 413
    assert act(client, "list_files", project.id) == []


def test_client_ts_tolerates_non_json_errors():
    src = (FRONTEND / "src/api/client.ts").read_text()
    assert "JSON.parse(text)" in src and "statusText" in src
    assert "try" in src.split("async function request")[1].split("export const")[0]


# ---------------------------------------------------------------- (3) Host / Origin checks

def test_untrusted_host_rejected(client):
    r = client.post("/api/actions/list_projects", headers={"host": "evil.example:8092"})
    assert r.status_code == 400
    assert client.post("/api/actions/list_projects",
                       headers={"host": "127.0.0.1:8082"}).status_code == 200
    assert client.post("/api/actions/list_projects",
                       headers={"host": "localhost:5173"}).status_code == 200


def test_cross_origin_mutation_rejected(client, project):
    url = f"/api/projects/{project.id}/files"
    r = client.post(url, files=[("files", ("a.csv", b"x"))],
                    headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/actions/create_project", json={"name": "x"},
                    headers={"origin": "null"})
    assert r.status_code == 403
    for origin in ("http://localhost:5173", "http://127.0.0.1:8082"):  # vite dev, same host
        r = client.post("/api/actions/create_project", json={"name": "ok"},
                        headers={"origin": origin})
        assert r.status_code == 200, origin
    assert client.get("/api/health", headers={"origin": "https://evil.example"}).status_code == 200


def test_allowed_hosts_env(monkeypatch):
    from meridian_app.api.main import allowed_hosts
    monkeypatch.setenv("MERIDIAN_APP_ALLOWED_HOSTS", "mybox.local, devhost")
    assert {"127.0.0.1", "localhost", "mybox.local", "devhost"} <= set(allowed_hosts())


# ---------------------------------------------------------------- (4) SSE ends on shutdown

async def test_event_stream_ends_on_shutdown_event():
    bus, stop = EventBus(), asyncio.Event()
    bus.bind()
    gen = event_stream(bus, "p", None, keepalive=30, shutdown=stop)
    assert json.loads((await gen.__anext__())[6:])["type"] == "hello"
    bus.publish("p", "entity_changed", actor="user", entity="x")
    assert json.loads((await gen.__anext__())[6:])["type"] == "entity_changed"
    nxt = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0.05)
    stop.set()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(nxt, 2)
    assert not bus._subscribers["p"]


def _free_port() -> int:
    for port in range(8090, 8100):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    pytest.skip("no free port in 8090-8099")


def test_ctrl_c_with_open_sse_stream_exits(tmp_path):
    """uvicorn waits for open connections before lifespan teardown; SIGINT must end SSE."""
    script = tmp_path / "srv.py"
    script.write_text(textwrap.dedent("""
        import sys, uvicorn
        from meridian_app.api.main import create_app
        class NoDispatcher:
            def __init__(self, *a, **k):
                raise NotImplementedError
        app = create_app(dispatcher_factory=NoDispatcher, with_agents=False)
        uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    """))
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(script), str(port)], env={**os.environ, "PYTHONPATH": str(APP_DIR.parent)},
                            cwd=str(APP_DIR.parent))
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 90
        while True:
            assert proc.poll() is None and time.time() < deadline, "server did not start"
            try:
                httpx.get(f"{base}/api/health", timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.2)
        pid = httpx.post(f"{base}/api/actions/create_project", json={"name": "sse"}).json()["id"]
        with httpx.Client(base_url=base, timeout=httpx.Timeout(10, read=None)) as http:
            with http.stream("GET", f"/api/projects/{pid}/events") as r:
                lines = r.iter_lines()
                assert next(lines).startswith("data: ")  # hello: the stream is open
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    pytest.fail("server still running 8 s after SIGINT with an SSE stream open")
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_main_docstring_launch_command():
    import meridian_app.api.main as main
    assert "--timeout-graceful-shutdown" in main.__doc__


# ---------------------------------------------------------------- (5) list_jobs limit

def test_list_jobs_limit(client, project):
    store = client.app.state.store
    for _ in range(60):
        store.create_job(project.id, "stage0", "cpu", {}, actor="user")
    assert len(act(client, "list_jobs", project.id, active_only=False)) == 50
    jobs = act(client, "list_jobs", project.id, active_only=False, limit=5)
    assert len(jobs) == 5 and jobs[0]["id"] > jobs[-1]["id"]


# ---------------------------------------------------------------- (6) typed schemas + get_meta

def test_openapi_types_stage0_and_scorecard(client):
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]
    refs = lambda prop: {x.get("$ref") for x in prop.get("anyOf", [prop])}  # noqa: E731
    assert "#/components/schemas/Stage0Report" in refs(schemas["ConfigOut"]["properties"]["stage0"])
    assert "#/components/schemas/Scorecard" in refs(schemas["RunOut"]["properties"]["scorecard"])
    assert "knot_locations" in schemas["Stage0Report"]["properties"]
    assert "channels" in schemas["Scorecard"]["properties"]
    assert "MetaOut" in schemas


def test_stored_json_validates_on_read(client, project, config):
    store = client.app.state.store
    report = {"config_id": config["id"], "ok": True, "knot_locations": [3, 9]}
    cfg = store.set_config_stage0(project.id, config["id"], report)
    assert isinstance(cfg.stage0, Stage0Report) and cfg.stage0.knot_locations == [3, 9]
    assert cfg.stage0.get("ok") is True and cfg.stage0["config_id"] == config["id"]
    run = store.create_run(project.id, config["id"], "quick", actor="user")
    run = store.update_run(run.id, status="succeeded", scorecard=fake_scorecard())
    assert isinstance(run.scorecard, Scorecard) and run.scorecard.channels[0].channel == "TV"
    assert run.scorecard == fake_scorecard()  # dict-compatible for older callers
    got = act(client, "get_run", project.id, run_id=run.id, top_n_channels=1)
    assert [c["channel"] for c in got["scorecard"]["channels"]] == ["TV"]
    legacy = ConfigOut(**{**cfg.model_dump(), "stage0": {"ok": True}})  # bad blob: kept raw
    assert legacy.stage0 == {"ok": True} and legacy.model_dump()["stage0"] == {"ok": True}
    assert RunOut.model_fields["scorecard"].annotation is not dict


def test_get_meta(client):
    meta = act(client, "get_meta")
    assert meta["presets"] == PRESETS
    assert meta["param_role"] == PARAM_ROLE
    assert meta["meridian_default_family"] == MERIDIAN_DEFAULT_FAMILY
    assert meta["family_fields"]["truncated_normal"] == ["loc", "scale", "low", "high"]
    assert meta["family_fields"]["deterministic"] == ["value"]
    assert not REGISTRY["get_meta"].agent and REGISTRY["get_meta"].scope == "global"


def test_frontend_uses_generated_types_and_meta():
    openapi = json.loads((FRONTEND / "openapi.json").read_text())
    assert "get_meta" in {op["post"]["operationId"] for p, op in openapi["paths"].items()
                          if "post" in op}
    schema_ts = (FRONTEND / "src/api/schema.d.ts").read_text()
    assert "Stage0Report: {" in schema_ts and "MetaOut: {" in schema_ts
    models_ts = (FRONTEND / "src/api/models.ts").read_text()
    assert "interface Stage0Report" not in models_ts and "interface Scorecard" not in models_ts
    for f in ("ConfigEditor.tsx", "PriorsEditor.tsx"):
        src = (FRONTEND / "src/views" / f).read_text()
        assert "useMeta" in src, f
    assert "n_adapt: 1000" not in (FRONTEND / "src/views/ConfigEditor.tsx").read_text()
    assert "gamma_c: \"control\"" not in (FRONTEND / "src/views/PriorsEditor.tsx").read_text()


# ---------------------------------------------------------------- (7) UI parity

def test_ui_parity_compare_and_copy_to_package():
    runs = (FRONTEND / "src/views/RunsView.tsx").read_text()
    assert "api.compareRuns" in runs
    model = (FRONTEND / "src/views/ModelView.tsx").read_text()
    assert "base_config_id" in model and "Copy to another package" in model  # the config page's More menu (U4)


def test_copy_config_to_package_via_api(client, project, config):
    """The call the 'Copy to package…' control makes."""
    from meridian_app.tests.test_api import make_package
    other = make_package(client.app.state.store, project.id, name="year_split")
    out = act(client, "create_config", project.id, package_id=other.meta.id, name="copy",
              base_config_id=config["id"])
    assert out["package_id"] == other.meta.id and out["body"]["media"] == config["body"]["media"]
