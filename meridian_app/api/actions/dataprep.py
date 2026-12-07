"""Data-prep agent actions (S4): start a session, answer its question, read its transcript."""
from typing import Any

from pydantic import BaseModel, Field

from meridian_app.api.actions.jobs import project_job, submit_job
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action


class StartDataPrepIn(BaseModel):
    task: str = Field(description="What to build, in the user's words plus anything you know "
                      "(e.g. 'packages from the POS file; the report's Input Data sheet names "
                      "the variables'). Don't add choices the user didn't make: ask for a pooled "
                      "package only if the user asked to pool year splits (packages keep them by default)")
    file_ids: list[int] = Field(default_factory=list, description="Files to use (default: all uploads)")


def _session_jobs(ctx: ActionContext, root: int):
    return [j for j in ctx.store.list_jobs(ctx.require_project(), active_only=False, limit=500)
            if j.kind == "data_prep" and (j.id == root or (j.payload or {}).get("root_job_id") == root)]


@action(mode="job")
def start_data_prep(ctx: ActionContext, inp: StartDataPrepIn) -> JobHandle:
    """Start the data-prep agent (a background job): it inspects the files, drafts and checks an
    import spec, runs Python where needed, builds draft packages and ends with a summary and
    maybe a question ([system] notice). Don't wait for it."""
    pid = ctx.require_project()
    known = {f.id for f in ctx.store.list_files(pid)}
    if not known:
        raise ActionError("no files uploaded yet")
    if bad := [i for i in inp.file_ids if i not in known]:
        raise ActionError(f"unknown file id(s) {bad}; see list_files")
    return submit_job(ctx, "data_prep", {"task": inp.task, "file_ids": inp.file_ids})


class ContinueDataPrepIn(BaseModel):
    job_id: int = Field(description="Any job of the session (usually the one that asked)")
    answer: str = Field(description="The user's answer or new instructions")


@action(mode="job")
def continue_data_prep(ctx: ActionContext, inp: ContinueDataPrepIn) -> JobHandle:
    """Continue a data-prep session with the user's answer (a new background job, same session)."""
    job = _job(ctx, inp.job_id)
    root = int((job.payload or {}).get("root_job_id") or job.id)
    if any(j.status in ("queued", "running") for j in _session_jobs(ctx, root)):
        raise ActionError(f"data-prep session dp-{root} is still running; wait for its notice")
    return submit_job(ctx, "data_prep", {"root_job_id": root, "answer": inp.answer})


def _job(ctx: ActionContext, job_id: int):
    try:
        job = project_job(ctx, job_id)
    except KeyError:
        raise ActionError(f"unknown job {job_id}", 404) from None
    if job.kind != "data_prep":
        raise ActionError(f"job {job_id} is a {job.kind} job, not data_prep")
    return job


class GetDataPrepIn(BaseModel):
    job_id: int
    entries: int = Field(40, ge=0, le=2000, description="Last N transcript entries")


class DataPrepJob(BaseModel):
    job_id: int
    status: str
    answer: str | None = None
    summary: str = ""
    question: str = ""
    package_ids: list[str] = Field(default_factory=list)
    stopped: str | None = None


class DataPrepView(BaseModel):
    session_id: str
    root_job_id: int
    jobs: list[DataPrepJob]
    running: bool
    package_ids: list[str] = Field(default_factory=list)
    steps_py: str = Field("", description="The recorded Python steps")
    transcript: list[dict[str, Any]] = Field(default_factory=list,
                                             description="kind user|text|call|result|python|build|note|finish")
    n_entries: int = 0


@action()
def get_data_prep(ctx: ActionContext, inp: GetDataPrepIn) -> DataPrepView:
    """A data-prep session: its jobs (summary, question, packages), the recorded Python steps
    and the latest transcript entries (code, outputs, tool calls)."""
    from meridian_app.agents.data_prep import read_transcript
    job = _job(ctx, inp.job_id)
    root = int((job.payload or {}).get("root_job_id") or job.id)
    jobs = sorted(_session_jobs(ctx, root), key=lambda j: j.id)
    workdir = ctx.store.project_dir(ctx.require_project()) / "prep" / f"dp-{root}"
    rows = read_transcript(workdir)
    steps = workdir / "steps.py"
    out_jobs = [DataPrepJob(job_id=j.id, status=j.status, answer=(j.payload or {}).get("answer"),
                            summary=(j.result or {}).get("summary", ""), question=(j.result or {}).get("question", ""),
                            package_ids=(j.result or {}).get("package_ids", []), stopped=(j.result or {}).get("stopped"))
                for j in jobs]
    pkgs = list(dict.fromkeys(i for j in out_jobs for i in j.package_ids))
    return DataPrepView(session_id=f"dp-{root}", root_job_id=root, jobs=out_jobs,
                        running=any(j.status in ("queued", "running") for j in jobs), package_ids=pkgs,
                        steps_py=steps.read_text()[-20000:] if steps.exists() else "",
                        transcript=rows[-inp.entries:] if inp.entries else [], n_entries=len(rows))
