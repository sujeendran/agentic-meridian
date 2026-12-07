"""Action registry: one definition per capability, shared by the UI and the agent.

An action is a sync function `fn(ctx: ActionContext, inp: InModel) -> OutModel`
decorated with @action. From that one definition:
  - api.main exposes POST /api/actions/{name} (scope="global") or
    POST /api/projects/{project_id}/actions/{name} (scope="project");
  - agents.tools builds an ADK FunctionTool for every action with agent=True.

Modes (docs/ENHANCEMENT_PLAN.md §3.0): "instant" actions finish in about a
second; "job" actions only submit a job and return a JobHandle at once. With
wait_up_to > 0 a job action waits that long for a fast job, then returns the
handle (status still queued/running) if it isn't done.

`mutates` says whether a call changes state worth putting on the timeline: only
those are persisted as "action" events (the agent's "recent user actions"
context). It defaults to False for read-style names (list_/get_/validate_/
compare_/check_) and True otherwise; job actions always count.

`gated(ctx, inp) -> bool` marks calls that need the user's approval when the
*agent* makes them (ADK require_confirmation). User calls from the UI are never
gated: the user is the approver.
"""
import inspect
import typing
from dataclasses import dataclass
from typing import Any, Callable, Literal

from pydantic import BaseModel, ValidationError

from meridian_app.events import EventBus

Mode = Literal["instant", "job"]
Scope = Literal["global", "project"]
Actor = Literal["user", "agent", "system"]


class ActionError(Exception):
    """A user-facing failure (bad input, missing entity, invalid state).

    The API turns it into a 400/404 with the message; agent tools return it as
    {"status": "error", "error": message} so the model can repair its call.
    """

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class NoInput(BaseModel):
    pass


class JobHandle(BaseModel):
    job_id: int
    kind: str
    status: str
    run_id: int | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    message: str = ""


@dataclass
class ActionContext:
    actor: Actor
    store: Any  # meridian_app.store.Store
    dispatcher: Any  # meridian_app.jobs.dispatcher.Dispatcher
    bus: EventBus
    project_id: str | None = None
    confirmed: bool = False  # an agent call the user approved through an approval card

    def publish(self, type: str, persist: bool = False, **data):
        if self.project_id:
            self.bus.publish(self.project_id, type, actor=self.actor, persist=persist, **data)

    def changed(self, entity: str, id: Any = None):
        """Tell every client (and the agent's next turn) that an entity changed."""
        self.publish("entity_changed", entity=entity, id=id)

    def require_project(self) -> str:
        if not self.project_id:
            raise ActionError("this action needs a project")
        return self.project_id


@dataclass
class ActionDef:
    name: str
    fn: Callable
    input_model: type[BaseModel]
    output_model: Any  # a BaseModel subclass or list[...] of one
    mode: Mode
    scope: Scope
    agent: bool
    gated: Callable[[ActionContext, BaseModel], bool] | None
    wait_up_to: float
    description: str
    takes_input: bool
    mutates: bool = True


REGISTRY: dict[str, ActionDef] = {}

READ_PREFIXES = ("list_", "get_", "validate_", "compare_", "check_")


def default_mutates(name: str) -> bool:
    return not name.startswith(READ_PREFIXES)


def action(*, mode: Mode = "instant", scope: Scope = "project", agent: bool = True,
           gated: Callable[[ActionContext, BaseModel], bool] | None = None,
           wait_up_to: float = 0.0, name: str | None = None, mutates: bool | None = None):
    def register(fn):
        hints = typing.get_type_hints(fn)
        params = list(inspect.signature(fn).parameters)
        takes_input = len(params) > 1
        input_model = hints[params[1]] if takes_input else NoInput
        output_model = hints.get("return")
        if output_model is None:
            raise TypeError(f"action {fn.__name__} needs a return annotation")
        if mode == "job" and output_model is not JobHandle:
            raise TypeError(f"job action {fn.__name__} must return JobHandle")
        action_name = name or fn.__name__
        if action_name in REGISTRY:
            raise ValueError(f"duplicate action {action_name}")
        REGISTRY[action_name] = ActionDef(
            name=action_name, fn=fn, input_model=input_model, output_model=output_model,
            mode=mode, scope=scope, agent=agent, gated=gated, wait_up_to=wait_up_to,
            description=inspect.cleandoc(fn.__doc__ or action_name), takes_input=takes_input,
            mutates=(mode == "job" or (default_mutates(action_name) if mutates is None
                                       else mutates)))
        return fn
    return register


def parse_input(defn: ActionDef, args: dict | BaseModel | None) -> BaseModel:
    if isinstance(args, defn.input_model):
        return args
    try:
        return defn.input_model.model_validate(args or {})
    except ValidationError as e:
        raise ActionError(f"invalid input for {defn.name}: {e}") from e


def invoke(name: str, ctx: ActionContext, args: dict | BaseModel | None = None):
    """Run an action (sync; call from a worker thread, never the event loop)."""
    defn = REGISTRY.get(name)
    if defn is None:
        raise ActionError(f"unknown action {name}", 404)
    if defn.scope == "project":
        ctx.require_project()
    inp = parse_input(defn, args)
    out = defn.fn(ctx, inp) if defn.takes_input else defn.fn(ctx)
    if defn.mode == "job" and defn.wait_up_to > 0 and out.status in ("queued", "running"):
        job = ctx.dispatcher.wait_sync(out.job_id, timeout=defn.wait_up_to)
        # A handle's own result (e.g. {"optimization_id": N}) stands until the job has one.
        out = out.model_copy(update={"status": job.status, "error": job.error,
                                     "result": job.result if job.result is not None else out.result})
    if defn.mutates:  # reads would flood the timeline and the agent's context
        ctx.publish("action", persist=True, name=name,
                    args=inp.model_dump(mode="json") if defn.takes_input else {}, mode=defn.mode)
    return out


def dump_output(out) -> Any:
    """JSON-ready form of an action result (models, lists of models, plain data)."""
    if isinstance(out, BaseModel):
        return out.model_dump(mode="json")
    if isinstance(out, list):
        return [dump_output(o) for o in out]
    return out
