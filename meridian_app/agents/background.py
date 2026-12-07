"""Shared plumbing for background agent jobs (data prep, modeler).

A background agent runs in an agent-lane thread with its own event loop, ADK app and
session. Its job object records a transcript (JSON lines the UI shows) and counts tool
calls; `drive` runs one message through the runner and stops on finish, cancel or budget.

A job object needs: `record(kind, **data)`, `ctx` (JobContext: progress, cancelled),
`finished` (set by the agent's finish tool) and `calls` (tool calls so far).
"""
import json
import time
from pathlib import Path
from typing import Any, Callable

from google.genai import types

from meridian_app.agents.tools import cap

USER_ID = "user"


class TranscriptJob:
    """Base for a job's shared state: a transcript file plus the finish/call bookkeeping."""

    def __init__(self, ctx, transcript: Path):
        self.ctx = ctx
        self.transcript = Path(transcript)
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        self.finished: dict | None = None
        self.calls = 0

    def record(self, kind: str, **data):
        entry = {"t": round(time.time(), 3), "job_id": self.ctx.job_id, "kind": kind, **data}
        with self.transcript.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")


def event_lines(job, event, quiet: tuple[str, ...] = ()) -> list[str]:
    """Record an event's text, calls and results in the transcript; return progress lines.
    Tools in `quiet` record themselves (their calls and results are not recorded here)."""
    lines = []
    for part in (event.content.parts if event.content and event.content.parts else []):
        if part.text and event.author != "user" and not getattr(part, "thought", False):
            job.record("text", text=part.text)
        if part.function_call:
            fc = part.function_call
            args = dict(fc.args or {})
            if fc.name not in quiet:
                job.record("call", tool=fc.name, args=cap(args))
            lines.append(f"{fc.name}" + (f": {args.get('purpose')}" if args.get("purpose") else ""))
        if part.function_response:
            fr = part.function_response
            resp = fr.response or {}
            if fr.name not in quiet:
                job.record("result", tool=fr.name, result=cap(resp))
            if isinstance(resp, dict) and resp.get("error"):
                lines.append(f"{fr.name}: error: {str(resp['error'])[:120]}")
    return lines


async def drive(job, runner, *, session_id: str, message: str, max_calls: int, deadline: float,
                lines_for: Callable[[Any, Any], list[str]] = event_lines) -> str:
    """Run one user message; returns why it stopped: finished | cancelled | budget | done."""
    content = types.Content(role="user", parts=[types.Part(text=message)])
    agen = runner.run_async(user_id=USER_ID, session_id=session_id, new_message=content)
    try:
        async for event in agen:
            parts = event.content.parts if event.content and event.content.parts else []
            responses_only = bool(parts) and all(p.function_response for p in parts)
            if job.finished and not responses_only:
                return "finished"  # the model's next turn after finish: stop before it acts
            for line in lines_for(job, event):
                job.ctx.progress("step", line)
            job.calls += sum(1 for p in parts if p.function_call)
            if job.ctx.cancelled.is_set():
                return "cancelled"
            if job.calls >= max_calls or time.monotonic() > deadline:
                return "budget"
    finally:
        await agen.aclose()
    return "finished" if job.finished else "done"


def read_transcript(workdir: Path, limit: int | None = None) -> list[dict[str, Any]]:
    path = Path(workdir) / "transcript.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return rows[-limit:] if limit else rows
