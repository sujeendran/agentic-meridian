"""Derived variables in the import spec and holiday calendars (docs/S7_SPEC.md)."""
from datetime import date

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from meridian_app.core.datapkg import VariableDef
from meridian_app.core.importspec import (DerivedEdit, FileRef, ImportSpec, SourceRef, TimeSpec,
                                          VariantSpec, apply_derived_edits, build_frame, preview,
                                          run_spec, spec_problems)
from meridian_app.prep.holidays import (holiday_calendar, list_countries, subdivisions,
                                        super_bowl)

# ---- holiday calendar ------------------------------------------------------------------------


def _days(country, name, start, end, subdivision=None):
    return [h["date"] for h in holiday_calendar(country, subdivision, start, end) if h["name"] == name]


def _kind(country, name, start, end):
    return {h["kind"] for h in holiday_calendar(country, None, start, end) if h["name"] == name}


def test_known_holiday_dates():
    assert _days("US", "Easter Sunday", "2024-01-01", "2024-12-31") == [date(2024, 3, 31)]
    assert _days("US", "Thanksgiving Day", "2023-01-01", "2023-12-31") == [date(2023, 11, 23)]
    assert _kind("US", "Thanksgiving Day", "2023-01-01", "2023-12-31") == {"official"}
    assert _days("US", "Super Bowl Sunday", "2024-01-01", "2024-12-31") == [date(2024, 2, 11)]
    assert super_bowl(2021) == date(2021, 2, 7) and super_bowl(2023) == date(2023, 2, 12)
    assert _days("US", "Mother's Day", "2024-01-01", "2024-12-31") == [date(2024, 5, 12)]
    assert _days("US", "Father's Day", "2024-01-01", "2024-12-31") == [date(2024, 6, 16)]
    assert _days("US", "Black Friday", "2023-01-01", "2023-12-31") == [date(2023, 11, 24)]
    assert _days("US", "Cyber Monday", "2023-01-01", "2023-12-31") == [date(2023, 11, 27)]
    assert _kind("US", "Cyber Monday", "2023-01-01", "2023-12-31") == {"retail"}
    assert _days("GB", "Mothering Sunday", "2024-01-01", "2024-12-31") == [date(2024, 3, 10)]
    assert _days("GB", "Black Friday", "2024-01-01", "2024-12-31") == [date(2024, 11, 29)]
    # Easter Sunday is added where the package lacks it (Germany), on the Orthodox date in Greece
    assert _days("DE", "Easter Sunday", "2024-01-01", "2024-12-31") == [date(2024, 3, 31)]
    assert _days("GR", "Easter Sunday", "2024-01-01", "2024-12-31") == [date(2024, 5, 5)]
    # a name is listed once per date (US Mother's Day is also a package observance)
    us = holiday_calendar("US", None, "2024-01-01", "2024-12-31")
    assert sum(h["name"] == "Mother's Day" for h in us) == 1
    assert [h["date"] for h in us] == sorted(h["date"] for h in us)


def test_subdivisions_and_other_countries():
    assert _days("US", "Cesar Chavez Day", "2024-01-01", "2024-12-31") == []
    assert _days("US", "Cesar Chavez Day", "2024-01-01", "2024-12-31", "CA") == [date(2024, 3, 31)]
    assert _days("US", "Cesar Chavez Day", "2024-01-01", "2024-12-31", "california") == [date(2024, 3, 31)]
    assert _days("IN", "Diwali (Deepavali)", "2024-01-01", "2024-12-31") == [date(2024, 10, 31)]
    assert subdivisions("US")["CA"] == "California"
    countries = dict(list_countries())
    assert countries["US"] == "United States" and countries["GB"] == "United Kingdom"
    assert len(countries) > 100
    assert holiday_calendar("uk", None, "2024-12-25", "2024-12-26")[0]["name"] == "Christmas Day"


def test_bad_calendar_inputs():
    with pytest.raises(ValueError, match="unknown country 'XX'"):
        holiday_calendar("XX", None, "2024-01-01", "2024-12-31")
    with pytest.raises(ValueError, match="unknown subdivision 'ZZ' for US; codes: AK"):
        holiday_calendar("US", "ZZ", "2024-01-01", "2024-12-31")
    with pytest.raises(ValueError, match="before start"):
        holiday_calendar("US", None, "2024-12-31", "2024-01-01")


# ---- a small synthetic table -----------------------------------------------------------------

N = 26  # Sundays 2023-10-01 .. 2024-03-24


def _table() -> pd.DataFrame:
    t = pd.date_range("2023-10-01", periods=N, freq="7D")
    rng = np.random.default_rng(3)
    volume = 100.0 + np.arange(N) % 3  # rolling-median deviations of 0 or 1
    volume[12] = 300  # one spike: week ending 2023-12-24
    tv = np.where(np.arange(N) % 2 == 0, 4.0, 0.0)  # mean over its non-zero weeks: 4
    social = np.full(N, 10.0)
    social[:4] = 0.0
    return pd.DataFrame({
        "time": t, "volume": volume, "price": 4 + 0.01 * np.arange(N),
        "tv_impressions": tv, "tv_spend": tv / 2,
        "social_impressions": social, "social_spend": social / 5,
        "promo": rng.uniform(0, 0.3, N)}).sample(frac=1, random_state=0)


def _spec(derived=()) -> ImportSpec:
    v = [VariableDef(id="time", name="time", role="time", column="time"),
         VariableDef(id="volume", name="volume", role="kpi", column="volume"),
         VariableDef(id="price", name="price", role="revenue_per_kpi", column="price"),
         VariableDef(id="tv", name="TV", role="media", exposure_column="tv_impressions",
                     spend_column="tv_spend", driver="TV"),
         VariableDef(id="social", name="PAID SOCIAL", role="media", exposure_column="social_impressions",
                     spend_column="social_spend", driver="SOCIAL"),
         VariableDef(id="promo", name="promo", role="non_media", column="promo", unit="fraction",
                     channel_type="promo")]
    return ImportSpec(source=SourceRef(file_id=1), time=TimeSpec(column="time"), variables=v,
                      variants=[VariantSpec(kind="as_delivered", variant="as_delivered", name="Toy"),
                                VariantSpec(kind="pooled", variant="pooled", name="Toy (pooled)")],
                      derived=apply_derived_edits([], [DerivedEdit(**d) for d in derived]))


def _built(*derived):
    spec = _spec(derived)
    assert spec_problems(spec, _table()) == []
    frame = build_frame(_table(), spec)
    return frame.set_index("time"), spec


def _weeks(series: pd.Series) -> list[str]:
    return [t for t, x in series.items() if x == 1]


# ---- each kind -------------------------------------------------------------------------------


def test_holiday_week_marking_and_lead_weeks():
    f, _ = _built({"name": "hol", "kind": "holiday_weeks", "holidays": ["Thanksgiving Day", "Christmas Day"]},
                  {"name": "lead1", "kind": "holiday_weeks", "holidays": ["Thanksgiving Day"], "lead_weeks": 1},
                  {"name": "lead2", "kind": "holiday_weeks", "holidays": ["Thanksgiving Day"], "lead_weeks": 2},
                  {"name": "each", "kind": "holiday_weeks", "holidays": ["thanksgiving day", "New Year's Day"],
                   "combine": False})
    # Thanksgiving Thu 2023-11-23 is in the week ending Sun 11-26; Christmas Mon 12-25 in the one ending 12-31
    assert _weeks(f["hol"]) == ["2023-11-26", "2023-12-31"]
    assert _weeks(f["lead1"]) == ["2023-11-19"]
    assert _weeks(f["lead2"]) == ["2023-11-12", "2023-11-19"]
    assert _weeks(f["each_thanksgiving_day"]) == ["2023-11-26"]
    assert _weeks(f["each_new_years_day"]) == ["2024-01-07"]  # Mon 2024-01-01
    assert f["hol"].dtype.kind == "i" and set(f["hol"].unique()) == {0, 1}


def test_holiday_on_the_week_date_and_other_week_endings():
    from meridian_app.core.importspec import _mark_days
    sundays = pd.Series(pd.date_range("2022-12-11", periods=4, freq="7D"))  # 12-11 .. 01-01
    assert _mark_days(sundays, [date(2022, 12, 25)]).tolist() == [0, 0, 1, 0]  # a Sunday: its own week
    saturdays = pd.Series(pd.date_range("2023-11-11", periods=4, freq="7D"))  # weeks ending Saturday
    assert _mark_days(saturdays, [date(2023, 11, 23)]).tolist() == [0, 0, 1, 0]  # week ending 11-25
    assert _mark_days(sundays, [date(2022, 12, 4)]).tolist() == [0, 0, 0, 0]  # before the first week


def test_every_official_holiday_and_subdivision():
    f, spec = _built({"name": "official", "kind": "holiday_weeks"},
                     {"name": "ca", "kind": "holiday_weeks", "subdivision": "CA",
                      "holidays": ["Day After Thanksgiving"]})
    assert "2023-11-26" in _weeks(f["official"]) and "2024-01-14" not in _weeks(f["official"])
    assert "2024-01-21" in _weeks(f["official"])  # MLK Day 2024-01-15
    assert _weeks(f["ca"]) == ["2023-11-26"]
    _, previews = preview(spec, _table(), include_dictionary=True)
    d = {v.id: v for v in previews[0].dictionary}
    assert d["official"].transform == "1 in the week containing any official holiday (US), else 0"
    assert d["ca"].transform == "1 in the week containing Day After Thanksgiving (US-CA), else 0"


def test_event_weeks():
    f, spec = _built({"name": "recall", "kind": "event_weeks", "reason": "product recall",
                      "events": [{"label": "recall", "start": "2023-11-28", "end": "2023-12-05"},
                                 {"label": "strike", "start": "2024-02-11"}]})
    # 11-28..12-05 overlaps the weeks ending 12-03 and 12-10; 2024-02-11 is itself a week date
    assert _weeks(f["recall"]) == ["2023-12-03", "2023-12-10", "2024-02-11"]
    _, previews = preview(spec, _table(), include_dictionary=True)
    v = next(v for v in previews[0].dictionary if v.id == "recall")
    assert v.role == "control" and v.unit == "0/1" and v.source_columns == ["time"]
    assert v.transform == ("1 in weeks overlapping recall 2023-11-28 … 2023-12-05; strike 2024-02-11, "
                           "else 0. Reason: product recall")


def test_product_scaling_and_organic_role():
    f, spec = _built({"name": "SYN_TV_SOCIAL", "kind": "product", "a": "tv", "b": "social_impressions"},
                     {"name": "OVERLAP", "kind": "product", "a": "tv_impressions", "b": "social",
                      "how": "min"})
    tv = f["tv_impressions"] / 4.0  # every non-zero TV week is 4
    social = f["social_impressions"] / 10.0
    assert np.allclose(f["SYN_TV_SOCIAL"], tv * social)
    assert np.allclose(f["OVERLAP"], np.minimum(tv, social))
    assert f["SYN_TV_SOCIAL"].max() == 1.0  # 1 = both at their usual level
    problems, previews = preview(spec, _table(), include_dictionary=True)
    assert problems == [] and all(p.validation.ok for p in previews), previews
    for p in previews:  # both variants carry the derived variables
        d = {v.id: v for v in p.dictionary}
        syn = d["SYN_TV_SOCIAL"]
        assert syn.role == "organic_media" and syn.column == "SYN_TV_SOCIAL"
        assert syn.exposure_column is None and syn.spend_column is None
        assert syn.source_columns == ["tv_impressions", "social_impressions"]
        assert syn.transform == "product of TV × PAID SOCIAL, each / its mean over non-zero weeks"
        assert d["OVERLAP"].transform.startswith("min of TV, PAID SOCIAL (overlap)")
    roles = [v.role for v in previews[0].dictionary]
    assert roles.index("organic_media") > roles.index("media")


def test_product_of_drivers_sums_their_media():
    spec = _spec([{"name": "SYN", "kind": "product", "a": "ALL", "b": "promo"}])
    spec = spec.model_copy(update={"variables": [v.model_copy(update={"driver": "ALL"}) if v.role == "media"
                                                 else v for v in spec.variables]})
    assert spec_problems(spec, _table()) == []
    f = build_frame(_table(), spec)
    total = f["tv_impressions"] + f["social_impressions"]
    expected = total / total[total != 0].mean() * f["promo"] / f["promo"][f["promo"] != 0].mean()
    assert np.allclose(f["SYN"], expected)
    _, previews = preview(spec, _table(), include_dictionary=True)
    syn = next(v for v in previews[0].dictionary if v.id == "SYN")
    assert syn.source_columns == ["tv_impressions", "social_impressions", "promo"]
    assert syn.transform == "product of ALL × promo, each / its mean over non-zero weeks"


def test_spike_marker_and_its_warning():
    f, spec = _built({"name": "spike", "kind": "spike_marker"})
    assert _weeks(f["spike"]) == ["2023-12-24"]
    _, previews = preview(spec, _table(), include_dictionary=True)
    v = next(v for v in previews[0].dictionary if v.id == "spike")
    assert v.role == "control" and v.source_columns == ["volume"]
    assert "more than 3 scaled MADs" in v.transform and "(1 week)" in v.transform
    assert "explains it away with dummies" in v.transform and "never for promotion peaks" in v.transform


def test_shift():
    f, spec = _built({"name": "promo_lag2", "kind": "shift", "column": "promo", "weeks": 2},
                     {"name": "promo_lead1", "kind": "shift", "column": "promo", "weeks": -1},
                     {"name": "tv_lag1", "kind": "shift", "column": "tv_impressions", "weeks": 1})
    promo = f["promo"].to_numpy()
    assert np.allclose(f["promo_lag2"].to_numpy(), np.r_[promo[0], promo[0], promo[:-2]])
    assert np.allclose(f["promo_lead1"].to_numpy(), np.r_[promo[1:], promo[-1]])
    _, previews = preview(spec, _table(), include_dictionary=True)
    d = {v.id: v for v in previews[0].dictionary}
    assert d["promo_lag2"].role == "non_media" and d["promo_lag2"].unit == "fraction"  # the source's role
    assert d["tv_lag1"].role == "control"  # a media column alone can't be media
    assert d["promo_lag2"].transform == ("promo moved 2 weeks later (each week takes the value from 2 weeks "
                                         "before); the first 2 weeks take the nearest value")
    assert d["promo_lead1"].transform.endswith("the last week takes the nearest value")


def test_shift_within_geos():
    from meridian_app.core.importspec import derive
    frame = pd.DataFrame({"time": ["2024-01-07", "2024-01-07", "2024-01-14", "2024-01-14", "2024-01-21",
                                   "2024-01-21"], "geo": ["a", "b"] * 3, "x": [1.0, 10, 2, 20, 3, 30]})
    spec = _spec().model_copy(update={"derived": apply_derived_edits([], [
        DerivedEdit(name="x_lag", kind="shift", column="x", weeks=1)])})
    out = derive(frame, spec)
    assert out.problems == [] and out.frame["x_lag"].tolist() == [1, 10, 1, 10, 2, 20]


# ---- problems and validation -----------------------------------------------------------------


def test_problems_for_bad_inputs():
    table = _table()
    spec = _spec([
        {"name": "p1", "kind": "product", "a": "nope", "b": "tv"},
        {"name": "h1", "kind": "holiday_weeks", "holidays": ["Thanksgiving", "Christmas Day"]},
        {"name": "h2", "kind": "holiday_weeks", "country": "XX"},
        {"name": "h3", "kind": "holiday_weeks", "subdivision": "ZZ"},
        {"name": "promo", "kind": "event_weeks", "events": [{"label": "x", "start": "2024-01-01"}]},
        {"name": "TV", "kind": "shift", "column": "promo", "weeks": 1},
        {"name": "ok", "kind": "shift", "column": "promo", "weeks": 1},
        {"name": "o2", "kind": "shift", "column": "promo", "weeks": 1, "role": "other"},
        {"name": "s1", "kind": "spike_marker", "threshold": 1000},
        {"name": "e1", "kind": "holiday_weeks", "combine": False, "holidays": ["Christmas Day"]},
        {"name": "e1_christmas_day", "kind": "shift", "column": "promo", "weeks": 1},
    ])
    probs = spec_problems(spec, table)
    text = "\n".join(probs)
    assert "derived 'p1': unknown column 'nope'" in text
    assert "derived 'h1': unknown holiday(s) 'Thanksgiving' for US" in text and "list_holidays" in text
    assert "derived 'h2': unknown country 'XX'" in text
    assert "derived 'h3': unknown subdivision 'ZZ' for US" in text
    assert "derived 'promo': 'promo' clashes with an existing column" in text
    assert "derived 'TV': 'TV' clashes with a variable id or name" in text
    assert "derived 'o2': role other needs a reason" in text
    assert "derived 's1': no KPI week is beyond 1000 scaled MADs" in text
    assert "derived 'e1_christmas_day': 'e1_christmas_day' is made twice" in text
    assert not any("'ok'" in p for p in probs) and len(probs) == 9
    problems, previews = preview(spec, table)
    assert problems == probs and previews == []
    with pytest.raises(ValueError, match="import spec problems: .*unknown column 'nope'"):
        _run_with_table(spec, table)
    with pytest.raises(ValueError, match="derived variables: .*unknown column 'nope'"):
        build_frame(table, spec)


def _run_with_table(spec, table):
    return run_spec(spec, files={1: FileRef("unused.parquet", "sha")}, prep_dir=".", packages_dir=".",
                    project_id="p", loader=lambda path, sheet, sha: table)


def test_model_validation():
    with pytest.raises(ValidationError, match="String should match pattern"):
        ImportSpec.model_validate({**_spec().model_dump(), "derived": [{"name": "bad name",
                                                                         "kind": "spike_marker"}]})
    with pytest.raises(ValueError, match="derived 'bad name': name: String should match pattern"):
        _spec([{"name": "bad name", "kind": "spike_marker"}])
    with pytest.raises(ValueError, match="weeks: Value error, weeks must not be 0"):
        apply_derived_edits([], [DerivedEdit(name="s", kind="shift", column="promo", weeks=0)])
    with pytest.raises(ValueError, match="lead_weeks: Input should be less than or equal to 2"):
        apply_derived_edits([], [DerivedEdit(name="h", kind="holiday_weeks", lead_weeks=3)])
    with pytest.raises(ValueError, match="end 2024-01-01 is before start"):
        DerivedEdit(name="e", kind="event_weeks", events=[{"label": "x", "start": "2024-02-01",
                                                           "end": "2024-01-01"}])


# ---- edits -----------------------------------------------------------------------------------


def test_edit_add_replace_remove():
    d = apply_derived_edits([], [
        DerivedEdit(name="hol", kind="holiday_weeks", holidays=["Christmas Day"]),
        DerivedEdit(name="syn", kind="product", a="tv", b="social")])
    assert [x.name for x in d] == ["hol", "syn"] and d[1].role == "organic_media" and d[0].role == "control"
    # change some fields of one (kind may be left out; other fields are kept)
    d2 = apply_derived_edits(d, [DerivedEdit(name="hol", lead_weeks=1, subdivision="CA")])
    assert d2[0].holidays == ["Christmas Day"] and d2[0].lead_weeks == 1 and d2[0].subdivision == "CA"
    assert apply_derived_edits(d2, [DerivedEdit(name="hol", subdivision="")])[0].subdivision is None
    # a different kind replaces it in place
    d3 = apply_derived_edits(d2, [DerivedEdit(name="hol", kind="spike_marker", threshold=4)])
    assert d3[0].kind == "spike_marker" and d3[0].threshold == 4 and [x.name for x in d3] == ["hol", "syn"]
    # remove, then add again under the same name
    d4 = apply_derived_edits(d3, [DerivedEdit(name="hol", kind="event_weeks",
                                              events=[{"label": "launch", "start": "2024-01-02"}])],
                             remove=["hol", "syn"])
    assert [(x.name, x.kind) for x in d4] == [("hol", "event_weeks")]
    with pytest.raises(ValueError, match="no derived variable named 'zz'"):
        apply_derived_edits(d, remove=["zz"])
    with pytest.raises(ValueError, match="derived 'new' is new: give its kind"):
        apply_derived_edits(d, [DerivedEdit(name="new", column="promo")])
    with pytest.raises(ValueError, match=r"derived 'syn': column, weeks do\(es\) not apply to kind product"):
        apply_derived_edits(d, [DerivedEdit(name="syn", column="promo", weeks=2)])


# ---- build and replay --------------------------------------------------------------------------


def test_build_and_replay_same_package_ids(tmp_path, capsys):
    table = _table()
    path = tmp_path / "toy.parquet"
    table.to_parquet(path, index=False)
    spec = _spec([{"name": "SYN_TV_SOCIAL", "kind": "product", "a": "tv", "b": "social"},
                  {"name": "holidays_us", "kind": "holiday_weeks",
                   "holidays": ["Thanksgiving Day", "Christmas Day", "Valentine's Day"], "lead_weeks": 1},
                  {"name": "events", "kind": "event_weeks", "events": [{"label": "x", "start": "2024-01-02"}]},
                  {"name": "spike", "kind": "spike_marker", "reason": "known data error"},
                  {"name": "promo_lag", "kind": "shift", "column": "promo", "weeks": 1}])
    files = {1: FileRef(path, "abc123", "toy.parquet")}
    pkgs = run_spec(spec, files=files, prep_dir=tmp_path / "prep", packages_dir=tmp_path / "pk",
                    project_id="prj_t")
    ids = [p.meta.id for p in pkgs]
    assert ids == [p.package_id for p in preview(spec, table)[1]] and len(set(ids)) == 2
    frame = pkgs[0].frame()
    assert list(frame.columns[-6:]) == ["promo", "SYN_TV_SOCIAL", "holidays_us", "events", "spike", "promo_lag"]
    # prep.py replays the spec (with its derived variables) to the same package ids
    script = (tmp_path / "pk" / ids[0] / "prep.py").read_text()
    assert '"derived"' in script and '"Valentine\'s Day"' in script
    replay_dir = tmp_path / "replay"
    script = script.replace(repr(str((tmp_path / "pk").resolve())), repr(str(replay_dir)))
    exec(compile(script, "prep.py", "exec"), {"__name__": "__main__"})
    assert capsys.readouterr().out.strip() == repr(ids)
    assert sorted(p.name for p in replay_dir.iterdir() if not p.name.startswith(".")) == sorted(ids)
    # and a spec round-trip through JSON keeps them
    again = ImportSpec.model_validate_json(spec.model_dump_json())
    assert [p.package_id for p in preview(again, table)[1]] == ids


def test_spec_without_derived_is_unchanged():
    spec = _spec()
    assert "derived" not in spec.model_dump(mode="json", exclude_defaults=True)
    frame = build_frame(_table(), spec)
    assert list(frame.columns) == ["time", "volume", "price", "tv_impressions", "tv_spend",
                                   "social_impressions", "social_spend", "promo"]
