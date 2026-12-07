"""ImportSpec: a declarative recipe that turns one table into DataPackages (docs/S4_SPEC.md).

The UI's import wizard and the agents edit the same spec. `run_spec` builds one
package per variant:
  as_delivered  variables as listed; a split group keeps its year parts and
                excludes its total
  pooled        kept media summed per driver; a split group keeps its total and
                excludes its parts (opt-in: suggest drafts as_delivered only)
Frame and dictionary order are deterministic (time first, then the source columns in
sheet order, then derived columns; dictionary sorted by role, stable within a role),
so equivalent inputs produce reproducible package ids.
Derived variables (`ImportSpec.derived`, docs/S7_SPEC.md) are computed by `derive` once the
weeks are parsed; their columns follow the source columns and their entries come last
within each role, so a spec without them builds exactly as before.
"""
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Callable, Literal

import numpy as np
import pandas as pd
from pydantic import (BaseModel, Field, TypeAdapter, ValidationError, field_validator,
                      model_validator)

from meridian_app.core.datapkg import (DataPackage, RawFile, Role, ValidationReport, VariableDef,
                                       is_unassigned, save_package, validate, _normalize)
from meridian_app.prep import lib

TimeKind = Literal["date", "week_code", "excel_serial"]
UNASSIGNED = "unassigned: decide a role"


class SourceRef(BaseModel):
    file_id: int | None = Field(None, description="Uploaded file id (list_files)")
    prep_output: str | None = Field(None, description="A table written by run_python, relative to "
                                    "the project's prep dir (e.g. 'dp-12/clean.parquet')")
    sheet: str | None = Field(None, description="Workbook sheet (default: the first)")

    @model_validator(mode="after")
    def _one(self):
        if (self.file_id is None) == (self.prep_output is None):
            raise ValueError("source needs exactly one of file_id / prep_output")
        return self


class TimeSpec(BaseModel):
    column: str = Field(description="Column the weekly time comes from")
    kind: TimeKind = Field("date", description="date | week_code (week_zero + 7*code) | excel_serial")
    week_zero: str = Field(lib.DEFAULT_WEEK_ZERO, description="week_code only: date of code 0")


class DictionaryRef(BaseModel):
    """A name/driver lookup table (lineage; names and drivers are applied by suggest_import)."""
    file_id: int
    sheet: str | None = None
    code: str = Field(description="Column holding the data column / variable code")
    name: str | None = None
    driver: str | None = None
    type: str | None = None


class SplitGroup(BaseModel):
    total: str = Field(description="Variable id of the total")
    parts: list[str] = Field(description="Variable ids of its year parts, in year order")


class VariantSpec(BaseModel):
    kind: Literal["as_delivered", "pooled"]
    variant: str = Field("", description="Package variant label (default: kind)")
    name: str = Field(description="Package name")
    description: str = ""


# ---- derived variables (docs/S7_SPEC.md, "Derived variables") ----------------------------------
# New columns computed from the table once its weeks are parsed (build_frame), before roles and
# variants apply, so preview, build, every variant and the replayable prep.py all see them.

DerivedKind = Literal["product", "holiday_weeks", "event_weeks", "spike_marker", "shift"]
DerivedRole = Literal["organic_media", "non_media", "control", "other", "excluded"]
NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_]{0,63}$"


class _Derived(BaseModel):
    name: str = Field(pattern=NAME_PATTERN, description="New column, and the variable's id and "
                      "name (letters, digits, _; starts with a letter)")
    driver: str | None = Field(None, description="Business driver (optional)")
    reason: str = Field("", description="Why the variable is there (shown with its transform); "
                        "required for role other / excluded")

    @field_validator("driver")
    @classmethod
    def _blank_driver(cls, v):
        return v or None


class ProductVar(_Derived):
    """Synergy: A × B (or min(A, B)), each first divided by its mean over its non-zero weeks,
    so 1 = both at their usual level."""
    kind: Literal["product"]
    role: DerivedRole = "organic_media"
    a: str = Field(description="Source column, variable id, or media driver (sum of its media)")
    b: str = Field(description="Source column, variable id, or media driver (sum of its media)")
    how: Literal["product", "min"] = Field("product", description="product, or min (overlap)")


class HolidayWeeksVar(_Derived):
    """0/1 for the weeks containing holidays (prep/holidays.py), or the weeks before them."""
    kind: Literal["holiday_weeks"]
    role: DerivedRole = "control"
    country: str = Field("US", description="ISO 3166 country code")
    subdivision: str | None = Field(None, description="State / province code, e.g. CA")
    holidays: list[str] = Field(default_factory=list, description="Holiday names as list_holidays "
                                "gives them; empty = every official holiday")
    lead_weeks: int = Field(0, ge=0, le=2, description="Mark the k weeks before the holiday's "
                            "week instead of the week itself")
    combine: bool = Field(True, description="One 0/1 column, or one per holiday named <name>_<holiday>")


class EventRange(BaseModel):
    label: str = Field(description="What happened, e.g. 'recall'")
    start: date
    end: date | None = Field(None, description="Last day (default: start)")

    @model_validator(mode="after")
    def _order(self):
        if self.end is not None and self.end < self.start:
            raise ValueError(f"event {self.label!r}: end {self.end} is before start {self.start}")
        return self


class EventWeeksVar(_Derived):
    """0/1 for the weeks that overlap any of the event date ranges."""
    kind: Literal["event_weeks"]
    role: DerivedRole = "control"
    events: list[EventRange] = Field(min_length=1)


class SpikeMarkerVar(_Derived):
    """0/1 on KPI spike weeks (core/experiment.py spike_weeks). Only for known one-off
    anomalies: marking every spike explains it away with dummies."""
    kind: Literal["spike_marker"]
    role: DerivedRole = "control"
    threshold: float = Field(3.0, gt=0, description="Scaled MADs from the 9-week rolling median")


class ShiftVar(_Derived):
    """A column moved by k weeks; edge weeks left empty take the nearest value."""
    kind: Literal["shift"]
    role: DerivedRole | None = Field(None, description="Default: the source variable's role "
                                     "(control when that role needs more than one column)")
    column: str = Field(description="Source column, variable id, or media driver (sum of its media)")
    weeks: int = Field(ge=-4, le=4, description="+k: the value from k weeks before (delayed "
                       "effect); -k: from k weeks after (pre-buying)")

    @field_validator("weeks")
    @classmethod
    def _nonzero(cls, v):
        if v == 0:
            raise ValueError("weeks must not be 0 (-4..-1 or 1..4)")
        return v


DerivedVar = Annotated[ProductVar | HolidayWeeksVar | EventWeeksVar | SpikeMarkerVar | ShiftVar,
                       Field(discriminator="kind")]
_DERIVED_ADAPTER = TypeAdapter(DerivedVar)
DERIVED_MODELS = {"product": ProductVar, "holiday_weeks": HolidayWeeksVar,
                  "event_weeks": EventWeeksVar, "spike_marker": SpikeMarkerVar, "shift": ShiftVar}


class ImportSpec(BaseModel):
    source: SourceRef
    time: TimeSpec
    geo_column: str | None = None
    dictionary: DictionaryRef | None = None
    variables: list[VariableDef] = Field(description="Every source column as a variable (role "
                                         "'other' with a reason for columns the model doesn't use)")
    split_groups: list[SplitGroup] = Field(default_factory=list)
    variants: list[VariantSpec] = Field(min_length=1)
    fiscal_year_end_month: int = Field(10, ge=1, le=12)
    derived: list[DerivedVar] = Field(default_factory=list, description="New columns computed "
                                      "from the table (synergy products, holiday / event weeks, "
                                      "spike markers, shifted columns)")


class VariableEdit(BaseModel):
    """Change some fields of one variable (fields left out are kept)."""
    id: str
    role: Role | None = None
    name: str | None = None
    driver: str | None = None
    channel_type: str | None = None
    unit: str | None = None
    period: str | None = None
    excluded_reason: str | None = None
    column: str | None = None
    exposure_column: str | None = None
    spend_column: str | None = None


def apply_edits(variables: list[VariableDef], edits: list[VariableEdit]) -> list[VariableDef]:
    """Variables with the edits applied; KeyError for unknown ids. Clearing a reason is
    automatic: a variable moved into the model loses its excluded_reason, and an unassigned
    variable given any other role loses its 'unassigned: ...' hint (excluded needs a new one)."""
    by_id = {v.id: i for i, v in enumerate(variables)}
    out = list(variables)
    for e in edits:
        if e.id not in by_id:
            raise KeyError(f"unknown variable {e.id!r}")
        i = by_id[e.id]
        update = e.model_dump(exclude={"id"}, exclude_unset=True)
        role = update.get("role")
        if role and "excluded_reason" not in update and (
                role not in ("excluded", "other") or (role != "other" and is_unassigned(out[i]))):
            update["excluded_reason"] = ""
        out[i] = out[i].model_copy(update=update)
    return out


class DerivedEdit(BaseModel):
    """Add a derived variable, or change fields of the one with this name (fields left out
    are kept). Give only the fields of its kind:
      product        a, b, how (product | min)
      holiday_weeks  country, subdivision, holidays, lead_weeks, combine
      event_weeks    events [{label, start, end}]
      spike_marker   threshold
      shift          column, weeks
    and any kind: role, driver, reason."""
    name: str = Field(description="The derived variable (new column and variable id)")
    kind: DerivedKind | None = Field(None, description="Required for a new one")
    role: DerivedRole | None = None
    driver: str | None = None
    reason: str | None = None
    a: str | None = Field(None, description="product: a column, variable id or media driver")
    b: str | None = Field(None, description="product: a column, variable id or media driver")
    how: Literal["product", "min"] | None = Field(None, description="product: product or min")
    country: str | None = Field(None, description="holiday_weeks: ISO code (default US)")
    subdivision: str | None = Field(None, description="holiday_weeks: state / province ('' clears)")
    holidays: list[str] | None = Field(None, description="holiday_weeks: names from list_holidays "
                                       "(empty = every official holiday)")
    lead_weeks: int | None = Field(None, description="holiday_weeks: 0-2 weeks before")
    combine: bool | None = Field(None, description="holiday_weeks: one column (true) or one per holiday")
    events: list[EventRange] | None = Field(None, description="event_weeks: date ranges")
    threshold: float | None = Field(None, description="spike_marker: scaled MADs (default 3)")
    column: str | None = Field(None, description="shift: a column, variable id or media driver")
    weeks: int | None = Field(None, description="shift: -4..4, not 0 (+k = later)")


def _validation_text(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(str(p) for p in err['loc'][1:]) or 'value'}: {err['msg']}"
                     for err in e.errors())


def apply_derived_edits(derived: list, edits: list[DerivedEdit] = (),
                        remove: list[str] = ()) -> list:
    """Derived variables after removing `remove` (by name) and applying `edits`: an edit for a
    new name adds a variable (kind required); for an existing one it changes the fields given
    (a different kind replaces it). ValueError with a readable message for bad edits."""
    out = list(derived)
    names = [d.name for d in out]
    for name in remove:
        if name not in names:
            raise ValueError(f"no derived variable named {name!r} (have: {', '.join(names) or 'none'})")
        out = [d for d in out if d.name != name]
        names = [d.name for d in out]
    for e in edits:
        given = {k: v for k, v in e.model_dump(exclude_unset=True).items() if v is not None}
        i = names.index(e.name) if e.name in names else None
        kind = given.get("kind") or (out[i].kind if i is not None else None)
        if kind is None:
            raise ValueError(f"derived {e.name!r} is new: give its kind ({', '.join(DERIVED_MODELS)})")
        allowed = set(DERIVED_MODELS[kind].model_fields)
        extra = sorted(set(given) - allowed)
        if extra:
            raise ValueError(f"derived {e.name!r}: {', '.join(extra)} do(es) not apply to kind {kind} "
                             f"(it takes: {', '.join(sorted(allowed - {'kind', 'name'}))})")
        if "subdivision" in given and not str(given["subdivision"]).strip():
            given["subdivision"] = None
        base = out[i].model_dump() if i is not None and out[i].kind == kind else {}
        try:
            new = _DERIVED_ADAPTER.validate_python({**base, **given, "kind": kind})
        except ValidationError as err:
            raise ValueError(f"derived {e.name!r}: {_validation_text(err)}") from None
        if i is None:
            out.append(new)
            names.append(new.name)
        else:
            out[i] = new
    return out


# ---- building ----------------------------------------------------------------------------------


@dataclass
class FileRef:
    path: Path
    sha256: str
    name: str = ""


def derive_time(table: pd.DataFrame, spec: TimeSpec) -> pd.Series:
    if spec.column not in table.columns:
        raise ValueError(f"time column {spec.column!r} is not in the table")
    col = table[spec.column]
    if spec.kind == "week_code":
        return lib.week_code_to_date(col, spec.week_zero)
    if spec.kind == "excel_serial":
        return lib.excel_serial_to_date(col)
    return pd.to_datetime(col)


def build_frame(table: pd.DataFrame, spec: ImportSpec) -> pd.DataFrame:
    """The package frame: sorted by time, 'time' (YYYY-MM-DD) first, every source column kept,
    then the derived columns. ValueError if a derived variable can't be computed."""
    return frame_and_derived(table, spec)[0]


def frame_and_derived(table: pd.DataFrame, spec: ImportSpec) -> tuple[pd.DataFrame, list[VariableDef]]:
    """(package frame, the derived variables' dictionary entries)."""
    frame = _base_frame(table, spec)
    if not spec.derived:
        return frame, []
    res = derive(frame, spec)
    if res.problems:
        raise ValueError("derived variables: " + "; ".join(res.problems))
    return res.frame, res.variables


def _base_frame(table: pd.DataFrame, spec: ImportSpec) -> pd.DataFrame:
    t = derive_time(table, spec.time)
    df = table.assign(__t=t).sort_values("__t", kind="stable").reset_index(drop=True)
    t = df.pop("__t")
    if "time" in df.columns:
        if spec.time.column != "time" and not (pd.to_datetime(df["time"]) == t).all():
            raise ValueError("column 'time' disagrees with the time spec; rename it first")
        df = df.drop(columns=["time"])
    if spec.geo_column and spec.geo_column != "geo":
        if "geo" in df.columns:
            raise ValueError("the table already has a 'geo' column besides the geo column")
        df = df.rename(columns={spec.geo_column: "geo"})
    df.insert(0, "time", t.dt.strftime("%Y-%m-%d"))
    return df


class DerivedError(ValueError):
    """A derived variable that can't be computed (reported as a spec problem)."""


@dataclass
class DerivedResult:
    frame: pd.DataFrame
    variables: list[VariableDef] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


ZERO_ONE_NOTE = "else 0"
SPIKE_WARNING = ("Warning: marking every spike explains it away with dummies; use this only for "
                 "known one-off anomalies (data errors, stock-outs, strikes), never for promotion peaks.")


def derive(frame: pd.DataFrame, spec: ImportSpec, *, rebuild: bool = False) -> DerivedResult:
    """Add the spec's derived columns to a frame from `build_frame`'s first steps (time as
    YYYY-MM-DD, sorted, geo renamed). Each derived variable may use the columns before it,
    including earlier derived ones. Problems (unknown columns or holidays, name clashes) skip
    that variable. rebuild=True: the frame already has the derived columns (recompute them
    in place to get the dictionary entries)."""
    if not spec.derived:
        return DerivedResult(frame)
    df = frame.copy()
    times = pd.to_datetime(df["time"])
    var_names = {v.id for v in spec.variables} | {v.name for v in spec.variables}
    made: set[str] = set()
    out = DerivedResult(df)
    for dv in spec.derived:
        try:
            columns, defs = _COMPUTE[dv.kind](df, times, spec, dv)
            if dv.role is not None and dv.role in ("other", "excluded") and not dv.reason.strip():
                raise DerivedError(f"role {dv.role} needs a reason")
        except (DerivedError, ValueError, KeyError) as e:
            out.problems.append(f"derived {dv.name!r}: {e}")
            continue
        clash = []
        for col in columns:
            if col in made:
                clash.append(f"{col!r} is made twice (names must be unique)")
            elif col in ("time", "geo") or (col in df.columns and not rebuild):
                clash.append(f"{col!r} clashes with an existing column (pick another name)")
            elif col in var_names:
                clash.append(f"{col!r} clashes with a variable id or name (pick another name)")
        if clash:
            out.problems.append(f"derived {dv.name!r}: " + "; ".join(clash))
            continue
        for col, values in columns.items():
            df[col] = values
        made |= set(columns)
        out.variables += defs
    return out


def _owner(spec: ImportSpec, col: str) -> VariableDef | None:
    return next((v for v in spec.variables if col in (v.column, v.exposure_column, v.spend_column)), None)


def _source(df: pd.DataFrame, spec: ImportSpec, ref: str) -> tuple[pd.Series, list[str], str]:
    """(values, source columns, display name) for a column name, a variable id (its column or
    exposure column) or a media driver (the sum of its kept media's exposure columns, e.g.
    'LINEAR TV' over its year splits), tried in that order."""
    cols = [ref] if ref in df.columns else []
    if not cols:
        v = next((v for v in spec.variables if v.id == ref), None)
        col = (v.column or v.exposure_column) if v else None
        cols = [col] if col in df.columns else []
    label = None
    if not cols:
        group = [v for v in spec.variables if v.role == "media" and v.driver == ref and v.exposure_column]
        cols, label = [v.exposure_column for v in group if v.exposure_column in df.columns], ref
    if not cols:
        sample = ", ".join(str(c) for c in list(df.columns[1:13]))
        raise DerivedError(f"unknown column {ref!r} (a table column, an earlier derived column, a "
                           f"variable id or a media driver; columns include {sample} ...)")
    for col in cols:
        if not pd.api.types.is_numeric_dtype(df[col]) or pd.api.types.is_bool_dtype(df[col]):
            raise DerivedError(f"column {col!r} is not numeric")
    values = (pd.to_numeric(df[cols[0]], errors="coerce") if len(cols) == 1
              else df[cols].apply(pd.to_numeric, errors="coerce").sum(axis=1, min_count=1))
    if label is None:
        owner = _owner(spec, cols[0])
        label = owner.name if owner else cols[0]
    return values, cols, label


def _groups(df: pd.DataFrame) -> pd.Series | None:
    return df["geo"] if "geo" in df.columns else None


def _entry(dv, col: str, *, transform: str, unit: str = "", channel_type: str | None = None,
           source_columns: list[str], role: str | None = None, driver: str | None = None) -> VariableDef:
    role = role or dv.role
    excluded = role in ("other", "excluded")
    sep = " " if transform.endswith(".") else ". "
    text = transform if (excluded or not dv.reason.strip()) else f"{transform}{sep}Reason: {dv.reason.strip()}"
    return VariableDef(id=col, name=col, role=role, column=col, unit=unit, driver=dv.driver or driver,
                       channel_type=channel_type, source_columns=source_columns, transform=text,
                       excluded_reason=dv.reason.strip() if excluded else "")


def _product(df, times, spec, dv: ProductVar):
    scaled, labels, cols = [], [], []
    for ref in (dv.a, dv.b):
        s, refs, label = _source(df, spec, ref)
        s = s.astype(float)
        nonzero = s[(s != 0) & s.notna()]
        if nonzero.empty or not float(nonzero.mean()) > 0:
            raise DerivedError(f"{label!r} has no positive non-zero weeks to scale by")
        scaled.append(s / float(nonzero.mean()))
        labels.append(label)
        cols += refs
    if dv.how == "product":
        values = scaled[0] * scaled[1]
        text = f"product of {labels[0]} × {labels[1]}, each / its mean over non-zero weeks"
    else:
        values = np.fmin(scaled[0], scaled[1])
        text = f"min of {labels[0]}, {labels[1]} (overlap), each / its mean over non-zero weeks"
    return {dv.name: values}, [_entry(dv, dv.name, transform=text, unit="index (1 = usual level)",
                                      channel_type="synergy", source_columns=cols)]


def _mark_days(times: pd.Series, days) -> np.ndarray:
    """0/1 per row: 1 when one of `days` falls in the row's week (the 7 days ending on its date)."""
    weeks = np.array(sorted(times.dt.normalize().unique()), dtype="datetime64[D]")
    marked = np.zeros(len(weeks), dtype=bool)
    if len(days) and len(weeks):
        d = np.array(sorted(days), dtype="datetime64[D]")
        idx = np.searchsorted(weeks, d, side="left")  # the first week ending on or after the day
        ok = idx < len(weeks)
        idx, d = idx[ok], d[ok]
        inside = (weeks[idx] - d).astype(int) <= 6
        marked[idx[inside]] = True
    row_weeks = times.dt.normalize().to_numpy().astype("datetime64[D]")
    return np.isin(row_weeks, weeks[marked]).astype(int)


def _slug(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^0-9a-zA-Z]+", "_", ascii_text.replace("'", "").replace("’", "")).strip("_").lower()


def _holiday_weeks(df, times, spec, dv: HolidayWeeksVar):
    from meridian_app.prep import holidays as hol
    try:
        code = hol.country_code(dv.country)
        subdiv = hol.subdivision_code(code, dv.subdivision)
    except ValueError as e:
        raise DerivedError(str(e)) from None
    where = code + (f"-{subdiv}" if subdiv else "")
    k = dv.lead_weeks
    first, last = times.min().date(), times.max().date()
    lo, hi = first - timedelta(days=6), last + timedelta(days=7 * k)
    cal = hol.holiday_calendar(code, subdiv, lo, hi)
    by_key: dict[str, str] = {}
    for h in cal:
        by_key.setdefault(h["name"].casefold(), h["name"])
    if dv.holidays:
        unknown = [n for n in dv.holidays if n.strip().casefold() not in by_key]
        if unknown:
            raise DerivedError(f"unknown holiday(s) {', '.join(map(repr, unknown))} for {where} in "
                               f"{lo} … {hi}; list_holidays shows the names")
        names = list(dict.fromkeys(by_key[n.strip().casefold()] for n in dv.holidays))
    else:
        names = list(dict.fromkeys(h["name"] for h in cal if h["kind"] == "official"))
        if not names:
            raise DerivedError(f"no official {where} holidays in {lo} … {hi}")
    offsets = range(1, k + 1) if k else [0]

    def days_of(group: list[str]) -> list[date]:
        wanted = set(group)
        return [h["date"] - timedelta(days=7 * j) for h in cal if h["name"] in wanted for j in offsets]

    lead = {0: "the week containing", 1: "the week before the week containing"}.get(
        k, f"the {k} weeks before the week containing")
    groups: list[tuple[str, list[str]]]
    if dv.combine:
        groups = [(dv.name, names)]
    else:
        groups, taken = [], set()
        for i, n in enumerate(names, 1):
            col = f"{dv.name}_{_slug(n) or f'h{i}'}"
            while col in taken:
                col += f"_{i}"
            taken.add(col)
            groups.append((col, [n]))
    columns, defs = {}, []
    for col, group in groups:
        label = ("any official holiday" if not dv.holidays and len(group) > 1 else ", ".join(group))
        columns[col] = _mark_days(times, days_of(group))
        defs.append(_entry(dv, col, transform=f"1 in {lead} {label} ({where}), {ZERO_ONE_NOTE}",
                           unit="0/1", channel_type="event", source_columns=["time"]))
    return columns, defs


def _event_weeks(df, times, spec, dv: EventWeeksVar):
    week_end = times.dt.normalize()
    week_start = week_end - pd.Timedelta(days=6)
    hit = np.zeros(len(df), dtype=bool)
    parts = []
    for ev in dv.events:
        end = ev.end or ev.start
        hit |= ((week_start <= pd.Timestamp(end)) & (week_end >= pd.Timestamp(ev.start))).to_numpy()
        parts.append(f"{ev.label} {ev.start}" + (f" … {end}" if end != ev.start else ""))
    text = f"1 in weeks overlapping {'; '.join(parts)}, {ZERO_ONE_NOTE}"
    return {dv.name: hit.astype(int)}, [_entry(dv, dv.name, transform=text, unit="0/1",
                                               channel_type="event", source_columns=["time"])]


def _spike_marker(df, times, spec, dv: SpikeMarkerVar):
    from meridian_app.core.experiment import spike_weeks
    kpi = next((v for v in spec.variables if v.role == "kpi"), None)
    if kpi is None or not kpi.column or kpi.column not in df.columns:
        raise DerivedError("needs the spec's kpi variable and its column")
    weekly = pd.to_numeric(df[kpi.column], errors="coerce").groupby(df["time"]).sum(min_count=1)
    spikes = spike_weeks(weekly.to_numpy(dtype=float), dv.threshold)
    if not spikes:
        raise DerivedError(f"no KPI week is beyond {dv.threshold:g} scaled MADs of its rolling "
                           "median; lower the threshold or drop this variable")
    spike_times = {weekly.index[i] for i in spikes}
    values = df["time"].isin(spike_times).astype(int).to_numpy()
    text = (f"1 in weeks where {kpi.name} is more than {dv.threshold:g} scaled MADs from its 9-week "
            f"rolling median ({len(spikes)} week{'s' if len(spikes) != 1 else ''}), {ZERO_ONE_NOTE}. "
            f"{SPIKE_WARNING}")
    return {dv.name: values}, [_entry(dv, dv.name, transform=text, unit="0/1", channel_type="event",
                                      source_columns=[kpi.column])]


SHIFT_ROLES = ("organic_media", "non_media", "control")


def _shift(df, times, spec, dv: ShiftVar):
    s, cols, label = _source(df, spec, dv.column)
    k = dv.weeks

    def move(s: pd.Series) -> pd.Series:
        out = s.shift(k)
        if len(s):
            if k > 0:
                out.iloc[:k] = s.iloc[0]
            else:
                out.iloc[k:] = s.iloc[-1]
        return out
    g = _groups(df)
    values = move(s) if g is None else s.groupby(g, sort=False).transform(move)
    owner = _owner(spec, cols[0]) if len(cols) == 1 else None
    role = dv.role or (owner.role if owner and owner.role in SHIFT_ROLES and owner.column == cols[0]
                       else "control")
    n = abs(k)
    weeks = f"{n} week{'s' if n > 1 else ''}"
    edge = f"{'first' if k > 0 else 'last'} " + ("week takes" if n == 1 else f"{n} weeks take")
    if k > 0:
        text = (f"{label} moved {weeks} later (each week takes the value from {weeks} before); "
                f"the {edge} the nearest value")
    else:
        text = (f"{label} moved {weeks} earlier (each week takes the value from {weeks} after); "
                f"the {edge} the nearest value")
    return {dv.name: values}, [_entry(dv, dv.name, transform=text, role=role,
                                      unit=owner.unit if owner else "",
                                      channel_type=owner.channel_type if owner else None,
                                      source_columns=cols)]


_COMPUTE = {"product": _product, "holiday_weeks": _holiday_weeks, "event_weeks": _event_weeks,
            "spike_marker": _spike_marker, "shift": _shift}


def _is_media(v: VariableDef) -> bool:
    return bool(v.exposure_column)


def variant_package(frame: pd.DataFrame, spec: ImportSpec, variant: VariantSpec,
                    derived: list[VariableDef] | None = None) -> tuple[pd.DataFrame, list[VariableDef]]:
    """(frame, ordered dictionary) for one variant. `derived`: the derived variables'
    entries from frame_and_derived (recomputed from the frame when not given). They come
    after the delivered variables within each role."""
    if derived is None:
        derived = derive(frame, spec, rebuild=True).variables if spec.derived else []
    derived = list(derived)
    by_id = {v.id: v for v in spec.variables}
    in_groups = {i for g in spec.split_groups for i in [g.total, *g.parts]}
    common = [v for v in spec.variables if not _is_media(v) and v.id not in in_groups]
    media = [v for v in spec.variables if _is_media(v) and v.id not in in_groups]
    groups: list[VariableDef] = []
    if variant.kind == "as_delivered":
        for g in spec.split_groups:
            groups += [by_id[p] for p in g.parts]
            groups.append(by_id[g.total].model_copy(update={
                "role": "excluded",
                "excluded_reason": f"duplicate: equals {' + '.join(g.parts)} (package keeps the year split)"}))
        return frame, lib.order_dictionary(common + media + groups + derived)
    media = [v if v.driver or v.role != "media" else v.model_copy(update={"driver": v.name})
             for v in media]
    pooled_frame, pooled_media = lib.pool_by_driver(frame, media)
    # A driver named like one of its own channels (no dictionary): keep names unique.
    taken = {v.name for v in common + pooled_media if not v.transform.startswith("sum of ")}
    pooled_media = [v.model_copy(update={"name": f"{v.name} (pooled)"})
                    if v.transform.startswith("sum of ") and v.name in taken else v for v in pooled_media]
    for g in spec.split_groups:
        groups.append(by_id[g.total])
        groups += [by_id[p].model_copy(update={
            "role": "excluded", "excluded_reason": f"year split of {g.total} (package uses the total)"})
            for p in g.parts]
    return pooled_frame, lib.order_dictionary(common + pooled_media + groups + derived)


def spec_problems(spec: ImportSpec, table: pd.DataFrame) -> list[str]:
    """Structural problems that stop a build (data issues come from validation)."""
    out = []
    ids = [v.id for v in spec.variables]
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        out.append(f"variable id {dup!r} is listed twice")
    known = set(ids)
    for g in spec.split_groups:
        for i in [g.total, *g.parts]:
            if i not in known:
                out.append(f"split group {g.total!r}: unknown variable {i!r}")
    if spec.time.column not in table.columns:
        out.append(f"time column {spec.time.column!r} is not in the table")
    if spec.geo_column and spec.geo_column not in table.columns:
        out.append(f"geo column {spec.geo_column!r} is not in the table")
    covered = {c for v in spec.variables for c in (v.column, v.exposure_column, v.spend_column) if c}
    covered |= {c for v in spec.variables for c in v.source_columns}
    missing = [str(c) for c in table.columns  # a 'time' column is replaced by the derived time
               if str(c) not in covered and c not in (spec.time.column, spec.geo_column, "time")]
    if missing:
        out.append(f"{len(missing)} source column(s) have no variable (list them, role 'other' "
                   f"with a reason if unused): {', '.join(missing[:12])}"
                   + (" ..." if len(missing) > 12 else ""))
    roles = [v.role for v in spec.variables]
    if roles.count("kpi") != 1:
        out.append(f"exactly one kpi variable is needed (found {roles.count('kpi')})")
    if "time" not in roles:
        out.append("no time variable (id 'time', role time, column 'time')")
    undecided = [v.id for v in spec.variables if is_unassigned(v)]
    if undecided:
        out.append(f"{len(undecided)} variable(s) still unassigned ({', '.join(undecided[:12])}"
                   + (" ..." if len(undecided) > 12 else "")
                   + "): pick a role for each; to leave one out, choose 'other' or 'excluded' "
                     "and write your own reason")
    labels = [v.variant or v.kind for v in spec.variants]
    if len(labels) != len(set(labels)):
        out.append("variant labels must be unique")
    if spec.derived and spec.time.column in table.columns:
        try:
            out += derive(_base_frame(table, spec), spec).problems
        except (ValueError, KeyError, TypeError) as e:
            out.append(f"derived variables not computed: {e}")
    return out


class VariantPreview(BaseModel):
    kind: str
    variant: str
    name: str
    package_id: str = Field(description="Id the package will have (content hash)")
    n_times: int
    start: str
    end: str
    roles: dict[str, int]
    validation: ValidationReport
    dictionary: list[VariableDef] | None = None


def preview(spec: ImportSpec, table: pd.DataFrame, *, include_dictionary: bool = False
            ) -> tuple[list[str], list[VariantPreview]]:
    """(spec problems, per-variant preview); previews are empty when there are problems."""
    from meridian_app.core.datapkg import package_id
    problems = spec_problems(spec, table)
    if problems:
        return problems, []
    frame, derived = frame_and_derived(table, spec)
    out = []
    for variant in spec.variants:
        f, d = variant_package(frame, spec, variant, derived)
        norm = _normalize(f)
        times = sorted(norm["time"].unique())
        roles: dict[str, int] = {}
        for v in d:
            roles[v.role] = roles.get(v.role, 0) + 1
        out.append(VariantPreview(
            kind=variant.kind, variant=variant.variant or variant.kind, name=variant.name,
            package_id=package_id(norm, d), n_times=len(times), start=times[0], end=times[-1],
            roles=roles, validation=validate(norm, d), dictionary=d if include_dictionary else None))
    return [], out


def prep_script(spec: ImportSpec, files: dict[int, FileRef], *, prep_dir: Path, packages_dir: Path,
                project_id: str, steps: str = "") -> str:
    """A standalone script that rebuilds the packages (run from the repo root)."""
    lines = "\n".join(f"    {fid}: FileRef(Path({str(Path(f.path).resolve())!r}), {f.sha256!r}),"
                      for fid, f in sorted(files.items()))
    body = json.dumps(spec.model_dump(mode="json", exclude_defaults=True), indent=1)
    steps_part = ""
    if steps.strip():
        steps_part = ("\n# Python steps recorded by the data-prep agent (they write the prep_output table)\n"
                      f"STEPS = {steps!r}\n"
                      "replay(STEPS, workdir=PREP_DIR / SPEC['source']['prep_output'].split('/')[0], "
                      "files={k: f.path for k, f in FILES.items()})\n")
    return ('"""Rebuilds this package from an ImportSpec (meridian_app/core/importspec.py).\n\n'
            'Run from the repo root: PYTHONPATH=. python prep.py\n"""\n'
            "import json\nfrom pathlib import Path\n\n"
            "from meridian_app.core.importspec import FileRef, ImportSpec, run_spec\n"
            + ("from meridian_app.prep.sandbox import replay\n" if steps_part else "")
            + f"\nPREP_DIR = Path({str(Path(prep_dir).resolve())!r})\n"
            f"FILES = {{\n{lines}\n}}\n"
            f"SPEC = json.loads(r'''{body}''')\n"
            + steps_part
            + "packages = run_spec(ImportSpec.model_validate(SPEC), files=FILES, prep_dir=PREP_DIR,\n"
            f"                    packages_dir=Path({str(Path(packages_dir).resolve())!r}), "
            f"project_id={project_id!r})\n"
            "print([p.meta.id for p in packages])\n")


TableLoader = Callable[[Path, str | None, str | None], pd.DataFrame]  # (path, sheet, sha256)


def load_source(spec: ImportSpec, files: dict[int, FileRef], prep_dir: Path,
                loader: TableLoader | None = None) -> pd.DataFrame:
    loader = loader or (lambda path, sheet, sha: lib.read_table(path, sheet))
    src = spec.source
    if src.file_id is not None:
        if src.file_id not in files:
            raise KeyError(f"unknown file {src.file_id}")
        f = files[src.file_id]
        return loader(Path(f.path), src.sheet, f.sha256)
    path = (Path(prep_dir) / src.prep_output).resolve()
    if not path.is_relative_to(Path(prep_dir).resolve()):
        raise ValueError("prep_output must stay inside the project's prep dir")
    if not path.exists():
        found = sorted(str(p.relative_to(Path(prep_dir).resolve())) for p in Path(prep_dir).resolve().rglob("*")
                       if p.suffix.lower() in lib.TABLE_SUFFIXES and ".tmp" not in p.parts)[:12]
        raise FileNotFoundError(f"prep output {src.prep_output!r} does not exist (paths are relative to the "
                                f"prep dir; tables there: {', '.join(found) or 'none'})")
    return loader(path, src.sheet, None)


def run_spec(spec: ImportSpec, *, files: dict[int, FileRef], prep_dir: Path, packages_dir: Path,
             project_id: str, created_by: str = "system", steps: str = "",
             loader: TableLoader | None = None) -> list[DataPackage]:
    """Build and save one package per variant (idempotent per content)."""
    table = load_source(spec, files, prep_dir, loader)
    problems = spec_problems(spec, table)
    if problems:
        raise ValueError("import spec problems: " + "; ".join(problems))
    frame, derived = frame_and_derived(table, spec)
    used = {spec.source.file_id} | ({spec.dictionary.file_id} if spec.dictionary else set())
    raw = [RawFile(name=files[i].name or Path(files[i].path).name, sha256=files[i].sha256)
           for i in sorted(x for x in used if x is not None and x in files)]
    script = prep_script(spec, {i: files[i] for i in used if i is not None and i in files},
                         prep_dir=prep_dir, packages_dir=packages_dir, project_id=project_id,
                         steps=steps)
    out = []
    for variant in spec.variants:
        f, d = variant_package(frame, spec, variant, derived)
        errors = [i for i in validate(_normalize(f), d).issues if i.severity == "error"]
        if errors:
            raise ValueError(f"variant {variant.name!r} fails validation: "
                             + "; ".join(i.message for i in errors[:8]))
        out.append(save_package(packages_dir, project_id=project_id, name=variant.name, frame=f,
                                dictionary=d, variant=variant.variant or variant.kind,
                                description=variant.description, recipe="import_spec",
                                raw_files=raw, prep_script=script, created_by=created_by))
    return out


# ---- suggestion --------------------------------------------------------------------------------

KPI_NAMES = ["volume", "vol", "units", "unit_sales", "sales", "kpi", "conversions", "dollars",
             "revenue"]
PRICE_NAMES = ["price", "avg_price", "average_price", "revenue_per_kpi"]
LEAKAGE = re.compile(r"^base_?(vol|volume|dollar|dollars|unit|units|sales)$", re.I)


def _week_ending_label(times: pd.Series) -> str:
    days = pd.to_datetime(times).dt.day_name().unique()
    return f"week ending ({days[0]})" if len(days) == 1 else "week"


def _is_week_code(name: str, s: pd.Series) -> bool:
    if not (re.search(r"week|(^|_)wk($|_)", name, re.I) and pd.api.types.is_integer_dtype(s)):
        return False
    steps = pd.Series(sorted(s.unique())).diff().dropna()
    return bool(len(steps)) and bool((steps == 1).all())


def suggest_time(table: pd.DataFrame) -> TimeSpec | None:
    """A datetime column if there is one, else consecutive integer week codes."""
    for c in table.columns:
        if pd.api.types.is_datetime64_any_dtype(table[c]):
            return TimeSpec(column=str(c), kind="date")
    for c in table.columns:
        s = table[c]
        if re.search(r"date|time|period", str(c), re.I) and s.dtype == object:
            parsed = pd.to_datetime(s, errors="coerce")
            if parsed.notna().all():
                return TimeSpec(column=str(c), kind="date")
    for c in table.columns:
        if _is_week_code(str(c), table[c]):
            t = lib.week_code_to_date(table[c])
            if 1990 <= t.min().year and t.max().year <= 2040:
                return TimeSpec(column=str(c), kind="week_code")
    return None


def suggest(table: pd.DataFrame, *, source: SourceRef, names: dict[str, dict] | None = None,
            dictionary: DictionaryRef | None = None, title: str = "Package") -> ImportSpec:
    """Draft spec: time, media pairs (dictionary names/drivers), KPI and price guesses,
    split groups and data-check exclusions. Undecided columns are role 'other' with the
    reason 'unassigned: decide a role'. One as_delivered variant: a pooled variant is
    added only when the user asks for one (edit the spec's variants)."""
    names = names or {}
    tspec = suggest_time(table)
    if tspec is None:
        raise ValueError("no time column found (a date column or consecutive week codes); "
                         "reshape the table with run_python first")
    t = derive_time(table, tspec)
    fy0 = lib.fiscal_year(t.min())
    frame = build_frame(table, ImportSpec(source=source, time=tspec, variables=[],
                                          variants=[VariantSpec(kind="as_delivered", name="x")]))
    cols = [str(c) for c in table.columns]
    lower = {c.lower(): c for c in cols}
    used: set[str] = {tspec.column}
    transform = {"week_code": f"{tspec.week_zero} + 7*{tspec.column}",
                 "excel_serial": f"Excel serial {tspec.column}", "date": ""}[tspec.kind]
    variables = [VariableDef(id="time", name="time", role="time", column="time",
                             unit=_week_ending_label(t), source_columns=[tspec.column],
                             transform=transform)]

    kpi = next((lower[n] for n in KPI_NAMES if n in lower), None)
    if kpi:
        variables.append(VariableDef(id=kpi, name=kpi, role="kpi", column=kpi, unit=kpi,
                                     source_columns=[kpi]))
        used.add(kpi)
    price = next((lower[n] for n in PRICE_NAMES if n in lower and lower[n] != kpi), None)
    if price:
        variables.append(VariableDef(id=price, name=price, role="revenue_per_kpi", column=price,
                                     unit=f"$ per {kpi or 'KPI'}", channel_type="price",
                                     source_columns=[price]))
        used.add(price)

    media = []
    for code, exp, spend in lib.pair_media(cols):
        d = names.get(code, {})
        name = d.get("name") or code
        driver = d.get("driver") or name
        kind = lib.guess_channel_type(name, driver)
        media.append(VariableDef(id=code, name=name, role="media", exposure_column=exp,
                                 spend_column=spend, unit=lib.exposure_unit(kind, driver),
                                 driver=driver, channel_type=kind,
                                 period=lib.period_label(name, fy0), source_columns=[exp, spend]))
        used |= {exp, spend}
    media = lib.exclude_by_checks(frame, media)

    groups = lib.split_groups(table[[c for c in cols if c not in used]])
    grouped = {c for g in groups for c in [g["total"], *g["parts"]]}
    alt_kpis = {lower[n] for n in KPI_NAMES if n in lower} - {kpi}
    prices = [c for c in cols if c not in used and c not in grouped
              and lib.guess_non_media_type(c) == "price"]
    model_price = next((c for c in prices if c.lower().startswith("base")), prices[0] if prices else None)
    rest = []
    for c in cols:
        if c in used:
            continue
        s = table[c]
        d = names.get(c, {})
        name, driver = d.get("name") or c, d.get("driver") or None
        numeric = pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s)
        base = dict(id=c, name=name, column=c, source_columns=[c])
        if c == "time":
            continue  # replaced by the derived time (build_frame checks that they agree)
        if pd.api.types.is_datetime64_any_dtype(s):
            rest.append(VariableDef(**base, role="other", excluded_reason="date column (time comes from "
                                    f"{tspec.column})"))
        elif not numeric:
            rest.append(VariableDef(**base, role="other", excluded_reason="non-numeric"))
        elif s.nunique(dropna=True) <= 1:
            rest.append(VariableDef(**base, role="other", excluded_reason="constant"))
        elif c in alt_kpis:
            rest.append(VariableDef(**base, role="other", excluded_reason=f"alternative KPI ({c})"))
        elif _is_week_code(c, s):
            rest.append(VariableDef(**base, role="other",
                                    excluded_reason=f"week code (time comes from {tspec.column})"))
        elif c in prices and c != model_price:
            rest.append(VariableDef(**base, role="other",
                                    excluded_reason=f"unassigned: another price measure besides "
                                                    f"{model_price} (decide a role)"))
        elif LEAKAGE.match(c):
            rest.append(VariableDef(**base, role="excluded",
                                    excluded_reason="derived from a prior model's baseline (leakage)"))
        elif c in grouped or lib.split_index(c):
            period = lib.period_label(c, fy0)
            kind = lib.guess_non_media_type(name, driver) or "promo"
            rest.append(VariableDef(**base, role="non_media", unit="fraction" if s.between(0, 1).all() else "",
                                    driver=driver or (lib.split_base(c) or c).upper(),
                                    channel_type=kind, period=period))
        elif set(s.dropna().unique()) <= {0, 1}:
            rest.append(VariableDef(**base, role="non_media", unit="0/1", driver=driver,
                                    channel_type="event", period=lib.period_label(name, fy0)))
        elif (kind := lib.guess_non_media_type(name, driver)) is not None:
            rest.append(VariableDef(**base, role="non_media", driver=driver or c.upper(),
                                    channel_type=kind, unit="fraction" if s.between(0, 1).all() else ""))
        else:
            rest.append(VariableDef(**base, role="other", excluded_reason=UNASSIGNED))
    # Split-group totals take the driver of their parts.
    by_id = {v.id: v for v in rest}
    for g in groups:
        drv = by_id[g["parts"][0]].driver
        by_id[g["total"]] = by_id[g["total"]].model_copy(update={"driver": drv, "period": None})
    rest = [by_id[v.id] for v in rest]

    variants = [VariantSpec(kind="as_delivered", variant="as_delivered", name=f"{title} (as delivered)")]
    return ImportSpec(source=source, time=tspec, dictionary=dictionary,
                      variables=variables + media + rest,
                      split_groups=[SplitGroup(**g) for g in groups], variants=variants,
                      fiscal_year_end_month=10)


# ---- applying a spec to another file -----------------------------------------------------------

MODEL_ROLES = {"kpi", "revenue_per_kpi", "media", "non_media", "control", "organic_media",
               "population"}


def _refs(v: VariableDef) -> set[str]:
    return {c for c in (v.column, v.exposure_column, v.spend_column) if c} - {"time"}


def _names_list(items, n: int = 8) -> str:
    items = list(items)
    return ", ".join(items[:n]) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def _window(table: pd.DataFrame, time: TimeSpec) -> str:
    t = derive_time(table, time)
    return f"{t.min():%Y-%m-%d} … {t.max():%Y-%m-%d} ({t.nunique()} weeks)"


def rebase(spec: ImportSpec, new: pd.DataFrame, *, source: SourceRef, old: pd.DataFrame | None = None,
           names: dict[str, dict] | None = None, title: str = "Package") -> tuple[ImportSpec, list[str]]:
    """The spec applied to another table in the same layout (e.g. next quarter's delivery),
    and a list of what changed. Decisions are kept for every column that is still there.
    A variable whose column is gone is dropped. A new column is added as unassigned (with the
    suggester's guess in its reason), unless the suggester puts it outside the model with a
    reason (constant, leakage, ...). A split group is kept only if its total still equals the
    sum of its parts; otherwise it takes the new year parts if the new table has them, or is
    dropped and its total becomes unassigned (so total and parts can't both enter the model)."""
    cols = [str(c) for c in new.columns]
    colset = set(cols)
    if spec.time.column not in colset:
        raise ValueError(f"the new table has no time column {spec.time.column!r}: not the same layout")
    if spec.geo_column and spec.geo_column not in colset:
        raise ValueError(f"the new table has no geo column {spec.geo_column!r}: not the same layout")
    changes: list[str] = []

    kept, dropped = [], []
    for v in spec.variables:
        missing = _refs(v) - colset
        (dropped if missing else kept).append(v)
    if dropped:
        changes.append(f"dropped {len(dropped)} variable(s) whose columns are gone: "
                       + _names_list(f"{v.id} ({v.role})" for v in dropped))
    by_id = {v.id: v for v in kept}

    # new columns, named and paired by the suggester (same dictionary)
    covered = {c for v in kept for c in _refs(v)} | {spec.time.column, spec.geo_column, "time"}
    new_cols = [c for c in cols if c not in covered]
    added: list[VariableDef] = []
    if new_cols:
        try:
            suggested = suggest(new, source=source, names=names, title=title).variables
        except ValueError:
            suggested = []
        todo = set(new_cols)
        for sv in suggested:
            refs = _refs(sv)
            if sv.role == "time" or not refs or not refs <= todo:
                continue
            vid = sv.id
            while vid in by_id or any(a.id == vid for a in added):
                vid += "_new"
            if sv.role in MODEL_ROLES or sv.role == "other" and sv.excluded_reason.startswith("unassigned"):
                guess = f"suggested: {sv.role}" + (f", {sv.channel_type}" if sv.channel_type else "")
                if sv.role == "other":
                    guess = sv.excluded_reason.removeprefix("unassigned:").strip()
                sv = sv.model_copy(update={"role": "other",
                                           "excluded_reason": f"unassigned: new in this file ({guess})"})
            added.append(sv.model_copy(update={"id": vid}))
            todo -= refs
        for c in new_cols:
            if c in todo:
                vid = c
                while vid in by_id or any(a.id == vid for a in added):
                    vid += "_new"
                added.append(VariableDef(id=vid, name=c, role="other", column=c, source_columns=[c],
                                         excluded_reason="unassigned: new column in this file"))
        changes.append(f"{len(new_cols)} new column(s), added as {len(added)} variable(s) to decide: "
                       + _names_list(a.id for a in added))
    variables = kept + added
    vars_by_id = {v.id: v for v in variables}

    # split groups: still adding up?
    detected = {g["total"]: g["parts"] for g in lib.split_groups(new)}
    col_to_id = {v.column: v.id for v in variables if v.column}
    groups: list[SplitGroup] = []
    unassign: dict[str, str] = {}
    for g in spec.split_groups:
        members = [g.total, *g.parts]
        gone = [m for m in members if m not in vars_by_id]
        total_col = vars_by_id[g.total].column if g.total in vars_by_id else None
        part_cols = [vars_by_id[p].column for p in g.parts if p in vars_by_id]
        if not gone and total_col and all(part_cols):
            total = pd.to_numeric(new[total_col], errors="coerce")
            summed = new[part_cols].apply(pd.to_numeric, errors="coerce").sum(axis=1)
            if total.notna().all() and np.allclose(total, summed, atol=1e-9, rtol=1e-9):
                groups.append(g)
                continue
        parts = detected.get(total_col) if total_col else None
        if parts and all(p in col_to_id for p in parts):
            new_g = SplitGroup(total=g.total, parts=[col_to_id[p] for p in parts])
            groups.append(new_g)
            changes.append(f"split group {g.total}: parts now {' + '.join(new_g.parts)} "
                           f"(was {' + '.join(g.parts)})")
            continue
        why = (f"{_names_list(gone)} not in the new file" if gone
               else "it no longer equals the sum of its parts")
        changes.append(f"split group {g.total} dropped: {why}")
        if g.total in vars_by_id and vars_by_id[g.total].role != "excluded":
            unassign[g.total] = (f"unassigned: was the total of split group "
                                 f"{' + '.join(g.parts)}, which no longer adds up (avoid double counting)")
    if unassign:
        variables = [v.model_copy(update={"role": "other", "excluded_reason": unassign[v.id]})
                     if v.id in unassign else v for v in variables]

    if old is not None:
        try:
            before, after = _window(old, spec.time), _window(new, spec.time)
            changes.append(f"window {before} → {after}" if before != after else f"same window {after}")
        except Exception:  # noqa: BLE001 - informational only
            pass
    if not dropped and not new_cols and not unassign and len(groups) == len(spec.split_groups):
        changes.insert(0, "same columns: every decision carried over")
    out = ImportSpec.model_validate(spec.model_copy(update={
        "source": source, "variables": variables, "split_groups": groups}).model_dump())
    return out, changes
