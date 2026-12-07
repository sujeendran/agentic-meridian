"""Registered job kinds (docs/S1_SPEC.md §Jobs).

Imported by the dispatcher (for lanes and `finalize`) and by both workers (for
`fn`). Keep module-level imports light: Meridian, TF and pandas-heavy modules
are imported inside the kind functions, which only run in worker processes.
`finalize` runs in the server, in a thread, and is the only place a job's
result touches the store.
"""
import json
import os
import subprocess
import sys
import time
from collections import OrderedDict
from pathlib import Path

from meridian_app.jobs.protocol import JobContext, job_kind

FAKE_SCORECARD = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fake_scorecard.json"


def fake_fit_enabled() -> bool:
    return os.environ.get("MERIDIAN_APP_FAKE_FIT") == "1"


def _sleep(payload: dict, ctx: JobContext) -> dict:
    seconds = float(payload.get("seconds", 1.0))
    steps = max(1, int(payload.get("steps", 4)))
    child = None
    if payload.get("spawn_child"):  # tests: prove cancel kills the whole process group
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        ctx.progress("child", str(child.pid), 0.0)
    for i in range(steps):
        time.sleep(seconds / steps)
        ctx.progress("sleep", f"step {i + 1}/{steps}", (i + 1) / steps)
    if child:
        child.kill()
        child.wait()
    return {"slept": seconds, "pid": os.getpid()}


@job_kind("sleep_gpu", "gpu")
def sleep_gpu(payload: dict, ctx: JobContext) -> dict:
    """Sleep `seconds` in `steps` with progress (GPU lane; tests and smoke checks)."""
    return _sleep(payload, ctx)


@job_kind("sleep_cpu", "cpu")
def sleep_cpu(payload: dict, ctx: JobContext) -> dict:
    """Sleep `seconds` in `steps` with progress (CPU lane; tests and smoke checks)."""
    return _sleep(payload, ctx)


@job_kind("fail_cpu", "cpu")
def fail_cpu(payload: dict, ctx: JobContext) -> dict:
    """Raise RuntimeError(message); with `exit_code`, hard-exit the worker (crash test)."""
    if payload.get("exit_code") is not None:
        os._exit(int(payload["exit_code"]))
    raise RuntimeError(payload.get("message", "fail_cpu: deliberate failure"))


# recipe ---------------------------------------------------------------------

def _finalize_recipe(store, job, result: dict):
    from meridian_app.core import datapkg
    known = {m.id for m in store.list_packages(job.project_id)}
    for path in result.get("package_paths", []):
        pkg = datapkg.load_package(Path(path))
        store.register_package(job.project_id, pkg)
        if pkg.meta.id not in known:  # deterministic code the user ran: approved
            store.set_package_status(job.project_id, pkg.meta.id, status="approved", source="recipe",
                                     actor=job.created_by if job.created_by in ("user", "agent") else "system",
                                     job_id=job.id)


@job_kind("recipe", "cpu", finalize=_finalize_recipe)
def recipe(payload: dict, ctx: JobContext) -> dict:
    """Run a data recipe on uploaded files -> {package_ids, package_paths, validation}."""
    from meridian_app.recipes import RECIPES
    name = payload["recipe"]
    if name not in RECIPES:
        raise KeyError(f"unknown recipe {name!r}")
    ctx.progress("recipe", f"running {name}")
    files = {role: Path(p) for role, p in payload["files"].items()}
    pkgs = RECIPES[name].fn(files, project_id=ctx.project_id,
                            packages_dir=Path(payload["packages_dir"]))
    validation = {p.meta.id: {"variant": p.meta.variant, "ok": p.validation.ok,
                              **{f"n_{sev}s": sum(i.severity == sev for i in p.validation.issues)
                                 for sev in ("error", "warning")}} for p in pkgs}
    return {"package_ids": [p.meta.id for p in pkgs], "package_paths": [p.path for p in pkgs],
            "validation": validation}


# build_package (S4 import specs) ---------------------------------------------

def register_built(store, project_id: str, paths: list[str], *, actor: str, source: str,
                   job_id: int | None = None, spec_id: int | None = None,
                   reproducible: bool | None = None, note: str = "") -> dict[str, str]:
    """Register built packages; new ones get a status row (user: approved, else draft).
    A package that already existed keeps its status. Returns {package_id: status}."""
    from meridian_app.core import datapkg
    known = {m.id for m in store.list_packages(project_id)}
    out = {}
    for path in paths:
        pkg = datapkg.load_package(Path(path))
        store.register_package(project_id, pkg)
        if pkg.meta.id in known:
            st = store.package_status(project_id, pkg.meta.id)
            if reproducible is not None and st.source != "legacy" and st.reproducible != reproducible:
                store.set_package_status(project_id, pkg.meta.id, status=st.status, actor=st.created_by or "system",
                                         reproducible=reproducible)  # a rebuild re-checked it
            out[pkg.meta.id] = st.status
            continue
        status = "approved" if actor == "user" else "draft"
        store.set_package_status(project_id, pkg.meta.id, status=status, source=source,
                                 actor=actor if actor in ("user", "agent") else "system",
                                 job_id=job_id, spec_id=spec_id, reproducible=reproducible,
                                 note=note)
        out[pkg.meta.id] = status
    return out


def _finalize_build(store, job, result: dict):
    actor = job.payload.get("actor", "user")
    result["status"] = register_built(
        store, job.project_id, result.get("package_paths", []), actor=actor,
        source="import" if actor == "user" else "agent", job_id=job.id,
        spec_id=job.payload.get("spec_id"), reproducible=True)


@job_kind("build_package", "cpu", finalize=_finalize_build)
def build_package(payload: dict, ctx: JobContext) -> dict:
    """Build an ImportSpec's packages -> {package_ids, package_paths, validation}."""
    from meridian_app.core.importspec import FileRef, ImportSpec, run_spec
    from meridian_app.prep.inspect import load_table
    spec = ImportSpec.model_validate(payload["spec"])
    files = {int(k): FileRef(Path(f["path"]), f["sha256"], f.get("name", ""))
             for k, f in payload["files"].items()}
    cache = Path(payload["cache_dir"])
    ctx.progress("build", f"building {len(spec.variants)} package(s)")
    pkgs = run_spec(spec, files=files, prep_dir=Path(payload["prep_dir"]),
                    packages_dir=Path(payload["packages_dir"]), project_id=ctx.project_id,
                    created_by=payload.get("actor", "user"), steps=payload.get("steps", ""),
                    loader=lambda path, sheet, sha: load_table(path, sheet, sha256=sha,
                                                               cache_dir=cache if sha else None))
    validation = {p.meta.id: {"variant": p.meta.variant, "ok": p.validation.ok,
                              **{f"n_{sev}s": sum(i.severity == sev for i in p.validation.issues)
                                 for sev in ("error", "warning")}} for p in pkgs}
    return {"package_ids": [p.meta.id for p in pkgs], "package_paths": [p.path for p in pkgs],
            "validation": validation, "spec_id": payload.get("spec_id")}


# data_prep (S4 background agent) ----------------------------------------------

@job_kind("data_prep", "agent")
def data_prep(payload: dict, ctx: JobContext) -> dict:
    """The data-prep agent's session (agents/data_prep.py) -> {summary, question, package_ids, ...}."""
    from meridian_app.agents.data_prep import run_job
    return run_job(payload, ctx)


# stage0 ---------------------------------------------------------------------

def _finalize_stage0(store, job, result: dict):
    cid = job.payload.get("config_id") or result["config_id"]
    store.set_config_stage0(job.project_id, cid, result)


@job_kind("stage0", "cpu", finalize=_finalize_stage0)
def stage0(payload: dict, ctx: JobContext) -> dict:
    """Pre-fit check (build, EDA, prior sampling) -> Stage0Report dict."""
    from meridian_app.core import compiler, datapkg
    from meridian_app.core.config import ModelConfig
    cfg = ModelConfig.model_validate(payload["config"])
    pkg = datapkg.load_package(Path(payload["package_path"]))
    ctx.progress("stage0", "building model and sampling the prior")
    kw = {"n_prior_draws": payload["n_prior_draws"]} if payload.get("n_prior_draws") else {}
    return compiler.stage0(cfg, pkg, **kw).model_dump(mode="json")


# fit ------------------------------------------------------------------------

def _finalize_fit(store, job, result: dict):
    if job.run_id is not None:
        store.update_run(job.run_id, scorecard=result.get("scorecard"))


def _fake_scorecard() -> dict:
    if FAKE_SCORECARD.exists():
        return json.loads(FAKE_SCORECARD.read_text())
    from meridian_app.core.scorecard import Scorecard  # pydantic only, no Meridian
    return Scorecard(outcome="kpi", warnings=["fake fit: fixtures/fake_scorecard.json missing"]
                     ).model_dump(mode="json")


def _write_sidecars(run_dir: Path, config: dict, scorecard: dict):
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.json").write_text(json.dumps(config, indent=2))
    (run_dir / "scorecard.json").write_text(json.dumps(scorecard, indent=2))


@job_kind("fit", "gpu", finalize=_finalize_fit)
def fit(payload: dict, ctx: JobContext) -> dict:
    """Fit a model (prior + MCMC), save model.binpb/config.json/scorecard.json -> scorecard."""
    t0 = time.time()
    run_dir = Path(payload["run_dir"])
    if fake_fit_enabled():
        seconds = float(payload.get("fake_seconds", 3))
        phases = ("build", "prior", "posterior", "save", "scorecard")
        for i, phase in enumerate(phases):
            ctx.progress(phase, "fake fit", i / len(phases))
            time.sleep(seconds / len(phases))
        sc = _fake_scorecard()
        _write_sidecars(run_dir, payload["config"], sc)
        from meridian_app.core import curves  # pydantic only
        from meridian_app.core.timeseries import FILENAME, fake_timeseries
        (run_dir / FILENAME).write_text(fake_timeseries(sc).model_dump_json())
        window = curves.Window()
        _write_json(curves.cache_path(run_dir, window),
                    curves.fake_curves(sc, run_id=_run_id(payload), window=window))
        return {"run_dir": str(run_dir), "scorecard": sc, "seconds": time.time() - t0,
                "fake": True}

    from meridian.schema.serde import meridian_serde  # meridian/schema/serde/meridian_serde.py
    from meridian_app.core import compiler, datapkg, sampling
    from meridian_app.core.config import ModelConfig
    from meridian_app.core.scorecard import compute_scorecard
    cfg = ModelConfig.model_validate(payload["config"])
    pkg = datapkg.load_package(Path(payload["package_path"]))
    s = cfg.sampler
    ctx.progress("build", "compiling config", 0.0)
    mmm = compiler.build_meridian(cfg, pkg)
    ctx.progress("prior", f"{s.n_prior_draws} prior draws", 0.05)
    mmm.sample_prior(s.n_prior_draws, seed=cfg.seed)
    ctx.progress("posterior", f"{s.n_chains} chains x {s.n_adapt}+{s.n_burnin}+{s.n_keep}", 0.1)

    # Meridian 2.0 model.py:1055; raises MCMCOOMError / MCMCSamplingError / ModelFittingError.
    sampler_start, sampler_notes = sampling.sample_posterior(
        mmm, s, seed=cfg.seed, prior_start_first=bool(cfg.organic_media),
        progress=lambda msg: ctx.progress("posterior", msg, 0.5))
    ctx.progress("save", "writing model.binpb", 0.9)
    run_dir.mkdir(parents=True, exist_ok=True)
    meridian_serde.save_meridian(mmm, str(run_dir / "model.binpb"))
    ctx.progress("scorecard", "computing scorecard", 0.95)
    names = compiler.name_to_variable(cfg, pkg)
    sc = compute_scorecard(mmm, name_to_variable=names).model_dump(mode="json")
    sc["warnings"] = [*sampler_notes, *sc.get("warnings", [])]
    _write_sidecars(run_dir, cfg.model_dump(mode="json"), sc)
    result = {"run_dir": str(run_dir), "scorecard": sc, "seconds": time.time() - t0,
              "sampler_start": sampler_start}
    ctx.progress("timeseries", "fit and decomposition series", 0.98)
    try:  # charts are best-effort; get_run_timeseries can recompute them later
        _write_timeseries(mmm, cfg, names, run_dir)
    except Exception as e:  # noqa: BLE001
        result["timeseries_error"] = f"{type(e).__name__}: {e}"
    ctx.progress("curves", "response curves, latest 52 weeks", 0.99)
    try:  # best-effort too; get_run_curves recomputes on demand
        _write_curves(mmm, cfg, names, run_dir, _run_id(payload), None)
    except Exception as e:  # noqa: BLE001
        result["curves_error"] = f"{type(e).__name__}: {e}"
    return result


def _run_id(payload: dict) -> int:
    """The fit's run id: payload["run_id"], else the run dir's name (<project>/runs/<id>)."""
    if payload.get("run_id") is not None:
        return int(payload["run_id"])
    name = Path(payload["run_dir"]).name
    return int(name) if name.isdigit() else 0


def _write_json(path: Path, model) -> Path:
    """Write a pydantic model atomically (readers never see a half-written file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(model.model_dump_json())
    os.replace(tmp, path)
    return path


def _write_curves(mmm, cfg, names: dict, run_dir: Path, run_id: int, window: dict | None) -> Path:
    from meridian_app.core import compiler, curves
    win = curves.Window.model_validate(window or {})
    data = curves.compute_curves(mmm, run_id=run_id, window=win, use_kpi=compiler.use_kpi(cfg),
                                 name_to_variable=names)
    return _write_json(curves.cache_path(run_dir, win), data)


def _write_timeseries(mmm, cfg, names: dict, run_dir: Path) -> Path:
    from meridian_app.core import compiler
    from meridian_app.core.timeseries import FILENAME, compute_timeseries
    ts = compute_timeseries(mmm, use_kpi=compiler.use_kpi(cfg), name_to_variable=names)
    path = run_dir / FILENAME
    path.write_text(ts.model_dump_json())
    return path


@job_kind("run_timeseries", "cpu")
def run_timeseries(payload: dict, ctx: JobContext) -> dict:
    """(Re)compute a fitted run's chart series from its saved model -> {path}."""
    from meridian_app.core import compiler, datapkg
    from meridian_app.core.config import ModelConfig
    run_dir = Path(payload["run_dir"])
    cfg = ModelConfig.model_validate_json((run_dir / "config.json").read_text())
    pkg = datapkg.load_package(Path(payload["package_path"]))
    ctx.progress("load", "loading the fitted model", 0.1)
    mmm = load_model(run_dir / "model.binpb")
    ctx.progress("timeseries", "fit and decomposition series", 0.5)
    t0 = time.time()
    path = _write_timeseries(mmm, cfg, compiler.name_to_variable(cfg, pkg), run_dir)
    return {"path": str(path), "seconds": time.time() - t0}


def _saved_run(payload: dict):
    """(config, name -> variable id, model path) of a fitted run directory."""
    from meridian_app.core import compiler, datapkg
    from meridian_app.core.config import ModelConfig
    run_dir = Path(payload["run_dir"])
    cfg = ModelConfig.model_validate_json((run_dir / "config.json").read_text())
    pkg = datapkg.load_package(Path(payload["package_path"]))
    return cfg, compiler.name_to_variable(cfg, pkg), run_dir / "model.binpb"


def _fake_run(run_dir: Path) -> dict | None:
    """The scorecard of a fake-fit run (no model.binpb), when fake fits are on."""
    if fake_fit_enabled() and not (run_dir / "model.binpb").exists():
        path = run_dir / "scorecard.json"
        return json.loads(path.read_text()) if path.exists() else _fake_scorecard()
    return None


@job_kind("run_curves", "cpu")
def run_curves(payload: dict, ctx: JobContext) -> dict:
    """Response curves of a fitted run over a window -> <run_dir>/curves/<window>.json."""
    from meridian_app.core import curves
    run_dir = Path(payload["run_dir"])
    win = curves.Window.model_validate(payload.get("window") or {})
    t0 = time.time()
    if (sc := _fake_run(run_dir)) is not None:
        path = _write_json(curves.cache_path(run_dir, win),
                           curves.fake_curves(sc, run_id=int(payload["run_id"]), window=win))
        return {"path": str(path), "window": win.key, "seconds": time.time() - t0, "fake": True}
    cfg, names, model_path = _saved_run(payload)
    ctx.progress("load", "loading the fitted model", 0.1)
    mmm = load_model(model_path)
    ctx.progress("curves", f"response curves ({win.key})", 0.4)
    path = _write_curves(mmm, cfg, names, run_dir, int(payload["run_id"]), win.model_dump())
    return {"path": str(path), "window": win.key, "seconds": time.time() - t0}


@job_kind("export_run", "cpu")
def export_run(payload: dict, ctx: JobContext) -> dict:
    """A run's export -> <run_dir>/exports/run_<id>.xlsx (or .zip with data and the model file).

    The weekly series and response curves come from the run's folder (the fit writes them);
    for older runs they are computed from the saved model first."""
    from meridian_app.core import curves, datapkg, export
    from meridian_app.core.timeseries import FILENAME as TS_FILE, RunTimeseries
    t0 = time.time()
    run_dir, run_id = Path(payload["run_dir"]), int(payload["run_id"])
    data = export.ExportInput.model_validate_json(Path(payload["input_path"]).read_text())
    ts_path, win = run_dir / TS_FILE, curves.Window()
    curves_path = curves.cache_path(run_dir, win)
    if (not ts_path.exists() or not curves_path.exists()) and (run_dir / "model.binpb").exists():
        cfg, names, model_path = _saved_run(payload)
        ctx.progress("load", "loading the fitted model", 0.1)
        mmm = load_model(model_path)
        if not ts_path.exists():
            ctx.progress("timeseries", "weekly series", 0.3)
            _write_timeseries(mmm, cfg, names, run_dir)
        if not curves_path.exists():
            ctx.progress("curves", "response curves, latest 52 weeks", 0.5)
            _write_curves(mmm, cfg, names, run_dir, run_id, win.model_dump())
    ts = RunTimeseries.model_validate_json(ts_path.read_text()) if ts_path.exists() else None
    cv = curves.RunCurves.model_validate_json(curves_path.read_text()) if curves_path.exists() else None
    ctx.progress("write", "writing the workbook", 0.8)
    out = export.write_workbook(run_dir / "exports" / f"run_{run_id}.xlsx", data, ts, cv)
    if payload.get("kind") == "bundle":
        frame = datapkg.load_package(Path(payload["package_path"])).frame()
        out = export.write_bundle(run_dir / "exports" / f"run_{run_id}.zip", out, data, run_dir=run_dir,
                                  package_frame=frame)
    return {"run_id": run_id, "kind": payload.get("kind", "workbook"), "filename": out.name,
            "url": f"{payload['url_base']}/{out.name}", "seconds": round(time.time() - t0, 2),
            "missing": [n for n, x in (("weekly series", ts), ("response curves", cv)) if x is None]}


def _finalize_optimize(store, job, result: dict):
    full = json.loads(Path(result["result_path"]).read_text())  # OptimizationResult JSON
    store.update_optimization(job.payload["optimization_id"], status="succeeded", result=full,
                              error=None)


def _optimize_status(store, job, status: str, error: dict | None):
    """Mirror the optimize job's status onto its optimization row (announced as an entity)."""
    oid = job.payload.get("optimization_id")
    if oid is None:
        return None
    fields = {"status": status}
    if error:
        fields["error"] = f"{error.get('type', 'Error')}: {error.get('message', '')}"
    store.update_optimization(int(oid), **fields)
    return "optimization", int(oid)


@job_kind("optimize", "cpu", finalize=_finalize_optimize, on_status=_optimize_status)
def optimize(payload: dict, ctx: JobContext) -> dict:
    """Budget optimization scenario on a fitted run -> {optimization_id, headline numbers}.

    The full OptimizationResult goes to <workdir>/optimization.json (finalize stores it on
    the optimization row), so the job result, and with it the agent's inline tool
    result and [system] notice, stays small.
    """
    from meridian_app.core import compiler
    from meridian_app.core.optimize import (OptimizationRequest, fake_optimization,
                                            run_optimization)
    run_dir = Path(payload["run_dir"])
    request = OptimizationRequest.model_validate(payload["request"])
    if (sc := _fake_run(run_dir)) is not None:
        res = fake_optimization(sc, request)
    else:
        cfg, names, model_path = _saved_run(payload)
        ctx.progress("load", "loading the fitted model", 0.1)
        mmm = load_model(model_path)
        ctx.progress("optimize", "envelope grid and allocation", 0.3)
        res = run_optimization(mmm, request, use_kpi=compiler.use_kpi(cfg), name_to_variable=names,
                               grid_cache=grid_cache(model_path))
    path = _write_json(Path(ctx.workdir) / "optimization.json", res)
    t = res.totals
    return {"optimization_id": payload["optimization_id"], "run_id": request.run_id,
            "method": res.method, "lift_pct": t.lift_pct, "lift": t.lift,
            "current_spend": t.current_spend, "optimized_spend": t.optimized_spend,
            "optimized_roas": t.optimized_roas, "seconds": res.seconds, "result_path": str(path)}


# warm-worker caches (S2 CPU kinds: curves, optimization) ---------------------

_MODEL_CACHE: "OrderedDict[tuple[str, float], object]" = OrderedDict()
_GRID_CACHE: "dict[tuple[str, float], dict]" = {}  # per cached model: envelope grids by window


def grid_cache(path: str | Path) -> dict:
    """The envelope-grid cache of a saved model, keyed inside by (start, end, use_kpi).

    Lives as long as the model stays in _MODEL_CACHE (same (path, mtime) key), so a
    refit that rewrites model.binpb never reuses a stale grid.
    """
    path = str(Path(path).resolve())
    key = (path, os.path.getmtime(path))
    for stale in [k for k in _GRID_CACHE if k not in _MODEL_CACHE]:
        del _GRID_CACHE[stale]
    return _GRID_CACHE.setdefault(key, {})


def load_model(path: str | Path, max_models: int | None = None):
    """Load a saved Meridian model, LRU-cached per (path, mtime) in this worker process."""
    from meridian.schema.serde import meridian_serde
    path = str(Path(path).resolve())
    key = (path, os.path.getmtime(path))
    if key in _MODEL_CACHE:
        _MODEL_CACHE.move_to_end(key)
        return _MODEL_CACHE[key]
    mmm = meridian_serde.load_meridian(path)
    _MODEL_CACHE[key] = mmm
    limit = max_models or int(os.environ.get("MERIDIAN_APP_MODEL_CACHE", "4"))
    while len(_MODEL_CACHE) > limit:
        _MODEL_CACHE.popitem(last=False)
    return mmm


# prior proposals (io lane: an LLM call in a server thread) -------------------------

def _finalize_proposal(store, job, result: dict):
    from meridian_app.core.priors import ProposalItem
    from meridian_app.store.proposals import finish_proposal
    items = [ProposalItem.model_validate(i) for i in result.get("items", [])]
    _, followup = finish_proposal(store, job.project_id, result["proposal_id"], items,
                                  result.get("summary", ""), result.get("notes", []), actor=job.created_by)
    return [followup] if followup else []


def _proposal_status(store, job, status: str, error: dict | None):
    pid = job.payload.get("proposal_id")
    if pid is None or status in ("running", "succeeded"):  # succeeded: finalize sets "ready"
        return None
    if store.get_proposal(job.project_id, pid).status in ("rejected", "approved"):
        return None  # the user's decision stands (e.g. a reject that cancelled this job)
    msg = f"{error.get('type')}: {error.get('message')}" if error else status
    store.update_proposal(pid, status="failed", error=msg)
    return ("proposal", pid)


@job_kind("propose_priors", "io", finalize=_finalize_proposal, on_status=_proposal_status)
def propose_priors(payload: dict, ctx: JobContext) -> dict:
    """LLM prior proposal: one structured call -> items (precedence applied)."""
    from meridian_app.agents.models import fake_llm_enabled
    from meridian_app.core import priors
    pctx = priors.PriorContext.model_validate(payload["context"])
    if fake_llm_enabled():
        ctx.progress("llm", "offline fake proposal")
        data = priors.fake_llm_response(pctx)
    else:
        from meridian_app.agents.llm_json import call_tool
        ctx.progress("llm", f"asking the model for priors on {len(pctx.variables)} variables")
        data = call_tool("priors", priors.LLM_SYSTEM, priors.llm_user_prompt(pctx), priors.LLM_TOOL_NAME,
                         priors.LLM_SCHEMA, description="Submit the prior proposal")
    items, summary, notes = priors.propose_from_llm_data(pctx, data)
    if not items:
        raise ValueError("the model proposed no usable priors: " + "; ".join(notes[:5]))
    return {"proposal_id": payload["proposal_id"], "items": [i.model_dump(mode="json") for i in items],
            "summary": summary, "notes": notes}


# experiment_review (S5 background agent) ----------------------------------------


def _finalize_review(store, job, result: dict):
    from meridian_app.api.actions.experiments import finish_review
    finish_review(store, job, result)


def _review_status(store, job, status: str, error: dict | None):
    from meridian_app.api.actions.experiments import review_status
    return review_status(store, job, status, error)


@job_kind("experiment_review", "agent", finalize=_finalize_review, on_status=_review_status)
def experiment_review(payload: dict, ctx: JobContext) -> dict:
    """The modeler agent reviews an experiment (agents/modeler.py) -> {summary, shortlist, question, ...}."""
    from meridian_app.agents.modeler import run_job
    return run_job(payload, ctx)


# public data (S7; io lane: one HTTP request in a server thread) ---------------------------


def _finalize_public(store, job, result: dict):
    from meridian_app.research.job import finalize_fetch
    finalize_fetch(store, job, result)


def _public_status(store, job, status: str, error: dict | None):
    return ("file", None) if status == "succeeded" else None  # the two new project files


@job_kind("fetch_public_series", "io", finalize=_finalize_public, on_status=_public_status)
def fetch_public_series(payload: dict, ctx: JobContext) -> dict:
    """Fetch an allowlisted public series (research/sources.py) -> raw and weekly CSVs (project files)."""
    from meridian_app.research.job import run_fetch
    return run_fetch(payload, ctx)
