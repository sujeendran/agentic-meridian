"""Allowlisted public data sources (docs/S7_SPEC.md, "Public data").

A source builds its request URL from structured parameters only: a FRED series id, or a
named location plus a weather variable, and a date range. There is no free-form URL, so
nothing outside these domains can be fetched, and nothing from the project goes out.

`fetch(query)` sends the request through an HTTP getter, `get(url) -> (status, text)`.
Tests pass recorded responses. Otherwise it is `http_get` (httpx, timeout, a generic
User-Agent), or `fake_get` when MERIDIAN_APP_FAKE_PUBLIC_DATA=1 (offline synthetic data
for E2E runs). Every failure is a PublicDataError whose message says how to get the data
by hand.
"""
import io
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Literal
from urllib.parse import parse_qs, urlencode, urlsplit

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

USER_AGENT = "public-data-client/1.0"  # generic on purpose: no user, project or app details
TIMEOUT_SECONDS = 30.0
FAKE_ENV = "MERIDIAN_APP_FAKE_PUBLIC_DATA"

SourceId = Literal["fred", "noaa", "open_meteo"]
SourceKind = Literal["economic", "weather"]
Frequency = Literal["daily", "weekly", "monthly", "quarterly", "annual"]
WeatherVariableId = Literal["temperature_2m_mean", "precipitation_sum"]
HttpGet = Callable[[str], tuple[int, str]]

FRED_ID = re.compile(r"^[A-Z0-9_]{1,40}$")
COLUMN_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
NATIONAL = "us_national"
WEATHER_SOURCES = ("noaa", "open_meteo")  # share the locations, variables and weekly conversion
OPEN_METEO_FIRST_DAY = date(1940, 1, 1)  # the archive's first day


class PublicDataError(Exception):
    """A fetch that failed: network, HTTP status or an unreadable response. User-facing."""


# ---- catalogs -------------------------------------------------------------------------------


class CatalogSeries(BaseModel):
    id: str
    title: str
    units: str
    frequency: Frequency


class Location(BaseModel):
    id: str
    name: str
    latitude: float
    longitude: float
    population: int | None = Field(None, description="Metro (MSA) population, for the us_national weights")
    members: list[str] = Field(default_factory=list, description="us_national: the metros it averages")


class WeatherVariable(BaseModel):
    id: WeatherVariableId
    title: str
    units: str
    weekly_units: str


FRED_CATALOG: list[CatalogSeries] = [
    CatalogSeries(id="CPIAUCSL", title="Consumer Price Index for All Urban Consumers: All Items in U.S. City Average",
                  units="Index 1982-1984=100, seasonally adjusted", frequency="monthly"),
    CatalogSeries(id="CUSR0000SAF11", title="Consumer Price Index for All Urban Consumers: Food at Home in U.S. City "
                  "Average", units="Index 1982-1984=100, seasonally adjusted", frequency="monthly"),
    CatalogSeries(id="UNRATE", title="Unemployment Rate", units="Percent, seasonally adjusted", frequency="monthly"),
    CatalogSeries(id="GASREGW", title="US Regular All Formulations Gas Price",
                  units="Dollars per gallon, not seasonally adjusted (weeks dated Monday)", frequency="weekly"),
    CatalogSeries(id="UMCSENT", title="University of Michigan: Consumer Sentiment",
                  units="Index 1966:Q1=100, not seasonally adjusted", frequency="monthly"),
    CatalogSeries(id="PSAVERT", title="Personal Saving Rate", units="Percent, seasonally adjusted annual rate",
                  frequency="monthly"),
]
FRED_BY_ID = {s.id: s for s in FRED_CATALOG}

# The 10 largest US metropolitan statistical areas by population, from the U.S. Census
# Bureau's 2020 Census counts (April 1, 2020; OMB 2020 MSA delineations). Coordinates are
# each metro's principal city. us_national weights the metros by these populations.
METROS: list[Location] = [
    Location(id="new_york", name="New York, NY", latitude=40.7128, longitude=-74.0060, population=20_140_470),
    Location(id="los_angeles", name="Los Angeles, CA", latitude=34.0522, longitude=-118.2437, population=13_200_998),
    Location(id="chicago", name="Chicago, IL", latitude=41.8781, longitude=-87.6298, population=9_618_502),
    Location(id="dallas", name="Dallas-Fort Worth, TX", latitude=32.7767, longitude=-96.7970, population=7_637_387),
    Location(id="houston", name="Houston, TX", latitude=29.7604, longitude=-95.3698, population=7_122_240),
    Location(id="washington", name="Washington, DC", latitude=38.9072, longitude=-77.0369, population=6_385_162),
    Location(id="philadelphia", name="Philadelphia, PA", latitude=39.9526, longitude=-75.1652, population=6_245_051),
    Location(id="miami", name="Miami, FL", latitude=25.7617, longitude=-80.1918, population=6_138_333),
    Location(id="atlanta", name="Atlanta, GA", latitude=33.7490, longitude=-84.3880, population=6_089_815),
    Location(id="boston", name="Boston, MA", latitude=42.3601, longitude=-71.0589, population=4_941_632),
]
OTHER_CITIES: list[Location] = [
    Location(id="phoenix", name="Phoenix, AZ", latitude=33.4484, longitude=-112.0740),
    Location(id="san_francisco", name="San Francisco, CA", latitude=37.7749, longitude=-122.4194),
    Location(id="seattle", name="Seattle, WA", latitude=47.6062, longitude=-122.3321),
    Location(id="detroit", name="Detroit, MI", latitude=42.3314, longitude=-83.0458),
    Location(id="minneapolis", name="Minneapolis, MN", latitude=44.9778, longitude=-93.2650),
    Location(id="san_diego", name="San Diego, CA", latitude=32.7157, longitude=-117.1611),
    Location(id="tampa", name="Tampa, FL", latitude=27.9506, longitude=-82.4572),
    Location(id="denver", name="Denver, CO", latitude=39.7392, longitude=-104.9903),
    Location(id="st_louis", name="St. Louis, MO", latitude=38.6270, longitude=-90.1994),
    Location(id="charlotte", name="Charlotte, NC", latitude=35.2271, longitude=-80.8431),
]
_TOTAL = sum(m.population or 0 for m in METROS)
US_NATIONAL = Location(id=NATIONAL, name="US national (population-weighted mean of the 10 largest metros)",
                       latitude=sum(m.latitude * m.population for m in METROS) / _TOTAL,
                       longitude=sum(m.longitude * m.population for m in METROS) / _TOTAL,
                       population=_TOTAL, members=[m.id for m in METROS])
LOCATIONS: dict[str, Location] = {loc.id: loc for loc in [US_NATIONAL, *METROS, *OTHER_CITIES]}

WEATHER_VARIABLES: dict[str, WeatherVariable] = {
    "temperature_2m_mean": WeatherVariable(id="temperature_2m_mean", title="Mean air temperature at 2 m",
                                           units="°C (daily mean)", weekly_units="°C (weekly mean of daily means)"),
    "precipitation_sum": WeatherVariable(id="precipitation_sum", title="Precipitation (rain and snow water)",
                                         units="mm per day", weekly_units="mm per day (weekly mean of daily sums)"),
}
SHORT_VARIABLE = {"temperature_2m_mean": "temperature", "precipitation_sum": "precipitation"}


# ---- queries and plans ----------------------------------------------------------------------


class SeriesTarget(BaseModel):
    """What to fetch: a FRED series id, or a weather location and variable (noaa, open_meteo). No URL."""
    model_config = ConfigDict(extra="forbid")

    source: SourceId = Field(description="fred | noaa | open_meteo (list_public_sources)")
    series_id: str | None = Field(None, description="FRED: the series id, e.g. CPIAUCSL (any FRED id; the catalog "
                                  "in list_public_sources has common ones)")
    location: str | None = Field(None, description="noaa or open_meteo: a location id from list_public_sources, "
                                 "or 'us_national' (population-weighted mean of the 10 largest US metros)")
    variable: WeatherVariableId | None = Field(None, description="noaa or open_meteo: temperature_2m_mean or "
                                               "precipitation_sum")

    @field_validator("series_id", "location", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _check_target(self):
        if self.source == "fred":
            if self.location is not None or self.variable is not None:
                raise ValueError("fred takes series_id only (no location or variable)")
            if not self.series_id:
                raise ValueError("fred needs series_id, e.g. CPIAUCSL")
            sid = self.series_id.upper()
            if not FRED_ID.fullmatch(sid):
                raise ValueError(f"invalid FRED series id {self.series_id!r}: letters, digits and _ only, "
                                 "at most 40 characters (e.g. CPIAUCSL)")
            self.series_id = sid
        else:
            if self.series_id is not None:
                raise ValueError(f"{self.source} takes location and variable (no series_id)")
            if not self.location or self.location not in LOCATIONS:
                raise ValueError(f"unknown location {self.location!r}; one of: {', '.join(LOCATIONS)}")
            if self.variable is None:
                raise ValueError(f"{self.source} needs variable: temperature_2m_mean or precipitation_sum")
        return self


class SeriesQuery(SeriesTarget):
    """A target plus the week range to cover (the first and last week-ending dates)."""
    start: date
    end: date

    @model_validator(mode="after")
    def _check_range(self):
        if self.end < self.start:
            raise ValueError(f"end {self.end} is before start {self.start}")
        if self.source == "open_meteo" and self.end < OPEN_METEO_FIRST_DAY:
            raise ValueError(f"Open-Meteo's archive starts on {OPEN_METEO_FIRST_DAY}")
        return self


class Plan(BaseModel):
    """One request, fully determined by a SeriesQuery: the URL and exactly what it sends."""
    source: SourceId
    domain: str
    url: str
    sends: dict[str, Any] = Field(description="The query parameters the request carries, and nothing else")
    key: str = Field(description="File-name part, e.g. CPIAUCSL or us_national_temperature_2m_mean")
    default_name: str = Field(description="Default value column, e.g. cpiaucsl or temperature_us_national")
    title: str
    units: str
    frequency: Frequency | None = Field(None, description="None: inferred from the data (FRED ids outside the "
                                        "catalog)")
    series_id: str | None = None
    location: dict[str, Any] | None = None  # id, name, points: [{id, name, latitude, longitude, weight}]
    variable: str | None = None
    request_start: str
    request_end: str
    manual: str = Field(description="How to get the same data by hand")


@dataclass(frozen=True)
class Source:
    id: SourceId
    title: str
    domain: str
    description: str
    terms: str
    sends: str  # in plain words: what a request carries
    kind: SourceKind  # "weather": location and variable pickers, weekly conversion of daily values
    plan: Callable[[SeriesQuery], Plan]
    parse: Callable[[str, Plan], tuple[pd.DataFrame, str]]  # -> (date/value series, raw CSV text)


def _url(domain: str, path: str, params: dict[str, Any]) -> str:
    return f"https://{domain}{path}?" + urlencode(params, safe=",")


# ---- FRED -----------------------------------------------------------------------------------

FRED_DOMAIN = "fred.stlouisfed.org"


def _fred_plan(q: SeriesQuery) -> Plan:
    # Whole calendar years around the weeks: a monthly, quarterly or annual value dated on the
    # first day of its period still covers the first weeks, and interpolation gets a value past
    # the last week. The weekly conversion keeps only the project's weeks.
    cosd = date((q.start - timedelta(days=7)).year, 1, 1)
    coed = date(q.end.year, 12, 31)
    sid = q.series_id
    params = {"id": sid, "cosd": cosd.isoformat(), "coed": coed.isoformat()}
    known = FRED_BY_ID.get(sid)
    return Plan(source="fred", domain=FRED_DOMAIN, url=_url(FRED_DOMAIN, "/graph/fredgraph.csv", params),
                sends=params, key=sid, default_name=sid.lower(),
                title=known.title if known else sid,
                units=known.units if known else "(not in the catalog: see the series page on FRED)",
                frequency=known.frequency if known else None, series_id=sid,
                request_start=cosd.isoformat(), request_end=coed.isoformat(),
                manual=f"download the CSV by hand from https://{FRED_DOMAIN}/series/{sid} (Download, CSV) "
                       "and upload it to the project's files")


def _fred_parse(text: str, plan: Plan) -> tuple[pd.DataFrame, str]:
    head = text.lstrip()[:200].lower()
    if not head or head.startswith("<"):
        raise PublicDataError("FRED sent a web page instead of a CSV")
    try:
        df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    except Exception as e:  # noqa: BLE001 - any parser error is the same failure here
        raise PublicDataError(f"FRED's response is not a readable CSV ({e})") from e
    if df.shape[1] < 2 or df.columns[0].strip().lower() not in ("observation_date", "date"):
        raise PublicDataError(f"FRED's CSV has unexpected columns {list(df.columns)[:4]}")
    col = df.columns[1]
    if col.strip().upper() != plan.series_id:
        raise PublicDataError(f"FRED's CSV holds {col!r}, not {plan.series_id}")
    dates = pd.to_datetime(df.iloc[:, 0].str.strip(), errors="coerce", format="%Y-%m-%d")
    raw = df[col].str.strip().replace({".": "", "NaN": ""})
    values = pd.to_numeric(raw, errors="coerce")
    if dates.isna().any() or (values.isna() & (raw != "")).any():
        raise PublicDataError("FRED's CSV has dates or values that don't parse")
    return pd.DataFrame({"date": dates, "value": values}), text


FRED = Source(
    id="fred", title="FRED (Federal Reserve Bank of St. Louis)", domain=FRED_DOMAIN,
    description="US economic series as public CSV: prices (CPI, food at home), unemployment, gas prices, "
                "consumer sentiment, saving rate. Any FRED series id is allowed.",
    terms="Public FRED data from the Federal Reserve Bank of St. Louis; cite 'Source: FRED, Federal Reserve "
          "Bank of St. Louis'. Some series belong to third parties with their own copyright or terms: check the "
          "series page on fred.stlouisfed.org before sharing the data outside the team.",
    sends="the series id and a date range (whole calendar years around the weeks)",
    kind="economic", plan=_fred_plan, parse=_fred_parse)


# ---- weather (shared by NOAA and Open-Meteo) --------------------------------------------------


def _points(loc: Location) -> list[dict[str, Any]]:
    if not loc.members:
        return [{"id": loc.id, "name": loc.name, "latitude": loc.latitude, "longitude": loc.longitude,
                 "weight": 1.0}]
    members = [LOCATIONS[m] for m in loc.members]
    total = sum(m.population for m in members)
    return [{"id": m.id, "name": m.name, "latitude": m.latitude, "longitude": m.longitude,
             "population": m.population, "weight": m.population / total} for m in members]


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _weather_request(q: SeriesQuery, first_day: date, nothing: str):
    """(location, variable, points, first day, last day) of a weather query: the first week's 7 days
    through the query's end, which the source's data can't pass (today)."""
    loc, var, points = LOCATIONS[q.location], WEATHER_VARIABLES[q.variable], _points(LOCATIONS[q.location])
    first = max(q.start - timedelta(days=6), first_day)
    last = min(q.end, _today())
    if last < first:
        raise PublicDataError(f"{nothing} for {q.start}..{q.end} yet")
    return loc, var, points, first, last


def _weather_plan(q: SeriesQuery, *, source: SourceId, domain: str, path: str, params: dict[str, Any],
                  points: list[dict[str, Any]], first: date, last: date, manual: str) -> Plan:
    loc, var = LOCATIONS[q.location], WEATHER_VARIABLES[q.variable]
    return Plan(source=source, domain=domain, url=_url(domain, path, params), sends=params,
                key=f"{loc.id}_{var.id}", default_name=f"{SHORT_VARIABLE[var.id]}_{loc.id}",
                title=f"{var.title}, {loc.name}", units=var.units, frequency="daily", variable=var.id,
                location={"id": loc.id, "name": loc.name, "points": points},
                request_start=first.isoformat(), request_end=last.isoformat(), manual=manual)


def _national(table: pd.DataFrame, plan: Plan, *, renormalize: bool) -> pd.Series:
    """The location's daily series from the per-metro table (columns in `points` order). A single
    point is its own column. us_national weights the metros by population; a day with a metro
    missing is empty (Open-Meteo: no edge bias) or, with `renormalize`, the weighted mean of the
    metros present with their weights rescaled to sum to 1 (NOAA: a station can miss a day)."""
    points = plan.location["points"]
    if len(points) == 1:
        return table[points[0]["id"]]
    weights = pd.Series({p["id"]: p["weight"] for p in points})
    if not renormalize:
        return (table * weights).sum(axis=1, min_count=len(points))
    present = table.notna()
    total = (present * weights).sum(axis=1)
    return (table.fillna(0.0) * weights).sum(axis=1).div(total.where(total > 0))


# ---- Open-Meteo -----------------------------------------------------------------------------

OPEN_METEO_DOMAIN = "archive-api.open-meteo.com"


def _open_meteo_plan(q: SeriesQuery) -> Plan:
    _, var, points, first, last = _weather_request(q, OPEN_METEO_FIRST_DAY, "Open-Meteo has no archive data")
    params = {"latitude": ",".join(f"{p['latitude']:.4f}" for p in points),
              "longitude": ",".join(f"{p['longitude']:.4f}" for p in points),
              "start_date": first.isoformat(), "end_date": last.isoformat(),
              "daily": var.id, "timezone": "auto"}
    return _weather_plan(
        q, source="open_meteo", domain=OPEN_METEO_DOMAIN, path="/v1/archive", params=params, points=points,
        first=first, last=last,
        manual="download the daily data by hand from https://open-meteo.com/en/docs/historical-weather-api "
               "(same coordinates and dates, CSV) and upload it to the project's files")


def _open_meteo_parse(text: str, plan: Plan) -> tuple[pd.DataFrame, str]:
    try:
        data = json.loads(text)
    except ValueError as e:
        raise PublicDataError(f"Open-Meteo's response is not JSON ({e})") from e
    if isinstance(data, dict) and data.get("error"):
        raise PublicDataError(f"Open-Meteo refused the request: {data.get('reason', 'no reason given')}")
    items = data if isinstance(data, list) else [data]
    points = plan.location["points"]
    if len(items) != len(points):
        raise PublicDataError(f"Open-Meteo returned {len(items)} locations for {len(points)} requested")
    columns: dict[str, pd.Series] = {}
    for i, item in enumerate(items):
        idx = int(item.get("location_id", i)) if isinstance(item, dict) else i
        daily = item.get("daily") if isinstance(item, dict) else None
        if not isinstance(daily, dict) or "time" not in daily or plan.variable not in daily:
            raise PublicDataError(f"Open-Meteo's response has no daily {plan.variable} values")
        if len(daily["time"]) != len(daily[plan.variable]) or not 0 <= idx < len(points):
            raise PublicDataError("Open-Meteo's response is malformed (times and values don't match)")
        values = pd.to_numeric(pd.Series(daily[plan.variable], dtype="object"), errors="coerce").to_numpy()
        columns[points[idx]["id"]] = pd.Series(values, index=pd.to_datetime(daily["time"], format="%Y-%m-%d"))
    table = pd.DataFrame(columns)[[p["id"] for p in points]].sort_index()
    if len(points) > 1:  # a day counts only when every metro has it (no edge bias)
        table[plan.location["id"]] = _national(table, plan, renormalize=False)
    value = table[plan.location["id"]]
    table.index.name = "date"
    raw = table.reset_index()
    raw["date"] = raw["date"].dt.strftime("%Y-%m-%d")
    return (pd.DataFrame({"date": value.index, "value": value.to_numpy()}),
            raw.round(4).to_csv(index=False))


OPEN_METEO = Source(
    id="open_meteo", title="Open-Meteo historical weather", domain=OPEN_METEO_DOMAIN,
    description="Daily mean temperature and precipitation by location (reanalysis, from 1940). "
                "'US national' is the population-weighted mean of the 10 largest US metros; or pick a city. "
                "Non-commercial use only on the free API, so it is off by default (Settings).",
    terms="Open-Meteo data is licensed CC BY 4.0: credit 'Weather data by Open-Meteo.com'. Non-commercial use "
          "only on the free API (within its fair-use limits); commercial use needs an Open-Meteo API plan.",
    sends="the location's coordinates (us_national: the 10 metros' coordinates), a date range and the variable",
    kind="weather", plan=_open_meteo_plan, parse=_open_meteo_parse)


# ---- NOAA NCEI ------------------------------------------------------------------------------

NOAA_DOMAIN = "www.ncei.noaa.gov"
# One GHCN-Daily station per location: the main airport or city station. Each returns TMAX, TMIN and
# PRCP (checked against a live response for 2024-01-01..2024-01-14).
NOAA_STATIONS: dict[str, str] = {
    "new_york": "USW00094728",  # Central Park
    "los_angeles": "USW00023174",  # Los Angeles International Airport
    "chicago": "USW00094846",  # O'Hare International Airport
    "dallas": "USW00003927",  # Dallas/Fort Worth International Airport
    "houston": "USW00012960",  # Houston Intercontinental Airport
    "washington": "USW00013743",  # Reagan National Airport
    "philadelphia": "USW00013739",  # Philadelphia International Airport
    "miami": "USW00012839",  # Miami International Airport
    "atlanta": "USW00013874",  # Hartsfield-Jackson Atlanta International Airport
    "boston": "USW00014739",  # Logan International Airport
    "phoenix": "USW00023183",  # Sky Harbor International Airport
    "san_francisco": "USW00023234",  # San Francisco International Airport
    "seattle": "USW00024233",  # Seattle-Tacoma International Airport
    "detroit": "USW00094847",  # Detroit Metropolitan Airport
    "minneapolis": "USW00014922",  # Minneapolis-St. Paul International Airport
    "san_diego": "USW00023188",  # San Diego Lindbergh Field
    "tampa": "USW00012842",  # Tampa International Airport
    "denver": "USW00003017",  # Denver International Airport
    "st_louis": "USW00013994",  # St. Louis Lambert International Airport
    "charlotte": "USW00013881",  # Charlotte Douglas International Airport
}
NOAA_FIRST_DAY = date(1750, 1, 1)  # GHCN-Daily's earliest records


def _noaa_plan(q: SeriesQuery) -> Plan:
    _, _, points, first, last = _weather_request(q, NOAA_FIRST_DAY, "NOAA NCEI has no data")
    points = [{**p, "station": NOAA_STATIONS[p["id"]]} for p in points]
    params = {"dataset": "daily-summaries", "stations": ",".join(p["station"] for p in points),
              "dataTypes": "TMAX,TMIN,PRCP", "startDate": first.isoformat(), "endDate": last.isoformat(),
              "format": "csv", "units": "metric"}
    return _weather_plan(
        q, source="noaa", domain=NOAA_DOMAIN, path="/access/services/data/v1", params=params, points=points,
        first=first, last=last,
        manual="download the daily summaries by hand from https://www.ncei.noaa.gov/access/search/data-search/"
               "daily-summaries (same stations and dates, CSV, metric units) and upload it to the project's files")


def _noaa_parse(text: str, plan: Plan) -> tuple[pd.DataFrame, str]:
    """NOAA's CSV (STATION, DATE, TMAX, TMIN, PRCP in any order; °C and mm with units=metric).
    Daily temperature is (TMAX+TMIN)/2, never TAVG (often missing); precipitation is PRCP. A blank is
    missing. The raw file is the download as-is."""
    if text.lstrip()[:20].lower().startswith("<"):
        raise PublicDataError("NOAA NCEI sent a web page instead of a CSV")
    points = plan.location["points"]
    if not text.strip():  # no station has a record in the range
        return pd.DataFrame({"date": pd.to_datetime([]), "value": []}), text
    try:
        df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    except Exception as e:  # noqa: BLE001 - any parser error is the same failure here
        raise PublicDataError(f"NOAA NCEI's response is not a readable CSV ({e})") from e
    df.columns = [c.strip().upper() for c in df.columns]
    needed = ["STATION", "DATE", *(["PRCP"] if plan.variable == "precipitation_sum" else ["TMAX", "TMIN"])]
    if not {"STATION", "DATE"} <= set(df.columns):
        raise PublicDataError(f"NOAA NCEI's CSV has unexpected columns {list(df.columns)[:6]}")
    for c in needed[2:]:
        if c not in df.columns:  # NOAA leaves out a data type no row has
            df[c] = ""
    dates = pd.to_datetime(df["DATE"].str.strip(), errors="coerce", format="%Y-%m-%d")
    nums = {c: pd.to_numeric(df[c].str.strip(), errors="coerce") for c in needed[2:]}
    if dates.isna().any() or any((n.isna() & (df[c].str.strip() != "")).any() for c, n in nums.items()):
        raise PublicDataError("NOAA NCEI's CSV has dates or values that don't parse")
    daily = nums["PRCP"] if plan.variable == "precipitation_sum" else (nums["TMAX"] + nums["TMIN"]) / 2
    by_loc = {p["station"]: p["id"] for p in points}
    long = pd.DataFrame({"date": dates, "loc": df["STATION"].str.strip().map(by_loc), "value": daily}).dropna(
        subset=["loc"])  # only the requested stations
    table = long.groupby(["date", "loc"])["value"].mean().unstack("loc")
    table = table.reindex(columns=[p["id"] for p in points]).sort_index()
    value = _national(table, plan, renormalize=True)
    return pd.DataFrame({"date": value.index, "value": value.to_numpy()}), text


NOAA = Source(
    id="noaa", title="NOAA NCEI daily weather (GHCN-Daily)", domain=NOAA_DOMAIN,
    description="Daily mean temperature ((TMAX+TMIN)/2) and precipitation from NOAA weather stations, one "
                "airport or city station per location. 'US national' is the population-weighted mean of the 10 "
                "largest US metros' stations (a station missing a day is left out of that day's mean). Public "
                "domain, no key.",
    terms="Public domain US government data. Cite 'NOAA National Centers for Environmental Information (NCEI), "
          "Global Historical Climatology Network – Daily'.",
    sends="the weather stations' ids (us_national: the 10 metros' stations) and a date range",
    kind="weather", plan=_noaa_plan, parse=_noaa_parse)


SOURCES: dict[str, Source] = {s.id: s for s in (FRED, NOAA, OPEN_METEO)}


# ---- fetching -------------------------------------------------------------------------------


def http_get(url: str) -> tuple[int, str]:
    """GET with httpx: generic User-Agent, a timeout, no redirects (they could leave the domain)."""
    import httpx
    r = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_SECONDS, follow_redirects=False)
    return r.status_code, r.text


def fake_get(url: str) -> tuple[int, str]:
    """Offline stand-in for http_get (MERIDIAN_APP_FAKE_PUBLIC_DATA=1): deterministic synthetic
    data in each source's response format, for the URL's parameters."""
    parts = urlsplit(url)
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    if parts.hostname == FRED_DOMAIN:
        sid = q["id"]
        weekly = FRED_BY_ID.get(sid) is not None and FRED_BY_ID[sid].frequency == "weekly"
        dates = (pd.date_range(q["cosd"], q["coed"], freq="W-MON") if weekly
                 else pd.date_range(q["cosd"], q["coed"], freq="MS"))
        rows = [f"{d:%Y-%m-%d},{100 + 0.25 * i:.3f}" for i, d in enumerate(dates)]
        return 200, "\n".join([f"observation_date,{sid}", *rows]) + "\n"
    if parts.hostname == OPEN_METEO_DOMAIN:
        days = pd.date_range(q["start_date"], q["end_date"], freq="D")
        times = [f"{d:%Y-%m-%d}" for d in days]
        out = []
        for i, lat in enumerate(q["latitude"].split(",")):
            if q["daily"] == "temperature_2m_mean":
                vals = [round(25 - 0.4 * float(lat) + 10 * math.sin(2 * math.pi * (d.dayofyear - 110) / 365.25), 1)
                        for d in days]
            else:
                vals = [round(float((d.dayofyear * 7 + i) % 9 > 5) * ((d.dayofyear + i) % 13), 1) for d in days]
            out.append({"latitude": float(lat), "location_id": i,
                        "daily": {"time": times, q["daily"]: vals}})
        return 200, json.dumps(out[0] if len(out) == 1 else out)
    if parts.hostname == NOAA_DOMAIN:
        days = pd.date_range(q["startDate"], q["endDate"], freq="D")
        rows = ['"STATION","DATE","PRCP","TMAX","TMIN"']  # NOAA's column order and quoting
        for station in q["stations"].split(","):
            i = sum(station.encode()) % 17  # a stable offset per station
            for d in days:
                mean = 25 - 1.1 * i + 10 * math.sin(2 * math.pi * (d.dayofyear - 110) / 365.25)
                rain = float((d.dayofyear * 7 + i) % 9 > 5) * ((d.dayofyear + i) % 13)
                rows.append(f'"{station}","{d:%Y-%m-%d}","{rain:.1f}","{mean + 5:.1f}","{mean - 5:.1f}"')
        return 200, "\n".join(rows) + "\n"
    return 404, "unknown host"


def default_get() -> HttpGet:
    return fake_get if os.environ.get(FAKE_ENV) == "1" else http_get


def check_url(url: str, domain: str) -> None:
    """The URL must be https on the source's own domain (a guard: plans only build such URLs)."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != domain or parts.port is not None or parts.username:
        raise PublicDataError(f"refusing to fetch {url!r}: only https://{domain} is allowed for this source")


def plan_for(query: SeriesQuery) -> Plan:
    src = SOURCES[query.source]
    plan = src.plan(query)
    check_url(plan.url, src.domain)
    return plan


@dataclass
class Fetched:
    plan: Plan
    series: pd.DataFrame  # date (datetime64), value (float; NaN = missing)
    raw_csv: str
    fetched_at: str


def fetch(query: SeriesQuery, get: HttpGet | None = None) -> Fetched:
    """Fetch one series. Raises PublicDataError (network, HTTP status, unreadable response,
    no values) with a message that says how to get the data by hand."""
    src = SOURCES[query.source]
    plan = plan_for(query)
    getter = get or default_get()
    hint = f" Alternatively, {plan.manual}."
    try:
        status, text = getter(plan.url)
    except Exception as e:  # noqa: BLE001 - network errors of any kind
        raise PublicDataError(f"could not reach {src.domain} ({type(e).__name__}: {e}).{hint}") from e
    if status != 200:
        reason = ""
        if status == 404 and src.id == "fred":
            reason = f"FRED has no series {plan.series_id!r}"
        elif src.id == "open_meteo":
            try:
                reason = str(json.loads(text).get("reason") or "")[:300]
            except (ValueError, AttributeError):
                pass
        elif src.id == "noaa" and text.strip() and not text.lstrip().startswith("<"):
            try:
                body = json.loads(text)
                reason = str(body.get("errorMessage") or body.get("message") or "")[:300]
            except (ValueError, AttributeError):
                reason = " ".join(text.split())[:300]
        raise PublicDataError(f"{src.domain} answered HTTP {status}" + (f": {reason}" if reason else "") + f".{hint}")
    try:
        series, raw = src.parse(text, plan)
    except PublicDataError as e:
        raise PublicDataError(f"{e}.{hint}") from e
    except Exception as e:  # noqa: BLE001 - malformed responses of any kind
        raise PublicDataError(f"could not read the response from {src.domain} ({type(e).__name__}: {e}).{hint}") from e
    series = series.sort_values("date").reset_index(drop=True)
    if series["value"].notna().sum() == 0:
        raise PublicDataError(f"{src.domain} returned no values for {plan.request_start}..{plan.request_end}.{hint}")
    return Fetched(plan=plan, series=series, raw_csv=raw,
                   fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def origin(fetched: Fetched, **extra) -> dict[str, Any]:
    """The `origin` record of a fetched file: source, request, series and terms."""
    p, src = fetched.plan, SOURCES[fetched.plan.source]
    return {"kind": "public_data", "source": p.source, "source_title": src.title, "domain": p.domain,
            "url": p.url, "sends": p.sends, "series_id": p.series_id, "location": p.location,
            "variable": p.variable, "title": p.title, "units": p.units, "frequency": p.frequency,
            "request_start": p.request_start, "request_end": p.request_end,
            "fetched_at": fetched.fetched_at, "terms": src.terms, **extra}
