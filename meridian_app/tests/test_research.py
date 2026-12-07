"""Public data (S7): source registry, parsing, weekly conversion, the fetch job, the approval gate.

No network: every fetch runs against recorded responses (tests/fixtures/research, trimmed real
downloads from fred.stlouisfed.org, www.ncei.noaa.gov and archive-api.open-meteo.com).
"""
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pandas as pd
import pytest

from meridian_app.api.actions.research import FetchPublicSeriesIn
from meridian_app.api.registry import REGISTRY, ActionContext, ActionError, invoke
from meridian_app.events import EventBus
from meridian_app.jobs.protocol import JOB_KINDS
from meridian_app.research import sources, weekly
from meridian_app.tests.test_api import act, client, project  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures" / "research"


def recorded(name: str, status: int = 200):
    """An HTTP getter that answers every URL with a fixture file (and records the URLs)."""
    def get(url):
        get.urls.append(url)
        return status, (FIXTURES / name).read_text()
    get.urls = []
    return get


def fred_query(series_id="CPIAUCSL", start=date(2023, 11, 5), end=date(2024, 3, 3)):
    return sources.SeriesQuery(source="fred", series_id=series_id, start=start, end=end)


def enable_open_meteo(client):
    """Open-Meteo is off by default (company defaults); the tests that fetch from it switch it on."""
    defaults = act(client, "get_company_defaults")
    act(client, "save_company_defaults", **{**defaults, "disabled_sources": []})


def _run_job(client, job_id):  # noqa: F811
    """Run a queued job's kind function and its finalize, as the dispatcher would."""
    store = client.app.state.store
    job = store.get_job(job_id)
    ctx = SimpleNamespace(job_id=job.id, project_id=job.project_id, workdir=Path(job.workdir),
                          progress=lambda *a, **k: None)
    kind = JOB_KINDS[job.kind]
    result = kind.fn(job.payload, ctx)
    kind.finalize(store, job, result)
    return result


def _ctx(client, pid, actor="agent", confirmed=False):  # noqa: F811
    app = client.app
    return ActionContext(actor=actor, store=app.state.store, dispatcher=app.state.dispatcher, bus=EventBus(),
                         project_id=pid, confirmed=confirmed)


# ---- parsing ------------------------------------------------------------------------------------


def test_fred_csv_parsing():
    get = recorded("fred_CPIAUCSL.csv")
    f = sources.fetch(fred_query(), get=get)
    assert get.urls == ["https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCSL&cosd=2023-01-01&coed=2024-12-31"]
    assert f.plan.sends == {"id": "CPIAUCSL", "cosd": "2023-01-01", "coed": "2024-12-31"}
    assert len(f.series) == 24 and str(f.series["date"].dtype).startswith("datetime64")
    assert f.series.iloc[0].tolist() == [pd.Timestamp("2023-01-01"), 300.42]
    assert f.raw_csv == (FIXTURES / "fred_CPIAUCSL.csv").read_text()  # the raw file is the download as-is
    assert f.plan.frequency == "monthly" and "1982-1984=100" in f.plan.units

    oil = sources.fetch(fred_query("DCOILWTICO", date(2024, 6, 30), date(2024, 7, 14)), get=recorded("fred_DCOILWTICO.csv"))
    assert oil.plan.frequency is None and oil.plan.title == "DCOILWTICO"  # outside the catalog: inferred later
    assert np.isnan(oil.series.set_index("date").loc["2024-07-04", "value"])  # FRED's blank = missing
    assert weekly.infer_frequency(oil.series["date"]) == "daily"

    for text, msg in (("<!DOCTYPE html><html>Error</html>", "web page"),
                      ("observation_date,UNRATE\n2024-01-01,3.7\n", "not CPIAUCSL"),
                      ("observation_date,CPIAUCSL\n2024-01-01,abc\n", "don't parse")):
        with pytest.raises(sources.PublicDataError, match=msg) as err:
            sources.fetch(fred_query(), get=lambda url, t=text: (200, t))
        assert "upload it" in str(err.value)


def test_open_meteo_parsing_and_us_national_weighting():
    q = sources.SeriesQuery(source="open_meteo", location="new_york", variable="temperature_2m_mean",
                            start=date(2024, 1, 7), end=date(2024, 1, 21))
    get = recorded("open_meteo_new_york.json")
    f = sources.fetch(q, get=get)
    sent = parse_qs(urlsplit(get.urls[0]).query)
    assert urlsplit(get.urls[0]).hostname == "archive-api.open-meteo.com"
    assert {k: v[0] for k, v in sent.items()} == {
        "latitude": "40.7128", "longitude": "-74.0060", "start_date": "2024-01-01", "end_date": "2024-01-21",
        "daily": "temperature_2m_mean", "timezone": "auto"}  # the first week's 7 days, nothing else
    assert len(f.series) == 21 and f.series["value"].iloc[0] == 3.4
    assert f.raw_csv.splitlines()[0] == "date,new_york"

    q = q.model_copy(update={"location": "us_national", "end": date(2024, 1, 14)})
    get = recorded("open_meteo_us_national.json")
    f = sources.fetch(q, get=get)
    sent = {k: v[0] for k, v in parse_qs(urlsplit(get.urls[0]).query).items()}
    assert len(sent["latitude"].split(",")) == len(sent["longitude"].split(",")) == 10
    points = f.plan.location["points"]
    assert [p["id"] for p in points] == [m.id for m in sources.METROS]
    assert sum(p["weight"] for p in points) == pytest.approx(1.0)
    assert points[0]["weight"] == pytest.approx(20_140_470 / sum(m.population for m in sources.METROS))
    # the weighted mean by hand, from the recorded JSON
    data = json.loads((FIXTURES / "open_meteo_us_national.json").read_text())
    day0 = [item["daily"]["temperature_2m_mean"][0] for item in data]
    pops = [m.population for m in sources.METROS]
    expect = sum(v * p for v, p in zip(day0, pops)) / sum(pops)
    assert f.series["value"].iloc[0] == pytest.approx(expect)
    raw = pd.read_csv(pd.io.common.StringIO(f.raw_csv))
    assert list(raw.columns) == ["date", *[m.id for m in sources.METROS], "us_national"]

    # a missing metro value makes that day missing (no edge bias)
    data[3]["daily"]["temperature_2m_mean"][2] = None
    f = sources.fetch(q, get=lambda url: (200, json.dumps(data)))
    assert np.isnan(f.series["value"].iloc[2]) and not np.isnan(f.series["value"].iloc[1])

    with pytest.raises(sources.PublicDataError, match="out of allowed range"):
        sources.fetch(q, get=lambda url: (400, '{"error":true,"reason":"Parameter \'end_date\' is out of '
                                                'allowed range"}'))


def noaa_query(location="new_york", variable="temperature_2m_mean", start=date(2024, 1, 7), end=date(2024, 1, 14)):
    return sources.SeriesQuery(source="noaa", location=location, variable=variable, start=start, end=end)


def test_noaa_parsing_and_the_tmax_tmin_rule():
    q = noaa_query()
    get = recorded("noaa_daily_summaries.csv")
    f = sources.fetch(q, get=get)
    parts = urlsplit(get.urls[0])
    sent = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert (parts.scheme, parts.hostname, parts.path) == ("https", "www.ncei.noaa.gov", "/access/services/data/v1")
    assert sent == {"dataset": "daily-summaries", "stations": "USW00094728", "dataTypes": "TMAX,TMIN,PRCP",
                    "startDate": "2024-01-01", "endDate": "2024-01-14", "format": "csv", "units": "metric"}
    assert f.plan.sends == sent and f.plan.frequency == "daily" and f.plan.location["points"][0]["station"] == "USW00094728"
    assert f.plan.title.endswith("New York, NY") and f.plan.units.startswith("°C")
    assert f.raw_csv == (FIXTURES / "noaa_daily_summaries.csv").read_text()  # the raw file is the download as-is
    # New York, 2024-01-01: TMAX 8.3, TMIN 1.7 -> 5.0; 01-02: 5.6 and -1.6 -> 2.0 (never TAVG)
    assert len(f.series) == 14 and str(f.series["date"].dtype).startswith("datetime64")
    assert f.series["value"].iloc[:2].tolist() == pytest.approx([5.0, 2.0])
    # the other stations in the recording are ignored for a single location
    rows = pd.read_csv(FIXTURES / "noaa_daily_summaries.csv", dtype={"STATION": str})
    ny = rows[rows["STATION"] == "USW00094728"]
    assert f.series["value"].tolist() == pytest.approx(((ny["TMAX"] + ny["TMIN"]) / 2).tolist())

    p = sources.fetch(noaa_query(variable="precipitation_sum"), get=recorded("noaa_daily_summaries.csv"))
    assert p.series["value"].tolist() == pytest.approx(ny["PRCP"].tolist())  # precipitation = PRCP, mm

    # a blank TMAX or TMIN makes that day missing; PRCP is independent; column order doesn't matter
    text = (FIXTURES / "noaa_daily_summaries.csv").read_text().replace('"2024-01-03","0.0","6.1","1.1"',
                                                                       '"2024-01-03","0.0","","1.1"')
    assert text != (FIXTURES / "noaa_daily_summaries.csv").read_text()
    f = sources.fetch(noaa_query(), get=lambda url: (200, text))
    assert np.isnan(f.series["value"].iloc[2]) and not np.isnan(f.series["value"].iloc[3])
    shuffled = "STATION,DATE,TMIN,TMAX\nUSW00094728,2024-01-01,1.7,8.3\n"
    assert sources.fetch(noaa_query(), get=lambda url: (200, shuffled)).series["value"].tolist() == [5.0]

    for body, msg in (("<!DOCTYPE html><html>Error</html>", "web page"),
                      ("FOO,BAR\n1,2\n", "unexpected columns"),
                      ("STATION,DATE,TMAX,TMIN\nUSW00094728,2024-01-01,hot,1.7\n", "don't parse"),
                      ("", "returned no values")):
        with pytest.raises(sources.PublicDataError, match=msg) as err:
            sources.fetch(noaa_query(), get=lambda url, t=body: (200, t))
        assert "upload it" in str(err.value) and "ncei.noaa.gov" in str(err.value)
    with pytest.raises(sources.PublicDataError, match="HTTP 400: Bad station"):
        sources.fetch(noaa_query(), get=lambda url: (400, '{"errorMessage": "Bad station"}'))


def test_noaa_us_national_renormalizes_weights_over_the_stations_present():
    q = noaa_query("us_national", end=date(2024, 1, 7))
    get = recorded("noaa_daily_summaries.csv")
    f = sources.fetch(q, get=get)
    plan_pts = f.plan.location["points"]
    assert [p["id"] for p in plan_pts] == [m.id for m in sources.METROS]
    assert [p["station"] for p in plan_pts] == [sources.NOAA_STATIONS[m.id] for m in sources.METROS]
    assert sum(p["weight"] for p in plan_pts) == pytest.approx(1.0)
    sent = {k: v[0] for k, v in parse_qs(urlsplit(get.urls[0]).query).items()}
    assert sent["stations"] == ",".join(sources.NOAA_STATIONS[m.id] for m in sources.METROS)  # all 10 requested
    assert sent["endDate"] == "2024-01-07"

    # the recording has 3 of the 10 stations: the mean is over those three, weights rescaled to 1
    rows = pd.read_csv(FIXTURES / "noaa_daily_summaries.csv", dtype={"STATION": str})
    rows["t"] = (rows["TMAX"] + rows["TMIN"]) / 2
    pop = {m.id: m.population for m in sources.METROS}
    st = {"USW00094728": "new_york", "USW00023174": "los_angeles", "USW00094846": "chicago"}

    def expect(day, drop=()):
        d = rows[(rows["DATE"] == day) & ~rows["STATION"].isin(drop)]
        w = np.array([pop[st[s]] for s in d["STATION"]], dtype=float)
        return float((d["t"].to_numpy() * w).sum() / w.sum())

    got = f.series.set_index("date")["value"]
    assert got[pd.Timestamp("2024-01-01")] == pytest.approx(expect("2024-01-01"))
    assert len(got) == 14

    # Chicago has no row on 2024-01-02: that day is the weighted mean of New York and Los Angeles only
    text = "\n".join(l for l in (FIXTURES / "noaa_daily_summaries.csv").read_text().splitlines()
                     if not ('"USW00094846"' in l and '"2024-01-02"' in l)) + "\n"
    f = sources.fetch(q, get=lambda url: (200, text))
    got = f.series.set_index("date")["value"]
    assert got[pd.Timestamp("2024-01-02")] == pytest.approx(expect("2024-01-02", drop=("USW00094846",)))
    assert got[pd.Timestamp("2024-01-02")] != pytest.approx(expect("2024-01-02"))
    assert got[pd.Timestamp("2024-01-03")] == pytest.approx(expect("2024-01-03"))
    # a blank TMIN (a station present but without the value) is treated the same way
    blank = (FIXTURES / "noaa_daily_summaries.csv").read_text().replace('"USW00023174","2024-01-04","0.0","18.3","11.1"',
                                                                         '"USW00023174","2024-01-04","0.0","18.3",""')
    f = sources.fetch(q, get=lambda url: (200, blank))
    assert f.series.set_index("date")["value"][pd.Timestamp("2024-01-04")] == pytest.approx(
        expect("2024-01-04", drop=("USW00023174",)))


def test_noaa_stations_cover_every_location_once():
    assert set(sources.NOAA_STATIONS) == {loc for loc in sources.LOCATIONS if loc != sources.NATIONAL}
    assert len(set(sources.NOAA_STATIONS.values())) == len(sources.NOAA_STATIONS)
    assert all(sid.startswith("USW000") and len(sid) == 11 for sid in sources.NOAA_STATIONS.values())
    assert sources.NOAA_STATIONS["new_york"] == "USW00094728" and sources.NOAA_STATIONS["los_angeles"] == "USW00023174"
    assert sources.NOAA_STATIONS["chicago"] == "USW00094846"


# ---- weekly conversion -----------------------------------------------------------------------------


def test_monthly_to_weekly_fill_and_interpolate():
    series = pd.DataFrame({"date": pd.to_datetime(["2024-01-01", "2024-02-01", "2024-03-01"]),
                           "value": [10.0, 20.0, 40.0]})
    grid = weekly.week_grid("2023-12-24", "2024-04-14")  # Sundays; two weeks before, two after
    values, rep = weekly.to_weekly(series, "monthly", grid)
    v = values.to_dict()
    assert v[pd.Timestamp("2024-01-28")] == 10 and v[pd.Timestamp("2024-02-04")] == 20  # by week-ending month
    assert v[pd.Timestamp("2024-03-31")] == 40
    assert np.isnan(v[pd.Timestamp("2023-12-31")]) and np.isnan(v[pd.Timestamp("2024-04-07")])
    assert rep["n_weeks"] == 17 and rep["n_missing"] == 4
    assert (rep["missing_before"], rep["missing_inside"], rep["missing_after"]) == (2, 0, 2)
    assert rep["method"] == "forward_fill" and rep["week_ending"] == "SUN"

    values, rep = weekly.to_weekly(series, "monthly", grid, interpolate=True)
    v = values.to_dict()
    assert rep["method"] == "interpolate" and rep["n_missing"] == 4  # outside the months: still empty
    assert v[pd.Timestamp("2024-01-07")] == 10  # before January's midpoint: held
    assert v[pd.Timestamp("2024-03-24")] == 40  # after March's midpoint: held
    feb_mid = pd.Timestamp("2024-02-15 12:00")  # 29 days
    jan_mid = pd.Timestamp("2024-01-16 12:00")
    t = pd.Timestamp("2024-02-04")
    assert v[t] == pytest.approx(10 + 10 * (t - jan_mid) / (feb_mid - jan_mid))
    assert 10 < v[pd.Timestamp("2024-01-28")] < v[t] < 20

    # quarterly series fill their quarter
    q = pd.DataFrame({"date": pd.to_datetime(["2024-01-01", "2024-04-01"]), "value": [1.0, 2.0]})
    values, _ = weekly.to_weekly(q, "quarterly", weekly.week_grid("2024-03-24", "2024-04-07"))
    assert values.tolist() == [1.0, 1.0, 2.0]


def test_daily_to_weekly_mean_and_weekly_alignment():
    days = pd.date_range("2024-01-01", "2024-01-20", freq="D")  # Mon Jan 1 .. Sat Jan 20
    series = pd.DataFrame({"date": days, "value": np.arange(len(days), dtype=float)})
    grid = weekly.week_grid("2023-12-31", "2024-01-28")
    values, rep = weekly.to_weekly(series, "daily", grid)
    v = values.tolist()
    assert np.isnan(v[0])  # week ending Dec 31: no days
    assert v[1] == pytest.approx(np.mean(range(0, 7)))  # Jan 1..7
    assert v[2] == pytest.approx(np.mean(range(7, 14)))  # Jan 8..14
    assert v[3] == pytest.approx(np.mean(range(14, 20)))  # Jan 15..20: the days it has
    assert np.isnan(v[4]) and rep["n_missing"] == 2 and rep["method"] == "daily_mean"

    # NOAA's daily values on the week grid: the mean of the 7 days ending on each week date
    f = sources.fetch(noaa_query(), get=recorded("noaa_daily_summaries.csv"))  # Mon Jan 1 .. Sun Jan 14
    values, rep = weekly.to_weekly(f.series, "daily", weekly.week_grid("2024-01-07", "2024-01-14"))
    daily = f.series["value"].to_numpy()
    assert values.tolist() == pytest.approx([daily[:7].mean(), daily[7:14].mean()])
    assert rep["method"] == "daily_mean" and rep["n_missing"] == 0

    gas = sources.fetch(fred_query("GASREGW", date(2024, 1, 7), date(2024, 4, 14)), get=recorded("fred_GASREGW.csv"))
    assert gas.plan.frequency == "weekly"
    grid = weekly.week_grid("2023-12-31", "2024-04-21")
    values, rep = weekly.to_weekly(gas.series, "weekly", grid)
    monday = gas.series.set_index("date")["value"]
    assert values[pd.Timestamp("2024-01-07")] == monday[pd.Timestamp("2024-01-01")]  # Monday -> the Sunday after
    assert values[pd.Timestamp("2024-04-14")] == monday[pd.Timestamp("2024-04-08")]
    assert rep["n_missing"] == 1 and rep["missing_after"] == 1  # the fixture ends on April 8

    # a package on Saturdays gets Saturday weeks
    assert weekly.weekday_of("2024-01-06") == "SAT"
    assert list(weekly.week_grid("2024-01-03", "2024-01-20", "SAT")) == list(pd.to_datetime(["2024-01-06", "2024-01-13",
                                                                                            "2024-01-20"]))
    assert weekly.infer_frequency(["2024-01-01", "2024-04-01", "2024-07-01"]) == "quarterly"
    with pytest.raises(ValueError, match="unsupported"):
        weekly.infer_frequency(["2024-01-01", "2024-01-15", "2024-01-29"])


# ---- the job: files and their origin ----------------------------------------------------------------


def test_fetch_saves_raw_and_weekly_files_with_origin(client, project, monkeypatch):  # noqa: F811
    store, pid = client.app.state.store, project.id
    get = recorded("fred_CPIAUCSL.csv")
    monkeypatch.setattr(sources, "http_get", get)
    handle = act(client, "fetch_public_series", pid, source="fred", series_id="cpiaucsl")  # case-insensitive
    assert handle["kind"] == "fetch_public_series" and "fred.stlouisfed.org" in handle["message"]
    job = store.get_job(handle["job_id"])
    assert job.lane == "io" and job.payload["weeks"] == {"start": "2023-01-01", "end": "2023-07-23",
                                                         "week_ending": "SUN"}  # the package's 30 weeks
    assert "url" not in json.dumps(job.payload)  # the job rebuilds the URL from the query

    result = _run_job(client, handle["job_id"])
    assert get.urls == ["https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCSL&cosd=2022-01-01&coed=2023-12-31"]
    assert (result["n_weeks"], result["n_missing"], result["name"]) == (30, 0, "cpiaucsl")
    assert "_files" not in result and "file " in result["summary"] and "monthly" in result["summary"]
    files = {f.id: f for f in store.list_files(pid)}
    raw, wk = files[result["raw_file_id"]], files[result["weekly_file_id"]]
    assert (raw.filename, wk.filename) == ("fred_CPIAUCSL.csv", "fred_CPIAUCSL_weekly.csv")
    assert Path(raw.path).read_text() == (FIXTURES / "fred_CPIAUCSL.csv").read_text()

    frame = pd.read_csv(wk.path)
    assert list(frame.columns) == ["time", "cpiaucsl"] and len(frame) == 30
    assert frame.iloc[0].tolist() == ["2023-01-01", 300.42] and frame.iloc[4].tolist() == ["2023-01-29", 300.42]
    assert frame.iloc[5]["cpiaucsl"] == 301.45  # Feb 5 falls in February

    o = raw.origin
    assert o["kind"] == "public_data" and o["source"] == "fred" and o["domain"] == "fred.stlouisfed.org"
    assert o["url"] == get.urls[0] and o["series_id"] == "CPIAUCSL" and o["file"] == "raw"
    assert o["title"].startswith("Consumer Price Index") and o["frequency"] == "monthly" and "1982" in o["units"]
    assert o["fetched_at"].endswith("+00:00") and "FRED" in o["terms"] and o["location"] is None
    w = wk.origin
    assert w["file"] == "weekly" and w["column"] == "cpiaucsl" and w["source_frequency"] == "monthly"
    assert w["raw_file_id"] == raw.id and w["raw_filename"] == raw.filename
    assert w["conversion"]["method"] == "forward_fill" and w["conversion"]["n_weeks"] == 30
    assert w["conversion"]["n_missing"] == 0 and "month" in w["conversion"]["rule"]
    assert store.get_project_settings(pid)["approved_sources"] == ["fred"]
    listed = act(client, "list_files", pid)
    assert {f["id"]: f["origin"]["file"] for f in listed if f["origin"]} == {raw.id: "raw", wk.id: "weekly"}


def test_fetch_weather_us_national_job(client, project, monkeypatch):  # noqa: F811
    store, pid = client.app.state.store, project.id
    enable_open_meteo(client)
    get = recorded("open_meteo_us_national.json")
    monkeypatch.setattr(sources, "http_get", get)
    handle = act(client, "fetch_public_series", pid, source="open_meteo", location="us_national",
                 variable="temperature_2m_mean", start="2024-01-07", end="2024-01-21", name="temp_us")
    result = _run_job(client, handle["job_id"])
    sent = {k: v[0] for k, v in parse_qs(urlsplit(get.urls[0]).query).items()}
    assert (sent["start_date"], sent["end_date"]) == ("2024-01-01", "2024-01-21")
    assert (result["n_weeks"], result["n_missing"]) == (3, 1)  # the recording stops on Jan 14
    wk = store.get_file(pid, result["weekly_file_id"])
    frame = pd.read_csv(wk.path)
    assert list(frame.columns) == ["time", "temp_us"] and frame["time"].tolist() == ["2024-01-07", "2024-01-14",
                                                                                     "2024-01-21"]
    raw = pd.read_csv(store.get_file(pid, result["raw_file_id"]).path)
    assert frame["temp_us"].iloc[1] == pytest.approx(raw["us_national"].iloc[7:14].mean(), abs=1e-3)
    o = wk.origin
    assert o["source"] == "open_meteo" and o["variable"] == "temperature_2m_mean" and o["series_id"] is None
    assert o["location"]["id"] == "us_national" and len(o["location"]["points"]) == 10
    assert o["units"].startswith("°C (weekly mean") and "CC BY 4.0" in o["terms"]
    assert o["conversion"]["method"] == "daily_mean" and o["conversion"]["missing_after"] == 1
    assert store.get_project_settings(pid)["approved_sources"] == ["open_meteo"]


def test_fetch_noaa_job_saves_files_with_origin(client, project, monkeypatch):  # noqa: F811
    store, pid = client.app.state.store, project.id
    get = recorded("noaa_daily_summaries.csv")
    monkeypatch.setattr(sources, "http_get", get)
    handle = act(client, "fetch_public_series", pid, source="noaa", location="chicago",
                 variable="temperature_2m_mean", start="2024-01-07", end="2024-01-14", name="temp_chi")
    assert "www.ncei.noaa.gov" in handle["message"]
    result = _run_job(client, handle["job_id"])
    sent = {k: v[0] for k, v in parse_qs(urlsplit(get.urls[0]).query).items()}
    assert (sent["stations"], sent["startDate"], sent["endDate"]) == ("USW00094846", "2024-01-01", "2024-01-14")
    assert (result["n_weeks"], result["n_missing"], result["name"]) == (2, 0, "temp_chi")
    assert result["source"] == "noaa" and "NOAA NCEI" in result["summary"]
    assert (result["raw_filename"], result["weekly_filename"]) == (
        "noaa_chicago_temperature_2m_mean.csv", "noaa_chicago_temperature_2m_mean_weekly.csv")
    raw, wk = store.get_file(pid, result["raw_file_id"]), store.get_file(pid, result["weekly_file_id"])
    assert Path(raw.path).read_text() == (FIXTURES / "noaa_daily_summaries.csv").read_text()
    frame = pd.read_csv(wk.path)
    rows = pd.read_csv(FIXTURES / "noaa_daily_summaries.csv", dtype={"STATION": str})
    chi = rows[rows["STATION"] == "USW00094846"].reset_index(drop=True)
    daily = ((chi["TMAX"] + chi["TMIN"]) / 2).to_numpy()
    assert list(frame.columns) == ["time", "temp_chi"] and frame["time"].tolist() == ["2024-01-07", "2024-01-14"]
    assert frame["temp_chi"].tolist() == pytest.approx([daily[:7].mean(), daily[7:].mean()], abs=1e-6)

    o = wk.origin
    assert o["kind"] == "public_data" and o["source"] == "noaa" and o["domain"] == "www.ncei.noaa.gov"
    assert o["source_title"].startswith("NOAA NCEI") and o["url"] == get.urls[0] and o["series_id"] is None
    assert o["variable"] == "temperature_2m_mean" and o["frequency"] == "weekly" and o["file"] == "weekly"
    assert o["location"]["id"] == "chicago" and o["location"]["points"][0]["station"] == "USW00094846"
    assert o["sends"] == sent and o["units"].startswith("°C (weekly mean") and o["source_frequency"] == "daily"
    assert "public domain" in o["terms"].lower() and "Global Historical Climatology Network – Daily" in o["terms"]
    assert o["conversion"]["method"] == "daily_mean" and o["raw_file_id"] == raw.id
    assert raw.origin["file"] == "raw" and raw.origin["request_start"] == "2024-01-01"
    assert store.get_project_settings(pid)["approved_sources"] == ["noaa"]


def test_network_failure_and_bad_responses_fail_with_a_plain_message(client, project, monkeypatch):  # noqa: F811
    import httpx
    pid = project.id

    def offline(url):
        raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
    for getter, msg in ((offline, "could not reach fred.stlouisfed.org"),
                        (recorded("fred_CPIAUCSL.csv", status=404), "HTTP 404: FRED has no series 'CPIAUCSL'"),
                        (lambda url: (200, "<html>maintenance</html>"), "web page")):
        monkeypatch.setattr(sources, "http_get", getter)
        handle = act(client, "fetch_public_series", pid, source="fred", series_id="CPIAUCSL")
        with pytest.raises(sources.PublicDataError, match=msg) as err:
            _run_job(client, handle["job_id"])
        assert "download the CSV by hand from https://fred.stlouisfed.org/series/CPIAUCSL" in str(err.value)
        assert "upload it to the project's files" in str(err.value)
    store = client.app.state.store
    assert store.list_files(pid) == [] and "approved_sources" not in store.get_project_settings(pid)


# ---- approval gate, disabled sources, input checks ----------------------------------------------------


def test_first_fetch_per_source_is_gated_for_the_agent(client, project, monkeypatch):  # noqa: F811
    gate = REGISTRY["fetch_public_series"].gated
    pid = project.id
    fred = FetchPublicSeriesIn(source="fred", series_id="UNRATE")
    weather = FetchPublicSeriesIn(source="noaa", location="chicago", variable="precipitation_sum")
    assert gate(_ctx(client, pid), fred) is True and gate(_ctx(client, pid), weather) is True
    assert gate(_ctx(client, pid, "user"), fred) is False  # the UI confirms on its side
    for domain in ("fred.stlouisfed.org", "www.ncei.noaa.gov", "archive-api.open-meteo.com"):
        assert domain in gate.__doc__
    open_meteo = FetchPublicSeriesIn(source="open_meteo", location="chicago", variable="precipitation_sum")
    assert gate(_ctx(client, pid), open_meteo) is False  # off by default: refused, so no approval card
    enable_open_meteo(client)
    assert gate(_ctx(client, pid), open_meteo) is True

    with pytest.raises(ActionError, match="needs the user's approval"):  # an unapproved agent call never runs
        invoke("fetch_public_series", _ctx(client, pid), fred)
    monkeypatch.setattr(sources, "http_get", recorded("fred_CPIAUCSL.csv"))
    handle = invoke("fetch_public_series", _ctx(client, pid, confirmed=True), {"source": "fred", "series_id": "CPIAUCSL"})
    _run_job(client, handle.job_id)
    assert gate(_ctx(client, pid), fred) is False  # approved once: later fetches (any series) run at once
    assert gate(_ctx(client, pid), weather) is True  # per source
    assert invoke("fetch_public_series", _ctx(client, pid), fred).kind == "fetch_public_series"

    listing = act(client, "list_public_sources", pid)
    by_id = {s["id"]: s for s in listing["sources"]}
    assert list(by_id) == ["fred", "noaa", "open_meteo"]  # the Data view opens on the first enabled source
    assert by_id["fred"]["approved"] and not by_id["open_meteo"]["approved"]
    assert [s["kind"] for s in by_id.values()] == ["economic", "weather", "weather"]
    assert "Non-commercial use only on the free API" in by_id["open_meteo"]["description"]
    assert "non-commercial use only" in by_id["open_meteo"]["terms"].lower()
    assert "public domain" in by_id["noaa"]["terms"].lower() and by_id["noaa"]["domain"] == "www.ncei.noaa.gov"
    assert {s["id"] for s in by_id["fred"]["catalog"]} == {"CPIAUCSL", "CUSR0000SAF11", "UNRATE", "GASREGW",
                                                           "UMCSENT", "PSAVERT"}
    for weather_id in ("noaa", "open_meteo"):  # the same locations and variables
        locs = by_id[weather_id]["locations"]
        assert locs[0]["id"] == "us_national" and len(locs[0]["members"]) == 10
        assert {v["id"] for v in by_id[weather_id]["variables"]} == {"temperature_2m_mean", "precipitation_sum"}
    assert by_id["fred"]["locations"] == [] and by_id["fred"]["variables"] == []
    assert (listing["default_start"], listing["default_end"], listing["week_ending"]) == ("2023-01-01", "2023-07-23",
                                                                                           "SUN")


def test_fetch_plan_shows_exactly_what_is_sent(client, project):  # noqa: F811
    pid = project.id
    plan = act(client, "get_public_fetch_plan", pid, source="open_meteo", location="us_national",
               variable="precipitation_sum")
    assert plan["domain"] == "archive-api.open-meteo.com" and plan["url"].startswith("https://archive-api.open-meteo.com/")
    assert plan["sends"]["start_date"] == "2022-12-26" and plan["sends"]["end_date"] == "2023-07-23"
    assert len(plan["sends"]["latitude"].split(",")) == 10 and plan["sends"]["daily"] == "precipitation_sum"
    assert set(plan["sends"]) == {"latitude", "longitude", "start_date", "end_date", "daily", "timezone"}
    assert (plan["first_week"], plan["last_week"], plan["n_weeks"]) == ("2023-01-01", "2023-07-23", 30)
    assert plan["files"] == ["open_meteo_us_national_precipitation_sum.csv",
                             "open_meteo_us_national_precipitation_sum_weekly.csv"]
    assert plan["name"] == "precipitation_us_national" and not plan["approved"]
    assert plan["disabled"]  # off by default: the plan still shows what would be sent, the UI disables Fetch
    noaa = act(client, "get_public_fetch_plan", pid, source="noaa", location="us_national",
               variable="precipitation_sum")
    assert noaa["domain"] == "www.ncei.noaa.gov" and not noaa["disabled"] and not noaa["approved"]
    assert noaa["url"].startswith("https://www.ncei.noaa.gov/access/services/data/v1?dataset=daily-summaries&stations=")
    assert set(noaa["sends"]) == {"dataset", "stations", "dataTypes", "startDate", "endDate", "format", "units"}
    assert noaa["sends"]["startDate"] == "2022-12-26" and noaa["sends"]["endDate"] == "2023-07-23"
    assert len(noaa["sends"]["stations"].split(",")) == 10 and noaa["sends"]["units"] == "metric"
    assert noaa["files"] == ["noaa_us_national_precipitation_sum.csv", "noaa_us_national_precipitation_sum_weekly.csv"]
    assert noaa["name"] == "precipitation_us_national" and "Global Historical Climatology Network" in noaa["terms"]
    fred = act(client, "get_public_fetch_plan", pid, source="fred", series_id="UMCSENT", name="sentiment")
    assert fred["sends"] == {"id": "UMCSENT", "cosd": "2022-01-01", "coed": "2023-12-31"} and fred["name"] == "sentiment"
    assert REGISTRY["get_public_fetch_plan"].agent is False and client.app.state.store.list_jobs(pid) == []


def test_open_meteo_is_disabled_by_default_and_can_be_re_enabled(client, project, monkeypatch):  # noqa: F811
    pid = project.id
    defaults = act(client, "get_company_defaults")
    assert defaults["disabled_sources"] == ["open_meteo"]  # its free API is non-commercial only
    body = {"source": "open_meteo", "location": "us_national", "variable": "temperature_2m_mean"}
    r = client.post(f"/api/projects/{pid}/actions/fetch_public_series", json=body)
    assert r.status_code == 400 and "switched off in the company settings" in r.text
    inp = FetchPublicSeriesIn(**body)
    assert REGISTRY["fetch_public_series"].gated(_ctx(client, pid), inp) is False  # no card: refused anyway
    with pytest.raises(ActionError, match="switched off"):
        invoke("fetch_public_series", _ctx(client, pid, confirmed=True), inp)
    by_id = {s["id"]: s for s in act(client, "list_public_sources", pid)["sources"]}
    assert by_id["open_meteo"]["disabled"] and not by_id["fred"]["disabled"] and not by_id["noaa"]["disabled"]
    assert {s["id"] for s in act(client, "list_public_source_catalog") if s["disabled"]} == {"open_meteo"}
    assert client.app.state.store.list_jobs(pid) == []
    # NOAA is unaffected
    monkeypatch.setattr(sources, "http_get", recorded("noaa_daily_summaries.csv"))
    noaa = act(client, "fetch_public_series", pid, source="noaa", location="new_york", variable="precipitation_sum",
               start="2024-01-07", end="2024-01-14")
    assert noaa["kind"] == "fetch_public_series"

    # a user can re-enable it in Settings
    act(client, "save_company_defaults", **{**defaults, "disabled_sources": []})
    assert act(client, "get_company_defaults")["disabled_sources"] == []
    assert act(client, "fetch_public_series", pid, source="open_meteo", location="us_national",
               variable="temperature_2m_mean")["kind"] == "fetch_public_series"
    assert not {s["id"]: s for s in act(client, "list_public_sources", pid)["sources"]}["open_meteo"]["disabled"]

    # and switch another one off for everyone
    act(client, "save_company_defaults", **{**defaults, "disabled_sources": ["noaa"]})
    r = client.post(f"/api/projects/{pid}/actions/fetch_public_series",
                    json={"source": "noaa", "location": "chicago", "variable": "precipitation_sum"})
    assert r.status_code == 400 and "switched off in the company settings" in r.text


@pytest.mark.parametrize("series_id", ["CPI-AUCSL", "../../etc/passwd", "https://evil.example/x.csv", "",
                                       "CPI AUCSL", "A" * 41, "CPIAUCSL&id=X"])
def test_invalid_series_id_refused(client, project, series_id):  # noqa: F811
    body = {"source": "fred", "series_id": series_id}
    r = client.post(f"/api/projects/{project.id}/actions/fetch_public_series", json=body)
    assert r.status_code == 422 and "series" in r.text.lower()  # the input model refuses it
    with pytest.raises(ActionError, match="series"):  # the agent's path
        invoke("fetch_public_series", _ctx(client, project.id, confirmed=True), body)
    assert client.app.state.store.list_jobs(project.id) == []


def test_no_way_to_pass_a_url(client, project):  # noqa: F811
    pid = project.id
    for body in ({"source": "fred", "series_id": "CPIAUCSL", "url": "https://evil.example/data.csv"},
                 {"source": "web", "url": "https://evil.example/"},
                 {"source": "open_meteo", "location": "https://evil.example/", "variable": "temperature_2m_mean"},
                 {"source": "open_meteo", "location": "chicago", "variable": "temperature_2m_mean",
                  "series_id": "X"},
                 {"source": "noaa", "location": "https://evil.example/", "variable": "temperature_2m_mean"},
                 {"source": "noaa", "location": "chicago", "variable": "temperature_2m_mean", "series_id": "X"},
                 {"source": "noaa", "location": "chicago", "variable": "temperature_2m_mean",
                  "stations": "USW00094846"},  # no free-form station ids either
                 {"source": "fred", "series_id": "CPIAUCSL", "name": "x;drop"}):
        r = client.post(f"/api/projects/{pid}/actions/fetch_public_series", json=body)
        assert r.status_code == 422, body
        with pytest.raises(ActionError, match="invalid input"):
            invoke("fetch_public_series", _ctx(client, pid, confirmed=True), body)
    fields = set(FetchPublicSeriesIn.model_fields)
    assert fields == {"source", "series_id", "location", "variable", "start", "end", "name", "interpolate"}
    # every request a source can build stays on its own https domain
    for loc in sources.LOCATIONS:
        plan = sources.plan_for(sources.SeriesQuery(source="open_meteo", location=loc, variable="precipitation_sum",
                                                    start=date(2020, 1, 5), end=date(2020, 2, 2)))
        assert urlsplit(plan.url).scheme == "https" and urlsplit(plan.url).hostname == "archive-api.open-meteo.com"
    for loc in sources.LOCATIONS:
        plan = sources.plan_for(noaa_query(loc, "temperature_2m_mean", date(2020, 1, 5), date(2020, 2, 2)))
        assert urlsplit(plan.url).scheme == "https" and urlsplit(plan.url).hostname == "www.ncei.noaa.gov"
        stations = parse_qs(urlsplit(plan.url).query)["stations"][0].split(",")
        assert set(stations) <= set(sources.NOAA_STATIONS.values())  # only the registry's stations go out
    for sid in ("CPIAUCSL", "A_1", "Z" * 40):
        plan = sources.plan_for(fred_query(sid))
        assert urlsplit(plan.url).hostname == "fred.stlouisfed.org" and set(parse_qs(urlsplit(plan.url).query)) == {
            "id", "cosd", "coed"}
    with pytest.raises(sources.PublicDataError, match="only https://fred.stlouisfed.org"):
        sources.check_url("https://fred.stlouisfed.org.evil.example/x", "fred.stlouisfed.org")
    with pytest.raises(sources.PublicDataError):
        sources.check_url("http://fred.stlouisfed.org/graph/fredgraph.csv?id=X", "fred.stlouisfed.org")


def test_dates_default_to_the_package_and_need_one_otherwise(client):  # noqa: F811
    pid = act(client, "create_project", name="Empty")["id"]
    r = client.post(f"/api/projects/{pid}/actions/fetch_public_series", json={"source": "fred", "series_id": "UNRATE"})
    assert r.status_code == 400 and "give start and end" in r.text
    r = client.post(f"/api/projects/{pid}/actions/fetch_public_series",
                    json={"source": "fred", "series_id": "UNRATE", "start": "2024-02-01", "end": "2024-01-01"})
    assert r.status_code == 400 and "before start" in r.text
    handle = act(client, "fetch_public_series", pid, source="fred", series_id="UNRATE", start="2024-01-03",
                 end="2024-03-31")
    weeks = client.app.state.store.get_job(handle["job_id"]).payload["weeks"]
    assert weeks == {"start": "2024-01-07", "end": "2024-03-31", "week_ending": "SUN"}  # the first Sunday on/after
    assert act(client, "list_public_sources", pid)["default_start"] is None


def test_fake_getter_serves_every_source_offline():
    for q in (fred_query("GASREGW"), fred_query("UNRATE"),
              noaa_query("us_national", "temperature_2m_mean", date(2024, 1, 7), date(2024, 2, 4)),
              noaa_query("chicago", "precipitation_sum", date(2024, 1, 7), date(2024, 2, 4)),
              sources.SeriesQuery(source="open_meteo", location="us_national", variable="precipitation_sum",
                                  start=date(2024, 1, 7), end=date(2024, 2, 4))):
        f = sources.fetch(q, get=sources.fake_get)
        assert f.series["value"].notna().all() and len(f.series) > 4
    # NOAA's format: quoted columns, one row per station and day, °C and mm
    f = sources.fetch(noaa_query("us_national"), get=sources.fake_get)
    frame = pd.read_csv(pd.io.common.StringIO(f.raw_csv), dtype={"STATION": str})
    assert list(frame.columns) == ["STATION", "DATE", "PRCP", "TMAX", "TMIN"]
    assert set(frame["STATION"]) == set(sources.NOAA_STATIONS[m.id] for m in sources.METROS)
    assert (frame["TMAX"] > frame["TMIN"]).all() and (frame["PRCP"] >= 0).all()
    assert f.raw_csv.splitlines()[0] == '"STATION","DATE","PRCP","TMAX","TMIN"'
    assert sources.fetch(noaa_query(), get=sources.fake_get).series.equals(
        sources.fetch(noaa_query(), get=sources.fake_get).series)  # deterministic


# ---- store: the origin column ---------------------------------------------------------------------


def test_origin_column_is_added_to_an_old_database(tmp_path):
    import sqlite3

    from meridian_app.store import Store
    from meridian_app.store.db import make_engine
    db = tmp_path / "old.db"
    make_engine(db).dispose()
    con = sqlite3.connect(db)  # an S6 database: files without origin, with one upload
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("ALTER TABLE files DROP COLUMN origin")
    con.execute("INSERT INTO projects (id, name, client, brand, description, created_at, updated_at) "
                "VALUES ('prj_old', 'Old', '', '', '', 't', 't')")
    con.execute("INSERT INTO files (project_id, filename, path, sha256, size, uploaded_at) "
                "VALUES ('prj_old', 'a.csv', '/x/a.csv', 'abc', 3, 't')")
    con.commit()
    con.close()
    store = Store(db, tmp_path / "projects")
    con = sqlite3.connect(db)
    assert "origin" in {r[1] for r in con.execute("PRAGMA table_info(files)")}
    con.close()
    assert [f.origin for f in store.list_files("prj_old")] == [None]
    new = store.add_file("prj_old", "b.csv", b"x,y\n", origin={"source": "fred", "series_id": "UNRATE"})
    assert store.get_file("prj_old", new.id).origin == {"source": "fred", "series_id": "UNRATE"}
