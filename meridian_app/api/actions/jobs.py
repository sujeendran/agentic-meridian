"""Job actions (list, inspect, cancel) and the submit helper the job actions share."""
from typing import Any

from pydantic import BaseModel, Field

from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.store.models import JobOut


class JobBrief(BaseModel):
    id: int
    kind: str
    status: str
    progress: dict[str, Any] | None = None
    run_id: int | None = None


def job_brief(job: JobOut) -> JobBrief:
    return JobBrief(id=job.id, kind=job.kind, status=job.status, progress=job.progress,
                    run_id=job.run_id)


def submit_job(ctx: ActionContext, kind: str, payload: dict, *,
               run_id: int | None = None) -> JobHandle:
    """Queue a job through the dispatcher and return its handle at once."""
    if ctx.dispatcher is None:
        raise ActionError("the job dispatcher is not running", 503)
    job = ctx.dispatcher.submit(ctx.require_project(), kind, payload, actor=ctx.actor,
                                run_id=run_id)
    ctx.changed("job", job.id)
    return JobHandle(job_id=job.id, kind=job.kind, status=job.status, run_id=job.run_id,
                     result=job.result, error=job.error,
                     message=f"{kind} job {job.id} started in the background; "
                             "a [system] notice follows when it finishes")


def project_job(ctx: ActionContext, job_id: int) -> JobOut:
    """The job, if it belongs to the context's project (KeyError otherwise)."""
    job = ctx.store.get_job(job_id)
    if job.project_id != ctx.require_project():
        raise KeyError(f"unknown job {job_id!r}")
    return job


class ListJobsIn(BaseModel):
    active_only: bool = Field(True, description="Only queued and running jobs")
    limit: int = Field(50, ge=1, le=500, description="Newest N jobs at most")


class JobIdIn(BaseModel):
    job_id: int


@action()
def list_jobs(ctx: ActionContext, inp: ListJobsIn) -> list[JobOut]:
    """List the project's jobs, newest first (by default only queued and running ones)."""
    return ctx.store.list_jobs(ctx.require_project(), active_only=inp.active_only,
                               limit=inp.limit)


@action()
def get_job(ctx: ActionContext, inp: JobIdIn) -> JobOut:
    """Get one job: status, progress, result or error."""
    return project_job(ctx, inp.job_id)


@action()
def cancel_job(ctx: ActionContext, inp: JobIdIn) -> JobOut:
    """Cancel a queued or running job. A finished job is returned unchanged."""
    job = project_job(ctx, inp.job_id)
    if job.status not in ("queued", "running"):
        return job
    if ctx.dispatcher is None:
        raise ActionError("the job dispatcher is not running", 503)
    job = ctx.dispatcher.cancel(job.id)
    ctx.changed("job", job.id)
    return job
