"""Scripted LLM for tests and offline dev (MERIDIAN_APP_FAKE_LLM=1).

Rules match the latest user text (regex, first match wins). A rule can reply
with text, call tools one after another (one call per model step; the next
call is made once the previous function response is in), sleep first, and
summarize after the last function response. Without a matching rule the model
echoes the text. In streaming mode text arrives as partial chunks followed by
the aggregated final response, as BaseLlm.generate_content_async specifies.
"""
import asyncio
import json
import re
from typing import Any, AsyncGenerator

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import BaseModel, Field


class FakeCall(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)


class FakeRule(BaseModel):
    pattern: str  # re.search against the latest user text (case-insensitive)
    reply: str | None = None  # text sent before the first call (or alone)
    calls: list[FakeCall] = Field(default_factory=list)
    summary: str | None = None  # text after the last function response
    delay: float = 0.0  # seconds to sleep before each model step


def _last_user_text(contents: list[types.Content]) -> tuple[str, int]:
    """(text of the latest user text message, function responses after it)."""
    responses = 0
    for content in reversed(contents):
        parts = content.parts or []
        texts = [p.text for p in parts if p.text and not p.thought]
        if content.role == "user" and texts:
            return "\n".join(texts), responses
        responses += sum(1 for p in parts if p.function_response)
    return "", responses


def _last_function_response(contents: list[types.Content]) -> types.FunctionResponse | None:
    if not contents:
        return None
    for part in contents[-1].parts or []:
        if part.function_response:
            return part.function_response
    return None


class FakeLlm(BaseLlm):
    model: str = "fake-llm"
    rules: list[FakeRule] = Field(default_factory=list)
    chunk_size: int = 12
    requests: list[LlmRequest] = Field(default_factory=list, exclude=True)  # for assertions

    def add_rule(self, pattern: str, **kw) -> FakeRule:
        rule = FakeRule(pattern=pattern, **kw)
        self.rules.append(rule)
        return rule

    def _match(self, text: str) -> FakeRule | None:
        for rule in self.rules:
            if re.search(rule.pattern, text, re.IGNORECASE | re.DOTALL):
                return rule
        return None

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False
                                     ) -> AsyncGenerator[LlmResponse, None]:
        self.requests.append(llm_request)
        text, n_responses = _last_user_text(llm_request.contents)
        rule = self._match(text)
        if rule and rule.delay:
            await asyncio.sleep(rule.delay)
        last_response = _last_function_response(llm_request.contents)
        calls = rule.calls if rule else []
        if last_response is None:
            reply = rule.reply if rule else None
            if reply is None and not calls:
                reply = f"You said: {text}"
            call = calls[0] if calls else None
        elif n_responses < len(calls):
            reply, call = None, calls[n_responses]
        else:
            payload = json.dumps(last_response.response, default=str)[:300]
            reply = (rule.summary if rule and rule.summary else
                     f"{last_response.name} returned: {payload}")
            call = None

        if stream and reply:
            for i in range(0, len(reply), self.chunk_size):
                yield LlmResponse(content=types.Content(
                    role="model", parts=[types.Part(text=reply[i:i + self.chunk_size])]),
                    partial=True)
                await asyncio.sleep(0)
        parts = [types.Part(text=reply)] if reply else []
        if call:
            parts.append(types.Part(function_call=types.FunctionCall(name=call.name,
                                                                     args=call.args)))
        yield LlmResponse(content=types.Content(role="model", parts=parts), partial=False,
                          turn_complete=True)
