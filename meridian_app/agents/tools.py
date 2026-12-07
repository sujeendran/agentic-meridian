"""ADK tools generated from the action registry (api.registry.REGISTRY).

Each action with agent=True becomes an `ActionTool`: a FunctionTool around a
generated async function whose signature is the input model's fields
(flattened, with annotations, defaults and descriptions) plus `tool_context`.
ADK 2.10 builds the declaration from `inspect.signature` + `get_type_hints`
(tools/_function_tool_declarations.py, pydantic create_model), so setting
`__signature__`/`__annotations__`/`__doc__` is enough; nested models come out
as `$defs`/`$ref`, which `clean_schema` inlines.

ADK only runs sync tools in a thread pool in live mode
(flows/llm_flows/tools/_caller.py), so tools are async and run the sync action
with asyncio.to_thread. Gated actions use require_confirmation (a callable that
receives the call's args plus tool_context); on resume ADK sets
tool_context.tool_confirmation (tools/function_tool.py).

`bind_services` is called once by the chat layer; tools read the project id
from session state "project_id".

Stop cancels the turn, but a thread can't be cancelled: the action keeps
running. Each running call's future is kept by function call id so the chat
layer can wait briefly for it (`settle`) and tell the model what really happened.
"""
import asyncio
import inspect
import json
import logging
from dataclasses import dataclass
from typing import Annotated, Any, Iterable

from google.adk.tools import FunctionTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from pydantic import Field
from pydantic_core import PydanticUndefined

from meridian_app.api.registry import (REGISTRY, ActionContext, ActionDef, ActionError,
                                       dump_output, invoke, parse_input)
from meridian_app.events import EventBus

log = logging.getLogger(__name__)

MAX_DOC = 1024
MAX_ITEMS = 50
MAX_RESULT_BYTES = 20_000  # serialized tool result sent to the model (and kept in the session)
_NO_WALK = ("default", "enum", "const", "examples")  # values, not schemas


@dataclass
class AgentServices:
    store: Any
    dispatcher: Any
    bus: EventBus


_services: AgentServices | None = None


def bind_services(store, dispatcher, bus: EventBus) -> AgentServices:
    global _services
    _services = AgentServices(store=store, dispatcher=dispatcher, bus=bus)
    return _services


def services() -> AgentServices:
    if _services is None:
        raise RuntimeError("agents.tools.bind_services() was not called")
    return _services


def action_context(project_id: str | None, confirmed: bool = False) -> ActionContext:
    svc = services()
    return ActionContext(actor="agent", store=svc.store, dispatcher=svc.dispatcher, bus=svc.bus,
                         project_id=project_id, confirmed=confirmed)


def cap(value: Any) -> Any:
    """Truncate long lists (recursively) to MAX_ITEMS plus {"truncated": n}."""
    if isinstance(value, list):
        items = [cap(v) for v in value[:MAX_ITEMS]]
        if len(value) > MAX_ITEMS:
            items.append({"truncated": len(value) - MAX_ITEMS})
        return items
    if isinstance(value, dict):
        return {k: cap(v) for k, v in value.items()}
    return value


def cap_bytes(out: dict) -> dict:
    """Replace a result whose JSON exceeds MAX_RESULT_BYTES with its truncated text."""
    text = json.dumps(out, default=str, separators=(",", ":"))
    size = len(text.encode())
    if size <= MAX_RESULT_BYTES:
        return out
    head = text.encode()[:MAX_RESULT_BYTES].decode(errors="ignore")
    return {"truncated": True, "bytes": size,
            "note": f"Result too large ({size} bytes); showing the first {MAX_RESULT_BYTES}. "
                    "Ask for less (filters, one item) if you need the rest.",
            "partial_json": head}


def call_action(name: str, args: dict, project_id: str | None, confirmed: bool = False) -> dict:
    """Run an action as the agent (sync, worker thread) and return a JSON-ready dict.

    confirmed=True: the user approved this call through an approval card."""
    try:
        out = cap(dump_output(invoke(name, action_context(project_id, confirmed), args)))
    except ActionError as e:
        return {"status": "error", "error": str(e)}
    except Exception as e:  # never crash the turn; let the model see what happened
        log.exception("agent tool %s failed", name)
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}
    return cap_bytes(out if isinstance(out, dict) else {"items": out})


def _allowed_args(defn: ActionDef) -> set[str]:
    if not defn.takes_input:
        return set()
    fields = defn.input_model.model_fields
    return set(fields) | {f.alias for f in fields.values() if f.alias}


def unknown_args(defn: ActionDef, args: dict | None) -> dict | None:
    """An error result if `args` has keys the action doesn't take (else None)."""
    extra = sorted(set(args or {}) - _allowed_args(defn))
    if not extra:
        return None
    allowed = ", ".join(sorted(_allowed_args(defn))) or "(none)"
    return {"status": "error",
            "error": f"unknown argument(s) {', '.join(extra)} for {defn.name}; "
                     f"it takes: {allowed}. Nothing was run."}


# function_call_id -> the call's to_thread task, while the turn that started it
# is (or was, after a stop) waiting on it. Popped on completion or by settle().
_inflight: dict[str, asyncio.Future] = {}


async def settle(function_call_id: str, timeout: float) -> tuple[str, dict | None]:
    """After a stop: ("done", result), ("running", None) or ("unknown", None) if
    the call never started."""
    fut = _inflight.pop(function_call_id, None)
    if fut is None:
        return "unknown", None
    try:
        return "done", await asyncio.wait_for(asyncio.shield(fut), timeout)
    except asyncio.TimeoutError:
        return "running", None


def clean_schema(schema: dict) -> dict:
    """Inline $ref/$defs, drop titles, and turn Optional[X] anyOf into X + nullable."""
    defs = {**schema.get("definitions", {}), **schema.get("$defs", {})}

    def walk(node: Any, seen: frozenset) -> Any:
        if isinstance(node, list):
            return [walk(n, seen) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = node["$ref"].rsplit("/", 1)[-1]
            target = {"type": "object"} if ref in seen or ref not in defs else walk(
                defs[ref], seen | {ref})
            rest = walk({k: v for k, v in node.items() if k != "$ref"}, seen)
            return {**target, **rest}
        out = {}
        for k, v in node.items():
            if k in ("$defs", "definitions") or (k == "title" and isinstance(v, str)):
                continue
            if k == "properties" and isinstance(v, dict):
                out[k] = {name: walk(s, seen) for name, s in v.items()}
            elif k in _NO_WALK:
                out[k] = v
            else:
                out[k] = walk(v, seen)
        return _flatten_optional(out)

    return walk(schema, frozenset())


def _flatten_optional(node: dict) -> dict:
    any_of = node.get("anyOf")
    if not isinstance(any_of, list):
        return node
    non_null = [v for v in any_of if not (isinstance(v, dict) and v.get("type") == "null")]
    if len(non_null) == len(any_of) or len(non_null) != 1:
        return node
    flat = {**non_null[0], **{k: v for k, v in node.items() if k != "anyOf"}}
    flat["nullable"] = True
    return flat


def _doc(defn: ActionDef) -> str:
    notes = []
    if defn.mode == "job":
        notes.append("Background job: returns a job handle at once; the result arrives later "
                     "as a [system] notice. Do not wait or poll.")
    if defn.gated:
        notes.append("May need the user's approval before it runs.")
    tail = ("\n\n" + " ".join(notes)) if notes else ""
    body = defn.description
    if len(body) + len(tail) > MAX_DOC:
        body = body[:MAX_DOC - len(tail) - 3].rstrip() + "..."
    return body + tail


def _signature(defn: ActionDef) -> tuple[inspect.Signature, dict[str, Any]]:
    params, annotations = [], {}
    if defn.takes_input:
        for name, field in defn.input_model.model_fields.items():
            ann = field.annotation
            if field.description:
                ann = Annotated[ann, Field(description=field.description)]
            if field.default is not PydanticUndefined:
                default = field.default
            elif field.default_factory is not None:
                default = field.default_factory()
            else:
                default = inspect.Parameter.empty
            params.append(inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY,
                                            default=default, annotation=ann))
            annotations[name] = ann
    params.append(inspect.Parameter("tool_context", inspect.Parameter.KEYWORD_ONLY,
                                    default=None, annotation=ToolContext))
    annotations["tool_context"] = ToolContext
    annotations["return"] = dict
    return inspect.Signature(params, return_annotation=dict), annotations


def _make_func(defn: ActionDef):
    async def tool(tool_context: ToolContext = None, **kwargs) -> dict:
        confirmation = tool_context.tool_confirmation if tool_context else None
        confirmed = bool(confirmation and confirmation.confirmed)
        comment = None
        if confirmation and confirmation.confirmed and isinstance(confirmation.payload, dict):
            edits = confirmation.payload.get("args")  # the card sends the full edited set
            if isinstance(edits, dict):
                if err := unknown_args(defn, edits):
                    return err
                kwargs = dict(edits)
            comment = confirmation.payload.get("comment") or None
        project_id = tool_context.state.get("project_id") if tool_context else None
        call_id = tool_context.function_call_id if tool_context else None
        fut = asyncio.ensure_future(asyncio.to_thread(call_action, defn.name, kwargs, project_id,
                                                      confirmed))
        if call_id:
            _inflight[call_id] = fut
        # A stop cancels this await, not the thread; the future stays for settle().
        out = await asyncio.shield(fut)
        _inflight.pop(call_id, None)
        return {**out, "user_comment": comment} if comment else out

    tool.__name__ = tool.__qualname__ = defn.name
    tool.__doc__ = _doc(defn)
    tool.__signature__, tool.__annotations__ = _signature(defn)
    return tool


def _make_gate(defn: ActionDef):
    async def needs_confirmation(tool_context: ToolContext = None, **kwargs) -> bool:
        project_id = tool_context.state.get("project_id") if tool_context else None

        def check() -> bool:
            ctx = action_context(project_id)
            try:
                inp = parse_input(defn, kwargs)
            except ActionError:
                return False  # let the call run and return the validation error
            return bool(defn.gated(ctx, inp))

        try:
            return await asyncio.to_thread(check)
        except Exception:
            log.exception("gate for %s failed; asking for approval", defn.name)
            return True

    return needs_confirmation


class ActionTool(FunctionTool):
    """FunctionTool for one registry action."""

    def __init__(self, defn: ActionDef):
        super().__init__(_make_func(defn),
                         require_confirmation=_make_gate(defn) if defn.gated else False)
        self.action = defn

    def _get_declaration(self) -> types.FunctionDeclaration | None:
        decl = super()._get_declaration()
        if decl is not None and decl.parameters_json_schema:
            decl.parameters_json_schema = clean_schema(decl.parameters_json_schema)
        if decl is not None and decl.response_json_schema:
            decl.response_json_schema = None  # results are free-form dicts
        return decl

    async def check_require_confirmation(self, args: dict[str, Any],
                                         tool_context: ToolContext) -> bool:
        # ADK 2.10 gates calls in flows/llm_flows/tools/_caller.py
        # (_apply_confirmation_gate) and answers a denial itself, dropping the
        # payload. Once the user has answered, let the call through to run_async.
        if tool_context.tool_confirmation is not None:
            return False
        if unknown_args(self.action, args):
            return False  # run_async returns the error; don't ask to approve a bad call
        return await super().check_require_confirmation(args, tool_context)

    async def run_async(self, *, args: dict[str, Any], tool_context: ToolContext) -> Any:
        # ADK drops arguments that aren't in the signature; say so instead.
        if err := unknown_args(self.action, args):
            return err
        confirmation = tool_context.tool_confirmation
        if confirmation is not None and not confirmation.confirmed:
            payload = confirmation.payload
            comment = payload.get("comment") if isinstance(payload, dict) else payload
            return {"status": "rejected", "error": "The user rejected this call.",
                    "comment": comment or ""}
        return await super().run_async(args=args, tool_context=tool_context)


def confirmation_hint(tool_name: str | None) -> str:
    """Text for the approval card: the gate's docstring says why approval is needed."""
    defn = REGISTRY.get(tool_name or "")
    why = inspect.getdoc(defn.gated) if defn and defn.gated else ""
    return f"Approve {tool_name}? {why or ''}".strip()


_cache: dict[str, tuple[ActionDef, ActionTool]] = {}


def tool_for(defn: ActionDef) -> ActionTool:
    """The tool for an action, reused while the registry entry is unchanged."""
    hit = _cache.get(defn.name)
    if hit is None or hit[0] is not defn:
        hit = (defn, ActionTool(defn))
        _cache[defn.name] = hit
    return hit[1]


def agent_tools(names: Iterable[str] | None = None) -> list[ActionTool]:
    """Tools for every agent=True action currently registered (or just `names`)."""
    wanted = set(names) if names is not None else None
    return [tool_for(d) for d in REGISTRY.values()
            if d.agent and (wanted is None or d.name in wanted)]


def declarations(tools: Iterable[ActionTool] | None = None) -> list[dict]:
    """JSON form of the declarations sent to the model (for tests and debugging)."""
    return [t._get_declaration().model_dump(mode="json", exclude_none=True)
            for t in (agent_tools() if tools is None else tools)]
