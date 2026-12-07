"""Chat REST routes; replies stream over the project's SSE events.

Mounted by api.main, which keeps the ChatManager at app.state.chat.
"""
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from meridian_app.agents.chat import ChatManager

router = APIRouter(prefix="/api/projects/{project_id}/chat", tags=["chat"])


class ChatIn(BaseModel):
    text: str


class ConfirmationIn(BaseModel):
    confirmed: bool
    comment: str | None = None
    payload: dict[str, Any] | None = None  # edits, e.g. {"args": {...}}


class QueuedOut(BaseModel):
    queued: bool
    position: int


class StopOut(BaseModel):
    stopped: bool
    turn_id: str | None = None


class StatusOut(BaseModel):
    busy: bool
    queued: int
    pending_confirmation: dict[str, Any] | None = None


def _chat(request: Request) -> ChatManager:
    chat = getattr(request.app.state, "chat", None)
    if chat is None:
        raise HTTPException(503, "chat is not available")
    return chat


async def _call(coro):
    try:
        return await coro
    except KeyError as e:
        raise HTTPException(404, str(e).strip("'\""))


@router.post("", response_model=QueuedOut, operation_id="chat_send")
async def post_message(project_id: str, body: ChatIn, request: Request):
    if not body.text.strip():
        raise HTTPException(400, "empty message")
    return await _call(_chat(request).submit_user(project_id, body.text))


@router.post("/stop", response_model=StopOut, operation_id="chat_stop")
async def stop(project_id: str, request: Request):
    return await _chat(request).stop(project_id)


@router.post("/confirmations/{function_call_id}", response_model=QueuedOut,
             operation_id="chat_confirm")
async def confirm(project_id: str, function_call_id: str, body: ConfirmationIn, request: Request):
    payload = dict(body.payload or {})
    if body.comment is not None:
        payload["comment"] = body.comment
    return await _call(_chat(request).resolve_confirmation(
        project_id, function_call_id, body.confirmed, payload or None))


@router.get("/history", operation_id="chat_history")
async def history(project_id: str, request: Request) -> list[dict[str, Any]]:
    return await _call(_chat(request).history(project_id))


@router.get("/status", response_model=StatusOut, operation_id="chat_status")
async def status(project_id: str, request: Request):
    return await _call(_chat(request).status(project_id))
