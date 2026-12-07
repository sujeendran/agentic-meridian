"""Regression tests for the agent-chat review fixes (fake LLM; no fits, no GPU)."""
import asyncio
import json
import shutil
import subprocess
import textwrap
import threading
import time
from pathlib import Path

import pytest
from google.adk.events import Event
from google.genai import types
from pydantic import BaseModel

from meridian_app.agents import chat as chat_mod
from meridian_app.agents import tools as tools_mod
from meridian_app.agents.chat import CONFIRM, ChatManager
from meridian_app.agents.coordinator import build_root_agent
from meridian_app.agents.fake_llm import FakeCall, FakeLlm
from meridian_app.agents.models import model_for
from meridian_app.agents.tools import bind_services, call_action
from meridian_app.api.registry import REGISTRY, action
from meridian_app.tests.test_agents import (GATED_CALLS, FakeDispatcher, OkOut,  # noqa: F401
                                            _confirmation, bus, collect, dummy_actions, env, of,
                                            project, store, turn_ends)

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"

# ------------------------------------------------------------------ a slow action with a side effect

SIDE: list[str] = []
RELEASE = threading.Event()


class SideIn(BaseModel):
    tag: str
    seconds: float = 0.0  # sleep this long, unless 0 = wait for RELEASE


@pytest.fixture(autouse=True)
def side_action():
    REGISTRY.pop("fx_side", None)

    @action(name="fx_side")
    def fx_side(ctx, inp: SideIn) -> OkOut:
        """Slow action with a side effect (test action)."""
        if inp.seconds:
            time.sleep(inp.seconds)
        else:
            RELEASE.wait(10)
        SIDE.append(inp.tag)
        return OkOut(n=len(SIDE))

    SIDE.clear()
    RELEASE.clear()
    yield
    RELEASE.set()
    REGISTRY.pop("fx_side", None)


def _session_responses(session) -> list[dict]:
    return [p.function_response.response for e in session.events
            for p in (e.content.parts if e.content else []) if p.function_response]


# ------------------------------------------------------------------ (1) queued message vs a new card


async def test_message_queued_before_card_waits_and_does_not_deny_it(env):
    chat, llm, queue, pid = env
    llm.add_rule("gate", delay=0.5, reply="Asking first.",
                 calls=[FakeCall(name="t_gated", args={"value": 5})])
    await chat.submit_user(pid, "gate it")
    await collect(queue, lambda e: e["type"] == "chat_turn_start")
    await chat.submit_user(pid, "what is adstock?")  # no card exists yet
    events = await collect(queue, turn_ends(1))
    card = of(events, "chat_confirmation")[0]
    await asyncio.sleep(0.4)
    status = await chat.status(pid)
    assert status["busy"] is False and status["queued"] == 1  # the question waits
    assert status["pending_confirmation"]["function_call_id"] == card["function_call_id"]

    await chat.resolve_confirmation(pid, card["function_call_id"], True)
    events = await collect(queue, turn_ends(2))
    resolved = of(events, "chat_confirmation_resolved")
    assert resolved == [{**resolved[0], "function_call_id": card["function_call_id"],
                         "confirmed": True}]
    assert [s["source"] for s in of(events, "chat_turn_start")] == ["confirmation", "user"]
    assert GATED_CALLS == [5]
    assert of(events, "chat_tool_result")[0]["response"] == {"ok": True, "n": 5}
    assert "You said: what is adstock?" in "".join(e["text"] for e in of(events, "chat_delta"))


async def test_typed_denial_publishes_resolution(env):
    chat, llm, queue, pid = env
    card = await _confirmation(chat, llm, queue, pid)
    await chat.submit_user(pid, "no, use 3 instead")
    events = await collect(queue, turn_ends(1))
    assert [(e["function_call_id"], e["confirmed"]) for e in
            of(events, "chat_confirmation_resolved")] == [(card["function_call_id"], False)]
    assert GATED_CALLS == []


# ------------------------------------------------------------------ (2) stop vs a running action


async def test_stop_records_real_result_when_action_finishes_within_grace(env):
    chat, llm, queue, pid = env
    llm.add_rule("side", reply="On it.",
                 calls=[FakeCall(name="fx_side", args={"tag": "made", "seconds": 0.8})])
    await chat.submit_user(pid, "side effect")
    call = (await collect(queue, lambda e: e["type"] == "chat_tool_call"))[-1]
    await asyncio.sleep(0.2)
    await chat.stop(pid)
    events = await collect(queue, lambda e: e["type"] == "chat_turn_end")
    assert SIDE == ["made"]
    responses = _session_responses(await chat._session(pid))
    assert responses[-1] == {"ok": True, "n": 1}  # the real result, not "Cancelled"
    result = of(events, "chat_tool_result")[0]
    assert result["id"] == call["id"] and result["turn_id"] == call["turn_id"]
    assert result["response"] == {"ok": True, "n": 1}
    assert of(events, "chat_turn_end")[0]["cancelled"] is True


async def test_stop_says_action_may_still_complete_when_still_running(env, monkeypatch):
    chat, llm, queue, pid = env
    monkeypatch.setattr(chat_mod, "STOP_GRACE", 0.3)
    llm.add_rule("side", reply="On it.", calls=[FakeCall(name="fx_side", args={"tag": "late"})])
    await chat.submit_user(pid, "side effect")
    await collect(queue, lambda e: e["type"] == "chat_tool_call")
    await asyncio.sleep(0.2)
    await chat.stop(pid)
    events = await collect(queue, lambda e: e["type"] == "chat_turn_end")
    error = _session_responses(await chat._session(pid))[-1]["error"]
    assert "may still complete" in error and "before retrying" in error
    assert "may still complete" in of(events, "chat_tool_result")[0]["response"]["error"]
    RELEASE.set()
    await asyncio.sleep(0.3)
    assert SIDE == ["late"]
    await chat.submit_user(pid, "and now?")
    events = await collect(queue, turn_ends(1))
    assert of(events, "chat_error") == []


# ------------------------------------------------------------------ (3) result under the original turn


async def test_resumed_tool_result_uses_the_turn_that_showed_the_call(env):
    chat, llm, queue, pid = env
    llm.add_rule("gate", reply="Asking first.", calls=[FakeCall(name="t_gated", args={"value": 5})])
    await chat.submit_user(pid, "gate it")
    ev1 = await collect(queue, turn_ends(1))
    call, card = of(ev1, "chat_tool_call")[0], of(ev1, "chat_confirmation")[0]
    await chat.resolve_confirmation(pid, card["function_call_id"], True)
    ev2 = await collect(queue, turn_ends(1))
    result = of(ev2, "chat_tool_result")[0]
    assert result["id"] == call["id"] and result["turn_id"] == call["turn_id"]
    assert of(ev2, "chat_turn_start")[0]["turn_id"] != call["turn_id"]


# ------------------------------------------------------------------ (4) typed denial in history


async def test_typed_denial_text_is_in_history(env):
    chat, llm, queue, pid = env
    await _confirmation(chat, llm, queue, pid)
    await chat.submit_user(pid, "no, use 3 instead")
    await collect(queue, turn_ends(1))
    history = await chat.history(pid)
    roles = [(m["role"], m.get("text")) for m in history]
    assert ("user", "no, use 3 instead") in roles
    i = roles.index(("user", "no, use 3 instead"))
    assert history[i - 1]["role"] == "confirmation" and history[i - 1]["status"] == "denied"
    # a button denial's comment is not shown as a user message
    card = await _confirmation(chat, llm, queue, pid)
    await chat.resolve_confirmation(pid, card["function_call_id"], False, {"comment": "nope"})
    await collect(queue, turn_ends(1))
    assert not any(m["role"] == "user" and m.get("text") == "nope" for m in await chat.history(pid))


# ------------------------------------------------------------------ (5) approval comment reaches the model


async def test_approval_comment_reaches_the_model(env):
    chat, llm, queue, pid = env
    card = await _confirmation(chat, llm, queue, pid)
    await chat.resolve_confirmation(pid, card["function_call_id"], True,
                                    {"comment": "use the full preset next time"})
    events = await collect(queue, turn_ends(1))
    response = of(events, "chat_tool_result")[0]["response"]
    assert response == {"ok": True, "n": 5, "user_comment": "use the full preset next time"}
    assert "full preset" in str(llm.requests[-1].contents)


# ------------------------------------------------------------------ (6) edits replace the arguments


async def test_approve_with_edits_replaces_arguments(env):
    chat, llm, queue, pid = env
    card = await _confirmation(chat, llm, queue, pid, value=5)
    await chat.resolve_confirmation(pid, card["function_call_id"], True, {"args": {}})
    events = await collect(queue, turn_ends(1))
    assert GATED_CALLS == []  # the removed required argument is not put back
    response = of(events, "chat_tool_result")[0]["response"]
    assert response["status"] == "error" and "value" in response["error"]


async def test_approve_with_unknown_edited_argument_is_an_error(env):
    chat, llm, queue, pid = env
    card = await _confirmation(chat, llm, queue, pid, value=5)
    await chat.resolve_confirmation(pid, card["function_call_id"], True,
                                    {"args": {"value": 2, "valeu": 3}})
    events = await collect(queue, turn_ends(1))
    assert GATED_CALLS == []
    assert "unknown argument(s) valeu" in of(events, "chat_tool_result")[0]["response"]["error"]


# ------------------------------------------------------------------ (7) unknown tool arguments


async def test_unknown_tool_argument_returns_error(env):
    chat, llm, queue, pid = env
    llm.add_rule("typo", calls=[FakeCall(name="t_echo", args={"x": 2, "lable": "b"})])
    await chat.submit_user(pid, "typo please")
    events = await collect(queue, turn_ends(1))
    response = of(events, "chat_tool_result")[0]["response"]
    assert response["status"] == "error"
    assert response["error"].startswith("unknown argument(s) lable for t_echo")
    assert "label" in response["error"] and "x" in response["error"]


async def test_unknown_argument_on_gated_tool_errors_without_a_card(env):
    chat, llm, queue, pid = env
    llm.add_rule("gate", calls=[FakeCall(name="t_gated", args={"value": 1, "force": True})])
    await chat.submit_user(pid, "gate it")
    events = await collect(queue, turn_ends(1))
    assert of(events, "chat_confirmation") == []
    assert "unknown argument(s) force" in of(events, "chat_tool_result")[0]["response"]["error"]
    assert GATED_CALLS == []


# ------------------------------------------------------------------ (8) bounded history


def test_large_tool_results_are_capped_by_size(store, bus, project):
    bind_services(store, FakeDispatcher(store), bus)
    out = call_action("t_echo", {"x": 1, "label": "y" * 50_000}, project)
    assert out["truncated"] is True and out["bytes"] > tools_mod.MAX_RESULT_BYTES
    assert len(json.dumps(out)) < tools_mod.MAX_RESULT_BYTES + 1_000
    assert out["partial_json"].startswith('{"doubled":2')
    small = call_action("t_echo", {"x": 1}, project)
    assert small == {"doubled": 2, "label": "a"}


async def test_compaction_is_on_by_default(env, monkeypatch):
    chat = env[0]
    monkeypatch.delenv("AGENT_SUMMARIZER_MODEL", raising=False)
    config = chat.runner.app.events_compaction_config
    assert config is not None and isinstance(config.summarizer, chat_mod._SafeSummarizer)
    assert config.compaction_interval and config.compaction_interval > 0


async def test_failing_summarizer_does_not_fail_the_turn():
    class Boom(FakeLlm):
        async def generate_content_async(self, llm_request, stream=False):
            raise RuntimeError("summarizer down")
            yield  # pragma: no cover

    summarizer = chat_mod._SafeSummarizer(llm=Boom())
    event = Event(invocation_id="i", author="user",
                  content=types.Content(role="user", parts=[types.Part(text="hi")]))
    assert await summarizer.maybe_summarize_events(events=[event]) is None


def test_summarizer_falls_back_to_the_coordinator_model(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_FAKE_LLM", "0")
    monkeypatch.delenv("AGENT_SUMMARIZER_MODEL", raising=False)
    monkeypatch.delenv("AGENT_SUMMARIZER_PROVIDER", raising=False)
    monkeypatch.setenv("AGENT_COORDINATOR_PROVIDER", "litellm")
    monkeypatch.setenv("AGENT_COORDINATOR_MODEL", "coord-model")
    monkeypatch.setenv("LITELLM_API_KEY", "k")
    assert model_for("summarizer").model == "litellm_proxy/coord-model"
    monkeypatch.setenv("AGENT_SUMMARIZER_PROVIDER", "litellm")
    monkeypatch.setenv("AGENT_SUMMARIZER_MODEL", "small-model")
    assert model_for("summarizer").model == "litellm_proxy/small-model"


# ------------------------------------------------------------------ step separator + fake rules hook


async def test_text_from_consecutive_model_steps_is_separated(env):
    chat, llm, queue, pid = env
    p = chat._project_nowait(pid)
    p.step = {"closed": False, "text": False}
    for text in ("First step.", "Second step."):
        chat._publish_event(p, "t1", Event(invocation_id="i", author="meridian_copilot", content=
                                           types.Content(role="model", parts=[types.Part(text=text)])),
                            streamed=False)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    assert "".join(e["text"] for e in of(events, "chat_delta")) == "First step.\n\nSecond step."


async def test_streamed_turn_with_tool_matches_history_text(env):
    chat, llm, queue, pid = env
    llm.add_rule("double", reply="Doubling now.", calls=[FakeCall(name="t_echo", args={"x": 21})],
                 summary="Done: 42.")
    await chat.submit_user(pid, "please double 21")
    events = await collect(queue, turn_ends(1))
    live = "".join(e["text"] for e in of(events, "chat_delta"))
    assert live == "Doubling now.\n\nDone: 42."
    assert [m for m in await chat.history(pid) if m["role"] == "assistant"][0]["text"] == live


def test_fake_rules_file_adds_rules(tmp_path, monkeypatch):
    rules = [{"pattern": "approve me", "reply": "Asking.", "delay": 0.1,
              "calls": [{"name": "submit_fit", "args": {"config_id": "cfg_1"}}]}]
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(rules))
    monkeypatch.setenv("MERIDIAN_APP_FAKE_RULES", str(path))
    llm = model_for("coordinator")
    assert isinstance(llm, FakeLlm) and llm.rules[0].calls[0].name == "submit_fit"
    assert llm.rules[0].delay == 0.1
    path.write_text(json.dumps({"rules": rules}))
    assert model_for("coordinator").rules[0].pattern == "approve me"
    assert model_for("summarizer").rules == []


# ------------------------------------------------------------------ ChatDock reducer (node)


def _reducer_harness(tmp_path: Path) -> Path:
    """ChatDock.tsx's pure reducer, transpiled with the frontend's own TypeScript."""
    node = shutil.which("node")
    ts = FRONTEND / "node_modules" / "typescript" / "lib" / "typescript.js"
    if not node or not ts.exists():
        pytest.skip("node or frontend/node_modules/typescript not available")
    src = (FRONTEND / "src" / "views" / "ChatDock.tsx").read_text()
    body = src[src.index("type Seg"):src.index("export function ChatDock")]
    (tmp_path / "chatdock.ts").write_text(body + "\nexport { reducer };\n")
    (tmp_path / "build.cjs").write_text(textwrap.dedent(f"""
        const ts = require({json.dumps(str(ts))});
        const fs = require("fs");
        const out = ts.transpileModule(fs.readFileSync(process.argv[2], "utf8"),
          {{ compilerOptions: {{ module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2023 }} }});
        fs.writeFileSync(process.argv[3], out.outputText);
    """))
    subprocess.run([node, str(tmp_path / "build.cjs"), str(tmp_path / "chatdock.ts"),
                    str(tmp_path / "chatdock.mjs")], check=True)
    return tmp_path / "chatdock.mjs"


def _run_reducer(tmp_path: Path, actions: list[dict], initial: dict | None = None) -> dict:
    module = _reducer_harness(tmp_path)
    script = tmp_path / "run.mjs"
    script.write_text(textwrap.dedent(f"""
        import {{ reducer }} from {json.dumps(module.as_uri())};
        let s = {json.dumps(initial or {"items": [], "buffer": [], "busy": False, "turnId": None,
                                         "queue": [], "resyncing": False})};
        for (const a of {json.dumps(actions)}) s = reducer(s, a);
        console.log(JSON.stringify(s));
    """).replace("False", "false").replace("None", "null"))
    out = subprocess.run([shutil.which("node"), str(script)], check=True, capture_output=True,
                         text=True)
    return json.loads(out.stdout)


def _ev(**e) -> dict:
    return {"type": "event", "e": e}


def test_chatdock_resumed_result_and_resolution_update_the_original_card(tmp_path):
    s = _run_reducer(tmp_path, [
        _ev(type="chat_turn_start", turn_id="A", source="user"),
        _ev(type="chat_tool_call", turn_id="A", id="c1", name="t_gated", args={"value": 5}),
        _ev(type="chat_confirmation", turn_id="A", function_call_id="f1", tool="t_gated",
            args={"value": 5}, hint=""),
        _ev(type="chat_turn_end", turn_id="A", cancelled=False),
        _ev(type="chat_confirmation_resolved", function_call_id="f1", confirmed=True),
        _ev(type="chat_turn_start", turn_id="B", source="confirmation"),
        _ev(type="chat_tool_result", turn_id="B", id="c1", name="t_gated", response={"ok": True}),
        _ev(type="chat_turn_end", turn_id="B", cancelled=False),
    ])
    assistants = [it for it in s["items"] if it["kind"] == "assistant"]
    tool = assistants[0]["segs"][0]
    assert assistants[0]["turnId"] == "A" and tool["done"] is True and tool["response"] == {"ok": True}
    card = next(it for it in s["items"] if it["kind"] == "confirmation")
    assert card["status"] == "approved"


def test_chatdock_cancelled_turn_marks_open_tool_cards(tmp_path):
    s = _run_reducer(tmp_path, [
        _ev(type="chat_turn_start", turn_id="A", source="user"),
        _ev(type="chat_tool_call", turn_id="A", id="c1", name="fx_side", args={}),
        _ev(type="chat_turn_end", turn_id="A", cancelled=True),
    ])
    seg = s["items"][0]["segs"][0]
    assert seg["done"] is False and seg["cancelled"] is True and s["busy"] is False


def test_chatdock_resync_replaces_stale_state(tmp_path):
    history = [{"role": "user", "text": "hi"},
               {"role": "assistant", "text": "done", "tool_calls": []},
               {"role": "confirmation", "function_call_id": "f9", "tool": "t_gated", "args": {},
                "hint": "", "status": "pending"}]
    s = _run_reducer(tmp_path, [
        _ev(type="chat_turn_start", turn_id="A", source="user"),
        _ev(type="chat_queued", text="later", source="user"),
        _ev(type="chat_delta", turn_id="A", text="partial"),
        # stream drops; chat_turn_end for A is lost; reconnect -> hello -> resync
        {"type": "resync"},
        _ev(type="chat_turn_start", turn_id="C", source="system"),
        _ev(type="chat_delta", turn_id="C", text="buffered"),
        {"type": "history", "messages": history},
    ])
    assert s["busy"] is True and s["turnId"] == "C"  # only the buffered, post-hello turn
    assert s["queue"] == [] and s["resyncing"] is False and s["buffer"] == []
    kinds = [it["kind"] for it in s["items"]]
    assert kinds == ["user", "assistant", "confirmation", "assistant"]
    assert s["items"][2]["status"] == "pending"
    assert s["items"][3]["segs"] == [{"type": "text", "text": "buffered"}]
    # without the buffered turn: the stuck "thinking..." is cleared
    s2 = _run_reducer(tmp_path, [
        _ev(type="chat_turn_start", turn_id="A", source="user"),
        {"type": "resync"},
        {"type": "history", "messages": history},
        {"type": "status", "busy": False, "queued": 0},
    ])
    assert s2["busy"] is False and s2["turnId"] is None
