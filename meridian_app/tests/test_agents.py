"""Agents layer: generated tools, chat queue, stop, confirmations, sessions (fake LLM)."""
import asyncio
import json
import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from google.adk.events import Event
from google.genai import types
from pydantic import BaseModel, Field

from meridian_app import settings
from meridian_app.agents import chat as chat_mod
from meridian_app.agents.chat import CONFIRM, STOPPED_TEXT, ChatManager, job_summary
from meridian_app.agents.coordinator import build_root_agent
from meridian_app.agents.fake_llm import FakeCall, FakeLlm
from meridian_app.agents.models import model_for
from meridian_app.agents.router import router
from meridian_app.agents.tools import agent_tools, bind_services, call_action, declarations
from meridian_app.api.registry import REGISTRY, ActionError, JobHandle, action
from meridian_app.core.config import ParamPrior
from meridian_app.events import EventBus
from meridian_app.store import Store
from meridian_app.store.models import JobOut

# ------------------------------------------------------------------ dummy actions


class EchoIn(BaseModel):
    x: int = Field(description="number to double")
    label: str = "a"


class EchoOut(BaseModel):
    doubled: int
    label: str


class PriorsIn(BaseModel):
    config_id: str
    priors: list[ParamPrior] = Field(default_factory=list)
    replace: bool = False


class OkOut(BaseModel):
    ok: bool = True
    n: int = 0


class ListIn(BaseModel):
    n: int


class Row(BaseModel):
    i: int


class JobIn(BaseModel):
    seconds: float = 1.0


class GatedIn(BaseModel):
    value: int


GATED_CALLS: list[int] = []
GATED_CONFIRMED: list[bool] = []  # ActionContext.confirmed seen by t_gated
SLOW_RELEASE = threading.Event()


def _always(ctx, inp) -> bool:
    """Test gate: always ask."""
    return True


def _register():
    @action(name="t_echo")
    def t_echo(ctx, inp: EchoIn) -> EchoOut:
        """Double a number (test action)."""
        return EchoOut(doubled=2 * inp.x, label=inp.label)

    @action(name="t_set_priors")
    def t_set_priors(ctx, inp: PriorsIn) -> OkOut:
        """Set priors on a config (test action with nested models)."""
        return OkOut(n=len(inp.priors))

    @action(name="t_list")
    def t_list(ctx, inp: ListIn) -> list[Row]:
        """List n rows (test action)."""
        return [Row(i=i) for i in range(inp.n)]

    @action(name="t_fail")
    def t_fail(ctx, inp: ListIn) -> OkOut:
        """Fail (test action)."""
        if inp.n == 0:
            raise ActionError("n must be positive")
        raise RuntimeError("boom")

    @action(name="t_job", mode="job")
    def t_job(ctx, inp: JobIn) -> JobHandle:
        """Start a background job (test action)."""
        job = ctx.dispatcher.submit(ctx.require_project(), "sleep_cpu", {"seconds": inp.seconds},
                                    actor=ctx.actor)
        return JobHandle(job_id=job.id, kind=job.kind, status=job.status)

    @action(name="t_gated", gated=_always)
    def t_gated(ctx, inp: GatedIn) -> OkOut:
        """Do something that needs approval (test action)."""
        GATED_CALLS.append(inp.value)
        GATED_CONFIRMED.append(ctx.confirmed)
        ctx.changed("project", ctx.project_id)
        return OkOut(n=inp.value)

    @action(name="t_slow")
    def t_slow(ctx) -> OkOut:
        """Block until released (test action)."""
        SLOW_RELEASE.wait(10)
        return OkOut()

    @action(name="t_hidden", agent=False)
    def t_hidden(ctx) -> OkOut:
        """Not for the agent."""
        return OkOut()


DUMMIES = ("t_echo", "t_set_priors", "t_list", "t_fail", "t_job", "t_gated", "t_slow", "t_hidden")


@pytest.fixture(autouse=True)
def dummy_actions():
    for name in DUMMIES:
        REGISTRY.pop(name, None)
    _register()
    GATED_CALLS.clear()
    GATED_CONFIRMED.clear()
    SLOW_RELEASE.clear()
    yield
    SLOW_RELEASE.set()
    for name in DUMMIES:
        REGISTRY.pop(name, None)


class FakeDispatcher:
    def __init__(self, store: Store):
        self.store = store

    def submit(self, project_id, kind, payload, *, actor, run_id=None) -> JobOut:
        return self.store.create_job(project_id, kind, "cpu", payload, actor=actor, run_id=run_id)

    def cancel(self, job_id):
        return self.store.update_job(job_id, status="cancelled")

    def wait_sync(self, job_id, timeout):
        return self.store.get_job(job_id)


# ------------------------------------------------------------------ fixtures / helpers


@pytest.fixture
def store():
    return Store(settings.db_path(), settings.projects_dir())


@pytest.fixture
def bus(store):
    bus = EventBus()
    bus.persist_hook = store.add_event
    return bus


@pytest.fixture
def project(store):
    return store.create_project("Test", client="c", brand="b").id


@pytest.fixture
async def env(store, bus, project):
    """(chat, fake llm, event queue, project id) with a live bus on this test's loop."""
    bus.bind()
    chat = ChatManager(store, bus, FakeDispatcher(store), agent=build_root_agent())
    queue = bus.subscribe(project)
    yield chat, chat.agent.model, queue, project
    await chat.shutdown()


async def collect(queue: asyncio.Queue, until, timeout: float = 10.0) -> list[dict]:
    """Events from the queue up to and including the first one matching `until`."""
    events = []
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"timed out; got {[e['type'] for e in events]}")
        event = await asyncio.wait_for(queue.get(), remaining)
        events.append(event)
        if until(event):
            return events


def turn_ends(n: int):
    seen = []

    def pred(event):
        if event["type"] == "chat_turn_end":
            seen.append(event)
        return len(seen) >= n
    return pred


def of(events, type_):
    return [e for e in events if e["type"] == type_]


def assert_no_dangling(contents: list[types.Content]):
    calls, answered = set(), set()
    for content in contents:
        for part in content.parts or []:
            if part.function_call:
                calls.add(part.function_call.id or part.function_call.name)
            if part.function_response:
                answered.add(part.function_response.id or part.function_response.name)
    assert calls <= answered, f"dangling calls {calls - answered}"


# ------------------------------------------------------------------ tools


def test_declarations_flat_without_refs():
    decls = {d["name"]: d for d in declarations()}
    assert "t_hidden" not in decls
    assert {"t_echo", "t_set_priors", "t_job", "t_gated"} <= set(decls)
    text = json.dumps(list(decls.values()))
    assert "$ref" not in text and "$defs" not in text
    echo = decls["t_echo"]["parameters_json_schema"]
    assert set(echo["properties"]) == {"x", "label"}
    assert echo["required"] == ["x"]
    assert echo["properties"]["x"]["type"] == "integer"
    assert echo["properties"]["x"]["description"] == "number to double"
    assert echo["properties"]["label"]["default"] == "a"
    item = decls["t_set_priors"]["parameters_json_schema"]["properties"]["priors"]["items"]
    assert "lognormal" in item["properties"]["family"]["enum"]
    assert item["properties"]["variable"]["nullable"] is True
    assert "Background job" in decls["t_job"]["description"]
    assert "approval" in decls["t_gated"]["description"]
    assert all(len(d.get("description", "")) <= 1024 for d in decls.values())
    assert "parameters_json_schema" not in decls.get("t_slow", {})  # no input, no params


def test_every_registered_action_has_endpoint_safe_schema():
    try:
        import meridian_app.api.actions  # noqa: F401  real actions, if importable
    except Exception:  # being written concurrently; check what is registered
        pass
    tools = agent_tools()
    decls = declarations(tools)
    assert len(decls) == len(tools) == sum(1 for d in REGISTRY.values() if d.agent)
    for decl in decls:
        dumped = json.dumps(decl)
        assert "$ref" not in dumped and "$defs" not in dumped, decl["name"]
        assert len(decl.get("description", "")) <= 1024, decl["name"]


def test_call_action_caps_lists_and_reports_errors(store, bus, project):
    bind_services(store, FakeDispatcher(store), bus)
    out = call_action("t_list", {"n": 120}, project)
    assert len(out["items"]) == 51 and out["items"][-1] == {"truncated": 70}
    assert call_action("t_fail", {"n": 0}, project) == {"status": "error",
                                                       "error": "n must be positive"}
    err = call_action("t_fail", {"n": 1}, project)
    assert err["status"] == "error" and err["error"].startswith("RuntimeError")
    assert call_action("t_echo", {"x": "nope"}, project)["status"] == "error"
    job = call_action("t_job", {"seconds": 2}, project)
    assert job["status"] == "queued" and store.get_job(job["job_id"]).created_by == "agent"


def test_model_for(monkeypatch):
    assert isinstance(model_for("coordinator"), FakeLlm)
    monkeypatch.setenv("MERIDIAN_APP_FAKE_LLM", "0")
    monkeypatch.setenv("AGENT_DATA_PREP_PROVIDER", "litellm")
    monkeypatch.setenv("AGENT_DATA_PREP_MODEL", "my-model")
    monkeypatch.setenv("LITELLM_API_KEY", "k")
    llm = model_for("data_prep")
    assert llm.model == "litellm_proxy/my-model"
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    with pytest.raises(RuntimeError):
        model_for("coordinator")


# ------------------------------------------------------------------ chat turns


async def test_turn_streams_chat_events(env, store):
    chat, llm, queue, pid = env
    llm.add_rule("double", reply="Doubling now.", calls=[FakeCall(name="t_echo", args={"x": 21})])
    assert await chat.submit_user(pid, "please double 21") == {"queued": False, "position": 0}
    events = await collect(queue, turn_ends(1))
    types_ = [e["type"] for e in events]
    for t in ("chat_user_message", "chat_turn_start", "chat_delta", "chat_tool_call",
              "chat_tool_result", "chat_turn_end"):
        assert t in types_, t
    assert types_.index("chat_turn_start") < types_.index("chat_tool_call") < types_.index(
        "chat_tool_result") < types_.index("chat_turn_end")
    turn_id = of(events, "chat_turn_start")[0]["turn_id"]
    assert all(e["turn_id"] == turn_id for e in events if e["type"].startswith("chat_")
               and e["type"] != "chat_queued")
    call, result = of(events, "chat_tool_call")[0], of(events, "chat_tool_result")[0]
    assert call["name"] == "t_echo" and call["args"] == {"x": 21}
    assert result["id"] == call["id"] and result["response"] == {"doubled": 42, "label": "a"}
    text = "".join(e["text"] for e in of(events, "chat_delta"))
    assert "Doubling now." in text and "doubled" in text
    assert of(events, "chat_turn_end")[0]["cancelled"] is False
    # the agent's call is on the timeline, tagged with its actor
    acts = [e for e in store.list_events(pid) if e.type == "action"]
    assert acts[0].actor == "agent" and acts[0].data["name"] == "t_echo"
    # the instruction carries live state
    system = llm.requests[0].config.system_instruction
    assert pid in str(system) and "[system]" in str(system) and "unavailable" not in str(system)


async def test_instruction_lists_recent_user_actions(env, store, bus):
    chat, llm, queue, pid = env
    await chat.submit_user(pid, "hi")
    await collect(queue, turn_ends(1))
    from meridian_app.api.registry import ActionContext, invoke
    ctx = ActionContext(actor="user", store=store, dispatcher=None, bus=bus, project_id=pid)
    await asyncio.to_thread(invoke, "t_echo", ctx, {"x": 5, "label": "from-ui"})
    await chat.submit_user(pid, "what did I do?")
    await collect(queue, turn_ends(1))
    first, second = (str(r.config.system_instruction) for r in llm.requests[:2])
    assert "from-ui" not in first and "t_echo" in second and "from-ui" in second


async def test_user_messages_jump_ahead_of_coalesced_notices(env):
    chat, llm, queue, pid = env
    llm.add_rule("slow", delay=0.8, reply="slow done")
    await chat.submit_user(pid, "slow first")
    await collect(queue, lambda e: e["type"] == "chat_turn_start")
    chat.notify_system(pid, "[system] Job 1 (sleep_cpu) succeeded.")
    await asyncio.to_thread(chat.notify_system, pid, "Job 2 (sleep_cpu) succeeded.")  # off-loop
    await asyncio.sleep(0.05)
    queued = await chat.submit_user(pid, "hello")
    assert queued["queued"] is True and queued["position"] >= 1
    events = await collect(queue, turn_ends(3))
    starts = of(events, "chat_turn_start")
    assert [s["source"] for s in starts] == ["user", "system"]  # after the in-flight one
    assert "Job 1" in starts[1]["notice"] and "Job 2" in starts[1]["notice"]
    assert {e["source"] for e in of(events, "chat_queued")} == {"user", "system"}
    texts = [r.contents[-1].parts[0].text for r in llm.requests]
    assert texts[1] == "hello"
    assert texts[2].startswith("[system] 2 updates") and texts[2].count("\n- ") == 2
    assert len(llm.requests) == 3  # two notices became one turn


async def test_stop_cancels_turn_and_next_message_runs(env):
    chat, llm, queue, pid = env
    llm.add_rule("slow", delay=30, reply="never")
    t0 = time.monotonic()
    await chat.submit_user(pid, "slow please")
    await collect(queue, lambda e: e["type"] == "chat_turn_start")
    await chat.submit_user(pid, "after the stop")
    assert (await chat.stop(pid))["stopped"] is True
    events = await collect(queue, turn_ends(2))
    ends = of(events, "chat_turn_end")
    assert ends[0]["cancelled"] is True and ends[1]["cancelled"] is False
    assert "You said: after the stop" in "".join(e["text"] for e in of(events, "chat_delta"))
    assert time.monotonic() - t0 < 10
    assert (await chat.stop(pid))["stopped"] is False
    assert_no_dangling(llm.requests[-1].contents)
    history = await chat.history(pid)
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant"]
    assert history[1]["text"] == STOPPED_TEXT


async def test_stop_during_tool_leaves_no_dangling_call(env):
    chat, llm, queue, pid = env
    llm.add_rule("block", reply="Working on it.", calls=[FakeCall(name="t_slow")])
    await chat.submit_user(pid, "block now")
    await collect(queue, lambda e: e["type"] == "chat_delta")
    await asyncio.sleep(0.3)  # the tool is running in its thread
    await chat.stop(pid)
    await collect(queue, lambda e: e["type"] == "chat_turn_end")
    SLOW_RELEASE.set()
    await chat.submit_user(pid, "and now?")
    events = await collect(queue, turn_ends(1))
    assert of(events, "chat_error") == []
    assert_no_dangling(llm.requests[-1].contents)


async def test_repair_answers_dangling_function_call(env):
    chat, llm, queue, pid = env
    session = await chat._session(pid)
    await chat.session_service.append_event(session, Event(
        invocation_id="inv1", author="user",
        content=types.Content(role="user", parts=[types.Part(text="double 2")])))
    await chat.session_service.append_event(session, Event(
        invocation_id="inv1", author="meridian_copilot",
        content=types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
            id="fc-1", name="t_echo", args={"x": 2}))])))
    await chat._repair(chat._project_nowait(pid), chat_mod._Item("user"), time.time())
    session = await chat._session(pid)
    responses = [p.function_response for e in session.events for p in e.content.parts
                 if p.function_response]
    assert [(r.id, r.response["status"]) for r in responses] == [("fc-1", "error")]
    await chat.submit_user(pid, "next")
    await collect(queue, turn_ends(1))
    assert_no_dangling(llm.requests[-1].contents)


# ------------------------------------------------------------------ confirmations


async def _confirmation(chat, llm, queue, pid, value=5) -> dict:
    llm.add_rule("gate", reply="Asking first.", calls=[FakeCall(name="t_gated",
                                                                args={"value": value})])
    await chat.submit_user(pid, "gate it")
    events = await collect(queue, turn_ends(1))
    cards = of(events, "chat_confirmation")
    assert len(cards) == 1 and of(events, "chat_tool_result") == []  # placeholder not shown
    return cards[0]


async def test_confirmation_approve_runs_with_edits(env, store):
    chat, llm, queue, pid = env
    card = await _confirmation(chat, llm, queue, pid)
    assert card["tool"] == "t_gated" and card["args"] == {"value": 5}
    assert card["hint"].startswith("Approve t_gated?") and "Test gate" in card["hint"]
    assert GATED_CALLS == []
    status = await chat.status(pid)
    assert status["pending_confirmation"]["function_call_id"] == card["function_call_id"]
    await chat.resolve_confirmation(pid, card["function_call_id"], True, {"args": {"value": 7}})
    events = await collect(queue, turn_ends(1))
    assert of(events, "chat_turn_start")[0]["source"] == "confirmation"
    assert GATED_CALLS == [7] and GATED_CONFIRMED == [True]  # the action knows the user approved
    assert of(events, "chat_tool_result")[0]["response"] == {"ok": True, "n": 7}
    assert (await chat.status(pid))["pending_confirmation"] is None
    with pytest.raises(KeyError):
        await chat.resolve_confirmation(pid, card["function_call_id"], True)
    history = await chat.history(pid)
    assert [m for m in history if m["role"] == "confirmation"][0]["status"] == "approved"


async def test_confirmation_deny_does_not_run(env):
    chat, llm, queue, pid = env
    card = await _confirmation(chat, llm, queue, pid)
    await chat.resolve_confirmation(pid, card["function_call_id"], False, {"comment": "not yet"})
    events = await collect(queue, turn_ends(1))
    assert GATED_CALLS == []
    response = of(events, "chat_tool_result")[0]["response"]
    assert response["status"] == "rejected" and response["comment"] == "not yet"


async def test_typing_while_pending_denies_with_comment_and_holds_notices(env):
    chat, llm, queue, pid = env
    await _confirmation(chat, llm, queue, pid)
    chat.notify_system(pid, "Job 9 (sleep_cpu) succeeded.")
    await asyncio.sleep(0.3)
    assert (await chat.status(pid))["busy"] is False  # the notice waits for the card
    await chat.submit_user(pid, "no, use 3 instead")
    events = await collect(queue, turn_ends(2))
    starts = of(events, "chat_turn_start")
    assert [s["source"] for s in starts] == ["confirmation", "system"]
    assert of(events, "chat_user_message")[0]["text"] == "no, use 3 instead"
    rejected = of(events, "chat_tool_result")[0]
    assert rejected["name"] == "t_gated" and rejected["response"]["comment"] == "no, use 3 instead"
    assert GATED_CALLS == []
    sent = llm.requests[1].contents
    assert not any(p.function_response and p.function_response.name == CONFIRM
                   for c in sent for p in c.parts)


# ------------------------------------------------------------------ persistence / hooks


async def test_sessions_and_pending_confirmations_survive_restart(env, store, bus):
    chat, llm, queue, pid = env
    await chat.submit_user(pid, "remember me")
    await collect(queue, turn_ends(1))
    card = await _confirmation(chat, llm, queue, pid, value=4)
    await chat.shutdown()

    chat2 = ChatManager(store, bus, FakeDispatcher(store), agent=build_root_agent())
    try:
        history = await chat2.history(pid)
        assert history[0] == {**history[0], "role": "user", "text": "remember me"}
        assert history[1]["role"] == "assistant" and "remember me" in history[1]["text"]
        assert history[-1]["role"] == "confirmation" and history[-1]["status"] == "pending"
        status = await chat2.status(pid)
        assert status["pending_confirmation"]["function_call_id"] == card["function_call_id"]
        await chat2.resolve_confirmation(pid, card["function_call_id"], True)
        await collect(queue, turn_ends(1))
        assert GATED_CALLS == [4]
        llm2 = chat2.agent.model
        assert any(p.text == "remember me" for c in llm2.requests[0].contents for p in c.parts)
    finally:
        await chat2.shutdown()


async def test_unknown_project_is_keyerror(env):
    chat = env[0]
    with pytest.raises(KeyError):
        await chat.submit_user("prj_missing", "hi")


async def test_on_job_finished_notifies_agent(env, store):
    chat, llm, queue, pid = env
    job = store.create_job(pid, "fit", "gpu", {}, actor="user")
    job = store.update_job(job.id, status="succeeded", result={"scorecard": {
        "fit": [{"eval_set": "all", "r2": 0.91, "mape": 0.05}],
        "convergence": {"max_rhat": 1.04}}})
    chat.on_job_finished(job)
    events = await collect(queue, turn_ends(1))
    notice = of(events, "chat_turn_start")[0]["notice"]
    assert f"Job {job.id} (fit) succeeded" in notice and "R² 0.910" in notice
    failed = job.model_copy(update={"status": "failed", "kind": "stage0",
                                    "error": {"type": "ValueError", "message": "bad knots"}})
    assert job_summary(failed).endswith("ValueError: bad knots")
    stage0 = job.model_copy(update={"kind": "stage0", "result": {
        "ok": False, "config_id": "cfg_1", "errors": ["x"], "warnings": []}})
    assert "stage-0 NOT ok, 1 errors" in job_summary(stage0)
    # the fitted shares and the run's warnings travel with the notice (not stage-0's prior shares)
    rich = job.model_copy(update={"result": {"scorecard": {
        "fit": [{"eval_set": "all", "r2": 0.856, "mape": 0.056}], "convergence": {"max_rhat": 1.006},
        "contributions": {"baseline_pct": 69.0, "media_pct": 9.1, "non_media_pct": 21.9, "organic_pct": 0.0},
        "warnings": ["LINEAR TV_Year 1: 24% of its fitted ROAS lies below its prior's 90% range"]}}})
    text = job_summary(rich)
    assert "fitted shares: baseline 69%, media 9%, non-media 22%" in text and "organic" not in text
    assert "Warnings (1): LINEAR TV_Year 1: 24% of its fitted ROAS" in text


async def test_router(env):
    chat, llm, queue, pid = env
    app = FastAPI()
    app.include_router(router)
    app.state.chat = chat
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.post(f"/api/projects/{pid}/chat", json={"text": "hi there"})
        assert r.status_code == 200 and r.json() == {"queued": False, "position": 0}
        await collect(queue, turn_ends(1))
        r = await client.get(f"/api/projects/{pid}/chat/status")
        assert r.json() == {"busy": False, "queued": 0, "pending_confirmation": None}
        r = await client.get(f"/api/projects/{pid}/chat/history")
        assert [m["role"] for m in r.json()] == ["user", "assistant"]
        r = await client.post(f"/api/projects/{pid}/chat/confirmations/nope",
                              json={"confirmed": True})
        assert r.status_code == 404
        r = await client.post(f"/api/projects/{pid}/chat/stop")
        assert r.json()["stopped"] is False
        r = await client.post("/api/projects/prj_missing/chat", json={"text": "x"})
        assert r.status_code == 404


async def test_concurrent_first_requests_create_one_session(tmp_path):
    """Page load fires history + status together; both must succeed (no AlreadyExistsError)."""
    import asyncio

    from meridian_app.agents.chat import ChatManager
    from meridian_app.events import EventBus
    from meridian_app.store import Store

    bus = EventBus()
    bus.bind()
    store = Store(tmp_path / "app.db", tmp_path / "projects")
    project = store.create_project("race")
    chat = ChatManager(store, bus, None, sessions_url=f"sqlite+aiosqlite:///{tmp_path / 's.db'}")
    try:
        results = await asyncio.gather(chat.history(project.id), chat.status(project.id),
                                       chat.history(project.id))
        assert len(results) == 3
    finally:
        await chat.shutdown()
