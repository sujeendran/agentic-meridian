"""Reference models: headline numbers from a model built outside the app, read from a file and
compared side by side with a run (docs/S6_SPEC.md).

A reference is context, never a target: nothing here scores a run against it, and the
comparison describes differences without verdicts.

Readers, tried in order by `read_reference`:
  - JSON in the ReferenceModel shape (the template);
  - the app's own run export (core/export.py), recognized by its Summary sheet's title;
  - a Meridian results workbook with summary sheets for model spec, statistics,
    ROAS, contribution, and fixed-budget optimization. Only summary sheets are read,
    never curve-data sheets.
"""
import re
from pathlib import Path

from pydantic import BaseModel, Field

EXPORT_TITLE = "Meridian Co-pilot run export"
RESULTS_SHEETS = {"Statistics", "ROAS & mROAS", "Incremental Outcome"}


class RefFit(BaseModel):
    eval_set: str = "all data"
    r2: float | None = None
    mape: float | None = Field(None, description="fraction: 0.064 = 6.4%")
    wmape: float | None = Field(None, description="fraction")
    max_rhat: float | None = None


class RefContributions(BaseModel):
    baseline_pct: float | None = None
    media_pct: float | None = None
    non_media_pct: float | None = None


class RefChannel(BaseModel):
    name: str
    variable: str | None = Field(None, description="dictionary id, when the reference uses the package's ids")
    driver: str | None = None
    period: str | None = Field(None, description="e.g. Y1 for a year-split channel")
    spend: float | None = None
    incremental: float | None = None
    roas: float | None = None
    roas_lo: float | None = None
    roas_hi: float | None = None
    mroas: float | None = None
    pct_of_outcome: float | None = Field(None, description="percent of total outcome")
    optimized_spend_change: float | None = None
    notes: str = ""


class RefNonMedia(BaseModel):
    name: str
    variable: str | None = None
    driver: str | None = None
    pct_of_outcome: float | None = None


class RefOptimization(BaseModel):
    budget: float | None = None
    spend_constraint: float | None = Field(None, description="fraction: 0.3 = each channel within ±30%")
    incremental_before: float | None = None
    incremental_after: float | None = None
    lift_pct: float | None = Field(None, description="percent: 5.7 = +5.7%")


class ReferenceModel(BaseModel):
    """Every number is optional: a report rarely has all of them."""
    name: str = ""
    source: str = Field("", description="where it comes from: file, author, date")
    notes: str = Field("", description="caveats, e.g. 'not the team's final model'")
    outcome: str = Field("", description="what its numbers measure, e.g. 'revenue (volume x price)'")
    weeks: int | None = None
    start: str | None = Field(None, description="first week, ISO date")
    end: str | None = Field(None, description="last week, ISO date")
    fit: RefFit = Field(default_factory=RefFit)
    contributions: RefContributions = Field(default_factory=RefContributions)
    channels: list[RefChannel] = Field(default_factory=list)
    non_media: list[RefNonMedia] = Field(default_factory=list)
    optimization: RefOptimization | None = None
    spec: dict[str, str] = Field(default_factory=dict, description="setup facts, label -> value")


class UnknownLayout(ValueError):
    """The file is not a layout any reader knows."""


# ---- readers ---------------------------------------------------------------------------------


def read_reference(path: str | Path) -> tuple[ReferenceModel, str]:
    """(reference, layout name). Raises UnknownLayout for files no reader recognizes."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".json":
        return ReferenceModel.model_validate_json(path.read_text()), "JSON template"
    if suffix in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            names = set(wb.sheetnames)
            if "Summary" in names and _text(_cell(wb["Summary"], 0, 0)) == EXPORT_TITLE:
                return read_export(wb), "run export"
            if RESULTS_SHEETS <= names:
                return read_results_workbook(wb), "Meridian results workbook"
        finally:
            wb.close()
        raise UnknownLayout(f"{path.name}: not a layout the app reads (a Meridian results workbook with sheets "
                            f"{', '.join(sorted(RESULTS_SHEETS))}, or a run export). Ask data prep to extract the "
                            "headline numbers into the JSON template instead")
    raise UnknownLayout(f"{path.name}: give a .json (the template) or .xlsx file")


def _rows(ws) -> list[list]:
    return [list(r) for r in ws.iter_rows(values_only=True)]


def _cell(ws, r: int, c: int):
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == r:
            return row[c] if c < len(row) else None
    return None


def _text(v) -> str:
    return "" if v is None else str(v).strip()


def _num(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _header(rows: list[list], first: str) -> tuple[int, dict[str, int]]:
    """Index of the first row whose first cell is `first` (case-insensitive) and its column map."""
    for i, r in enumerate(rows):
        if r and _text(r[0]).lower() == first.lower():
            return i, {_text(v): j for j, v in enumerate(r) if _text(v)}
    raise UnknownLayout(f"no header row starting with {first!r}")


_PERIOD = re.compile(r"[_ ]year[_ ]?(\d+)$", re.IGNORECASE)


def split_period(name: str) -> tuple[str, str | None]:
    """'LINEAR TV_Year 2' -> ('LINEAR TV', 'Y2'); names without a year suffix keep period None."""
    m = _PERIOD.search(name)
    return (name[:m.start()].strip(), f"Y{m.group(1)}") if m else (name, None)


def read_results_workbook(wb) -> ReferenceModel:
    """A Meridian results workbook (the layout of the other team's report)."""
    ref = ReferenceModel()
    names = set(wb.sheetnames)
    ids: dict[str, tuple[str | None, str, str | None]] = {}  # name -> (variable id, type, driver)
    if "Input Data" in names:
        rows = _rows(wb["Input Data"])
        h, cols = _header(rows, "user_varname")
        for r in rows[h + 1:]:
            name = _text(r[0])
            if name:
                get = lambda k: _text(r[cols[k]]) if k in cols and cols[k] < len(r) else ""  # noqa: E731
                ids[name] = (get("varname_org") or None, get("lmx_variable_type"), get("Driver") or None)
    if "Model Spec" in names:
        for r in _rows(wb["Model Spec"]):
            label, values = _text(r[0]) if r else "", [_text(v) for v in r[1:] if _text(v)]
            if label and values:
                ref.spec[label] = " · ".join(values)
    m = re.search(r"(\d+)\s*weeks?\s*\((\d{4}-\d{2}-\d{2})\s*-\s*(\d{4}-\d{2}-\d{2})\)", ref.spec.get("Time", ""))
    if m:
        ref.weeks, ref.start, ref.end = int(m.group(1)), m.group(2), m.group(3)
    ref.name = " · ".join(v for v in (ref.spec.get("Project Name"), ref.spec.get("Product")) if v)

    for r in _rows(wb["Statistics"]):
        key, value = (_text(r[1]).lower(), _num(r[2])) if len(r) > 2 else ("", None)
        if key == "rsquared":
            ref.fit.r2 = value
        elif key == "mape":
            ref.fit.mape = value
        elif key == "wmape":
            ref.fit.wmape = value
    if "r-hat" in names:
        rhats = [x for r in _rows(wb["r-hat"])[1:] if len(r) > 1 and (x := _num(r[1])) is not None]
        ref.fit.max_rhat = max(rhats) if rhats else None
    ref.fit.eval_set = "all data" if _text(ref.spec.get("holdout_id")).lower() in ("", "none") else "see spec"

    rows = _rows(wb["ROAS & mROAS"])
    h, cols = _header(rows, "Channel")
    val = lambda r, k: _num(r[cols[k]]) if k in cols and cols[k] < len(r) else None  # noqa: E731
    for r in rows[h + 1:]:
        name = _text(r[0]) if r else ""
        if not name:
            continue
        base, period = split_period(name)
        var, _, drv = ids.get(name, (None, "", None))
        spend, roas = val(r, "Spend"), val(r, "ROAS")
        prior = [f"{k} {val(r, k):g}" for k in ("ROAS Mean", "ROAS Min", "ROAS Max", "Std Dev") if val(r, k) is not None]
        ref.channels.append(RefChannel(
            name=name, variable=var, driver=_text(r[cols["Driver"]]) if "Driver" in cols else (drv or base),
            period=period, spend=spend, roas=roas, mroas=val(r, "mROAS"),
            incremental=spend * roas if spend is not None and roas is not None else None,
            notes=("prior: " + ", ".join(prior)) if prior else ""))

    rows = _rows(wb["Incremental Outcome"])
    h, cols = _header(rows, "Channel")
    pct_col = next((j for k, j in cols.items() if "meridian" in k.lower() and "contribution" in k.lower()), None)
    media = {c.name: c for c in ref.channels}
    media_pct = non_media_pct = 0.0
    for r in rows[h + 1:]:
        name = _text(r[0]) if r else ""
        pct = _num(r[pct_col]) if pct_col is not None and pct_col < len(r) else None
        if not name or pct is None:
            continue
        if name in media:
            media[name].pct_of_outcome = pct
            media_pct += pct
        else:
            var, _, drv = ids.get(name, (None, "", None))
            ref.non_media.append(RefNonMedia(name=name, variable=var, driver=drv, pct_of_outcome=pct))
            non_media_pct += pct
    ref.contributions = RefContributions(media_pct=media_pct, non_media_pct=non_media_pct,
                                         baseline_pct=100.0 - media_pct - non_media_pct)

    if "Fixed Budget Optimization" in names:
        ref.optimization = _read_optimization(_rows(wb["Fixed Budget Optimization"]), media)
        if ref.optimization:
            ref.optimization.budget = sum(c.spend for c in ref.channels if c.spend is not None) or None
    labels = " ".join(_text(v) for r in _rows(wb["Fixed Budget Optimization"])[:1] for v in r) if (
        "Fixed Budget Optimization" in names) else ""
    ref.outcome = "revenue (the report labels incremental outcome as revenue)" if "revenu" in labels.lower() else ""
    return ref


def _read_optimization(rows: list[list], media: dict[str, RefChannel]) -> RefOptimization | None:
    """Three side-by-side tables, each starting with a 'channel' column: spend shares, spend
    change per channel, incremental outcome (non_optimized / per-channel change / optimized)."""
    head = next((i for i, r in enumerate(rows) if sum(_text(v).lower() == "channel" for v in r) >= 2), None)
    if head is None:
        return None
    starts = [j for j, v in enumerate(rows[head]) if _text(v).lower() == "channel"]
    opt = RefOptimization()
    for r in rows[head + 1:]:
        if len(starts) >= 2 and starts[1] + 1 < len(r):
            name, change = _text(r[starts[1]]), _num(r[starts[1] + 1])
            if name in media and change is not None:
                media[name].optimized_spend_change = change
        if len(starts) >= 3 and starts[2] + 1 < len(r):
            label, value = _text(r[starts[2]]).lower(), _num(r[starts[2] + 1])
            if label == "non_optimized":
                opt.incremental_before = value
            elif label == "optimized":
                opt.incremental_after = value
    if opt.incremental_before and opt.incremental_after is not None:
        opt.lift_pct = 100.0 * (opt.incremental_after - opt.incremental_before) / opt.incremental_before
    return opt


def read_export(wb) -> ReferenceModel:
    """The app's own run export (core/export.py writes these sheets)."""
    from meridian_app.core import export as ex
    summary = {_text(r[0]): r[1] for r in _rows(wb["Summary"])[1:] if r and _text(r[0]) and len(r) > 1}
    ref = ReferenceModel(name=_text(summary.get("Run")), source=f"run export: {_text(summary.get('Project'))}",
                         outcome=_text(summary.get(ex.S_OUTCOME)),
                         weeks=int(_num(summary.get("Weeks")) or 0) or None,
                         start=_text(summary.get("First week")) or None, end=_text(summary.get("Last week")) or None)
    ref.fit = RefFit(eval_set=_text(summary.get(ex.S_EVAL_SET)) or "all data", r2=_num(summary.get("R²")),
                     mape=_num(summary.get("MAPE")), wmape=_num(summary.get("wMAPE")),
                     max_rhat=_num(summary.get("Max R-hat")))
    ref.contributions = RefContributions(baseline_pct=_num(summary.get("Baseline %")),
                                         media_pct=_num(summary.get("Media %")),
                                         non_media_pct=_num(summary.get("Non-media %")))
    rows = _rows(wb["Channels"])
    h, cols = _header(rows, "Channel")
    for r in rows[h + 1:]:
        if not r or not _text(r[0]):
            continue
        get = lambda k: r[cols[k]] if k in cols and cols[k] < len(r) else None  # noqa: E731
        ref.channels.append(RefChannel(
            name=_text(r[0]), variable=_text(get("Variable")) or None, driver=_text(get("Driver")) or None,
            period=_text(get("Period")) or None, spend=_num(get("Spend")), incremental=_num(get("Incremental outcome")),
            roas=_num(get("ROAS")), roas_lo=_num(get("ROAS low")), roas_hi=_num(get("ROAS high")),
            mroas=_num(get("mROAS")), pct_of_outcome=_num(get("% of outcome"))))
    rows = _rows(wb["Contributions"])
    h, cols = _header(rows, "Name")
    for r in rows[h + 1:]:
        if not r or _text(r[cols.get("Kind", 1)]) != "non-media":
            continue
        get = lambda k: r[cols[k]] if k in cols and cols[k] < len(r) else None  # noqa: E731
        ref.non_media.append(RefNonMedia(name=_text(r[0]), variable=_text(get("Variable")) or None,
                                         driver=_text(get("Driver")) or None, pct_of_outcome=_num(get("% of outcome"))))
    if "Model spec" in wb.sheetnames:
        ref.spec = {_text(r[0]): _text(r[1]) for r in _rows(wb["Model spec"])[1:]
                    if r and _text(r[0]) and len(r) > 1 and _text(r[1])}
    return ref


# ---- compare ---------------------------------------------------------------------------------


class CompareRow(BaseModel):
    label: str
    run: float | None = None
    reference: float | None = None
    diff: float | None = Field(None, description="run - reference")
    unit: str = ""


class ChannelCompare(BaseModel):
    key: str
    name: str
    driver: str | None = None
    period: str | None = None
    match: str = Field(description="both / run_only / reference_only")
    run_spend: float | None = None
    ref_spend: float | None = None
    run_roas: float | None = None
    run_roas_lo: float | None = None
    run_roas_hi: float | None = None
    ref_roas: float | None = None
    ref_roas_lo: float | None = None
    ref_roas_hi: float | None = None
    run_mroas: float | None = None
    ref_mroas: float | None = None
    run_pct: float | None = None
    ref_pct: float | None = None


class OptimizationCompare(BaseModel):
    ref_lift_pct: float | None = None
    ref_spend_constraint: float | None = None
    run_lift_pct: float | None = None
    run_optimization_id: int | None = None
    run_optimization_name: str = ""
    run_bounds: str = ""
    note: str = ""


class SpecRow(BaseModel):
    label: str
    run: str = ""
    reference: str = ""


class ReferenceComparison(BaseModel):
    run_id: int
    reference_id: int
    reference_name: str
    run_outcome: str
    reference_outcome: str
    banners: list[str] = Field(default_factory=list, description="like-for-like warnings")
    fit: list[CompareRow] = Field(default_factory=list)
    contributions: list[CompareRow] = Field(default_factory=list)
    drivers: list[ChannelCompare] = Field(default_factory=list, description="media summed per driver")
    channels: list[ChannelCompare] = Field(default_factory=list, description="media per variable")
    non_media: list[ChannelCompare] = Field(default_factory=list)
    optimization: OptimizationCompare | None = None
    spec: list[SpecRow] = Field(default_factory=list, description="setup facts: shared labels first")


class RunSide(BaseModel):
    """What the comparison needs from a run, assembled by the action."""
    run_id: int
    outcome: str  # scorecard outcome: revenue / kpi
    outcome_note: str  # e.g. "KPI units (sales units); ROAS in revenue via price per KPI unit"
    fit: dict | None = None  # FitMetric of the eval set used
    max_rhat: float | None = None
    contributions: dict = Field(default_factory=dict)
    channels: list[dict] = Field(default_factory=list)  # ChannelResult + driver, period, name
    non_media: list[dict] = Field(default_factory=list)  # NonMediaResult + driver
    weeks: int | None = None
    start: str | None = None
    end: str | None = None
    spec: dict[str, str] = Field(default_factory=dict)
    optimizations: list[dict] = Field(default_factory=list)  # OptimizationResult dumps (succeeded)


def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().upper())


def _row(label: str, run: float | None, ref: float | None, unit: str = "") -> CompareRow:
    return CompareRow(label=label, run=run, reference=ref, unit=unit,
                      diff=run - ref if run is not None and ref is not None else None)


def _by_driver(items: list[tuple[str, float | None, float | None, float | None, float | None]]):
    """[(driver, spend, incremental, mroas, pct)] -> {driver: (spend, incremental, roas, mroas, pct)};
    ROAS = incremental / spend, mROAS spend-weighted."""
    acc: dict[str, list] = {}
    for drv, spend, inc, mroas, pct in items:
        a = acc.setdefault(drv, [0.0, 0.0, 0.0, 0.0, 0.0, False])
        a[0] += spend or 0.0
        a[1] += inc or 0.0
        if mroas is not None and spend:
            a[2] += mroas * spend
            a[3] += spend
        a[4] += pct or 0.0
        a[5] = a[5] or inc is not None
    return {d: (a[0] or None, a[1] if a[5] else None, a[1] / a[0] if a[5] and a[0] else None,
                a[2] / a[3] if a[3] else None, a[4]) for d, a in acc.items()}


def compare(run: RunSide, ref: ReferenceModel, *, reference_id: int) -> ReferenceComparison:
    out = ReferenceComparison(run_id=run.run_id, reference_id=reference_id, reference_name=ref.name,
                              run_outcome=run.outcome_note, reference_outcome=ref.outcome or "not stated")
    shared = [k for k in ref.spec if k in run.spec]
    out.spec = ([SpecRow(label=k, run=run.spec[k], reference=ref.spec[k]) for k in shared]
                + [SpecRow(label=k, reference=v) for k, v in ref.spec.items() if k not in run.spec]
                + [SpecRow(label=k, run=v) for k, v in run.spec.items() if k not in ref.spec])
    if run.outcome == "kpi" and "revenu" in ref.outcome.lower():
        out.banners.append("ROAS is not like for like: this run's ROAS is KPI units per unit of spend, the "
                           "reference's is revenue per unit of spend.")
    if ref.weeks and run.weeks and (ref.weeks != run.weeks or (ref.start and run.start and ref.start != run.start)):
        out.banners.append(f"Different weeks: this run covers {run.weeks} weeks ({run.start} to {run.end}); the "
                           f"reference covers {ref.weeks} ({ref.start} to {ref.end}).")

    f = run.fit or {}
    out.fit = [_row("R²", f.get("r2"), ref.fit.r2), _row("MAPE", f.get("mape"), ref.fit.mape, "fraction"),
               _row("wMAPE", f.get("wmape"), ref.fit.wmape, "fraction"),
               _row("Max R-hat", run.max_rhat, ref.fit.max_rhat)]
    c = run.contributions
    out.contributions = [_row("Baseline", c.get("baseline_pct"), ref.contributions.baseline_pct, "%"),
                         _row("Media", c.get("media_pct"), ref.contributions.media_pct, "%"),
                         _row("Non-media", c.get("non_media_pct"), ref.contributions.non_media_pct, "%")]

    # media per variable: by id, then by name
    ref_by_var = {r.variable: r for r in ref.channels if r.variable}
    ref_by_name = {norm(r.name): r for r in ref.channels}
    used: set[int] = set()
    for ch in run.channels:
        r = ref_by_var.get(ch.get("variable")) or ref_by_name.get(norm(ch.get("name") or ch.get("channel")))
        if r is not None:
            used.add(id(r))
        out.channels.append(ChannelCompare(
            key=ch.get("variable") or ch.get("channel"), name=ch.get("name") or ch.get("channel"),
            driver=ch.get("driver"), period=ch.get("period"), match="both" if r else "run_only",
            run_spend=ch.get("spend"), run_roas=ch.get("roas"), run_roas_lo=ch.get("roas_lo"),
            run_roas_hi=ch.get("roas_hi"), run_mroas=ch.get("mroas"), run_pct=ch.get("pct_of_outcome"),
            **({"ref_spend": r.spend, "ref_roas": r.roas, "ref_roas_lo": r.roas_lo, "ref_roas_hi": r.roas_hi,
                "ref_mroas": r.mroas, "ref_pct": r.pct_of_outcome} if r else {})))
    for r in ref.channels:
        if id(r) not in used:
            out.channels.append(ChannelCompare(key=r.variable or r.name, name=r.name, driver=r.driver, period=r.period,
                                               match="reference_only", ref_spend=r.spend, ref_roas=r.roas,
                                               ref_roas_lo=r.roas_lo, ref_roas_hi=r.roas_hi, ref_mroas=r.mroas,
                                               ref_pct=r.pct_of_outcome))

    # media per driver (year splits summed on both sides)
    run_d = _by_driver([(norm(ch.get("driver") or split_period(ch.get("name") or ch.get("channel") or "")[0]),
                         ch.get("spend"), ch.get("incremental_outcome"), ch.get("mroas"), ch.get("pct_of_outcome"))
                        for ch in run.channels])
    ref_d = _by_driver([(norm(r.driver or split_period(r.name)[0]), r.spend,
                         r.incremental if r.incremental is not None else (
                             r.roas * r.spend if r.roas is not None and r.spend is not None else None),
                         r.mroas, r.pct_of_outcome) for r in ref.channels])
    for d in sorted(set(run_d) | set(ref_d), key=lambda k: -((run_d.get(k) or ref_d.get(k))[0] or 0)):
        a, b = run_d.get(d), ref_d.get(d)
        out.drivers.append(ChannelCompare(
            key=d, name=d, driver=d, match="both" if a and b else ("run_only" if a else "reference_only"),
            run_spend=a[0] if a else None, run_roas=a[2] if a else None, run_mroas=a[3] if a else None,
            run_pct=a[4] if a else None, ref_spend=b[0] if b else None, ref_roas=b[2] if b else None,
            ref_mroas=b[3] if b else None, ref_pct=b[4] if b else None))

    # non-media: by id, then driver or name
    ref_nm = list(ref.non_media)
    for nm in run.non_media:
        r = next((x for x in ref_nm if x.variable and x.variable == nm.get("variable")), None) or next(
            (x for x in ref_nm if norm(x.name) in (norm(nm.get("name")), norm(nm.get("label")))), None)
        if r is not None:
            ref_nm.remove(r)
        out.non_media.append(ChannelCompare(key=nm.get("variable") or nm.get("name"), name=nm.get("label") or nm.get("name"),
                                            driver=nm.get("driver"), match="both" if r else "run_only",
                                            run_pct=nm.get("pct_of_outcome"), ref_pct=r.pct_of_outcome if r else None))
    for r in ref_nm:
        out.non_media.append(ChannelCompare(key=r.variable or r.name, name=r.name, driver=r.driver,
                                            match="reference_only", ref_pct=r.pct_of_outcome))

    out.optimization = _compare_optimization(run.optimizations, ref.optimization)
    return out


def _compare_optimization(results: list[dict], ref: RefOptimization | None) -> OptimizationCompare | None:
    if ref is None and not results:
        return None
    oc = OptimizationCompare(ref_lift_pct=ref.lift_pct if ref else None,
                             ref_spend_constraint=ref.spend_constraint if ref else None)
    fixed = [r for r in results if (r.get("request") or {}).get("objective", "fixed_budget") == "fixed_budget"]

    def bounds(r: dict) -> tuple[float, float]:
        q = r.get("request") or {}
        return float(q.get("default_lower_pct", -30)), float(q.get("default_upper_pct", 30))

    pick = None
    if ref and ref.spend_constraint is not None:
        want = 100 * ref.spend_constraint
        pick = next((r for r in fixed if bounds(r) == (-want, want)), None)
    pick = pick or (fixed[0] if fixed else None)
    if pick is None:
        oc.note = "This run has no fixed-budget optimization yet: run one in Optimize to compare the lift."
        return oc
    lo, hi = bounds(pick)
    oc.run_lift_pct = (pick.get("totals") or {}).get("lift_pct")
    oc.run_optimization_id = pick.get("id")
    oc.run_optimization_name = (pick.get("request") or {}).get("name") or ""
    oc.run_bounds = f"each channel {lo:+g}% to {hi:+g}%"
    if ref and ref.spend_constraint is not None and (lo, hi) != (-100 * ref.spend_constraint, 100 * ref.spend_constraint):
        oc.note = (f"The reference used ±{100 * ref.spend_constraint:g}% per channel; this scenario uses {oc.run_bounds}, "
                   "so the lifts are not like for like.")
    elif ref and ref.spend_constraint is None:
        oc.note = "The reference doesn't state its per-channel limits, so the lifts may not be like for like."
    return oc
