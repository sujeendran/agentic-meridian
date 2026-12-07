"""The fetch_public_series job (io lane: the HTTP request runs in a server thread).

`run_fetch` fetches, converts to the week grid and writes the raw and weekly CSVs to the
job's workdir; `finalize_fetch` (server, after success) saves them as project files with
their `origin` records and adds the source to the project's `approved_sources`.
"""
from pathlib import Path

from meridian_app.research import sources, weekly


def file_names(plan: sources.Plan) -> tuple[str, str]:
    return f"{plan.source}_{plan.key}.csv", f"{plan.source}_{plan.key}_weekly.csv"


def run_fetch(payload: dict, ctx) -> dict:
    """payload: query (SeriesQuery), name (value column), interpolate, weeks {start, end,
    week_ending}. Returns names, counts, the summary and both origin records."""
    query = sources.SeriesQuery.model_validate(payload["query"])
    src = sources.SOURCES[query.source]
    ctx.progress("fetch", f"requesting {src.domain}", 0.1)
    fetched = sources.fetch(query)  # PublicDataError: the failed job's plain message
    plan = fetched.plan
    ctx.progress("weekly", "converting to the project's weeks", 0.7)
    w = payload["weeks"]
    grid = weekly.week_grid(w["start"], w["end"], w.get("week_ending", "SUN"))
    frequency = plan.frequency
    if frequency is None:
        try:
            frequency = weekly.infer_frequency(fetched.series["date"])
        except ValueError as e:
            raise sources.PublicDataError(f"{plan.series_id}: {e}; only daily, weekly, monthly, quarterly and "
                                          "annual series can be put on weeks") from None
    interpolate = bool(payload.get("interpolate"))
    values, report = weekly.to_weekly(fetched.series, frequency, grid, interpolate=interpolate)
    name = payload.get("name") or plan.default_name
    raw_name, weekly_name = file_names(plan)
    workdir = Path(ctx.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    raw_path, weekly_path = workdir / raw_name, workdir / weekly_name
    raw_path.write_text(fetched.raw_csv)
    weekly.weekly_frame(values, name).to_csv(weekly_path, index=False)
    raw_origin = sources.origin(fetched, file="raw", frequency=frequency)
    units = (sources.WEATHER_VARIABLES[plan.variable].weekly_units if plan.variable else plan.units)
    weekly_origin = sources.origin(fetched, file="weekly", frequency="weekly", column=name, units=units,
                                   source_frequency=frequency, raw_filename=raw_name,
                                   conversion={k: v for k, v in report.items() if k != "frequency"})
    what = plan.series_id or f"{plan.location['name']}, {plan.variable}"
    covered = f"{report['n_weeks'] - report['n_missing']} of {report['n_weeks']} weeks"
    summary = (f"{src.title}: {what} ({frequency}, {plan.units}) on weeks {report['first_week']}.."
               f"{report['last_week']}: {covered} filled ({report['method'].replace('_', ' ')})"
               + (f", {report['n_missing']} empty" if report["n_missing"] else ""))
    return {"source": plan.source, "domain": plan.domain, "series_id": plan.series_id,
            "location": plan.location["id"] if plan.location else None, "variable": plan.variable,
            "name": name, "title": plan.title, "frequency": frequency, "method": report["method"],
            "n_weeks": report["n_weeks"], "n_missing": report["n_missing"],
            "first_week": report["first_week"], "last_week": report["last_week"],
            "raw_filename": raw_name, "weekly_filename": weekly_name, "summary": summary,
            # finalize moves these onto the files and drops them from the result
            "_files": [{"path": str(raw_path), "filename": raw_name, "origin": raw_origin},
                       {"path": str(weekly_path), "filename": weekly_name, "origin": weekly_origin}]}


def finalize_fetch(store, job, result: dict) -> None:
    """Save both files with their origins, approve the source for the project, finish the result."""
    files = result.pop("_files")
    raw_spec, weekly_spec = files
    raw = store.add_file(job.project_id, raw_spec["filename"], Path(raw_spec["path"]).read_bytes(),
                         origin=raw_spec["origin"])
    wk_origin = {**weekly_spec["origin"], "raw_file_id": raw.id}
    wk = store.add_file(job.project_id, weekly_spec["filename"], Path(weekly_spec["path"]).read_bytes(),
                        origin=wk_origin)
    approved = list(store.get_project_settings(job.project_id).get("approved_sources") or [])
    if result["source"] not in approved:
        store.update_project_settings(job.project_id, approved_sources=[*approved, result["source"]])
    result.update(raw_file_id=raw.id, weekly_file_id=wk.id,
                  summary=f"{result['summary']}. Saved {raw.filename} (file {raw.id}) and {wk.filename} "
                          f"(file {wk.id}, column {result['name']}); merge it onto a package with data prep "
                          "(join_weekly).")
