"""Project actions: create/list projects, the compact project state, uploaded files."""
from pydantic import BaseModel, Field

from meridian_app.api.actions.configs import ConfigBrief, config_brief
from meridian_app.api.actions.data import PackageSummary, package_summary
from meridian_app.api.actions.jobs import JobBrief, job_brief
from meridian_app.api.actions.runs import RunBrief, run_brief
from meridian_app.api.registry import ActionContext, action
from meridian_app.core.compiler import FAMILY_TFD, MERIDIAN_DEFAULT_FAMILY, PARAM_ROLE
from meridian_app.core.config import PRESETS
from meridian_app.store.models import FileOut, ProjectOut


class CreateProjectIn(BaseModel):
    name: str = Field(min_length=1)
    client: str = ""
    brand: str = ""
    description: str = ""


class FileBrief(BaseModel):
    id: int
    name: str


class BriefSummary(BaseModel):
    version: int
    status: str
    approved_version: int | None = None


class ProposalBrief(BaseModel):
    id: int
    config_id: str
    status: str
    candidate_config_id: str | None = None
    n_items: int = 0


class ProjectState(BaseModel):
    project: ProjectOut
    files: list[FileBrief]
    packages: list[PackageSummary]
    configs: list[ConfigBrief]
    runs: list[RunBrief]
    active_jobs: list[JobBrief]
    brief: BriefSummary | None = Field(None, description="Client brief status; null = no brief yet")
    active_expectations: int = 0
    open_proposals: list[ProposalBrief] = Field(default_factory=list,
                                                description="Prior proposals pending or ready to approve")
    experiments: list["ExperimentBrief"] = Field(default_factory=list, description="Latest experiments, top 3 each")


class MetaOut(BaseModel):
    presets: dict[str, dict[str, int]] = Field(description="Sampler settings per fit preset")
    param_role: dict[str, str | None] = Field(
        description="Dictionary role each prior parameter applies to (null = scalar)")
    family_fields: dict[str, list[str]] = Field(
        description="ParamPrior fields each prior family uses")
    meridian_default_family: dict[str, str | None] = Field(
        description="Family of Meridian's default prior per parameter (null = not expressible)")


@action(scope="global", agent=False)
def get_meta(ctx: ActionContext) -> MetaOut:
    """App constants the UI needs: sampler presets, prior parameter roles and families."""
    return MetaOut(presets=PRESETS, param_role=PARAM_ROLE,
                   family_fields={f: list(fields.values()) for f, (_, fields) in FAMILY_TFD.items()},
                   meridian_default_family=MERIDIAN_DEFAULT_FAMILY)


@action(scope="global")
def list_projects(ctx: ActionContext) -> list[ProjectOut]:
    """List all projects, newest first."""
    return ctx.store.list_projects()


@action(scope="global")
def create_project(ctx: ActionContext, inp: CreateProjectIn) -> ProjectOut:
    """Create a project (one client/brand modeling engagement)."""
    from meridian_app.api.actions.business import company_defaults
    out = ctx.store.create_project(inp.name, client=inp.client, brand=inp.brand,
                                   description=inp.description)
    ctx.store.seed_expectations(out.id, company_defaults().expectations)
    return out


@action()
def get_project_state(ctx: ActionContext) -> ProjectState:
    """Compact project summary: files, packages, configs, runs (headline metrics), active jobs."""
    pid = ctx.require_project()
    s = ctx.store
    from meridian_app.api.actions.business import brief_state, project_expectations
    bs = brief_state(ctx)
    statuses = s.package_statuses(pid)
    return ProjectState(
        project=s.get_project(pid),
        files=[FileBrief(id=f.id, name=f.filename) for f in s.list_files(pid)],
        packages=[package_summary(s.get_package(pid, m.id), statuses.get(m.id))
                  for m in s.list_packages(pid)],
        configs=[config_brief(c) for c in s.list_configs(pid)],
        runs=[run_brief(r) for r in s.list_runs(pid)],
        active_jobs=[job_brief(j) for j in s.list_jobs(pid, active_only=True)],
        brief=BriefSummary(version=bs.brief.version, status=bs.brief.status,
                           approved_version=bs.approved_version) if bs.brief else None,
        active_expectations=len(project_expectations(ctx)),
        open_proposals=[ProposalBrief(id=p.id, config_id=p.config_id, status=p.status,
                                      candidate_config_id=p.candidate_config_id, n_items=len(p.items))
                        for p in s.list_proposals(pid) if p.status in ("pending", "ready")][:5],
        experiments=experiment_briefs(ctx))


@action()
def list_files(ctx: ActionContext) -> list[FileOut]:
    """List the project's uploaded files, newest first."""
    return ctx.store.list_files(ctx.require_project())


from meridian_app.api.actions.experiments import ExperimentBrief, experiment_briefs  # noqa: E402

ProjectState.model_rebuild()
