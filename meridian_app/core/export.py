"""Run export: an Excel workbook of a run's results, or a bundle (zip) that also holds the
data, the scorecard and the Meridian model file (docs/S6_SPEC.md).

The API assembles an ExportInput from the store; the export_run job (CPU lane) adds the
weekly series and response curves from the run's folder and writes the files. The Summary,
Channels and Contributions sheets are read back by core/reference.read_export, so an export
can serve as a reference for a later run.
"""
import json
import zipfile
from pathlib import Path

from pydantic import BaseModel, Field

from meridian_app.core.reference import EXPORT_TITLE

# Summary labels that read_export relies on
S_OUTCOME = "Outcome"
S_EVAL_SET = "Fit on"


class ExportInput(BaseModel):
    project: str
    run_id: int
    config_id: str
    config_name: str
    package_id: str
    preset: str
    finished_at: str | None = None
    promoted: bool = False
    outcome: str  # scorecard outcome: revenue / kpi
    outcome_note: str
    weeks: int | None = None
    start: str | None = None
    end: str | None = None
    scorecard: dict
    config: dict
    dictionary: list[dict] = Field(default_factory=list)
    prior_channels: list[dict] = Field(default_factory=list, description="stage-0 prior ROAS per channel")
    optimizations: list[dict] = Field(default_factory=list, description="OptimizationResult dumps + id")
    checks: dict | None = Field(None, description="ExpectationReport dump")
    spec: dict[str, str] = Field(default_factory=dict)
    exported_at: str = ""


def _pct(x: float | None) -> float | None:
    return None if x is None else round(x, 6)


def write_workbook(path: str | Path, data: ExportInput, timeseries=None, curves=None) -> Path:
    """The run as an .xlsx workbook, one table per sheet. `timeseries` / `curves` are a
    RunTimeseries / RunCurves (or None: the sheet then says why it is empty)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    sc = data.scorecard
    cl = float(sc.get("confidence_level") or 0.9)
    unit = "revenue" if data.outcome == "revenue" else "KPI units"
    known = {v["id"]: v for v in data.dictionary}
    wb = Workbook()
    bold = Font(bold=True)

    def sheet(title: str, header: list[str], rows: list[list], note: str = "", first: bool = False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        if note:
            ws.append([note])
            ws["A1"].font = Font(italic=True)
        ws.append(header)
        for c in ws[ws.max_row]:
            c.font = bold
        for r in rows:
            ws.append(r)
        ws.freeze_panes = ws.cell(row=ws.max_row - len(rows) + 1, column=1) if rows else None
        for i, h in enumerate(header, start=1):
            width = max([len(str(h))] + [len(f"{r[i - 1]:,.2f}" if isinstance(r[i - 1], float) else str(r[i - 1]))
                                         for r in rows[:200] if i - 1 < len(r) and r[i - 1] is not None])
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = min(max(10, width + 2), 60)
        return ws

    # Summary: title row, then label | value (read_export reads these labels)
    fits = {f["eval_set"]: f for f in sc.get("fit") or []}
    holdout = (data.config.get("holdout") or {}).get("mode", "none") != "none"
    eval_set = "test" if holdout and "test" in fits else "all"
    fit = fits.get(eval_set) or {}
    conv = sc.get("convergence") or {}
    contrib = sc.get("contributions") or {}
    checks = data.checks or {}
    spend = sum(c.get("spend") or 0 for c in sc.get("channels") or [])
    summary = [
        ("Project", data.project), ("Run", f"run {data.run_id} · {data.config_name}"), ("Config", data.config_id),
        ("Package", data.package_id), ("Sampler preset", data.preset), ("Fitted at", data.finished_at or ""),
        ("Promoted (project reference run)", "yes" if data.promoted else "no"),
        (S_OUTCOME, data.outcome_note),
        ("ROAS unit", f"{unit} per unit of spend"), ("Interval", f"{cl:.0%} credible interval"),
        ("Weeks", data.weeks), ("First week", data.start or ""), ("Last week", data.end or ""),
        (S_EVAL_SET, {"all": "all data", "test": "test weeks (holdout)"}[eval_set]),
        ("R²", fit.get("r2")), ("MAPE", fit.get("mape")), ("wMAPE", fit.get("wmape")),
        ("Max R-hat", conv.get("max_rhat")), ("Converged (max R-hat ≤ 1.2)", {True: "yes", False: "no"}.get(conv.get("converged"), "")),
        ("Baseline %", _pct(contrib.get("baseline_pct"))), ("Media %", _pct(contrib.get("media_pct"))),
        ("Non-media %", _pct(contrib.get("non_media_pct"))), ("Total outcome", contrib.get("total_outcome")),
        ("Total media spend", spend or None),
        ("Expectations passed", checks.get("n_pass")), ("Expectations failed", checks.get("n_fail")),
        ("Exported at", data.exported_at),
    ]
    ws = wb.active
    ws.title = "Summary"
    ws.append([EXPORT_TITLE, ""])
    ws["A1"].font = Font(bold=True, size=13)
    for label, value in summary:
        ws.append([label, value])
    for w in sc.get("warnings") or []:
        ws.append(["Scorecard warning", w])
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 34, 70

    sheet("Model spec", ["Setting", "Value"], [[k, v] for k, v in data.spec.items()])
    sheet("Priors", ["Parameter", "Variable", "Name", "Family", "loc", "scale", "low", "high", "value", "Source",
                     "Rationale"],
          [[p.get("parameter"), p.get("variable") or "(all)", (known.get(p.get("variable") or "") or {}).get("name", ""),
            p.get("family"), p.get("loc"), p.get("scale"), p.get("low"), p.get("high"), p.get("value"),
            p.get("source"), p.get("rationale", "")] for p in data.config.get("priors") or []],
          note="Explicit priors of the config; parameters without a row use Meridian's defaults.")
    sheet("Convergence", ["Parameter", "Max R-hat"],
          [[k, v] for k, v in sorted((conv.get("by_parameter") or {}).items(), key=lambda kv: -(kv[1] or 0))],
          note=f"Max R-hat {conv.get('max_rhat')}; parameters over 1.1: {conv.get('n_over_1_1', 0)}, "
               f"over 1.2: {conv.get('n_over_1_2', 0)}.")

    prior = {p.get("variable") or p.get("channel"): p for p in data.prior_channels}
    rows = []
    for c in sc.get("channels") or []:
        v = known.get(c.get("variable") or "") or {}
        pr = prior.get(c.get("variable")) or prior.get(c.get("channel")) or {}
        rows.append([c.get("channel"), c.get("variable"), v.get("driver"), v.get("period"), v.get("channel_type"),
                     c.get("spend"), c.get("incremental_outcome"), c.get("incremental_outcome_lo"),
                     c.get("incremental_outcome_hi"), c.get("roas"), c.get("roas_lo"), c.get("roas_hi"), c.get("mroas"),
                     c.get("cpik"), _pct(c.get("pct_of_outcome")), pr.get("roas_mean"), pr.get("roas_lo"),
                     pr.get("roas_hi")])
    sheet("Channels", ["Channel", "Variable", "Driver", "Period", "Channel type", "Spend", "Incremental outcome",
                       "Incremental low", "Incremental high", "ROAS", "ROAS low", "ROAS high", "mROAS", "CPIK",
                       "% of outcome", "Prior ROAS mean", "Prior ROAS low", "Prior ROAS high"], rows,
          note=f"ROAS and incremental outcome in {unit}; low / high = {cl:.0%} interval; prior ROAS from stage-0.")

    rows = [["Baseline", "baseline", "", "", _pct(contrib.get("baseline_pct")), None, None, None]]
    for c in sc.get("channels") or []:
        v = known.get(c.get("variable") or "") or {}
        rows.append([c.get("channel"), "media", c.get("variable"), v.get("driver"), _pct(c.get("pct_of_outcome")),
                     None, None, c.get("incremental_outcome")])
    for n in sc.get("non_media") or []:
        v = known.get(n.get("variable") or "") or {}
        rows.append([n.get("name"), "non-media", n.get("variable"), v.get("driver"), _pct(n.get("pct_of_outcome")),
                     _pct(n.get("pct_lo")), _pct(n.get("pct_hi")), n.get("incremental_outcome")])
    sheet("Contributions", ["Name", "Kind", "Variable", "Driver", "% of outcome", "% low", "% high",
                            "Incremental outcome"], rows, note=f"Share of total outcome ({unit}).")
    sheet("Priors vs posterior", ["Parameter", "Variable", "Prior mean", "Prior sd", "Posterior mean", "Posterior sd",
                                  "Shift (prior sds)", "sd ratio"],
          [[p.get("parameter"), p.get("variable"), p.get("prior_mean"), p.get("prior_sd"), p.get("posterior_mean"),
            p.get("posterior_sd"), p.get("shift_sd"), p.get("sd_ratio")] for p in sc.get("prior_shift") or []],
          note="sd ratio near 1 with a small shift = the data added little to the prior (prior echo).")

    if timeseries is not None:
        comps = timeseries.components
        rows = [[t, timeseries.actual[i], timeseries.expected[i], timeseries.expected_lo[i], timeseries.expected_hi[i],
                 timeseries.baseline[i], *(c.values[i] for c in comps)]
                + ([("test" if timeseries.holdout[i] else "train")] if timeseries.holdout else [])
                for i, t in enumerate(timeseries.times)]
        sheet("Weekly", ["Week", "Actual", "Fitted", "Fitted low", "Fitted high", "Baseline", *(c.name for c in comps)]
              + (["Set"] if timeseries.holdout else []), rows,
              note=f"Per week, in {unit}: actual, fitted (posterior mean) and each channel's contribution.")
    else:
        sheet("Weekly", ["Week"], [], note="Weekly series not available for this run.")

    if curves is not None:
        rows = [[ch.channel, ch.variable, p.multiplier, p.spend, p.incremental, p.incremental_lo, p.incremental_hi,
                 p.roas, p.mroas] for ch in curves.channels for p in ch.points]
        w = curves.window
        sheet("Response curves", ["Channel", "Variable", "Spend multiplier", "Spend", "Incremental outcome",
                                  "Incremental low", "Incremental high", "ROAS", "mROAS"], rows,
              note=f"Window {getattr(w, 'start', '')} to {getattr(w, 'end', '')}; spend as a multiple of the "
                   f"window's spend; outcome in {unit}.")
    else:
        sheet("Response curves", ["Channel"], [], note="Response curves not available for this run.")

    rows = []
    for o in data.optimizations:
        q, tot = o.get("request") or {}, o.get("totals") or {}
        name = q.get("name") or f"optimization {o.get('id')}"
        bounds = f"{q.get('default_lower_pct', -30):+g}% to {q.get('default_upper_pct', 30):+g}%"
        rows.append([name, q.get("objective"), bounds, "TOTAL", tot.get("current_spend"), tot.get("optimized_spend"),
                     None, tot.get("current_incremental"), tot.get("optimized_incremental"), tot.get("lift_pct")])
        for c in o.get("channels") or []:
            rows.append([name, q.get("objective"), bounds, c.get("channel"), c.get("current_spend"),
                         c.get("optimized_spend"), c.get("delta_pct"), c.get("current_incremental"),
                         c.get("optimized_incremental"), None])
    sheet("Optimization", ["Scenario", "Objective", "Channel bounds", "Channel", "Current spend", "Optimized spend",
                           "Spend change %", "Current incremental", "Optimized incremental", "Lift %"], rows,
          note="Saved optimization scenarios of this run." if rows else "No optimization scenarios saved for this run.")

    sheet("Expectations", ["Check", "Subject", "Status", "Value", "Expected", "Severity", "Source", "Message"],
          [[c.get("label"), c.get("subject"), c.get("status"), c.get("value"), c.get("expected"), c.get("severity"),
            c.get("source"), c.get("message")] for c in checks.get("checks") or []])
    ws = wb.create_sheet("Config")
    ws.append(["ModelConfig JSON (paste into a file to reproduce the run)"])
    for line in json.dumps(data.config, indent=2).splitlines():
        ws.append([line])
    ws.column_dimensions["A"].width = 100

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def write_bundle(path: str | Path, workbook: Path, data: ExportInput, *, run_dir: Path, package_frame=None) -> Path:
    """A zip with the workbook, the config, the package's dictionary and weekly data, the
    scorecard and the Meridian model file (when the run saved one)."""
    path = Path(path)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.write(workbook, workbook.name)
        z.writestr("config.json", json.dumps(data.config, indent=2))
        z.writestr("scorecard.json", json.dumps(data.scorecard, indent=2))
        z.writestr("dictionary.json", json.dumps(data.dictionary, indent=2))
        if package_frame is not None:
            z.writestr("data.csv", package_frame.to_csv(index=False))
        model = Path(run_dir) / "model.binpb"
        if model.exists():
            z.write(model, "model.binpb")
        z.writestr("README.txt", (
            f"{EXPORT_TITLE}: run {data.run_id} of project {data.project}.\n"
            f"{workbook.name}: results. config.json: the ModelConfig. dictionary.json + data.csv: the data package.\n"
            "model.binpb: the fitted Meridian model (meridian.schema.serde.meridian_serde.load_meridian), if present.\n"))
    return path
