"""Pydantic views of stored records (what actions, the API and the agent see)."""
import logging
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, ValidationError, WrapSerializer, WrapValidator

from meridian_app.core import compiler, scorecard
from meridian_app.core.business import BriefStatus, ClientBrief, Expectation
from meridian_app.core.config import ModelConfig
from meridian_app.core.experiment import ScenarioChanges, ScenarioScore
from meridian_app.core.importspec import ImportSpec
from meridian_app.core.priors import ProposalItem

log = logging.getLogger(__name__)

Actor = Literal["user", "agent", "system"]
RunStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
JobStatus = RunStatus


class ProjectOut(BaseModel):
    id: str
    name: str
    client: str = ""
    brand: str = ""
    description: str = ""
    created_at: str
    updated_at: str


class FileOut(BaseModel):
    id: int
    project_id: str
    filename: str
    path: str
    sha256: str
    size: int
    uploaded_at: str
    origin: dict[str, Any] | None = Field(None, description="Set when the app made the file, e.g. a public "
                                          "data fetch: source, url, series, fetched_at, terms")


class _JsonView:
    """Read-only dict access (`r["ok"]`, `r.get("channels")`, `{**r}`) over the JSON form.

    ConfigOut.stage0 and RunOut.scorecard used to be plain dicts; this keeps
    dict-style callers working while the field is typed.
    """

    def _json(self) -> dict:
        return self.model_dump(mode="json")

    def __getitem__(self, key: str):
        return self._json()[key]

    def get(self, key: str, default=None):
        return self._json().get(key, default)

    def keys(self):
        return self._json().keys()

    def __eq__(self, other):
        if isinstance(other, dict):
            return self.model_dump(mode="json", exclude_unset=True) == other
        return super().__eq__(other)

    __hash__ = None


class Stage0Report(_JsonView, compiler.Stage0Report):
    pass


class Scorecard(_JsonView, scorecard.Scorecard):
    pass


def _typed_or_raw(handler_model: type[BaseModel]):
    """Validate stored JSON into the model; keep (and log) a blob that doesn't validate,
    so one bad legacy row never makes a whole listing fail."""
    def validate(value, handler):
        if value is None or isinstance(value, handler_model):
            return value
        try:
            return handler(value)
        except ValidationError as e:
            log.warning("stored %s does not validate (%d errors); returned as raw JSON",
                        handler_model.__name__, e.error_count())
            return value
    return WrapValidator(validate)


# A raw dict (legacy row, or a caller's model_copy with a trimmed dict) dumps as-is.
_raw_passthrough = WrapSerializer(lambda v, handler: v if isinstance(v, dict) else handler(v))
StoredStage0 = Annotated[Stage0Report | None, _typed_or_raw(Stage0Report), _raw_passthrough]
StoredScorecard = Annotated[Scorecard | None, _typed_or_raw(Scorecard), _raw_passthrough]


ApprovalVia = Literal["user_edit", "proposal", "approval_card", "envelope", "inherited"]


class ApprovalOut(BaseModel):
    """Approval of a config's priors (docs/S3_SPEC.md §Approval and envelope)."""
    id: int
    project_id: str
    config_id: str
    actor: Actor
    via: ApprovalVia
    proposal_id: int | None = None
    base_config_id: str | None = None
    brief_version: int | None = None
    expectations: list[dict[str, Any]] = []  # snapshot: [{id, label, source, severity}]
    note: str = ""
    at: str


class ConfigOut(BaseModel):
    id: str  # config_id(body)
    project_id: str
    name: str
    parent_id: str | None = None
    package_id: str
    created_at: str
    created_by: Actor
    body: ModelConfig
    stage0: StoredStage0 = None  # latest stage-0 report
    approval: ApprovalOut | None = None  # latest approval of its priors; null = not approved


class RunOut(BaseModel):
    id: int
    project_id: str
    config_id: str
    preset: str  # "quick" | "full" | "custom"
    status: RunStatus
    job_id: int | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    created_by: Actor
    artifacts_dir: str
    scorecard: StoredScorecard = None
    error: str | None = None


class JobOut(BaseModel):
    id: int
    project_id: str
    kind: str
    lane: Literal["gpu", "cpu", "io", "agent"]
    status: JobStatus
    payload: dict[str, Any]
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    progress: dict[str, Any] | None = None  # last {"phase","message","fraction"}
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    created_by: Actor
    run_id: int | None = None
    workdir: str = ""


class EventOut(BaseModel):
    id: int
    project_id: str
    ts: str
    actor: Actor
    type: str
    data: dict[str, Any]


class OptimizationOut(BaseModel):
    id: int
    project_id: str
    run_id: int
    name: str
    status: RunStatus  # mirrors its optimize job
    job_id: int | None = None
    created_at: str
    created_by: Actor
    request: dict[str, Any]  # core.optimize.OptimizationRequest JSON
    result: dict[str, Any] | None = None  # core.optimize.OptimizationResult JSON
    error: str | None = None


class BriefOut(BaseModel):
    project_id: str
    version: int
    status: BriefStatus
    body: ClientBrief
    created_at: str
    created_by: Actor
    approved_at: str | None = None
    approved_by: Actor | None = None


class ExpectationOut(Expectation):
    id: int
    project_id: str
    active: bool = True
    created_at: str
    created_by: Actor
    updated_at: str


ProposalStatus = Literal["pending", "ready", "failed", "approved", "rejected"]


class PriorProposalOut(BaseModel):
    id: int
    project_id: str
    config_id: str  # base config
    source: Literal["llm", "expectations"]
    status: ProposalStatus
    job_id: int | None = None
    items: list[ProposalItem] = []
    candidate_config_id: str | None = None
    approved_config_id: str | None = None
    summary: str = ""
    notes: list[str] = []
    instructions: str = ""
    brief_version: int | None = None
    error: str | None = None
    created_at: str
    created_by: Actor


PackageStatus = Literal["draft", "approved", "rejected"]
PackageSource = Literal["recipe", "import", "agent", "edit", "legacy"]


class PackageStatusOut(BaseModel):
    package_id: str
    status: PackageStatus = "approved"
    source: PackageSource | str = "legacy"
    job_id: int | None = None
    spec_id: int | None = None
    reproducible: bool | None = Field(None, description="A replay of the recorded steps gave the same id")
    note: str = ""
    created_at: str | None = None
    created_by: str | None = None
    decided_at: str | None = None
    decided_by: str | None = None


class ImportSpecOut(BaseModel):
    id: int
    project_id: str
    parent_id: int | None = None
    spec: ImportSpec
    note: str = ""
    created_at: str
    created_by: Actor


ExperimentStatus = Literal["running", "reviewing", "idle", "waiting", "done", "stopped", "failed"]
ScenarioStatus = Literal["queued", "stage0", "screening", "screened", "confirming", "confirmed",
                         "discarded", "skipped", "failed", "cancelled"]


class ScenarioOut(BaseModel):
    id: int
    experiment_id: int
    project_id: str
    batch: int
    name: str
    hypothesis: str = ""
    changes: ScenarioChanges
    created_by: Actor
    config_id: str | None = None
    status: ScenarioStatus
    reason: str = ""
    notes: list[str] = Field(default_factory=list)
    stage0_job_id: int | None = None
    screen_run_id: int | None = None
    confirm_run_id: int | None = None
    screen_score: ScenarioScore | None = None
    confirm_score: ScenarioScore | None = None
    created_at: str
    updated_at: str

    @property
    def best_score(self) -> ScenarioScore | None:
        return self.confirm_score or self.screen_score


class ExperimentOut(BaseModel):
    id: int
    project_id: str
    name: str
    goal: str = ""
    base_config_id: str
    max_fits: int
    confirm_reserve: int
    screen_preset: str = "quick"
    confirm_preset: str = "full"
    autopilot: bool = True
    prior_freedom: Literal["envelope", "free"] = Field(
        "envelope", description="envelope: the agent's prior changes stay near approved priors; "
        "free: the user let the modeler set priors freely in this experiment")
    lock_media: bool = Field(False, description="Every media channel of the base stays in (no drops, no package change)")
    status: ExperimentStatus
    needs_review: bool = False
    review_job_id: int | None = None
    summary: str = ""
    shortlist: list[int] = Field(default_factory=list)
    question: str = ""
    promoted_run_id: int | None = None
    promoted_at: str | None = None
    created_at: str
    created_by: Actor
    updated_at: str
    finished_at: str | None = None



class ReferenceOut(BaseModel):
    id: int
    project_id: str
    name: str
    layout: str = Field("", description="the reader that imported it, e.g. 'Meridian results workbook'")
    body: dict = Field(description="ReferenceModel (core/reference.py)")
    created_at: str
    created_by: Actor
    updated_at: str
