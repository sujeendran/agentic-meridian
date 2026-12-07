"""§3.0 interactivity contract, end to end through the HTTP app.

A real uvicorn server (in a thread, so its event loop is not the test's) runs
the full app: real Store, real Dispatcher with worker processes (sleep kinds,
fake fit), real ChatManager with the scripted FakeLlm. The test talks HTTP and
reads the project's SSE stream.
"""
import time

import pytest

from meridian_app.agents.fake_llm import FakeCall
from meridian_app.tests.helpers import make_synthetic_package
from meridian_app.tests.live_server import App, live_server


@pytest.fixture
def server(monkeypatch):
    with live_server(monkeypatch) as env:
        yield env


def _project(env: App, tmp_path) -> tuple[str, str]:
    """A project with a synthetic package and its default config -> (project id, config id)."""
    pid = env.action(None, "create_project", {"name": "interactivity"})["id"]
    pkg = make_synthetic_package(tmp_path)
    env.app.state.store.register_package(pid, pkg)
    cfg = env.action(pid, "create_config", {"package_id": pkg.meta.id, "name": "base"})
    return pid, cfg["id"]


def test_chat_answers_while_gpu_job_runs(server):
    env = server
    pid = env.action(None, "create_project", {"name": "a"})["id"]
    events = env.events(pid)
    gpu = env.submit(pid, "sleep_gpu", {"seconds": 10, "steps": 10})
    events.wait(lambda e: e["type"] == "job_progress" and e["job_id"] == gpu)
    t0 = time.time()
    assert env.chat(pid, "hello there") == {"queued": False, "position": 0}
    delta = events.wait(lambda e: e["type"] == "chat_delta")
    end = events.wait(lambda e: e["type"] == "chat_turn_end")
    assert time.time() - t0 < 5
    assert not end["cancelled"]
    assert "".join(e["text"] for e in events.of("chat_delta", turn_id=delta["turn_id"])
                   ).startswith("You said: hello there")
    assert env.job(pid, gpu)["status"] == "running"  # still going underneath
    env.action(pid, "cancel_job", {"job_id": gpu})


def test_rest_action_completes_while_agent_turn_streams(server, tmp_path):
    env = server
    pid, cid = _project(env, tmp_path)
    events = env.events(pid)
    env.llm.add_rule(r"think slowly", reply="Done thinking.", delay=4.0)
    env.chat(pid, "please think slowly")
    start = events.wait(lambda e: e["type"] == "chat_turn_start")
    t0 = time.time()
    child = env.action(pid, "update_config", {"config_id": cid, "name": "lag 4",
                                             "changes": {"max_lag": 4}})
    assert time.time() - t0 < 2
    assert child["parent_id"] == cid and child["body"]["max_lag"] == 4
    assert not events.of("chat_turn_end", turn_id=start["turn_id"])  # turn still in flight
    assert env.http.get(f"/api/projects/{pid}/chat/status").json()["busy"] is True
    end = events.wait(lambda e: e["type"] == "chat_turn_end")
    assert end["turn_id"] == start["turn_id"] and not end["cancelled"]


def test_stop_cancels_turn_and_queued_message_runs(server):
    env = server
    pid = env.action(None, "create_project", {"name": "c"})["id"]
    events = env.events(pid)
    env.llm.add_rule(r"long answer", reply="never sent", delay=20.0)
    env.chat(pid, "give me a long answer")
    first = events.wait(lambda e: e["type"] == "chat_turn_start")
    assert env.chat(pid, "second question") == {"queued": True, "position": 1}
    t0 = time.time()
    r = env.http.post(f"/api/projects/{pid}/chat/stop").json()
    assert r == {"stopped": True, "turn_id": first["turn_id"]}
    end1 = events.wait(lambda e: e["type"] == "chat_turn_end")
    assert end1["turn_id"] == first["turn_id"] and end1["cancelled"] is True
    second = events.wait(lambda e: e["type"] == "chat_turn_start" and
                         e["turn_id"] != first["turn_id"])
    end2 = events.wait(lambda e: e["type"] == "chat_turn_end" and e["turn_id"] == second["turn_id"])
    # well under the first reply's 20 s delay (headroom for parallel runs, pytest -n)
    assert not end2["cancelled"] and time.time() - t0 < 15
    text = "".join(e["text"] for e in events.of("chat_delta", turn_id=second["turn_id"]))
    assert text.startswith("You said: second question")
    assert not events.of("chat_delta", turn_id=first["turn_id"])
    history = env.http.get(f"/api/projects/{pid}/chat/history").json()
    texts = [m["text"] for m in history if m.get("text")]
    assert "give me a long answer" in texts and "second question" in texts


def test_cpu_job_completes_while_gpu_job_runs(server):
    env = server
    pid = env.action(None, "create_project", {"name": "d"})["id"]
    events = env.events(pid)
    gpu = env.submit(pid, "sleep_gpu", {"seconds": 10, "steps": 10})
    events.wait(lambda e: e["type"] == "job_progress" and e["job_id"] == gpu)
    cpu = env.submit(pid, "sleep_cpu", {"seconds": 0.5, "steps": 2})
    done = events.wait(lambda e: e["type"] == "job_finished" and e["job_id"] == cpu)
    assert done["status"] == "succeeded"
    assert env.job(pid, gpu)["status"] == "running"
    active = {j["id"] for j in env.action(pid, "list_jobs", {"active_only": True})}
    assert active == {gpu}
    env.action(pid, "cancel_job", {"job_id": gpu})
    end = events.wait(lambda e: e["type"] == "job_finished" and e["job_id"] == gpu)
    assert end["status"] == "cancelled"


def test_agent_first_fit_needs_approval_then_notice_turn(server, tmp_path):
    env = server
    pid, cid = _project(env, tmp_path)
    events = env.events(pid)
    env.llm.add_rule(r"^please fit", reply="Submitting the fit.",
                     calls=[FakeCall(name="submit_fit", args={"config_id": cid})],
                     summary="The fit is running in the background.")
    env.chat(pid, "please fit the base config")
    card = events.wait(lambda e: e["type"] == "chat_confirmation")
    assert card["tool"] == "submit_fit" and card["args"]["config_id"] == cid
    assert card["hint"]
    events.wait(lambda e: e["type"] == "chat_turn_end")
    assert env.action(pid, "list_runs") == []  # nothing runs before approval
    status = env.http.get(f"/api/projects/{pid}/chat/status").json()
    assert status["pending_confirmation"]["function_call_id"] == card["function_call_id"]

    n = len(events.items)
    r = env.http.post(f"/api/projects/{pid}/chat/confirmations/{card['function_call_id']}",
                      json={"confirmed": True})
    assert r.status_code == 200, r.text
    resume = events.wait(lambda e: e["type"] == "chat_turn_start", after=n)
    assert resume["source"] == "confirmation"
    result = events.wait(lambda e: e["type"] == "chat_tool_result" and e["name"] == "submit_fit",
                         after=n)
    job_id, run_id = result["response"]["job_id"], result["response"]["run_id"]
    assert job_id and run_id
    finished = events.wait(lambda e: e["type"] == "job_finished" and e["job_id"] == job_id)
    assert finished["status"] == "succeeded" and finished["run_id"] == run_id
    notice = events.wait(lambda e: e["type"] == "chat_turn_start" and e["source"] == "system")
    assert f"Job {job_id} (fit) succeeded" in notice["notice"]
    events.wait(lambda e: e["type"] == "chat_turn_end" and e["turn_id"] == notice["turn_id"])
    run = env.action(pid, "get_run", {"run_id": run_id})
    assert run["status"] == "succeeded" and run["scorecard"]["channels"]
    assert run["created_by"] == "agent"
    # The project now has a successful fit, so the agent's next fit is not gated.
    assert env.app.state.store.has_successful_fit(pid)
