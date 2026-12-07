"""Public data actions (docs/S7_SPEC.md, "Public data"): the allowlisted sources and fetching
a series into the project as files.

The first fetch from a source in a project needs the user's approval: an approval card when
the agent asks (the `gated` hook), a confirm in the UI before the user's own call. A
successful fetch adds the source to the project settings' `approved_sources`; later fetches
run at once. Company defaults' `disabled_sources` switch a source off for everyone.
"""
from dataclasses import dataclass
from datetime import date
from typing import Any

import pandas as pd
from pydantic import BaseModel, Field, field_validator

from meridian_app.api.actions.business import company_defaults, latest_package
from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.research import sources, weekly
from meridian_app.research.job import file_names


class PublicSourceOut(BaseModel):
    id: str
    title: str
    domain: str
    kind: sources.SourceKind = Field(description="weather: the location and variable pickers apply "
                                     "(noaa, open_meteo); economic: a series id (fred)")
    description: str
    terms: str
    sends: str = Field(description="What a request carries, in plain words")
    catalog: list[sources.CatalogSeries] = Field(default_factory=list, description="fred: common series "
                                                 "(any valid id works)")
    locations: list[sources.Location] = Field(default_factory=list, description="weather sources: us_national, then "
                                              "the metros it averages, then other cities")
    variables: list[sources.WeatherVariable] = Field(default_factory=list)
    approved: bool = Field(description="The project already approved this source (fetches run at once)")
    disabled: bool = Field(description="Switched off in the company settings (fetches are refused)")


class PublicSourcesOut(BaseModel):
    sources: list[PublicSourceOut]
    default_start: str | None = Field(None, description="First week of the newest approved package")
    default_end: str | None = Field(None, description="Last week of the newest approved package")
    week_ending: str = Field("SUN", description="The package's week-ending day")
    package_id: str | None = None


class FetchPublicSeriesIn(sources.SeriesTarget):
    start: date | None = Field(None, description="First week (YYYY-MM-DD); default: the newest approved "
                               "package's first week")
    end: date | None = Field(None, description="Last week; default: the package's last week")
    name: str | None = Field(None, description="Value column of the weekly file; default e.g. cpiaucsl or "
                             "temperature_us_national")
    interpolate: bool = Field(False, description="Monthly (or quarterly, annual) series: interpolate linearly "
                              "between period midpoints instead of repeating each period's value")

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        if v is not None and not sources.COLUMN_NAME.fullmatch(v):
            raise ValueError(f"invalid column name {v!r}: start with a letter; letters, digits and _ only")
        return v


def approved_sources(ctx: ActionContext) -> list[str]:
    return list(ctx.store.get_project_settings(ctx.require_project()).get("approved_sources") or [])


def disabled_sources() -> list[str]:
    return list(company_defaults().disabled_sources)


def first_fetch_gate(ctx: ActionContext, inp: FetchPublicSeriesIn) -> bool:
    """This project hasn't used this public source yet. FRED requests go to fred.stlouisfed.org and carry
    only the series id and a date range; NOAA requests go to www.ncei.noaa.gov and carry only the weather
    stations' ids (us_national: the 10 largest US metros' stations) and a date range; Open-Meteo requests go
    to archive-api.open-meteo.com and carry only the location's coordinates (us_national: the 10 largest US
    metros), the variable and a date range. Nothing from the project is sent. Without start/end the range is the newest package's weeks. Once
    approved, later fetches from this source run at once."""
    if ctx.actor != "agent" or inp.source in disabled_sources():
        return False  # the user is the approver; a disabled source is refused anyway
    return inp.source not in approved_sources(ctx)


def _week_range(ctx: ActionContext, inp: FetchPublicSeriesIn) -> tuple[date, date, str, str | None]:
    """(start, end, week_ending, package id): the request's weeks, defaulting to the package's."""
    pkg = latest_package(ctx)
    week_ending = weekly.weekday_of(pkg.meta.start) if pkg and pkg.meta.start else "SUN"
    start = inp.start or (date.fromisoformat(pkg.meta.start[:10]) if pkg and pkg.meta.start else None)
    end = inp.end or (date.fromisoformat(pkg.meta.end[:10]) if pkg and pkg.meta.end else None)
    if start is None or end is None:
        raise ActionError("give start and end (YYYY-MM-DD): the project has no approved package to take the "
                          "weeks from")
    return start, end, week_ending, pkg.meta.id if pkg else None


def _source_out(src: sources.Source, approved: bool, disabled: bool) -> PublicSourceOut:
    weather = src.kind == "weather"
    return PublicSourceOut(
        id=src.id, title=src.title, domain=src.domain, kind=src.kind, description=src.description,
        terms=src.terms, sends=src.sends, catalog=sources.FRED_CATALOG if src.id == "fred" else [],
        locations=list(sources.LOCATIONS.values()) if weather else [],
        variables=list(sources.WEATHER_VARIABLES.values()) if weather else [],
        approved=approved, disabled=disabled)


@action()
def list_public_sources(ctx: ActionContext) -> PublicSourcesOut:
    """The allowlisted public data sources (FRED economic series, NOAA and Open-Meteo weather): what each
    sends, its catalog or locations, its terms, and whether this project approved it or the company switched
    it off (Open-Meteo is off by default: non-commercial use only on its free API)."""
    approved, disabled = set(approved_sources(ctx)), set(disabled_sources())
    out = [_source_out(src, src.id in approved, src.id in disabled) for src in sources.SOURCES.values()]
    pkg = latest_package(ctx)
    return PublicSourcesOut(sources=out, default_start=pkg.meta.start if pkg else None,
                            default_end=pkg.meta.end if pkg else None,
                            week_ending=weekly.weekday_of(pkg.meta.start) if pkg and pkg.meta.start else "SUN",
                            package_id=pkg.meta.id if pkg else None)


@action(scope="global", agent=False)
def list_public_source_catalog(ctx: ActionContext) -> list[PublicSourceOut]:
    """The allowlisted public data sources without a project (the company Settings page): the same entries as
    list_public_sources, `approved` always false because approval is per project."""
    disabled = set(disabled_sources())
    return [_source_out(src, False, src.id in disabled) for src in sources.SOURCES.values()]


class PublicFetchPlanOut(BaseModel):
    source: str
    domain: str
    url: str = Field(description="The exact request URL")
    sends: dict[str, Any] = Field(description="Its query parameters: all that leaves the machine")
    title: str
    units: str
    frequency: str | None = Field(None, description="None: inferred from the data after the fetch")
    first_week: str
    last_week: str
    n_weeks: int
    week_ending: str
    name: str = Field(description="The weekly file's value column")
    files: list[str] = Field(description="The two project files a fetch saves (raw, weekly)")
    terms: str
    approved: bool = Field(description="False: the first fetch from this source in the project (confirm first)")
    disabled: bool


@dataclass
class _Planned:
    query: sources.SeriesQuery
    plan: sources.Plan
    weeks: pd.DatetimeIndex
    week_ending: str
    package_id: str | None


def _planned(ctx: ActionContext, inp: FetchPublicSeriesIn) -> _Planned:
    start, end, week_ending, package_id = _week_range(ctx, inp)
    try:
        query = sources.SeriesQuery(**inp.model_dump(include={"source", "series_id", "location", "variable"}),
                                    start=start, end=end)
        plan = sources.plan_for(query)
    except (ValueError, sources.PublicDataError) as e:
        raise ActionError(str(e)) from None
    weeks = weekly.week_grid(start, end, week_ending)
    if len(weeks) == 0:
        raise ActionError(f"no {week_ending} week-ending dates between {start} and {end}")
    return _Planned(query, plan, weeks, week_ending, package_id)


@action(agent=False)
def get_public_fetch_plan(ctx: ActionContext, inp: FetchPublicSeriesIn) -> PublicFetchPlanOut:
    """The exact request fetch_public_series would send (domain, URL, parameters), the weeks it fills and the
    files it saves, for the UI's confirm before a source's first fetch. Sends nothing."""
    p = _planned(ctx, inp)
    return PublicFetchPlanOut(
        source=p.plan.source, domain=p.plan.domain, url=p.plan.url, sends=p.plan.sends, title=p.plan.title,
        units=p.plan.units, frequency=p.plan.frequency, first_week=f"{p.weeks[0]:%Y-%m-%d}",
        last_week=f"{p.weeks[-1]:%Y-%m-%d}", n_weeks=len(p.weeks), week_ending=p.week_ending,
        name=inp.name or p.plan.default_name, files=list(file_names(p.plan)),
        terms=sources.SOURCES[p.plan.source].terms, approved=inp.source in approved_sources(ctx),
        disabled=inp.source in disabled_sources())


@action(mode="job", wait_up_to=20.0, gated=first_fetch_gate)
def fetch_public_series(ctx: ActionContext, inp: FetchPublicSeriesIn) -> JobHandle:
    """Fetch a public series into the project: a FRED series (series_id) or weather from NOAA NCEI or
    Open-Meteo (location + variable; prefer noaa: open_meteo is off by default), for the weeks start..end
    (default: the newest approved package's weeks). Saves two project
    files: the raw download and a weekly CSV (`time` + one column) on the package's weeks, both with their
    origin (source, url, fetch time, terms). Monthly values are repeated over their weeks (or interpolated),
    daily values averaged per week. Then data prep can merge the weekly file onto a package (join_weekly).
    Background job (io lane, seconds); its result has the file ids and a summary."""
    ctx.require_project()
    if inp.source in disabled_sources():
        raise ActionError(f"public source {inp.source} is switched off in the company settings; ask an admin, "
                          "or download the data by hand and upload it")
    if ctx.actor == "agent" and not ctx.confirmed and inp.source not in approved_sources(ctx):
        raise ActionError(f"the first fetch from {inp.source} in this project needs the user's approval")
    p = _planned(ctx, inp)
    handle = submit_job(ctx, "fetch_public_series", {
        "query": p.query.model_dump(mode="json"), "name": inp.name or p.plan.default_name,
        "interpolate": inp.interpolate, "package_id": p.package_id, "actor": ctx.actor,
        "weeks": {"start": f"{p.weeks[0]:%Y-%m-%d}", "end": f"{p.weeks[-1]:%Y-%m-%d}", "week_ending": p.week_ending}})
    return handle.model_copy(update={"message": f"fetching from {p.plan.domain}: {p.plan.url}. " + handle.message})
