"""Data-import actions (S4): file inspection, import specs, package review and comparison.

The UI's import wizard and the agents use the same calls: suggest_import drafts a spec,
edit_import_spec changes it (each edit saves a new version), preview_import shows the
packages it would build, build_package builds them (a CPU job). Packages an agent builds
are drafts until the user approves them (docs/S4_SPEC.md).
"""
from datetime import date
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.core import importspec as isp
from meridian_app.core.compare import PackageComparison, compare
from meridian_app.core.datapkg import RawFile, Role, VariableDef, save_package
from meridian_app.core.importspec import (DerivedEdit, DerivedVar, DictionaryRef, ImportSpec,
                                          SourceRef, SplitGroup, TimeSpec, VariableEdit,
                                          VariantPreview, VariantSpec)
from meridian_app.prep import lib
from meridian_app.prep.inspect import TableProfile, load_table, profile_table
from meridian_app.store.models import ImportSpecOut, PackageStatusOut

# ---- helpers -----------------------------------------------------------------------------------


def cache_dir(ctx: ActionContext) -> Path:
    return ctx.store.project_dir(ctx.require_project()) / "files" / ".cache"


def prep_dir(ctx: ActionContext) -> Path:
    path = ctx.store.project_dir(ctx.require_project()) / "prep"
    path.mkdir(parents=True, exist_ok=True)
    return path


def file_refs(ctx: ActionContext) -> dict[int, isp.FileRef]:
    return {f.id: isp.FileRef(Path(f.path), f.sha256, f.filename)
            for f in ctx.store.list_files(ctx.require_project())}


def cached_loader(ctx: ActionContext):
    cdir = cache_dir(ctx)
    return lambda path, sheet, sha: load_table(path, sheet, sha256=sha, cache_dir=cdir if sha else None)


def _file(ctx: ActionContext, file_id: int):
    try:
        return ctx.store.get_file(ctx.require_project(), file_id)
    except KeyError:
        raise ActionError(f"unknown file {file_id}; see list_files", 404) from None


def _table(ctx: ActionContext, spec: ImportSpec):
    try:
        return isp.load_source(spec, file_refs(ctx), prep_dir(ctx), cached_loader(ctx))
    except (KeyError, FileNotFoundError, ValueError) as e:
        raise ActionError(str(e)) from None


def status_for(actor: str) -> str:
    return "approved" if actor == "user" else "draft"


# ---- file inspection ---------------------------------------------------------------------------


class InspectFileIn(BaseModel):
    file_id: int
    sheet: str | None = Field(None, description="Workbook sheet (default: the first)")
    rows: int = Field(10, ge=0, le=200, description="First rows to return")


@action()
def inspect_file(ctx: ActionContext, inp: InspectFileIn) -> TableProfile:
    """Profile an uploaded table: sheets, per-column dtype / nulls / zeros / range / pattern
    hint (date, week_code, 0/1, fraction, ...), and the first rows."""
    f = _file(ctx, inp.file_id)
    path = Path(f.path)
    if path.suffix.lower() not in lib.TABLE_SUFFIXES:
        raise ActionError(f"{f.filename}: not a table (xlsx, csv, tsv or parquet)")
    try:
        sheets = lib.list_sheets(path)
        if inp.sheet is not None and sheets and inp.sheet not in sheets:
            raise ActionError(f"{f.filename} has no sheet {inp.sheet!r} (sheets: {', '.join(sheets)})")
        sheet = inp.sheet or (sheets[0] if sheets else None)
        df = load_table(path, sheet, sha256=f.sha256, cache_dir=cache_dir(ctx))
    except ActionError:
        raise
    except Exception as e:  # noqa: BLE001 - unreadable file
        raise ActionError(f"{f.filename}: could not read ({type(e).__name__}: {e})") from None
    return profile_table(df, filename=f.filename, file_id=f.id, sheets=sheets, sheet=sheet, rows=inp.rows)


# ---- import specs ------------------------------------------------------------------------------


class VariableRow(BaseModel):
    id: str
    name: str
    role: Role
    driver: str | None = None
    channel_type: str | None = None
    period: str | None = None
    unit: str = ""
    columns: list[str] = Field(default_factory=list)
    reason: str = ""


class ImportSpecView(BaseModel):
    spec_id: int
    parent_id: int | None = None
    note: str = ""
    source: SourceRef
    time: TimeSpec
    dictionary: DictionaryRef | None = None
    split_groups: list[SplitGroup] = Field(default_factory=list)
    variants: list[VariantSpec] = Field(default_factory=list)
    roles: dict[str, int] = Field(default_factory=dict)
    variables: list[VariableRow] = Field(default_factory=list)
    n_variables: int = 0
    derived: list[DerivedVar] = Field(default_factory=list, description="Derived variables "
                                      "(new columns computed from the table)")
    problems: list[str] = Field(default_factory=list, description="Must be fixed before build_package")
    spec: ImportSpec | None = Field(None, description="The full spec (full=true)")


def _row(v: VariableDef) -> VariableRow:
    return VariableRow(id=v.id, name=v.name, role=v.role, driver=v.driver, channel_type=v.channel_type,
                       period=v.period, unit=v.unit, reason=v.excluded_reason,
                       columns=[c for c in (v.column, v.exposure_column, v.spend_column) if c])


def spec_view(ctx: ActionContext, out: ImportSpecOut, *, roles: list[str] | None = None,
              full: bool = False) -> ImportSpecView:
    spec = out.spec
    try:
        problems = isp.spec_problems(spec, _table(ctx, spec))
    except ActionError as e:
        problems = [str(e)]
    counts: dict[str, int] = {}
    for v in spec.variables:
        counts[v.role] = counts.get(v.role, 0) + 1
    rows = [_row(v) for v in spec.variables if roles is None or v.role in roles]
    return ImportSpecView(spec_id=out.id, parent_id=out.parent_id, note=out.note, source=spec.source,
                          time=spec.time, dictionary=spec.dictionary, split_groups=spec.split_groups,
                          variants=spec.variants, roles=counts, variables=rows,
                          n_variables=len(spec.variables), derived=spec.derived, problems=problems,
                          spec=spec if full else None)


def _spec(ctx: ActionContext, spec_id: int) -> ImportSpecOut:
    try:
        return ctx.store.get_import_spec(ctx.require_project(), spec_id)
    except KeyError:
        raise ActionError(f"unknown import spec {spec_id}", 404) from None


def _dictionary_names(ctx: ActionContext, dictionary: DictionaryRef | None) -> dict[str, dict]:
    if dictionary is None:
        return {}
    d = _file(ctx, dictionary.file_id)
    dtable = load_table(Path(d.path), dictionary.sheet, sha256=d.sha256, cache_dir=cache_dir(ctx))
    missing = [c for c in (dictionary.code, dictionary.name, dictionary.driver, dictionary.type)
               if c and c not in dtable.columns]
    if missing:
        raise ActionError(f"dictionary sheet has no column(s) {missing}; columns: "
                          f"{', '.join(map(str, dtable.columns[:30]))}")
    return lib.map_dictionary(dtable, dictionary.code, dictionary.name, dictionary.driver, dictionary.type)


class SuggestImportIn(BaseModel):
    file_id: int | None = Field(None, description="The data table (an upload)")
    prep_output: str | None = Field(None, description="Or a table written by run_python, relative "
                                    "to the prep dir, e.g. 'dp-12/clean.parquet'")
    sheet: str | None = None
    dictionary: DictionaryRef | None = Field(None, description="Optional name/driver lookup sheet")
    title: str = Field("", description="Package name stem (default: the project name)")


@action(mutates=True)
def suggest_import(ctx: ActionContext, inp: SuggestImportIn) -> ImportSpecView:
    """Draft an import spec from a table: time column, media paired by id, KPI / price guesses,
    year-split groups, data-check exclusions; undecided columns are 'unassigned'. Drafts one
    as_delivered variant (add a pooled one with edit_import_spec only if the user asks).
    Saves it as a new spec version; review problems, then edit_import_spec / preview_import."""
    pid = ctx.require_project()
    if (inp.file_id is None) == (inp.prep_output is None):
        raise ActionError("give exactly one of file_id / prep_output")
    if inp.file_id is not None:
        f = _file(ctx, inp.file_id)
        source, origin = SourceRef(file_id=f.id, sheet=inp.sheet), f.filename
    else:
        source, origin = SourceRef(prep_output=inp.prep_output, sheet=inp.sheet), inp.prep_output
    table = _table(ctx, ImportSpec.model_construct(source=source))
    names = _dictionary_names(ctx, inp.dictionary)
    title = inp.title or ctx.store.get_project(pid).name
    try:
        spec = isp.suggest(table, source=source, names=names, dictionary=inp.dictionary, title=title)
    except ValueError as e:
        raise ActionError(str(e)) from None
    out = ctx.store.add_import_spec(pid, spec, actor=ctx.actor, note=f"suggested from {origin}")
    ctx.changed("import_spec", out.id)
    return spec_view(ctx, out)


class GetImportSpecIn(BaseModel):
    spec_id: int
    roles: list[Role] | None = Field(None, description="Only variables with these roles")
    full: bool = Field(False, description="Include the full spec (large)")


@action()
def get_import_spec(ctx: ActionContext, inp: GetImportSpecIn) -> ImportSpecView:
    """An import spec: variables (id, role, driver, type, period, columns, reason), split
    groups, variants and the problems that block a build."""
    return spec_view(ctx, _spec(ctx, inp.spec_id), roles=inp.roles, full=inp.full)


class ListImportSpecsIn(BaseModel):
    limit: int = Field(20, ge=1, le=200)


class ImportSpecBrief(BaseModel):
    spec_id: int
    parent_id: int | None = None
    note: str = ""
    source: SourceRef
    n_variables: int
    created_at: str
    created_by: str


@action()
def list_import_specs(ctx: ActionContext, inp: ListImportSpecsIn) -> list[ImportSpecBrief]:
    """Saved import specs, newest first."""
    return [ImportSpecBrief(spec_id=s.id, parent_id=s.parent_id, note=s.note, source=s.spec.source,
                            n_variables=len(s.spec.variables), created_at=s.created_at,
                            created_by=s.created_by)
            for s in ctx.store.list_import_specs(ctx.require_project(), inp.limit)]


class EditImportSpecIn(BaseModel):
    spec_id: int
    edits: list[VariableEdit] = Field(default_factory=list, description="Per-variable changes")
    time: TimeSpec | None = None
    geo_column: str | None = None
    split_groups: list[SplitGroup] | None = Field(None, description="Replaces the split groups")
    variants: list[VariantSpec] | None = Field(None, description="Replaces the variants")
    derived: list[DerivedEdit] = Field(default_factory=list, description="Add derived variables, "
                                       "or change fields of existing ones (matched by name)")
    remove_derived: list[str] = Field(default_factory=list, description="Names of derived "
                                      "variables to remove")
    note: str = Field("", description="Why (shown in the spec history)")


@action()
def edit_import_spec(ctx: ActionContext, inp: EditImportSpecIn) -> ImportSpecView:
    """Change an import spec (roles, names, drivers, time, split groups, variants, derived
    variables); saves a new version whose parent is spec_id and returns it with its remaining
    problems. Derived variables are new columns: kind product (synergy a × b), holiday_weeks
    (names from list_holidays), event_weeks (date ranges), spike_marker (known one-off KPI
    anomalies only) or shift (a column moved -4..4 weeks)."""
    base = _spec(ctx, inp.spec_id)
    spec = base.spec
    try:
        variables = isp.apply_edits(spec.variables, inp.edits)
    except KeyError as e:
        raise ActionError(f"{e.args[0]}; get_import_spec lists the variable ids") from None
    update = {"variables": variables}
    if inp.derived or inp.remove_derived:
        try:
            update["derived"] = isp.apply_derived_edits(spec.derived, inp.derived, inp.remove_derived)
        except ValueError as e:
            raise ActionError(str(e)) from None
    for field in ("time", "split_groups", "variants"):
        if getattr(inp, field) is not None:
            update[field] = getattr(inp, field)
    if "geo_column" in inp.model_fields_set:
        update["geo_column"] = inp.geo_column
    new = ImportSpec.model_validate(spec.model_copy(update=update).model_dump())
    n_derived = len(inp.derived) + len(inp.remove_derived)
    out = ctx.store.add_import_spec(ctx.require_project(), new, actor=ctx.actor, parent_id=base.id,
                                    note=inp.note or f"{len(inp.edits)} edit(s)"
                                    + (f", {n_derived} derived" if n_derived else ""))
    ctx.changed("import_spec", out.id)
    return spec_view(ctx, out)


class SaveImportSpecIn(BaseModel):
    spec: ImportSpec
    parent_id: int | None = None
    note: str = ""


@action(agent=False)
def save_import_spec(ctx: ActionContext, inp: SaveImportSpecIn) -> ImportSpecView:
    """Save a whole spec (the import wizard); returns the new version."""
    out = ctx.store.add_import_spec(ctx.require_project(), inp.spec, actor=ctx.actor,
                                    parent_id=inp.parent_id, note=inp.note or "saved from the wizard")
    ctx.changed("import_spec", out.id)
    return spec_view(ctx, out, full=True)


class ApplySpecToFileIn(BaseModel):
    spec_id: int
    file_id: int = Field(description="The other upload, in the same layout (e.g. a newer delivery)")
    sheet: str | None = Field(None, description="Default: the spec's sheet if the file has it, "
                              "else its only sheet")


@action(mutates=True)
def apply_spec_to_file(ctx: ActionContext, inp: ApplySpecToFileIn) -> ImportSpecView:
    """Apply an import spec to another file in the same layout (e.g. next quarter's delivery).
    Keeps every decision for columns that are still there, drops variables whose columns are
    gone, adds new columns as unassigned, re-checks split groups. Saves a new version (parent
    spec_id) whose note lists the changes; review its problems, then preview_import /
    build_package. Only for specs that read an upload directly (not a data-prep output)."""
    pid = ctx.require_project()
    base = _spec(ctx, inp.spec_id)
    spec = base.spec
    if spec.source.file_id is None:
        session = (spec.source.prep_output or "").split("/")[0]
        raise ActionError(f"import spec v{base.id} reads a table prepared by data-prep session "
                          f"{session}, whose recorded steps read specific files. Ask the data-prep "
                          f"agent to redo that preparation on the new file instead.")
    f = _file(ctx, inp.file_id)
    path = Path(f.path)
    if path.suffix.lower() not in lib.TABLE_SUFFIXES:
        raise ActionError(f"{f.filename}: not a table (xlsx, csv, tsv or parquet)")
    sheets = lib.list_sheets(path)
    sheet = inp.sheet
    if sheet is not None and sheet not in sheets:
        raise ActionError(f"{f.filename} has no sheet {sheet!r} (sheets: {', '.join(sheets) or 'none'})")
    if sheet is None and sheets:
        if spec.source.sheet in sheets:
            sheet = spec.source.sheet
        elif len(sheets) == 1 or spec.source.sheet is None:
            sheet = sheets[0]
        else:
            raise ActionError(f"{f.filename} has no sheet {spec.source.sheet!r}; pass sheet= "
                              f"(sheets: {', '.join(sheets)})")
    if f.id == spec.source.file_id and sheet == spec.source.sheet:
        raise ActionError(f"import spec v{base.id} already reads {f.filename}"
                          + (f" · {sheet}" if sheet else ""))
    source = SourceRef(file_id=f.id, sheet=sheet)
    new_table = _table(ctx, ImportSpec.model_construct(source=source))
    try:
        old_table = _table(ctx, spec)
    except ActionError:
        old_table = None
    title = (spec.variants[0].name.rsplit(" (", 1)[0] if spec.variants else "") or ctx.store.get_project(pid).name
    try:
        new, changes = isp.rebase(spec, new_table, source=source, old=old_table,
                                  names=_dictionary_names(ctx, spec.dictionary), title=title)
    except ValueError as e:
        raise ActionError(str(e)) from None
    where = f.filename + (f" · {sheet}" if sheet else "")
    out = ctx.store.add_import_spec(pid, new, actor=ctx.actor, parent_id=base.id,
                                    note=f"applied v{base.id} to {where}: " + "; ".join(changes))
    ctx.changed("import_spec", out.id)
    return spec_view(ctx, out)


class PreviewImportIn(BaseModel):
    spec_id: int
    include_dictionary: bool = False


class ImportPreview(BaseModel):
    spec_id: int
    problems: list[str] = Field(default_factory=list)
    variants: list[VariantPreview] = Field(default_factory=list)
    existing: dict[str, str] = Field(default_factory=dict,
                                     description="Package id -> status, for previews that match a package")
    notes: list[str] = Field(default_factory=list, description="Non-blocking advice about the spec")


def variant_notes(spec: ImportSpec) -> list[str]:
    """A spec with year splits but only a pooled variant: the default package keeps the splits."""
    split = bool(spec.split_groups) or any(v.period for v in spec.variables if v.role != "other")
    if split and not any(v.kind == "as_delivered" for v in spec.variants):
        return ["no as_delivered variant: by default a package keeps the year splits (pooled is only an "
                "extra the user asks for). Add an as_delivered variant with edit_import_spec unless the user "
                "said they want the pooled package only; a task that just says 'pooled' isn't that"]
    return []


@action()
def preview_import(ctx: ActionContext, inp: PreviewImportIn) -> ImportPreview:
    """Build the spec's packages without saving: per variant the package id it will get,
    weeks, role counts and the validation report (errors block build_package)."""
    out = _spec(ctx, inp.spec_id)
    table = _table(ctx, out.spec)
    try:
        problems, previews = isp.preview(out.spec, table, include_dictionary=inp.include_dictionary)
    except ValueError as e:
        problems, previews = [str(e)], []
    pid = ctx.require_project()
    known = {m.id for m in ctx.store.list_packages(pid)}
    statuses = ctx.store.package_statuses(pid)
    existing = {p.package_id: (statuses[p.package_id].status if p.package_id in statuses else "approved")
                for p in previews if p.package_id in known}
    return ImportPreview(spec_id=out.id, problems=problems, variants=previews, existing=existing,
                         notes=variant_notes(out.spec))


class BuildPackageIn(BaseModel):
    spec_id: int


@action(mode="job")
def build_package(ctx: ActionContext, inp: BuildPackageIn) -> JobHandle:
    """Build the spec's packages (background CPU job). Refused while the spec has problems.
    Packages an agent builds are drafts until the user approves them (approve_package)."""
    out = _spec(ctx, inp.spec_id)
    problems, previews = isp.preview(out.spec, _table(ctx, out.spec))
    if problems:
        raise ActionError("fix the spec first: " + "; ".join(problems))
    bad = [f"{p.name}: " + "; ".join(i.message for i in p.validation.issues if i.severity == "error")[:300]
           for p in previews if not p.validation.ok]
    if bad:
        raise ActionError("validation errors: " + " | ".join(bad))
    pid = ctx.require_project()
    files = {str(i): {"path": str(f.path), "sha256": f.sha256, "name": f.name}
             for i, f in file_refs(ctx).items()}
    return submit_job(ctx, "build_package", {
        "spec": out.spec.model_dump(mode="json"), "spec_id": out.id, "files": files,
        "prep_dir": str(prep_dir(ctx)), "packages_dir": str(ctx.store.packages_dir(pid)),
        "cache_dir": str(cache_dir(ctx)), "actor": ctx.actor})


# ---- holidays (derived holiday_weeks variables) ------------------------------------------------


class ListHolidaysIn(BaseModel):
    country: str = Field("US", description="ISO 3166 code (list_holiday_countries)")
    subdivision: str | None = Field(None, description="State / province code or name, e.g. CA")
    start: date | None = Field(None, description="First day (default: the newest package's first week)")
    end: date | None = Field(None, description="Last day (default: the newest package's last week)")
    kinds: list[Literal["official", "observance", "retail"]] | None = Field(
        None, description="Only these kinds (default all)")


class HolidayDates(BaseModel):
    name: str = Field(description="Exact name to use in a holiday_weeks derived variable")
    kind: Literal["official", "observance", "retail"]
    dates: list[str]
    weeks: list[str] = Field(description="The week (week-ending date) each date falls in")


class HolidayList(BaseModel):
    country: str
    country_name: str
    subdivision: str | None = None
    start: str
    end: str
    range_from: str = Field(description="Where the date range came from")
    week_ending: str = Field(description="Weekday the weeks end on")
    holidays: list[HolidayDates] = Field(default_factory=list)


def _default_range(ctx: ActionContext) -> tuple[date, date, str, str] | None:
    """(first day, last day, week-ending weekday, source) of the newest package, else of the
    newest import spec's table."""
    pid = ctx.require_project()
    packages = ctx.store.list_packages(pid)
    if packages:
        m = packages[0]
        first, last = pd.Timestamp(m.start), pd.Timestamp(m.end)
        return ((first - pd.Timedelta(days=6)).date(), last.date(), first.day_name(),
                f"package {m.id} ({m.start} … {m.end})")
    specs = ctx.store.list_import_specs(pid, 1)
    if specs:
        try:
            t = isp.derive_time(_table(ctx, specs[0].spec), specs[0].spec.time)
        except (ActionError, ValueError, KeyError):
            return None
        return ((t.min() - pd.Timedelta(days=6)).date(), t.max().date(), t.min().day_name(),
                f"import spec v{specs[0].id} ({t.min():%Y-%m-%d} … {t.max():%Y-%m-%d})")
    return None


@action()
def list_holidays(ctx: ActionContext, inp: ListHolidaysIn) -> HolidayList:
    """Holiday names and dates for a country (optionally a state / province) over the
    project's weeks (default: the newest package's): official holidays, observances and retail
    events (Super Bowl, Black Friday, ...), each date with the week it falls in. Use these exact
    names in a holiday_weeks derived variable (edit_import_spec)."""
    from meridian_app.prep import holidays as hol
    start, end, weekday, source = inp.start, inp.end, "Sunday", "given"
    if start is None or end is None:
        default = _default_range(ctx)
        if default is None:
            raise ActionError("no package or import spec to take the weeks from: pass start and end")
        start, end = start or default[0], end or default[1]
        weekday, source = default[2], default[3]
    try:
        code = hol.country_code(inp.country)
        subdiv = hol.subdivision_code(code, inp.subdivision)
        cal = hol.holiday_calendar(code, subdiv, start, end)
    except ValueError as e:
        raise ActionError(str(e)) from None
    week_ending = weekday[:3].upper()
    grouped: dict[str, HolidayDates] = {}
    for h in cal:
        if inp.kinds and h["kind"] not in inp.kinds:
            continue
        item = grouped.setdefault(h["name"], HolidayDates(name=h["name"], kind=h["kind"], dates=[], weeks=[]))
        item.dates.append(h["date"].isoformat())
        item.weeks.append(lib.align_weeks(pd.Series([h["date"]]), week_ending).iloc[0].strftime("%Y-%m-%d"))
    names = dict(hol.list_countries())
    return HolidayList(country=code, country_name=names.get(code, code), subdivision=subdiv,
                       start=str(start), end=str(end), range_from=source, week_ending=weekday,
                       holidays=list(grouped.values()))


class ListHolidayCountriesIn(BaseModel):
    query: str = Field("", description="Filter by code or name; matches also list their subdivisions")


class HolidayCountry(BaseModel):
    code: str
    name: str
    subdivisions: dict[str, str] = Field(default_factory=dict, description="Code -> name (with a query)")


@action(scope="global")
def list_holiday_countries(ctx: ActionContext, inp: ListHolidayCountriesIn) -> list[HolidayCountry]:
    """Countries the holiday calendar covers (ISO code and name). Pass query (e.g. 'united'
    or 'CA') to filter; matches then include their subdivisions (states, provinces)."""
    from meridian_app.prep import holidays as hol
    q = inp.query.strip().casefold()
    rows = [(c, n) for c, n in hol.list_countries() if not q or q == c.casefold() or q in n.casefold()]
    return [HolidayCountry(code=c, name=n, subdivisions=hol.subdivisions(c) if q else {}) for c, n in rows]


# ---- package review ----------------------------------------------------------------------------


def _package(ctx: ActionContext, package_id: str):
    try:
        return ctx.store.get_package(ctx.require_project(), package_id)
    except KeyError:
        raise ActionError(f"unknown package {package_id}; see list_packages", 404) from None


class ApprovePackageIn(BaseModel):
    package_id: str
    note: str = ""


def _agent_approves(ctx: ActionContext, inp: BaseModel) -> bool:
    """Approving a data package lets configs use it; the user decides."""
    return ctx.actor == "agent"


@action(gated=_agent_approves)
def approve_package(ctx: ActionContext, inp: ApprovePackageIn) -> PackageStatusOut:
    """Approve a draft data package so configs can use it (an approval card for the agent)."""
    _package(ctx, inp.package_id)
    actor = "user" if (ctx.actor == "user" or ctx.confirmed) else ctx.actor
    out = ctx.store.set_package_status(ctx.require_project(), inp.package_id, status="approved",
                                       actor=actor, note=inp.note or None, decided=True)
    ctx.changed("package", inp.package_id)
    return out


class RejectPackageIn(BaseModel):
    package_id: str
    reason: str = ""


@action()
def reject_package(ctx: ActionContext, inp: RejectPackageIn) -> PackageStatusOut:
    """Reject a data package: it is hidden from the config picker and can't be used."""
    _package(ctx, inp.package_id)
    out = ctx.store.set_package_status(ctx.require_project(), inp.package_id, status="rejected",
                                       actor=ctx.actor, note=inp.reason or None, decided=True)
    ctx.changed("package", inp.package_id)
    return out


class ComparePackagesIn(BaseModel):
    a: str = Field(description="Package id (e.g. the reference)")
    b: str = Field(description="Package id to compare with it")
    max_lines: int = Field(80, ge=1, le=2000, description="Summary lines at most")


@action()
def compare_packages(ctx: ActionContext, inp: ComparePackagesIn) -> PackageComparison:
    """Diff two packages: weeks, roles, data of model variables, labels (driver, type,
    period, name) and cosmetic fields, with a verdict (identical / equivalent / N
    substantive differences) and readable summary lines, substantive first."""
    out = compare(_package(ctx, inp.a), _package(ctx, inp.b))
    if len(out.summary) > inp.max_lines:
        out.summary = out.summary[: inp.max_lines] + [f"... {len(out.summary) - inp.max_lines} more"]
    return out


class EditPackageDictionaryIn(BaseModel):
    package_id: str
    edits: list[VariableEdit] = Field(min_length=1)
    name: str | None = Field(None, description="Name of the new version (default: same name)")
    note: str = ""


class EditedPackage(BaseModel):
    package_id: str
    parent_id: str
    status: str
    n_errors: int
    n_warnings: int
    errors: list[str] = Field(default_factory=list)


@action()
def edit_package_dictionary(ctx: ActionContext, inp: EditPackageDictionaryIn) -> EditedPackage:
    """Change variables' roles / names / drivers / types / periods in a package; saves a new
    package version (same data, edited dictionary, re-validated). Agent edits are drafts."""
    pid = ctx.require_project()
    parent = _package(ctx, inp.package_id)
    try:
        dictionary = lib.order_dictionary(isp.apply_edits(parent.dictionary, inp.edits))
    except KeyError as e:
        raise ActionError(f"{e.args[0]}; get_package lists the variable ids") from None
    script = (f'"""Package {parent.meta.id} with dictionary edits (edit_package_dictionary)."""\n'
              "from pathlib import Path\n\n"
              "from meridian_app.core.datapkg import load_package, save_package\n"
              "from meridian_app.core.importspec import VariableEdit, apply_edits\n"
              "from meridian_app.prep.lib import order_dictionary\n\n"
              f"parent = load_package(Path({parent.path!r}))\n"
              f"EDITS = [VariableEdit.model_validate_json(e) for e in {[e.model_dump_json(exclude_unset=True) for e in inp.edits]!r}]\n"
              "print(save_package(Path(parent.path).parent, project_id=parent.meta.project_id, name=parent.meta.name,\n"
              "                   frame=parent.frame(), dictionary=order_dictionary(apply_edits(parent.dictionary, EDITS)),\n"
              "                   variant=parent.meta.variant).meta.id)\n")
    pkg = save_package(ctx.store.packages_dir(pid), project_id=pid, name=inp.name or parent.meta.name,
                       frame=parent.frame(), dictionary=dictionary, variant=parent.meta.variant,
                       description=(parent.meta.description + f" Edited from {parent.meta.id}.").strip(),
                       recipe="edit", raw_files=[RawFile(**r.model_dump()) for r in parent.meta.raw_files],
                       prep_script=script, created_by=ctx.actor)
    new = pkg.meta.id not in {m.id for m in ctx.store.list_packages(pid)}
    ctx.store.register_package(pid, pkg)
    status = ctx.store.package_status(pid, pkg.meta.id).status
    if new:
        status = status_for(ctx.actor)
        ctx.store.set_package_status(pid, pkg.meta.id, status=status, actor=ctx.actor, source="edit",
                                     note=inp.note or f"edited from {parent.meta.id}")
    ctx.changed("package", pkg.meta.id)
    errs = [i for i in pkg.validation.issues if i.severity == "error"]
    return EditedPackage(package_id=pkg.meta.id, parent_id=parent.meta.id, status=status,
                         n_errors=len(errs), n_warnings=sum(i.severity == "warning" for i in pkg.validation.issues),
                         errors=[i.message for i in errs[:10]])

