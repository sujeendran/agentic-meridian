"""DataPackage: an immutable, Meridian-ready dataset plus its dictionary.

On disk (one folder per package, `<project>/packages/<package_id>/`):
    data.parquet      tidy weekly frame: "time" (YYYY-MM-DD str) [+ "geo"] + data columns
    dictionary.json   list[VariableDef]: variable id -> role, columns, unit, driver, ...
    validation.json   ValidationReport
    package.json      PackageMeta
    prep.py           the script that rebuilt it (recipe call or data-prep agent steps)
Media variables reference an exposure column and a spend column; everything
else references one column. Configs name variables by `VariableDef.id`; the
Meridian channel name is `VariableDef.name`.

Owner: data-package agent (implements the functions marked NotImplementedError).
"""
import hashlib
import json
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

Role = Literal["time", "geo", "kpi", "revenue_per_kpi", "population", "media", "non_media",
               "control", "organic_media", "excluded", "other"]
Severity = Literal["error", "warning", "info"]


class VariableDef(BaseModel):
    id: str = Field(description="Stable id, e.g. 'var_1050113' or 'LINEAR_TV'")
    name: str = Field(description="Unique display name; used as the Meridian channel name")
    role: Role
    column: str | None = Field(None, description="Data column for non-media roles")
    exposure_column: str | None = Field(None, description="Media: impressions/GRPs/clicks column")
    spend_column: str | None = Field(None, description="Media: spend column")
    unit: str = ""
    driver: str | None = Field(None, description="Business driver, e.g. 'LINEAR TV' (pools year splits)")
    channel_type: str | None = Field(None, description="e.g. linear_tv, olv, ott, social, search, "
                                     "retail_media, sponsored_products, pr, display, multicultural, promo, price")
    period: str | None = Field(None, description="Fiscal period for year-split variables, e.g. 'FY24'")
    source_columns: list[str] = Field(default_factory=list)
    transform: str = ""
    excluded_reason: str = ""


class ValidationIssue(BaseModel):
    severity: Severity
    code: str  # e.g. "nan", "negative", "zero_spend_with_exposure", "spend_equals_exposure", "sparse"
    variable: str | None = None
    message: str


class ValidationReport(BaseModel):
    issues: list[ValidationIssue] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(i.severity == "error" for i in self.issues)


class RawFile(BaseModel):
    name: str
    sha256: str


class PackageMeta(BaseModel):
    id: str = Field(description="'pkg_' + content hash of data + dictionary")
    project_id: str
    name: str
    variant: str = ""  # e.g. "pooled", "year_split"
    description: str = ""
    created_at: str = ""
    created_by: str = "system"
    geo_column: str | None = None  # None = national
    n_geos: int = 1
    n_times: int
    start: str
    end: str
    recipe: str = ""
    raw_files: list[RawFile] = Field(default_factory=list)


class DataPackage(BaseModel):
    meta: PackageMeta
    dictionary: list[VariableDef]
    validation: ValidationReport = Field(default_factory=ValidationReport)
    path: str

    def var(self, variable_id: str) -> VariableDef:
        for v in self.dictionary:
            if v.id == variable_id:
                return v
        raise KeyError(f"unknown variable {variable_id!r} in package {self.meta.id}")

    def by_role(self, role: Role) -> list[VariableDef]:
        return [v for v in self.dictionary if v.role == role]

    def frame(self) -> pd.DataFrame:
        return pd.read_parquet(Path(self.path) / "data.parquet")


def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
    """Canonical frame: "time" as YYYY-MM-DD str first [then "geo"], rows sorted, fresh index."""
    if "time" not in frame.columns:
        raise ValueError("package frame needs a 'time' column")
    df = frame.copy()
    if pd.api.types.is_datetime64_any_dtype(df["time"]):
        df["time"] = df["time"].dt.strftime("%Y-%m-%d")
    else:
        df["time"] = df["time"].astype(str)
    keys = ["geo", "time"] if "geo" in df.columns else ["time"]
    df = df[["time"] + (["geo"] if "geo" in df.columns else [])
            + [c for c in df.columns if c not in ("time", "geo")]]
    return df.sort_values(keys, kind="stable").reset_index(drop=True)


def _dictionary_json(dictionary: list[VariableDef]) -> str:
    return json.dumps([v.model_dump(mode="json") for v in dictionary], sort_keys=True,
                      separators=(",", ":"))


def package_id(frame: pd.DataFrame, dictionary: list[VariableDef]) -> str:
    """'pkg_' + sha256(row hashes + column names + dictionary JSON)[:12]; frame must be normalized."""
    h = hashlib.sha256(pd.util.hash_pandas_object(frame, index=False).to_numpy().tobytes())
    h.update("\x1f".join(map(str, frame.columns)).encode())
    h.update(_dictionary_json(dictionary).encode())
    return "pkg_" + h.hexdigest()[:12]


def save_package(packages_dir: Path, *, project_id: str, name: str, frame: pd.DataFrame,
                 dictionary: list[VariableDef], variant: str = "", description: str = "",
                 recipe: str = "", raw_files: list[RawFile] = (), prep_script: str = "",
                 created_by: str = "system") -> DataPackage:
    """Validate, hash and write a package folder; return it (idempotent per content)."""
    df = _normalize(frame)
    pid = package_id(df, dictionary)
    packages_dir = Path(packages_dir)
    final = packages_dir / pid
    if (final / "package.json").exists():
        return load_package(final)
    report = validate(df, dictionary)
    geo = "geo" if "geo" in df.columns else None
    times = sorted(df["time"].unique())
    meta = PackageMeta(
        id=pid, project_id=project_id, name=name, variant=variant, description=description,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), created_by=created_by,
        geo_column=geo, n_geos=int(df[geo].nunique()) if geo else 1, n_times=len(times),
        start=times[0] if times else "", end=times[-1] if times else "", recipe=recipe,
        raw_files=list(raw_files))
    # Write into a temp folder, then rename, so readers never see a half-written package.
    packages_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{pid}-", dir=packages_dir))
    try:
        df.to_parquet(tmp / "data.parquet", index=False)
        (tmp / "dictionary.json").write_text(
            json.dumps([v.model_dump(mode="json") for v in dictionary], indent=1))
        (tmp / "validation.json").write_text(report.model_dump_json(indent=1))
        (tmp / "package.json").write_text(meta.model_dump_json(indent=1))
        (tmp / "prep.py").write_text(prep_script or f"# package {pid}: no prep script recorded\n")
        tmp.rename(final)
    except OSError:
        if not (final / "package.json").exists():
            raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)  # no-op after a successful rename
    return load_package(final)


def load_package(path: Path) -> DataPackage:
    path = Path(path)
    meta = PackageMeta.model_validate_json((path / "package.json").read_text())
    dictionary = [VariableDef.model_validate(v)
                  for v in json.loads((path / "dictionary.json").read_text())]
    vpath = path / "validation.json"
    validation = (ValidationReport.model_validate_json(vpath.read_text()) if vpath.exists()
                  else ValidationReport())
    return DataPackage(meta=meta, dictionary=dictionary, validation=validation, path=str(path))


# ---- validation -------------------------------------------------------------------------------

CORRELATION_LIMIT = 0.95
SPARSE_WEEKS = 10
_STRICT_ROLES = ("kpi", "media", "organic_media")  # NaN / negatives are errors


def data_column(v: "VariableDef") -> str | None:
    """The column holding a variable's values: exposure for media; for organic media its
    column, or its exposure column when it was moved over from paid media (no spend)."""
    if v.role == "media":
        return v.exposure_column
    if v.role == "organic_media":
        return v.column or v.exposure_column
    return v.column
_VARYING_ROLES = ("media", "organic_media", "non_media", "control")  # std 0 is an error


def is_unassigned(v: VariableDef) -> bool:
    """A variable whose role is still undecided: role 'other' with a reason starting
    'unassigned' (how suggest_import marks columns it could not classify)."""
    return v.role == "other" and v.excluded_reason.strip().lower().startswith("unassigned")


def _columns(v: VariableDef) -> list[str]:
    return [c for c in (v.column, v.exposure_column, v.spend_column) if c]


_SALES_PRICE = re.compile(r"(computed|derived|calculated) from (dollar |unit |volume )?sales"
                         r"|(dollars?|sales) ?(/|÷|per) ?(units?|volume|lbs?|pounds?)", re.I)


_COMPETITOR = re.compile(r"\bcomp(etitors?|etition)?\b|\bcomp_|competitor", re.I)


def is_price(v: VariableDef) -> bool:
    """The brand's own price: channel type 'price'; without a channel type, 'price' in its name, id
    or column (a competitor's price is a separate driver)."""
    if v.channel_type:
        return v.channel_type == "price"
    text = " ".join(x for x in (v.name, v.id, v.column) if x)
    return "price" in text.lower() and not _COMPETITOR.search(text)


def price_driver_issues(drivers: list[VariableDef]) -> list[tuple[str, str, str | None]]:
    """(code, message, variable) for price drivers that leak the KPI or double up. `drivers` are the
    variables that enter the model as non-media treatments or controls."""
    prices = [v for v in drivers if is_price(v)]
    out: list[tuple[str, str, str | None]] = []
    groups = dict.fromkeys(v.driver or v.id for v in prices)  # year splits of one price are one driver
    if len(groups) > 1:
        names = ", ".join(f"{v.id} ({v.name})" for v in prices)
        out.append(("multiple_price_drivers",
                    f"{len(groups)} price drivers ({names}): keep one, the shelf or base price (the regular price "
                    "before promotions). An average price computed from sales moves with promotions and mix, so "
                    "as a driver it overlaps the base price and leaks the KPI: make it 'other'", None))
    for v in prices:
        if _SALES_PRICE.search(v.excluded_reason or "") or _SALES_PRICE.search(v.transform or ""):
            out.append(("sales_price_driver",
                        f"{v.id} ({v.name}) is a driver, but its note says it is computed from sales: such a "
                        "price moves with promotions and mix and leaks the KPI; use the shelf or base price as "
                        "the driver and make this one 'other' (or revenue_per_kpi if it is per KPI unit)", v.id))
    return out


def validate(frame: pd.DataFrame, dictionary: list[VariableDef]) -> ValidationReport:
    """Deterministic data checks; see docs/S1_SPEC.md §Data package for the list."""
    issues: list[ValidationIssue] = []

    def add(severity: Severity, code: str, message: str, variable: str | None = None):
        issues.append(ValidationIssue(severity=severity, code=code, variable=variable,
                                      message=message))

    for field in ("id", "name"):
        values = [getattr(v, field) for v in dictionary]
        for dup in sorted({x for x in values if values.count(x) > 1}):
            add("error", f"duplicate_{field}", f"dictionary {field} {dup!r} is not unique", dup)
    for v in dictionary:
        if v.role == "excluded" and not (v.excluded_reason or "").strip():
            add("warning", "excluded_without_reason", f"{v.id} ({v.name}) is excluded without a reason; say why "
                "(duplicate, leakage, constant, ...) so the choice can be reviewed", v.id)
    for code, message, vid in price_driver_issues([v for v in dictionary if v.role in ("non_media", "control")]):
        add("warning", code, message, vid)

    # time (+ geo)
    geo = "geo" if "geo" in frame.columns else None
    if "time" not in frame.columns:
        add("error", "missing_column", "frame has no 'time' column")
    else:
        t = pd.to_datetime(frame["time"].astype(str), format="%Y-%m-%d", errors="coerce")
        if t.isna().any():
            add("error", "time_unparseable",
                f"{int(t.isna().sum())} time values are not YYYY-MM-DD dates")
        else:
            gt = pd.DataFrame({"g": frame[geo] if geo else 0, "t": t})
            dupes = int(gt.duplicated().sum())
            if dupes:
                add("error", "time_duplicate", f"{dupes} duplicate time values"
                    + (" within a geo" if geo else ""))
            steps = gt.drop_duplicates().sort_values(["g", "t"]).groupby("g")["t"].diff()
            steps = steps.dropna().dt.days
            bad = steps[steps != 7]
            if len(bad):
                add("warning", "cadence",
                    f"{len(bad)} time steps are not 7 days ({int((bad > 7).sum())} gaps; "
                    f"steps seen: {sorted(set(bad.astype(int).tolist()))[:5]})")

    def weekly(col: str) -> pd.Series:
        """Numeric series per time period (summed over geos)."""
        s = pd.to_numeric(frame[col], errors="coerce")
        return s.groupby(frame["time"]).sum(min_count=1) if geo and "time" in frame else s

    media_units: dict[str, str] = {}
    exposures: dict[str, pd.Series] = {}
    for v in dictionary:
        missing = [c for c in _columns(v) if c not in frame.columns]
        for c in missing:
            add("error", "missing_column", f"{v.name}: column {c!r} is not in the frame", v.id)
        if v.role in ("excluded", "other", "time", "geo"):
            continue
        if v.role == "media" and not (v.exposure_column and v.spend_column):
            add("error", "media_columns", f"{v.name}: media needs exposure_column and spend_column",
                v.id)
            continue
        if v.role != "media" and not v.column and not (v.role == "organic_media" and v.exposure_column):
            add("error", "missing_column", f"{v.name}: role {v.role} needs a column", v.id)
            continue
        if missing:
            continue
        strict = v.role in _STRICT_ROLES
        for c in _columns(v):
            raw = pd.to_numeric(frame[c], errors="coerce")
            n_nan = int(raw.isna().sum())
            if n_nan:
                add("error" if strict else "warning", "nan",
                    f"{v.name}: {n_nan} missing or non-numeric values in {c!r}", v.id)
            if strict and (raw < 0).any():
                add("error", "negative", f"{v.name}: {int((raw < 0).sum())} negative values in {c!r}",
                    v.id)
        main = data_column(v)
        values = pd.to_numeric(frame[main], errors="coerce")
        if v.role in _VARYING_ROLES and values.dropna().nunique() <= 1:
            add("error", "invariant", f"{v.name}: {main!r} is constant (std 0)", v.id)
        if v.role in _VARYING_ROLES:
            active = int((weekly(main).fillna(0) != 0).sum())
            if active < SPARSE_WEEKS:
                add("warning", "sparse", f"{v.name}: only {active} non-zero week(s)", v.id)
        if v.role != "media":
            continue
        exp, spend = weekly(v.exposure_column).fillna(0), weekly(v.spend_column).fillna(0)
        media_units[v.id] = v.unit
        exposures[v.id] = pd.to_numeric(frame[v.exposure_column], errors="coerce")
        if spend.sum() == 0:
            add("error", "zero_total_spend", f"{v.name}: total spend is 0 (Meridian rejects this)",
                v.id)
        n = int(((exp > 0) & (spend == 0)).sum())
        if n and spend.sum() != 0:
            add("warning", "zero_spend_with_exposure",
                f"{v.name}: {n} week(s) with exposure but zero spend", v.id)
        n = int(((spend > 0) & (exp == 0)).sum())
        if n:
            add("warning", "spend_without_exposure",
                f"{v.name}: {n} week(s) with spend but zero exposure", v.id)
        if spend.abs().sum() > 0 and np.allclose(exp.to_numpy(), spend.to_numpy(), rtol=1e-9,
                                                 atol=0):
            add("warning", "spend_equals_exposure",
                f"{v.name}: spend equals exposure in every week, so it is not paid media "
                f"(e.g. a synergy/interaction or competitor variable)", v.id)

    # KPI: zero weeks and spikes (beyond 4 scaled MADs of a centred 9-week rolling median)
    for v in dictionary:
        if v.role != "kpi" or not v.column or v.column not in frame.columns:
            continue
        k = weekly(v.column).astype(float)
        n_zero = int((k.fillna(0) == 0).sum())
        if n_zero:
            add("warning", "kpi_zero_weeks", f"{v.name}: KPI is 0 in {n_zero} week(s)", v.id)
        if len(k) >= 9:
            dev = (k - k.rolling(9, center=True, min_periods=3).median()).abs()
            mad = float(dev.median())
            if mad > 0:
                n_out = int((dev > 4 * 1.4826 * mad).sum())
                if n_out:
                    add("info", "kpi_outlier", f"{v.name}: {n_out} week(s) beyond 4 MADs of the "
                        "rolling median (promotions, holidays or data errors?)", v.id)

    # revenue_per_kpi must be a price per KPI unit (dollars / units), not a total
    kpi_cols = [v.column for v in dictionary if v.role == "kpi" and v.column in frame.columns]
    for v in dictionary:
        if v.role != "revenue_per_kpi" or not v.column or v.column not in frame.columns:
            continue
        r = weekly(v.column).astype(float)
        mean = float(r.mean()) if r.notna().any() else 0.0
        cv = float(r.std() / mean) if mean else 0.0
        corr = float(r.corr(weekly(kpi_cols[0]).astype(float))) if kpi_cols and r.nunique() > 2 else 0.0
        if corr > 0.9 or cv > 0.5:
            why = f"it moves with the KPI (correlation {corr:.2f})" if corr > 0.9 else f"it varies a lot (CV {cv:.2f})"
            add("warning", "revenue_per_kpi_not_price",
                f"{v.name}: revenue_per_kpi should be the price per KPI unit (e.g. dollars / units), but {why}; "
                "a total such as dollar sales would scale revenue by sales twice", v.id)

    # media that are off at the start or end of the window (year splits, launches)
    edge = []
    for v in dictionary:
        if v.role == "media" and v.spend_column in frame.columns:
            on = (weekly(v.spend_column).fillna(0) != 0).to_numpy()
            if on.any() and (not on[0] or not on[-1]):
                edge.append(v.name)
    if edge:
        add("info", "leading_trailing_zeros",
            f"{len(edge)} media variable(s) are off at the start or end of the window "
            f"(e.g. year splits): {', '.join(edge[:6])}" + (" ..." if len(edge) > 6 else ""))

    for v in dictionary:
        if is_unassigned(v):
            add("warning", "unassigned", f"{v.name}: no role decided ({v.excluded_reason})", v.id)

    # pairwise correlation of media exposures
    ids = [k for k, s in exposures.items() if s.dropna().nunique() > 1]
    if len(ids) > 1:
        corr = pd.DataFrame({k: exposures[k] for k in ids}).corr().to_numpy()
        names = {v.id: v.name for v in dictionary}
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                if abs(corr[i, j]) > CORRELATION_LIMIT:
                    add("warning", "high_correlation",
                        f"{names[ids[i]]} ~ {names[ids[j]]}: exposure correlation "
                        f"{corr[i, j]:.3f}", ids[i])

    units = sorted({u for u in media_units.values() if u})
    if len(units) > 1:
        add("info", "mixed_units", f"media exposures use mixed units: {', '.join(units)}")
    return ValidationReport(issues=issues)
