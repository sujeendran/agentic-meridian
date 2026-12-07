"""Endpoint schema smoke test (ENHANCEMENT_PLAN §S1): the REAL coordinator LLM.

Opt-in: MERIDIAN_APP_LLM_SMOKE=1 plus credentials in meridian_app/.env. One tiny
turn through the live app sends every generated tool declaration to the
endpoint and needs 2+ sequential tool calls. No jobs, no fits.

    MERIDIAN_APP_LLM_SMOKE=1 pytest meridian_app/tests/test_llm_smoke.py -s
"""
import os

import pytest

from meridian_app import settings  # noqa: F401  loads meridian_app/.env
from meridian_app.agents.tools import declarations
from meridian_app.tests.live_server import live_server

pytestmark = pytest.mark.skipif(
    os.environ.get("MERIDIAN_APP_LLM_SMOKE") != "1",
    reason="real-LLM smoke test; set MERIDIAN_APP_LLM_SMOKE=1")


def test_real_llm_accepts_schemas_and_chains_tool_calls(monkeypatch):
    monkeypatch.setenv("MERIDIAN_APP_FAKE_LLM", "0")
    with live_server(monkeypatch) as env:
        pid = env.action(None, "create_project", {"name": "llm smoke"})["id"]
        events = env.events(pid)
        env.chat(pid, "Smoke test. First call list_recipes. After it returns, call "
                      "get_project_state. Then answer in one short sentence: how many "
                      "recipes exist and how many packages the project has.")
        end = events.wait(lambda e: e["type"] == "chat_turn_end", timeout=180)
        errors = events.of("chat_error")
        calls = [e["name"] for e in events.of("chat_tool_call", turn_id=end["turn_id"])]
        results = events.of("chat_tool_result", turn_id=end["turn_id"])
        text = "".join(e["text"] for e in events.of("chat_delta", turn_id=end["turn_id"]))
        n_tools = len(declarations())
        print(f"\nmodel={env.llm.model} tools_sent={n_tools} calls={calls}\nreply={text[:400]}")
        assert not errors, errors
        assert not end["cancelled"]
        assert len(calls) >= 2 and "list_recipes" in calls and "get_project_state" in calls
        assert all((r["response"] or {}).get("status") != "error" for r in results), results
        assert text.strip()
