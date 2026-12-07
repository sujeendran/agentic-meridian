"""The coordinator's instruction describes only what the app has (KNOWN_ISSUES C5)."""
import asyncio
from types import SimpleNamespace

from meridian_app.agents import coordinator
from meridian_app.api.registry import REGISTRY

MAX_STATIC_BYTES = 8 * 1024  # instruction without live state; it is sent on every turn
NOT_BUILT = ["benchmark library"]  # exports and reference compare: built in S6
VIEWS = ["Data", "Brief", "Model", "Runs", "Experiments", "Curves", "Optimize", "Jobs", "Settings"]


def static_instruction() -> str:
    return coordinator.INSTRUCTION.format(app=coordinator.app_section(), state="", user_actions="")


def test_instruction_lists_every_agent_visible_action():
    text = static_instruction()
    visible = [d.name for d in REGISTRY.values() if d.agent]
    assert visible
    assert [n for n in visible if n not in text] == []


def test_instruction_omits_hidden_actions():
    text = static_instruction()
    hidden = [d.name for d in REGISTRY.values() if not d.agent]
    assert hidden and [n for n in hidden if n in text] == []


def test_instruction_lists_views_and_not_built():
    text = static_instruction()
    for view in VIEWS:
        assert f"{view} (" in text or f"{view}," in text or f"{view})" in text, view
    for item in NOT_BUILT:
        assert item in text, item
    assert "isn't built yet" in text
    assert "Budget Allocation" not in text


def test_instruction_size_budget():
    size = len(static_instruction().encode())
    assert size <= MAX_STATIC_BYTES, size


def test_async_instruction_without_project_includes_app_section():
    ctx = SimpleNamespace(state={})
    text = asyncio.run(coordinator.instruction(ctx))
    assert "What the app has" in text and "(no project)" in text and "{" not in text.replace("{}", "")
