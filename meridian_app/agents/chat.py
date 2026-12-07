"""Chat turns: one ADK session and one turn queue per project.

Each project has a worker task that runs turns one at a time. User messages
and confirmation resumes go ahead of [system] notices; queued notices are
coalesced into one message. A turn streams chat_* events to the project's bus
(docs/S1_SPEC.md §Events). Stop cancels the in-flight turn; the next queued
message then runs.

Confirmations (ADK 2.10 flows/llm_flows/tools/_confirmation.py): a gated tool
makes ADK emit an `adk_request_confirmation` function call (long-running) and
the invocation ends. We publish chat_confirmation and record it as pending. A
resume is a user message holding FunctionResponse(id=<that call's id>,
name="adk_request_confirmation", response={"confirmed", "payload"}); ADK then
re-runs the original call with tool_context.tool_confirmation set. While a
confirmation is pending, notices wait. Text the user typed while a card was
pending denies that card with payload={"comment": text, "typed": True}; a
message sent before the card existed waits until the card is resolved.
Resolving a card publishes chat_confirmation_resolved. A tool result is
published under the turn that showed the call (the resume turn re-runs it).

History stays bounded: ADK event compaction is always on (the summarizer is
AGENT_SUMMARIZER_* or else the coordinator's model) and tool results are
capped in size (tools.MAX_RESULT_BYTES).
"""
import asyncio
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from google.adk.agents import BaseAgent
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps.app import App, EventsCompactionConfig  # (not exported by google.adk.apps)
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService, Session
from google.genai import types

from meridian_app import settings
from meridian_app.agents.tools import bind_services, confirmation_hint, settle
from meridian_app.api.registry import REGISTRY
from meridian_app.events import EventBus
from meridian_app.store.models import JobOut

log = logging.getLogger(__name__)

APP_NAME = "meridian_app"
USER_ID = "user"  # single-user app; sessions are keyed by project
CONFIRM = "adk_request_confirmation"
STOPPED_TEXT = "[stopped by the user]"
STOP_GRACE = 5.0  # seconds a stop waits for a running action to finish
CANCELLED_ERROR = "Cancelled: the user stopped this turn."
INTERRUPTED_ERROR = ("Interrupted: the user stopped this turn while the action was running; it may "
                     "still complete. Check the current state (e.g. list_jobs, list_configs) "
                     "before retrying.")

Source = Literal["user", "system", "confirmation"]


@dataclass
class _Item:
    source: Source
    text: str = ""  # message text (user/system) or the user's typed denial
    responses: list[types.FunctionResponse] = field(default_factory=list)
    denies: tuple[str, ...] = ()  # cards pending when the user sent this message


@dataclass
class _Project:
    id: str
    urgent: deque = field(default_factory=deque)  # user messages + confirmation resumes
    notices: list[str] = field(default_factory=list)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task | None = None
    current: asyncio.Task | None = None
    turn_id: str | None = None
    pending: dict[str, dict] | None = None  # function_call_id -> card; None = not loaded
    checked: bool = False  # project exists in the store
    session_lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # get-or-create of the ADK session
    call_turns: dict[str, str] = field(default_factory=dict)  # tool call id -> turn that showed it
    step: dict = field(default_factory=dict)  # current turn: {"closed": bool, "text": bool}


class _SafeSummarizer(LlmEventSummarizer):
    """Compaction is best effort: a failing summarizer must not fail the turn."""

    async def maybe_summarize_events(self, *, events):
        try:
            return await super().maybe_summarize_events(events=events)
        except Exception:
            log.exception("chat history compaction failed; keeping the full history")
            return None


def _coalesce(notices: list[str]) -> str:
    if len(notices) == 1:
        return notices[0]
    lines = "\n".join(f"- {n.removeprefix('[system]').strip()}" for n in notices)
    return f"[system] {len(notices)} updates:\n{lines}"


def _parts(event: Event) -> list[types.Part]:
    return list(event.content.parts or []) if event.content else []


def _card(fc: types.FunctionCall) -> dict:
    args = fc.args or {}
    original = args.get("originalFunctionCall") or {}
    confirmation = args.get("toolConfirmation") or {}
    name = original.get("name")
    return {"function_call_id": fc.id, "tool": name, "args": original.get("args") or {},
            "hint": confirmation_hint(name) if name in REGISTRY else confirmation.get("hint", "")}


class ChatManager:
    def __init__(self, store, bus: EventBus, dispatcher, *, agent: BaseAgent | None = None,
                 sessions_url: str | None = None):
        self.store, self.bus, self.dispatcher = store, bus, dispatcher
        bind_services(store, dispatcher, bus)
        # A busy timeout: under load a concurrent session write must wait, not fail
        # with "database is locked".
        self.session_service = DatabaseSessionService(
            sessions_url or f"sqlite+aiosqlite:///{settings.sessions_db_path()}",
            connect_args={"timeout": 30})
        self._agent = agent
        self._runner: Runner | None = None
        self._projects: dict[str, _Project] = {}
        self._run_config = RunConfig(streaming_mode=StreamingMode.SSE)
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    # ------------------------------------------------------------ setup

    @property
    def agent(self) -> BaseAgent:
        if self._agent is None:
            from meridian_app.agents.coordinator import build_root_agent
            self._agent = build_root_agent()
        return self._agent

    @property
    def runner(self) -> Runner:
        if self._runner is None:
            from meridian_app.agents.models import model_for
            compaction = EventsCompactionConfig(
                summarizer=_SafeSummarizer(llm=model_for("summarizer")),
                compaction_interval=10, overlap_size=2)
            app = App(name=APP_NAME, root_agent=self.agent, events_compaction_config=compaction)
            self._runner = Runner(app=app, session_service=self.session_service)
        return self._runner

    async def shutdown(self):
        for p in self._projects.values():
            for task in (p.current, p.worker):
                if task and not task.done():
                    task.cancel()
        await asyncio.gather(*(t for p in self._projects.values() for t in (p.current, p.worker)
                               if t), return_exceptions=True)
        await self.session_service.close()

    def _publish(self, pid: str, type: str, actor: str = "agent", **data):
        self.bus.publish(pid, type, actor=actor, **data)

    def _project_nowait(self, pid: str) -> _Project:
        p = self._projects.get(pid)
        if p is None:
            p = self._projects[pid] = _Project(id=pid)
        return p

    async def _project(self, pid: str) -> _Project:
        """The project's chat state; KeyError if the project doesn't exist."""
        self._loop = asyncio.get_running_loop()
        p = self._project_nowait(pid)
        if not p.checked:
            await asyncio.to_thread(self.store.get_project, pid)
            p.checked = True
        await self._load_pending(p)
        return p

    async def _session(self, pid: str) -> Session:
        # Concurrent first requests (e.g. history + status on page load) would
        # both try to create the session; serialize get-or-create per project.
        async with self._project_nowait(pid).session_lock:
            session = await self.session_service.get_session(app_name=APP_NAME, user_id=USER_ID,
                                                             session_id=pid)
            if session is None:
                session = await self.session_service.create_session(
                    app_name=APP_NAME, user_id=USER_ID, session_id=pid, state={"project_id": pid})
            return session

    async def _load_pending(self, p: _Project):
        """Pending confirmations from the session (survives a restart)."""
        if p.pending is not None:
            return
        session = await self._session(p.id)
        cards, answered = {}, set()
        for event in session.events:
            for part in _parts(event):
                if part.function_call and part.function_call.name == CONFIRM:
                    cards[part.function_call.id] = _card(part.function_call)
                if (part.function_response and part.function_response.name == CONFIRM
                        and event.author == "user"):
                    answered.add(part.function_response.id)
        if p.pending is None:  # another coroutine may have loaded it meanwhile
            p.pending = {k: v for k, v in cards.items() if k not in answered}

    # ------------------------------------------------------------ public API

    async def submit_user(self, pid: str, text: str) -> dict:
        p = await self._project(pid)
        p.urgent.append(_Item("user", text=text, denies=tuple(p.pending)))
        return self._queued(p, text, "user", len(p.urgent) - 1)

    def notify_system(self, pid: str, text: str):
        """Queue a [system] notice (thread-safe; never blocks)."""
        if not text.startswith("[system]"):
            text = f"[system] {text}"
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self._loop is None or running is self._loop):
            self._loop = running
            self._add_notice(pid, text)
        elif self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._add_notice, pid, text)
        else:
            log.warning("chat notice dropped (no event loop): %s", text)

    def _add_notice(self, pid: str, text: str):
        p = self._project_nowait(pid)
        p.notices.append(text)
        self._queued(p, text, "system", len(p.urgent) + len(p.notices) - 1)

    async def resolve_confirmation(self, pid: str, function_call_id: str, confirmed: bool,
                                   payload: Any = None) -> dict:
        """Approve or deny a pending confirmation; KeyError if it isn't pending."""
        p = await self._project(pid)
        if function_call_id not in p.pending:
            raise KeyError(f"no pending confirmation {function_call_id!r}")
        p.pending.pop(function_call_id)
        self._publish(pid, "chat_confirmation_resolved", actor="user",
                      function_call_id=function_call_id, confirmed=confirmed)
        response = types.FunctionResponse(id=function_call_id, name=CONFIRM,
                                          response={"confirmed": confirmed, "payload": payload})
        p.urgent.appendleft(_Item("confirmation", responses=[response]))
        return self._queued(p, "approved" if confirmed else "denied", "confirmation", 0)

    async def stop(self, pid: str) -> dict:
        """Cancel the in-flight turn (the worker then publishes chat_turn_end cancelled)."""
        p = self._projects.get(pid)
        if p is None or p.current is None or p.current.done():
            return {"stopped": False}
        p.current.cancel()
        return {"stopped": True, "turn_id": p.turn_id}

    async def status(self, pid: str) -> dict:
        p = await self._project(pid)
        busy = p.current is not None and not p.current.done()
        pending = next(iter(p.pending.values()), None)
        return {"busy": busy, "queued": len(p.urgent) + len(p.notices),
                "pending_confirmation": pending}

    async def history(self, pid: str) -> list[dict]:
        """Simplified messages: user/system text, assistant text with tool calls, cards."""
        p = await self._project(pid)
        session = await self._session(pid)
        messages: list[dict] = []
        calls: dict[str, dict] = {}
        cards: dict[str, dict] = {}
        assistant: dict | None = None

        def current(msg: dict | None, event: Event) -> dict:
            """The assistant message for this invocation (one per turn)."""
            if msg is not None and msg["invocation_id"] == event.invocation_id:
                return msg
            msg = {"role": "assistant", "text": "", "tool_calls": [],
                   "invocation_id": event.invocation_id, "ts": event.timestamp}
            messages.append(msg)
            return msg

        for event in session.events:
            parts = _parts(event)
            if event.author == "user":
                assistant = None
                for part in parts:
                    fr = part.function_response
                    if fr and fr.name == CONFIRM and fr.id in cards:
                        answer = fr.response or {}
                        cards[fr.id]["status"] = "approved" if answer.get("confirmed") else "denied"
                        cards[fr.id]["payload"] = answer.get("payload")
                text = "".join(part.text for part in parts if part.text)
                if not text:  # a message typed on a pending card was sent as its denial
                    text = next((fr.response["payload"]["comment"] for fr in
                                 (part.function_response for part in parts)
                                 if fr and fr.name == CONFIRM and _typed(fr.response)), "")
                if text:
                    role = "system" if text.startswith("[system]") else "user"
                    messages.append({"role": role, "text": text, "ts": event.timestamp})
                continue
            for part in parts:
                if part.text and not part.thought:
                    assistant = current(assistant, event)
                    assistant["text"] += ("\n\n" if assistant["text"] else "") + part.text
                fc = part.function_call
                if fc and fc.name == CONFIRM:
                    card = {"role": "confirmation", **_card(fc), "ts": event.timestamp,
                            "status": "pending" if fc.id in p.pending else "expired"}
                    cards[fc.id] = card
                    messages.append(card)
                elif fc:
                    assistant = current(assistant, event)
                    call = {"id": fc.id, "name": fc.name, "args": fc.args or {}, "response": None}
                    calls[fc.id] = call
                    assistant["tool_calls"].append(call)
                fr = part.function_response
                if fr and fr.id in calls:
                    calls[fr.id]["response"] = fr.response
        return messages

    def on_job_finished(self, job: JobOut):
        """Dispatcher hook: a one-line [system] notice for the agent.

        UI-internal jobs (e.g. chart series) finish silently: an agent turn per
        chart load would be noise and cost.
        """
        if job.kind in SILENT_JOB_KINDS and job.status == "succeeded":
            return
        if job.kind == "export_run" and job.status == "succeeded" and job.created_by != "agent":
            return  # the user started it in the UI, which shows the download link
        if (job.payload or {}).get("experiment_id") is not None and not _experiment_notice(job):
            return  # the experiment engine handles its own jobs; one notice when it ends
        self.notify_system(job.project_id, job_summary(job))

    # ------------------------------------------------------------ queue

    def _queued(self, p: _Project, text: str, source: Source, index: int) -> dict:
        busy = p.current is not None and not p.current.done()
        blocked = source == "system" and bool(p.pending)
        position = index + (1 if busy else 0)
        if position > 0 or blocked:
            self._publish(p.id, "chat_queued", actor="user" if source != "system" else "system",
                          text=text, source=source, position=position)
        self._kick(p)
        return {"queued": position > 0 or blocked, "position": position}

    def _kick(self, p: _Project):
        if p.worker is None or p.worker.done():
            p.worker = asyncio.get_running_loop().create_task(self._worker(p))
        p.wake.set()

    def _next(self, p: _Project) -> _Item | None:
        for i, item in enumerate(p.urgent):
            if item.source == "user" and p.pending:
                targets = [fc_id for fc_id in item.denies if fc_id in p.pending]
                if not targets:
                    continue  # sent before the card existed: wait until it is resolved
                del p.urgent[i]  # typed on a pending card = deny it
                for fc_id in targets:
                    p.pending.pop(fc_id)
                    self._publish(p.id, "chat_confirmation_resolved", actor="user",
                                  function_call_id=fc_id, confirmed=False)
                responses = [types.FunctionResponse(
                    id=fc_id, name=CONFIRM,
                    response={"confirmed": False,
                              "payload": {"comment": item.text, "typed": True}})
                    for fc_id in targets]
                return _Item("confirmation", text=item.text, responses=responses)
            del p.urgent[i]
            return item
        if p.notices and not p.pending:
            text = _coalesce(p.notices)
            p.notices.clear()
            return _Item("system", text=text)
        return None

    async def _worker(self, p: _Project):
        await self._load_pending(p)
        while True:
            item = self._next(p)
            if item is None:
                p.wake.clear()
                await p.wake.wait()
                continue
            turn_id = uuid.uuid4().hex[:12]
            p.turn_id, started = turn_id, time.time()
            p.current = asyncio.get_running_loop().create_task(self._run_turn(p, item, turn_id))
            try:
                await p.current
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # the worker itself is shutting down
                try:
                    await self._repair(p, item, started, turn_id)
                except Exception:
                    log.exception("session repair after stop failed")
                self._publish(p.id, "chat_turn_end", turn_id=turn_id, cancelled=True)
            except Exception:
                log.exception("chat turn crashed")
            finally:
                p.current = None

    # ------------------------------------------------------------ turns

    async def _run_turn(self, p: _Project, item: _Item, turn_id: str):
        if item.source != "system" and item.text:
            self._publish(p.id, "chat_user_message", actor="user", text=item.text, turn_id=turn_id)
        start = {"notice": item.text.removeprefix("[system]").strip()} if item.source == "system" else {}
        self._publish(p.id, "chat_turn_start", turn_id=turn_id, source=item.source, **start)
        p.step = {"closed": False, "text": False}
        if item.responses:
            parts = [types.Part(function_response=r) for r in item.responses]
        else:
            parts = [types.Part(text=item.text)]
        message = types.Content(role="user", parts=parts)
        try:
            await self._session(p.id)  # created on first use
            streamed = False  # partial chunks already sent for the current message
            async for event in self.runner.run_async(user_id=USER_ID, session_id=p.id,
                                                     new_message=message,
                                                     run_config=self._run_config):
                self._publish_event(p, turn_id, event, streamed)
                streamed = bool(event.partial)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("agent turn failed")
            self._publish(p.id, "chat_error", turn_id=turn_id, message=f"Agent error: {e}")
        self._publish(p.id, "chat_turn_end", turn_id=turn_id, cancelled=False)

    def _publish_event(self, p: _Project, turn_id: str, event: Event, streamed: bool):
        """Turn one ADK event into chat_* events."""
        if event.error_message:
            self._publish(p.id, "chat_error", turn_id=turn_id, message=event.error_message)
        requested = event.actions.requested_tool_confirmations or {}
        step = p.step
        for part in _parts(event):
            if part.text and not part.thought and (event.partial or not streamed):
                if step.get("closed") and step.get("text"):  # a later step's text (as in history())
                    self._publish(p.id, "chat_delta", turn_id=turn_id, text="\n\n")
                step.update(closed=False, text=True)
                self._publish(p.id, "chat_delta", turn_id=turn_id, text=part.text)
            fc = part.function_call
            if fc and not event.partial:  # partials are fragments
                if fc.name == CONFIRM:
                    card = _card(fc)
                    p.pending[fc.id] = card
                    self._publish(p.id, "chat_confirmation", turn_id=turn_id, **card)
                else:
                    p.call_turns[fc.id] = turn_id
                    self._publish(p.id, "chat_tool_call", turn_id=turn_id, id=fc.id,
                                  name=fc.name, args=fc.args or {})
            fr = part.function_response
            if fr and fr.id not in requested:  # not the "needs confirmation" placeholder
                self._publish(p.id, "chat_tool_result", turn_id=p.call_turns.pop(fr.id, turn_id),
                              id=fr.id, name=fr.name, response=fr.response)
        if not event.partial:
            step["closed"] = True

    async def _repair(self, p: _Project, item: _Item, started: float,
                      turn_id: str | None = None):
        """After a stop, leave a session the next turn (and the provider) accepts.

        Dangling function calls get a response: the action's real result if it
        finishes within STOP_GRACE (a thread can't be stopped), else an error
        saying it may still complete (or that it was cancelled, if it never
        started). A user message that ADK had not yet saved is saved; an
        unanswered message gets a short "stopped" reply. Pending cards are
        recomputed, so an unsaved resume puts its card back.
        """
        def scan(session: Session) -> tuple[dict[str, types.FunctionCall], set[str], bool]:
            calls: dict[str, types.FunctionCall] = {}
            answered: set[str] = set()
            saved = False  # the turn's user message reached the session
            for event in session.events:
                saved = saved or (event.author == "user" and event.timestamp >= started)
                for part in _parts(event):
                    if part.function_call and part.function_call.name != CONFIRM:
                        calls[part.function_call.id] = part.function_call
                    if part.function_response:
                        answered.add(part.function_response.id)
            return calls, answered, saved

        calls, answered, _ = scan(await self._session(p.id))
        waiting = [fc_id for fc_id in calls if fc_id not in answered]
        outcomes = dict(zip(waiting, await asyncio.gather(
            *(settle(fc_id, STOP_GRACE) for fc_id in waiting))))
        session = await self._session(p.id)  # fresh after the wait
        calls, answered, saved = scan(session)
        agent_name = self.agent.name
        invocation_id = Event.new_id()
        if not saved and item.source != "confirmation" and item.text:
            await self.session_service.append_event(session, Event(
                invocation_id=invocation_id, author="user",
                content=types.Content(role="user", parts=[types.Part(text=item.text)])))
        else:
            invocation_id = session.events[-1].invocation_id if session.events else invocation_id
        dangling = [fc for fc_id, fc in calls.items() if fc_id not in answered]
        if dangling:
            responses = []
            for fc in dangling:
                state, result = outcomes.get(fc.id, ("unknown", None))
                if state == "done" and isinstance(result, dict):
                    response = result
                else:
                    error = INTERRUPTED_ERROR if state == "running" else CANCELLED_ERROR
                    response = {"status": "error", "error": error}
                responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=response))
            await self.session_service.append_event(session, Event(
                invocation_id=invocation_id, author=agent_name,
                content=types.Content(role="user", parts=[types.Part(function_response=r)
                                                          for r in responses])))
            for r in responses:  # finish the tool cards in the live UI
                self._publish(p.id, "chat_tool_result", turn_id=p.call_turns.pop(r.id, turn_id),
                              id=r.id, name=r.name, response=r.response)
        last = session.events[-1] if session.events else None
        if last is not None and (last.author == "user" or dangling):
            await self.session_service.append_event(session, Event(
                invocation_id=invocation_id, author=agent_name,
                content=types.Content(role="model", parts=[types.Part(text=STOPPED_TEXT)])))
        before = set(p.pending or ())
        p.pending = None
        await self._load_pending(p)
        for fc_id, card in p.pending.items():  # an unsaved resume: its card is back
            if fc_id not in before:
                self._publish(p.id, "chat_confirmation", turn_id=turn_id, **card)


def _typed(response: dict | None) -> bool:
    payload = (response or {}).get("payload")
    return isinstance(payload, dict) and bool(payload.get("typed")) and bool(payload.get("comment"))


SILENT_JOB_KINDS = {"run_timeseries", "run_curves"}  # no [system] notice on success


def _experiment_notice(job: JobOut) -> bool:
    """Experiment jobs notify the coordinator only when the modeler finishes, asks, or the
    experiment stops (or its review fails); stage-0s and fits stay silent."""
    if job.kind != "experiment_review":
        return False
    r = job.result or {}
    return (job.status != "succeeded" and job.status != "cancelled") or bool(
        r.get("finished") or r.get("question") or job.payload.get("reason") == "stop")


DATA_PREP_SUMMARY = 1500  # characters of the data-prep agent's summary in its notice


def _clip(text: str, limit: int, marker: str) -> str:
    """At most `limit` characters, cut at a line end when there is one, with a marker saying so."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if "\n" in cut[limit // 2:]:
        cut = cut[:cut.rfind("\n")]
    return cut.rstrip() + marker


def _package_facts(p: dict) -> str:
    """One package's roles from the data: counts, with names for the few-variable roles."""
    bits = []
    for role, names in (p.get("roles") or {}).items():
        shown = "" if role == "media" else " (" + ", ".join(names[:10]) + (", …" if len(names) > 10 else "") + ")"
        bits.append(f"{role} {len(names)}{shown}")
    return f"{p.get('id')} '{p.get('name')}' ({p.get('variant') or 'no variant'}): {'; '.join(bits)}."


def job_summary(job: JobOut) -> str:
    """One line per finished job, for the agent."""
    head = f"[system] Job {job.id} ({job.kind}) {job.status}"
    if job.status == "failed":
        err = job.error or {}
        return f"{head}: {err.get('type', 'Error')}: {str(err.get('message', ''))[:300]}"
    if job.status != "succeeded":
        return head + "."
    result = job.result or {}
    if job.kind == "fit":
        card = result.get("scorecard") or {}
        fit = {m.get("eval_set"): m for m in card.get("fit", [])}
        best = fit.get("test") or fit.get("all") or {}
        bits = [f"run {job.run_id}"]
        if best.get("r2") is not None:
            bits.append(f"R² {best['r2']:.3f} ({best.get('eval_set')})")
        if best.get("mape") is not None:
            bits.append(f"MAPE {best['mape']:.3f}")
        rhat = (card.get("convergence") or {}).get("max_rhat")
        if rhat is not None:
            bits.append(f"max R-hat {rhat:.3f}")
        con = card.get("contributions") or {}
        shares = [f"{label} {con[k]:.0f}%" for k, label in (("baseline_pct", "baseline"), ("media_pct", "media"),
                                                             ("non_media_pct", "non-media"),
                                                             ("organic_pct", "organic")) if con.get(k)]
        if shares:
            bits.append("fitted shares: " + ", ".join(shares))
        warns = card.get("warnings") or []
        tail = (f" Warnings ({len(warns)}): " + " | ".join(warns[:3]) + (" | …" if len(warns) > 3 else "")
                if warns else "")
        return f"{head}: {', '.join(bits)}.{tail} Use get_run for the scorecard."
    if job.kind == "optimize":
        bits = [f"scenario {result.get('optimization_id')} on run {result.get('run_id')}"]
        if result.get("current_spend") is not None and result.get("optimized_spend") is not None:
            bits.append(f"spend {result['current_spend']:,.0f} -> {result['optimized_spend']:,.0f}")
        if result.get("lift") is not None:
            pct = f" ({result['lift_pct']:+.1f}%)" if result.get("lift_pct") is not None else ""
            bits.append(f"incremental lift {result['lift']:+,.0f}{pct}")
        if result.get("optimized_roas") is not None:
            bits.append(f"optimized ROAS {result['optimized_roas']:.2f}")
        return f"{head}: {', '.join(bits)}. Use get_optimization for the allocation."
    if job.kind == "stage0":
        errors, warnings = result.get("errors") or [], result.get("warnings") or []
        verdict = "ok" if result.get("ok") else "NOT ok"
        return (f"{head}: config {result.get('config_id')} stage-0 {verdict}, {len(errors)} errors, "
                f"{len(warnings)} warnings." + (f" First error: {errors[0][:200]}" if errors else "")
                + " check_expectations(config_id) compares its prior with the expectations.")
    if job.kind == "propose_priors":
        items = result.get("items") or []
        n_media = sum(1 for i in items if i.get("parameter") == "roi_m")
        notes = result.get("notes") or []
        return (f"{head}: prior proposal {result.get('proposal_id')} ready: {n_media} media and "
                f"{len(items) - n_media} other priors. Its stage-0 prior preview is queued (another notice "
                f"follows). Summary: {str(result.get('summary', ''))[:400]}"
                + (f" Notes: {'; '.join(notes[:4])[:300]}" if notes else "")
                + " Next: get_prior_proposal for the checks, then ask the user to review and approve.")
    if job.kind == "data_prep":
        pkgs = result.get("package_ids") or []
        q = result.get("question") or ""
        facts = " ".join(_package_facts(p) for p in result.get("packages") or [])
        return (f"{head}: data-prep session {result.get('session_id')}: "
                + _clip(str(result.get("summary", "")), DATA_PREP_SUMMARY,
                        f" … (summary cut: get_data_prep(job_id={job.id}) has all of it)")
                + (f" Draft packages: {', '.join(pkgs)} (the user approves them in the Data view)." if pkgs else "")
                + (f" Package facts: {facts} Describe packages from these facts or get_package, never from "
                   "memory." if facts else "")
                + (f" Question for the user: {q[:400]} -> relay it, then continue_data_prep(job_id={job.id}, answer)."
                   if q else ""))
    if job.kind == "experiment_review":
        eid = job.payload.get("experiment_id")
        q = result.get("question") or ""
        short = result.get("shortlist") or []
        what = ("stopped by the user" if job.payload.get("reason") == "stop"
                else "has a question" if q else "finished")
        return (f"{head}: experiment {eid} {what}: {str(result.get('summary', ''))[:900]}"
                + (f" Shortlist (scenario ids, best first): {short}." if short else "")
                + (f" Question for the user: {q[:400]} -> relay it, then continue_experiment("
                   f"experiment_id={eid}, answer)." if q else
                   " The user can open it in the Experiments tab; promote_run makes a run the reference."))
    if job.kind in ("recipe", "build_package"):
        checks = result.get("validation") or {}

        def brief(pkg_id: str) -> str:
            v = checks.get(pkg_id)
            if not v:
                return pkg_id
            return (f"{pkg_id} ({v.get('variant')}, {v.get('n_errors', 0)} validation errors, "
                    f"{v.get('n_warnings', 0)} warnings)")
        return f"{head}: packages {', '.join(map(brief, result.get('package_ids') or [])) or '(none)'}."
    if job.kind == "fetch_public_series":
        return f"{head}: {result.get('summary', '')} Then it can be tested as a control."
    if job.kind == "export_run":
        missing = result.get("missing") or []
        return (f"{head}: run {result.get('run_id')} exported as {result.get('filename')}. Download link: "
                f"{result.get('url')} (give the user this link)."
                + (f" Not included: {', '.join(missing)}." if missing else ""))
    keys = ", ".join(list(result)[:8])
    return f"{head}." + (f" Result keys: {keys}." if keys else "")
