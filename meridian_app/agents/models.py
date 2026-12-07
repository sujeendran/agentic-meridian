"""LLM selection per agent, from the environment.

    AGENT_<NAME>_PROVIDER  databricks (default) | litellm
    AGENT_<NAME>_MODEL     endpoint / proxy model name; defaults to
                           DATABRICKS_MODEL or LITELLM_MODEL
The summarizer (chat history compaction) and the prior proposer (priors) use
the coordinator's settings unless AGENT_<NAME>_PROVIDER/MODEL are set.
Credentials from meridian_app/.env (DATABRICKS_HOST/TOKEN,
LITELLM_API_BASE/KEY). MERIDIAN_APP_FAKE_LLM=1 returns the scripted FakeLlm;
MERIDIAN_APP_FAKE_RULES=<path.json> adds rules to it (a list of FakeRule
objects: pattern, reply, calls [{name, args}], summary, delay), so approval
cards and Stop can be tried end to end without a real model.
"""
import json
import os

from google.adk.models.base_llm import BaseLlm

from meridian_app.agents.fake_llm import FakeLlm, FakeRule


def fake_llm_enabled() -> bool:
    return os.environ.get("MERIDIAN_APP_FAKE_LLM") == "1"


def fake_rules() -> list[FakeRule]:
    """Extra FakeLlm rules from MERIDIAN_APP_FAKE_RULES (dev hook)."""
    path = os.environ.get("MERIDIAN_APP_FAKE_RULES")
    if not path:
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [FakeRule.model_validate(r) for r in (data.get("rules", []) if isinstance(data, dict)
                                                 else data)]


def llm_settings(agent_name: str) -> dict:
    """LiteLLM call settings for one agent: model, api_base, api_key (from the env)."""
    key = agent_name.upper()
    if key in ("SUMMARIZER", "PRIORS", "DATA_PREP", "MODELER") and not (os.environ.get(f"AGENT_{key}_PROVIDER")
                                                or os.environ.get(f"AGENT_{key}_MODEL")):
        key = "COORDINATOR"
    provider = os.environ.get(f"AGENT_{key}_PROVIDER", "litellm").lower()
    if provider == "databricks":
        host = os.environ.get("DATABRICKS_HOST", "").rstrip("/")
        token = os.environ.get("DATABRICKS_TOKEN", "")
        if not host or not token:
            raise RuntimeError("Set DATABRICKS_HOST and DATABRICKS_TOKEN (see .env.example).")
        endpoint = os.environ.get(f"AGENT_{key}_MODEL") or os.environ.get(
            "DATABRICKS_MODEL", "databricks-claude-sonnet-5-5")
        return dict(model=f"databricks/{endpoint}", api_base=f"{host}/serving-endpoints", api_key=token)
    if provider == "litellm":
        api_key = os.environ.get("LITELLM_API_KEY", "")
        if not api_key:
            raise RuntimeError("Set LITELLM_API_KEY (see .env.example).")
        name = os.environ.get(f"AGENT_{key}_MODEL") or os.environ.get("LITELLM_MODEL", "claude-sonnet-5")
        return dict(model=f"litellm_proxy/{name}",
                    api_base=os.environ.get("LITELLM_API_BASE", "http://127.0.0.1:4000"), api_key=api_key)
    raise RuntimeError(f"AGENT_{key}_PROVIDER must be databricks or litellm, not {provider!r}")


def model_for(agent_name: str) -> BaseLlm:
    """The model for one agent (coordinator, data_prep, summarizer, ...)."""
    if fake_llm_enabled():
        return FakeLlm(rules=fake_rules() if agent_name != "summarizer" else [])
    from google.adk.models.lite_llm import LiteLlm  # imports litellm; keep it lazy

    return LiteLlm(**llm_settings(agent_name), num_retries=3, timeout=120)
