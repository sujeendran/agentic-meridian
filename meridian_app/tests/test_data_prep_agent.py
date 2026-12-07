"""The data-prep agent job with a scripted FakeLlm (docs/S4_SPEC.md)."""
import json
import threading
from pathlib import Path

import pytest

from meridian_app.agents.chat import job_summary
from meridian_app.agents.tools import bind_services
from meridian_app.jobs import kinds
from meridian_app.jobs.protocol import JobContext
from meridian_app.tests.test_api import act, client  # noqa: F401
from meridian_app.tests.test_prep_api import toy  # noqa: F401


@pytest.fixture
def agent_env(client, toy, tmp_path, monkeypatch):
    """Fake LLM on, services bound (the server binds them when the chat starts)."""
    app = client.app
    bind_services(app.state.store, app.state.dispatcher, app.state.bus)
    monkeypatch.setenv("MERIDIAN_APP_FAKE_LLM", "1")
    rules = tmp_path / "rules.json"
    monkeypatch.setenv("MERIDIAN_APP_FAKE_RULES", str(rules))

    def run(payload: dict, script: list[dict], cancel: bool = False):
        store = app.state.store
        job = store.create_job(toy.id, "data_prep", "agent", payload, actor="agent")
        rules.write_text(json.dumps([{**r, "calls": [
            {"name": c["name"], "args": json.loads(json.dumps(c.get("args", {})).replace("<ROOT>", str(
                payload.get("root_job_id") or job.id)))} for c in r.get("calls", [])]} for r in script]))
        ctx = JobContext(job_id=job.id, project_id=toy.id, workdir=tmp_path / f"job{job.id}",
                         emit=lambda m: None, cancelled=threading.Event())
        if cancel:
            ctx.cancelled.set()
        result = kinds.data_prep(payload, ctx)
        job = store.update_job(job.id, status="succeeded", result=result)
        return job, result
    return run


def test_spec_session_with_question_and_continue(client, toy, agent_env):
    script = [{"pattern": r"Task: build", "reply": "Inspecting the files.", "calls": [
        {"name": "inspect_file", "args": {"file_id": toy.data}},
        {"name": "suggest_import", "args": {"file_id": toy.data, "title": "Toy", "dictionary": {
            "file_id": toy.dictionary, "code": "code", "name": "label", "driver": "drv"}}},
        {"name": "run_python", "args": {"code": "t = lib.read_table(files[%d])\nt.shape" % toy.data,
                                        "purpose": "look", "record": False}},
        {"name": "preview_import", "args": {"spec_id": 1}},
        {"name": "build_package", "args": {"spec_id": 1}},
        {"name": "finish", "args": {"summary": "Built the as-delivered package.",
                                    "question": "Is basevol a leakage column?"}}]}]
    job, result = agent_env({"task": "build packages from the toy table"}, script)
    assert result["stopped"] == "finished" and result["question"] == "Is basevol a leakage column?"
    assert len(result["package_ids"]) == 1 and result["session_id"] == f"dp-{job.id}"
    pkgs = {p["id"]: p for p in act(client, "list_packages", toy.id)}
    assert {pkgs[i]["status"] for i in result["package_ids"]} == {"draft"}
    assert {pkgs[i]["reproducible"] for i in result["package_ids"]} == {True}
    notice = job_summary(job)
    assert "Is basevol a leakage column?" in notice and f"continue_data_prep(job_id={job.id}" in notice
    # the notice carries each package's roles from the data (rehearsal 3: a cut summary was guessed at)
    facts = result["packages"][0]
    assert facts["id"] == result["package_ids"][0] and "kpi" in facts["roles"] and "media" in facts["roles"]
    assert f"Package facts: {facts['id']} " in notice and "never from memory" in notice
    view = act(client, "get_data_prep", toy.id, job_id=job.id)
    kinds_seen = {e["kind"] for e in view["transcript"]}
    assert {"user", "text", "call", "result", "python", "build", "finish"} <= kinds_seen
    assert view["steps_py"] == "" and not view["running"]  # the only Python step was record=False
    # continue the session with the user's answer
    script2 = [{"pattern": r"\[user answer\] yes", "calls": [
        {"name": "finish", "args": {"summary": "Noted: basevol stays excluded."}}]}]
    handle = act(client, "continue_data_prep", toy.id, job_id=job.id, answer="yes, leakage")
    payload = client.app.state.store.get_job(handle["job_id"]).payload
    assert payload == {"root_job_id": job.id, "answer": "yes, leakage"}
    job2, result2 = agent_env(payload, script2)
    assert result2["session_id"] == f"dp-{job.id}" and result2["summary"].startswith("Noted")
    view = act(client, "get_data_prep", toy.id, job_id=job2.id)
    assert [j["job_id"] for j in view["jobs"]][-1] == job2.id and view["package_ids"] == result["package_ids"]
    # the job continue_data_prep queued (never run by the FakeDispatcher) blocks another one
    r = client.post(f"/api/projects/{toy.id}/actions/continue_data_prep",
                    json={"job_id": job.id, "answer": "again"})
    assert r.status_code == 400 and "still running" in r.text


def test_python_reshape_session_is_reproducible(client, toy, agent_env):
    code = ("t = lib.read_table(files[%d])\n"
            "t = t.drop(columns=['store'])\n"
            "t.to_parquet('clean.parquet', index=False)\n"
            "t.shape") % toy.data
    script = [{"pattern": r"Task: reshape", "calls": [
        {"name": "run_python", "args": {"code": code, "purpose": "drop the constant store column"}},
        {"name": "suggest_import", "args": {"prep_output": "dp-<ROOT>/clean.parquet", "title": "Clean"}},
        {"name": "build_package", "args": {"spec_id": 1}},
        {"name": "finish", "args": {"summary": "Built from a cleaned table."}}]}]
    job, result = agent_env({"task": "reshape and build"}, script)
    assert result["stopped"] == "finished" and len(result["package_ids"]) == 1
    pkgs = {p["id"]: p for p in act(client, "list_packages", toy.id)}
    assert all(pkgs[i]["reproducible"] is True for i in result["package_ids"])
    view = act(client, "get_data_prep", toy.id, job_id=job.id)
    assert "# --- step 1: drop the constant store column" in view["steps_py"]
    py = [e for e in view["transcript"] if e["kind"] == "python"][0]
    assert py["result"]["ok"] and py["result"]["files"] == ["clean.parquet"]
    prep = (Path(client.app.state.store.packages_dir(toy.id)) / result["package_ids"][0] / "prep.py").read_text()
    assert "STEPS = " in prep and "replay(STEPS" in prep


def test_cancelled_job_stops(client, toy, agent_env):
    script = [{"pattern": r"Task:", "calls": [{"name": "inspect_file", "args": {"file_id": toy.data}},
                                             {"name": "finish", "args": {"summary": "never"}}]}]
    _, result = agent_env({"task": "anything"}, script, cancel=True)
    assert result["stopped"] == "cancelled" and result["summary"] == "cancelled by the user"


def test_start_data_prep_validates_files(client, toy):
    r = client.post(f"/api/projects/{toy.id}/actions/start_data_prep", json={"task": "x", "file_ids": [999]})
    assert r.status_code == 400 and "999" in r.text
    handle = act(client, "start_data_prep", toy.id, task="build", file_ids=[toy.data])
    job = client.app.state.store.get_job(handle["job_id"])
    assert job.kind == "data_prep" and job.lane == "agent"


def test_data_prep_notice_cuts_long_summaries_visibly():
    from meridian_app.store.models import JobOut
    summary = "\n".join(f"line {i}: " + "x" * 60 for i in range(60))  # about 4,000 characters
    job = JobOut(id=7, project_id="p", kind="data_prep", lane="cpu", status="succeeded", payload={},
                 created_at="t", created_by="agent",
                 result={"summary": summary, "session_id": "dp-7", "package_ids": ["pkg_a"],
                         "packages": [{"id": "pkg_a", "name": "POS", "variant": "as_delivered", "roles": {
                             "kpi": ["units"], "media": [f"m{i}" for i in range(34)],
                             "non_media": ["Base Price", "TPR"], "control": ["Dummy Y1"]}}]})
    notice = job_summary(job)
    assert "(summary cut: get_data_prep(job_id=7) has all of it)" in notice
    cut = notice.split("dp-7: ", 1)[1].split(" … (summary cut")[0]
    assert cut.endswith("x" * 60) and len(cut) <= 1500  # ends at a whole line
    assert "pkg_a 'POS' (as_delivered): kpi 1 (units); media 34; non_media 2 (Base Price, TPR); control 1 (Dummy Y1)." in notice


def test_pooled_only_spec_gets_a_note():
    from types import SimpleNamespace as NS

    from meridian_app.api.actions.prep import variant_notes
    split = NS(split_groups=[NS(total="t", parts=["a", "b"])], variables=[], variants=[NS(kind="pooled")])
    assert variant_notes(split) and "no as_delivered variant" in variant_notes(split)[0]
    assert variant_notes(NS(split_groups=split.split_groups, variables=[],
                            variants=[NS(kind="pooled"), NS(kind="as_delivered")])) == []
    flat = NS(split_groups=[], variables=[NS(role="media", period=None)], variants=[NS(kind="pooled")])
    assert variant_notes(flat) == []  # no year splits: pooled and as-delivered are the same
