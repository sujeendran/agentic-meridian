"""Data-prep agent: a background agent job (docs/S4_SPEC.md).

`run_job(payload, ctx)` is the `data_prep` job kind. It runs in an agent-lane thread with
its own event loop, ADK app (`meridian_data_prep`) and session (`dp-<root job id>`), so the
coordinator's chat never waits on it. Each session has a working dir
`<project>/prep/dp-<root>/` holding the run_python kernel's files, `steps.py` (the
recorded Python steps) and `transcript.jsonl` (what the UI's Data prep panel shows).

The agent ends its job with `finish(summary, question)`. A question goes to the
coordinator as a [system] notice; `continue_data_prep` queues a new job on the same
session (the kernel restarts and replays steps.py). Packages it builds are drafts that
the user approves; each build gets a replay check (a fresh kernel reruns steps.py and the
spec is rebuilt in a temp dir: same package ids -> reproducible).
"""
import asyncio
import json
import logging
import tempfile
import time
from pathlib import Path

from google.adk.agents import Agent
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.adk.tools import FunctionTool

from meridian_app import settings
from meridian_app.agents.background import USER_ID, drive, read_transcript  # noqa: F401 (re-export)
from meridian_app.agents.models import model_for
from meridian_app.agents.tools import agent_tools, cap, services

log = logging.getLogger(__name__)

APP_NAME = "meridian_data_prep"
MAX_STEPS = 60  # tool calls per job
MAX_SECONDS = 20 * 60
WRAP_UP_STEPS = 4
REGISTRY_TOOLS = ["list_files", "inspect_file", "suggest_import", "get_import_spec", "edit_import_spec",
                  "list_import_specs", "apply_spec_to_file", "get_data_prep", "preview_import",
                  "list_packages", "get_package", "compare_packages", "list_holidays",
                  "list_holiday_countries"]

INSTRUCTION = """\
You are the data-prep specialist of a marketing-mix-modeling app (Google Meridian). You turn
the user's uploaded files into data packages: a tidy weekly table plus a dictionary that
gives every column a role (kpi, revenue_per_kpi, media with exposure + spend columns,
non_media, control, excluded, other) with drivers, channel types and fiscal periods.
You run as a background job; the user is not watching live. Work autonomously and end with
finish(summary, question).

How to work:
1. inspect_file every relevant file (and sheet) before deciding anything.
2. suggest_import drafts an import spec from the main table (pass the dictionary/lookup
   sheet when there is one). Read its problems and variables with get_import_spec.
   A newer delivery of a file already imported (list_import_specs shows the earlier spec):
   apply_spec_to_file(spec_id, file_id) carries every decision over; its note lists what
   changed, and you then decide only the new or unassigned variables. If the earlier spec
   read a prep output 'dp-N/...', get_data_prep(job_id=N) shows that session's recorded
   steps: redo them with run_python on the new file.
3. Decide every role. Verify claims with run_python instead of guessing, e.g. that a total
   equals the sum of its year parts, that two columns are duplicates, that week codes map
   to Sundays, or which columns are derived from a previous model's baseline (leakage).
   Every excluded or 'other' variable needs a concrete reason. revenue_per_kpi is the price
   per KPI unit (e.g. dollar sales / unit sales, or an average-price column), never a total
   such as dollar sales; a derived price column is exactly what revenue_per_kpi should be.
   The KPI: when the data has both a volume measure (e.g. pounds, equivalized units) and a
   unit count, check with run_python how volume per unit moves over time. If it jumps in
   some weeks (pack-size or mix shifts), a volume KPI carries peaks that no marketing driver
   explains: say so in the summary with the weeks, keep the other measure as 'other' so a
   later package can switch, and ask which one to model unless the user already said.
   revenue_per_kpi must then be per unit of the chosen KPI. A price computed from the KPI's
   own totals (dollars / volume) moves with that mix: it belongs in revenue_per_kpi, and as
   a non_media driver it leaks the KPI.
   The price driver: when a shelf or base price column exists (e.g. baseprice, the regular
   price before promotions), it is the non_media price driver. Any average price computed
   from sales (dollars / units, dollars / volume, whichever the KPI) moves with promotions
   and mix: never a driver; keep it 'other' (or revenue_per_kpi when it is per KPI unit).
   One price driver only. Before describing a price column, check with run_python what it is
   (compare it with dollars / units and dollars / volume, count its distinct values); a note
   you write that says "computed from sales" means that column can't be a driver. Validation
   warns multiple_price_drivers and sales_price_driver: fix the roles before building.
4. edit_import_spec to fix roles, names, drivers, channel types, periods, split groups and
   variants. Build the as_delivered variant (it keeps year splits) unless the user asks
   for a pooled one (kept media summed per driver, split totals instead of year parts);
   only then add a variant of kind 'pooled'. Don't ask whether they want one. The task is
   the copilot's summary: a task that says "pooled" (e.g. "a weekly pooled package") without
   the user asking to sum the year splits still gets as_delivered; when unsure, build both.
   Split groups (a total = the sum of its year parts) let one spec serve both variants:
   as_delivered uses the parts and excludes the total, pooled uses the total and
   excludes the parts.
   List split-group members with the role they have when used (e.g. non_media) and keep
   the groups unless a total is not really the sum. preview_import until there are no
   problems and no validation errors.
   Derived variables (synergy products, holiday weeks, event weeks, KPI spike markers, shifted
   columns) belong in the spec, not in run_python: edit_import_spec(derived=[...]) with kind
   product (a, b), holiday_weeks (call list_holidays first and use its exact names), event_weeks,
   spike_marker (known one-off anomalies only, never promotion peaks) or shift (column, weeks).
5. Only when the data needs reshaping a spec can't express (header rows to skip, wide to
   long, joins of several files or sheets, daily to weekly), build a clean weekly table with
   run_python and save it by bare file name, e.g. clean.parquet: the kernel's current
   directory already is your session dir. Then suggest_import(prep_output='<session id>/
   clean.parquet'). Keep steps deterministic; lib (the prep library) has helpers:
   lib.align_weeks moves dates, or weeks that end on another day, onto the package's weeks, and
   lib.join_weekly joins weekly tables and reports each one's coverage of the joined weeks.
6. build_package(spec_id) saves the packages as drafts and checks they are reproducible.
7. If packages already exist (list_packages), compare_packages yours against them and
   explain every substantive difference.
Reference models: when asked to extract another model's headline numbers (a results report
in a layout import_reference doesn't read), read only its summary and decomposition tables
(fit statistics, ROAS and spend per channel, contribution shares, optimization totals), never
long curve-data sheets, and write them with run_python as reference.json in the template's
shape (fields: name, source, notes, outcome, weeks, start, end, fit {r2, mape, wmape, max_rhat},
contributions {baseline_pct, media_pct, non_media_pct}, channels [{name, driver, period, spend,
roas, mroas, pct_of_outcome}], non_media [{name, pct_of_outcome}], optimization {budget,
spend_constraint, incremental_before, incremental_after, lift_pct}, spec {label: value}).
Leave out what the report doesn't give; never estimate a number. Say in finish that the
coordinator can import it with import_reference(prep_output='<session id>/reference.json').
8. finish: a short summary (packages built with ids and variants, the key decisions,
   anything left open) and a question only if the user must decide something. Call finish
   on its own, after every other call has returned.

run_python: a persistent Python kernel (pandas as pd, numpy as np, lib, Path, and `files`
mapping upload ids to paths). The last expression's value is shown. No network, no
subprocesses, writes only inside the session dir. Recorded steps (record=true, the default)
form steps.py, which must replay top to bottom in a fresh kernel to rebuild prep outputs:
use record=false only for steps that just look (print, describe, check). A recorded step
that reads a variable defined only in a record=false step is refused with a warning; then
re-run the defining step with record=true.
Be economical: at most {max_steps} tool calls in this job.
"""


class _Job:
    """State shared by one job's tools."""

    def __init__(self, payload: dict, ctx):
        self.ctx = ctx
        self.project_id: str = ctx.project_id
        self.job_id: int = ctx.job_id
        self.root: int = int(payload.get("root_job_id") or ctx.job_id)
        self.session_id = f"dp-{self.root}"
        store = services().store
        self.store = store
        self.workdir = store.project_dir(self.project_id) / "prep" / self.session_id
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.transcript = self.workdir / "transcript.jsonl"
        self.files = {f.id: f.path for f in store.list_files(self.project_id)}
        self.sandbox = None
        self.finished: dict | None = None
        self.package_ids: list[str] = []
        self.calls = 0

    def record(self, kind: str, **data):
        entry = {"t": round(time.time(), 3), "job_id": self.job_id, "kind": kind, **data}
        with self.transcript.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    def box(self):
        from meridian_app.prep.sandbox import Sandbox
        if self.sandbox is None:
            self.sandbox = Sandbox(self.workdir, self.files)
            note = self.sandbox.start()
            if note:
                self.record("note", text=note)
        return self.sandbox

    def close(self):
        if self.sandbox is not None:
            self.sandbox.close()


def _tools(job: _Job) -> list:
    def run_python(code: str, purpose: str = "", record: bool = True) -> dict:
        """Run Python in the session's persistent kernel (pd, np, lib, Path, files).

        Args:
            code: Python source. The value of a final expression is returned.
            purpose: One line saying what the step does (kept in the recorded steps).
            record: False for pure exploration; True (default) keeps the step in steps.py,
                which replays to rebuild prep outputs.
        """
        res = job.box().run(code, record=record, purpose=purpose)
        out = res.model_dump()
        job.record("python", step=res.step, code=code, purpose=purpose, result=out)
        return cap(out)

    def build_package(spec_id: int) -> dict:
        """Build an import spec's packages now (as drafts the user approves) and check that
        they are reproducible. Refused while the spec has problems or validation errors.

        Args:
            spec_id: The import spec to build.
        """
        return _build(job, spec_id)

    def finish(summary: str, question: str = "") -> dict:
        """End this job. The summary and question go to the coordinator and the user.

        Args:
            summary: What you built (package ids, variants), key decisions, open points.
            question: Only if the user must decide something before you can continue.
        """
        job.finished = {"summary": summary, "question": question}
        return {"ok": True, "note": "the job ends now"}

    return [*agent_tools(REGISTRY_TOOLS), FunctionTool(run_python), FunctionTool(build_package),
            FunctionTool(finish)]


def _build(job: _Job, spec_id: int) -> dict:
    from meridian_app.core import importspec as isp
    from meridian_app.jobs.kinds import register_built
    from meridian_app.prep.inspect import load_table
    from meridian_app.prep.sandbox import replay
    store, pid = job.store, job.project_id
    try:
        out = store.get_import_spec(pid, spec_id)
    except KeyError:
        return {"error": f"unknown import spec {spec_id}"}
    spec = out.spec
    files = {f.id: isp.FileRef(Path(f.path), f.sha256, f.filename) for f in store.list_files(pid)}
    prep_dir = store.project_dir(pid) / "prep"
    cache = store.project_dir(pid) / "files" / ".cache"

    def loader(path, sheet, sha):
        return load_table(path, sheet, sha256=sha, cache_dir=cache if sha else None)
    steps = job.sandbox.recorded_steps() if (job.sandbox and spec.source.prep_output) else ""
    if spec.source.prep_output and not steps:
        steps = (job.workdir / "steps.py").read_text() if (job.workdir / "steps.py").exists() else ""
    try:
        table = isp.load_source(spec, files, prep_dir, loader)
        problems, previews = isp.preview(spec, table)
        if problems:
            return {"error": "fix the spec first", "problems": problems}
        bad = {p.name: [i.message for i in p.validation.issues if i.severity == "error"][:5]
               for p in previews if not p.validation.ok}
        if bad:
            return {"error": "validation errors", "errors": bad}
        pkgs = isp.run_spec(spec, files=files, prep_dir=prep_dir, packages_dir=store.packages_dir(pid),
                            project_id=pid, created_by="agent", steps=steps, loader=loader)
    except Exception as e:  # noqa: BLE001 - reported to the agent
        return {"error": f"{type(e).__name__}: {e}"}
    ids = [p.meta.id for p in pkgs]
    reproducible, detail = True, "the spec reads uploaded files directly"
    if steps:
        try:
            with tempfile.TemporaryDirectory(prefix="replay-") as tmp:
                session = spec.source.prep_output.split("/")[0]
                replay(steps, workdir=Path(tmp) / session, files=job.files)
                again = isp.run_spec(spec, files=files, prep_dir=Path(tmp), packages_dir=Path(tmp) / "pk",
                                     project_id=pid, steps=steps)
                again_ids = [p.meta.id for p in again]
            reproducible = again_ids == ids
            detail = ("a fresh replay of steps.py gave the same package ids" if reproducible
                      else f"replay gave {again_ids} instead of {ids}")
        except Exception as e:  # noqa: BLE001
            reproducible, detail = False, f"replay failed: {e}"
    statuses = register_built(store, pid, [p.path for p in pkgs], actor="agent", source="agent",
                              job_id=job.root, spec_id=spec_id, reproducible=reproducible,
                              note=f"data-prep session {job.session_id}")
    bus = services().bus
    for i in ids:
        bus.publish(pid, "entity_changed", actor="agent", entity="package", id=i)
    job.package_ids += [i for i in ids if i not in job.package_ids]
    result = {"packages": [{"id": p.meta.id, "variant": p.meta.variant, "name": p.meta.name,
                            "status": statuses.get(p.meta.id),
                            "n_warnings": sum(i.severity == "warning" for i in p.validation.issues)}
                           for p in pkgs],
              "reproducible": reproducible, "reproducibility": detail}
    job.record("build", spec_id=spec_id, result=result)
    return result


def _event_lines(job: _Job, event) -> list[str]:
    """Record an event in the transcript; return progress lines for it."""
    lines = []
    for part in (event.content.parts if event.content and event.content.parts else []):
        if part.text and event.author != "user" and not getattr(part, "thought", False):
            job.record("text", text=part.text)
        if part.function_call:
            fc = part.function_call
            args = dict(fc.args or {})
            if fc.name != "run_python":
                job.record("call", tool=fc.name, args=cap(args))
            lines.append(f"{fc.name}" + (f": {args.get('purpose')}" if args.get("purpose") else ""))
        if part.function_response:
            fr = part.function_response
            resp = fr.response or {}
            if fr.name not in ("run_python",):
                job.record("result", tool=fr.name, result=cap(resp))
            if isinstance(resp, dict) and resp.get("error"):
                lines.append(f"{fr.name}: error: {str(resp['error'])[:120]}")
            elif fr.name == "run_python" and isinstance(resp, dict):
                frames = ", ".join(f"{f['name']} {f['shape'][0]}×{f['shape'][1]}" for f in resp.get("frames", [])[:3])
                lines.append(f"run_python step {resp.get('step')}: {'ok' if resp.get('ok') else 'failed'}"
                             + (f" ({frames})" if frames else ""))
    return lines


async def _drive(job: _Job, runner: Runner, message: str, max_calls: int, deadline: float) -> str:
    """Run one user message; returns why it stopped: finished | cancelled | budget | done."""
    return await drive(job, runner, session_id=job.session_id, message=message, max_calls=max_calls,
                       deadline=deadline, lines_for=_event_lines)


def _first_message(payload: dict, job: _Job) -> str:
    if payload.get("answer") is not None:
        return f"[user answer] {payload['answer']}"
    files = [f for f in job.store.list_files(job.project_id)
             if not payload.get("file_ids") or f.id in payload["file_ids"]]
    listing = "\n".join(f"- file {f.id}: {f.filename} ({f.size:,} bytes)" for f in files) or "- (none)"
    packages = job.store.list_packages(job.project_id)
    pk = "\n".join(f"- {m.id}: {m.name} ({m.variant})" for m in packages[:10]) or "- (none)"
    return (f"Task: {payload.get('task') or 'Build Meridian-ready data packages from the uploaded files.'}\n\n"
            f"Files:\n{listing}\n\nExisting packages:\n{pk}\n\n"
            f"Your session id is {job.session_id}. run_python's current directory is your session dir "
            f"(save clean tables there by bare file name); a spec reads them as "
            f"prep_output='{job.session_id}/<file>'.")


async def _run(payload: dict, job: _Job) -> dict:
    svc = DatabaseSessionService(f"sqlite+aiosqlite:///{settings.sessions_db_path()}",
                                 connect_args={"timeout": 30})
    try:
        agent = Agent(name="data_prep", model=model_for("data_prep"),
                      description="Turns uploaded files into Meridian data packages.",
                      instruction=INSTRUCTION.replace("{max_steps}", str(MAX_STEPS)), tools=_tools(job))
        runner = Runner(app=App(name=APP_NAME, root_agent=agent), session_service=svc)
        if await svc.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=job.session_id) is None:
            await svc.create_session(app_name=APP_NAME, user_id=USER_ID, session_id=job.session_id,
                                     state={"project_id": job.project_id, "root_job_id": job.root})
        message = _first_message(payload, job)
        job.record("user", text=message)
        deadline = time.monotonic() + MAX_SECONDS
        why = await _drive(job, runner, message, MAX_STEPS, deadline)
        if why in ("budget", "done") and not job.finished:
            nudge = ("[system] Step or time budget reached." if why == "budget"
                     else "[system] You stopped without calling finish.")
            nudge += " Call finish now with a summary of what you did and what remains."
            job.record("user", text=nudge)
            why = await _drive(job, runner, nudge, job.calls + WRAP_UP_STEPS, time.monotonic() + 120)
        return {"why": why}
    finally:
        await svc.close()


DIGEST_ROLES = ("kpi", "revenue_per_kpi", "media", "organic_media", "non_media", "control")


def package_digest(store, project_id: str, package_ids: list[str]) -> list[dict]:
    """Role facts per built package, so the copilot describes a package from data, not from a
    summary that may be cut short."""
    out = []
    for pid in package_ids:
        try:
            pkg = store.get_package(project_id, pid)
        except KeyError:
            continue
        roles = {r: [v.name for v in pkg.dictionary if v.role == r] for r in DIGEST_ROLES}
        out.append({"id": pid, "name": pkg.meta.name, "variant": pkg.meta.variant,
                    "roles": {r: names for r, names in roles.items() if names}})
    return out


def run_job(payload: dict, ctx) -> dict:
    job = _Job(payload, ctx)
    ctx.progress("start", f"data-prep session {job.session_id}")
    try:
        info = asyncio.run(_run(payload, job))
    finally:
        job.close()
    finished = job.finished or {}
    summary = finished.get("summary") or {
        "cancelled": "cancelled by the user", "budget": "stopped at the step budget without a summary",
    }.get(info["why"], "stopped without a summary")
    job.record("finish", summary=summary, question=finished.get("question", ""), why=info["why"])
    return {"summary": summary, "question": finished.get("question", ""), "package_ids": job.package_ids,
            "packages": package_digest(job.store, job.project_id, job.package_ids),
            "session_id": job.session_id, "root_job_id": job.root, "tool_calls": job.calls,
            "stopped": info["why"]}
