"""One structured LLM call outside ADK: force a tool call and return its arguments.

Used by io-lane jobs (e.g. LLMPriorSource). Settings come from
agents.models.llm_settings(agent_name). If the endpoint rejects a forced
tool_choice, the call is retried with tool_choice "auto"; if the model answers
in text, the first JSON object in it is used.
"""
import json
import logging
import re

from meridian_app.agents.models import llm_settings

log = logging.getLogger(__name__)


class LLMOutputError(RuntimeError):
    pass


def parse_json_text(text: str) -> dict:
    """The first top-level JSON object in `text` (markdown fences allowed)."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M)
    start = text.find("{")
    if start < 0:
        raise LLMOutputError("the model returned no JSON object")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            esc = ch == "\\" and not esc
            if ch == '"' and not esc:
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i + 1])
    raise LLMOutputError("the model's JSON object is incomplete")


def call_tool(agent_name: str, system: str, user: str, tool_name: str, schema: dict, *,
              description: str = "", max_tokens: int = 8000, timeout: float = 120) -> dict:
    """Ask the model to call `tool_name`; return the call's arguments as a dict."""
    import litellm  # lazy: heavy import

    tool = {"type": "function", "function": {"name": tool_name, "description": description or tool_name,
                                             "parameters": schema}}
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    common = dict(**llm_settings(agent_name), messages=messages, tools=[tool], max_tokens=max_tokens,
                  timeout=timeout, num_retries=2)
    try:
        resp = litellm.completion(**common, tool_choice={"type": "function", "function": {"name": tool_name}})
    except litellm.BadRequestError as e:
        log.warning("forced tool_choice rejected (%s); retrying with auto", e)
        resp = litellm.completion(**common, tool_choice="auto")
    msg = resp.choices[0].message
    for call in getattr(msg, "tool_calls", None) or []:
        if call.function.name == tool_name:
            args = call.function.arguments
            return json.loads(args) if isinstance(args, str) else dict(args)
    if msg.content:
        return parse_json_text(msg.content)
    raise LLMOutputError("the model returned neither a tool call nor text")
