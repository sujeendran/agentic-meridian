"""DataPackage: validator checks on small synthetic frames, idempotent save, round-trip load."""
import json

import numpy as np
import pandas as pd
import pytest

from meridian_app.core.datapkg import (VariableDef, load_package, package_id, save_package,
                                       validate)

N = 20


def make_frame(n: int = N) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    time = pd.date_range("2024-01-07", periods=n, freq="7D").strftime("%Y-%m-%d")
    tv = rng.uniform(10, 100, n)
    search = rng.uniform(1_000, 5_000, n)
    return pd.DataFrame({
        "time": time,
        "sales": rng.uniform(100, 200, n),
        "price": np.full(n, 4.5),
        "tv_grps": tv, "tv_spend": tv * 1_000,
        "search_clicks": search, "search_spend": rng.uniform(500, 2_000, n),
        "tpr": rng.uniform(0, 0.3, n),
        "acv": rng.uniform(50, 60, n),
        "base_sales": rng.uniform(90, 110, n),
    })


def make_dict() -> list[VariableDef]:
    return [
        VariableDef(id="sales", name="Sales", role="kpi", column="sales"),
        VariableDef(id="price", name="Price", role="revenue_per_kpi", column="price"),
        VariableDef(id="tv", name="TV", role="media", exposure_column="tv_grps",
                    spend_column="tv_spend", unit="GRPs"),
        VariableDef(id="search", name="Search", role="media", exposure_column="search_clicks",
                    spend_column="search_spend", unit="GRPs"),
        VariableDef(id="tpr", name="TPR", role="non_media", column="tpr"),
        VariableDef(id="acv", name="ACV", role="control", column="acv"),
        VariableDef(id="base_sales", name="base_sales", role="excluded", column="base_sales",
                    excluded_reason="leakage"),
    ]


def codes(report, severity=None, variable=None) -> set[str]:
    return {i.code for i in report.issues
            if (severity is None or i.severity == severity)
            and (variable is None or i.variable == variable)}


def test_clean_frame_has_no_issues():
    report = validate(make_frame(), make_dict())
    assert report.ok and report.issues == []


@pytest.mark.parametrize("mutate, code, variable", [
    (lambda f, d: d.append(VariableDef(id="tv", name="TV2", role="other", column="acv")),
     "duplicate_id", "tv"),
    (lambda f, d: d.append(VariableDef(id="tv2", name="TV", role="other", column="acv")),
     "duplicate_name", "TV"),
    (lambda f, d: f.drop(columns=["tpr"], inplace=True), "missing_column", "tpr"),
    (lambda f, d: f.drop(columns=["base_sales"], inplace=True), "missing_column", "base_sales"),
    (lambda f, d: d.__setitem__(2, d[2].model_copy(update={"spend_column": None})),
     "media_columns", "tv"),
    (lambda f, d: f.__setitem__("sales", f["sales"].where(f.index != 3)), "nan", "sales"),
    (lambda f, d: f.__setitem__("tv_spend", f["tv_spend"].where(f.index != 3)), "nan", "tv"),
    (lambda f, d: f.loc.__setitem__((2, "search_clicks"), -1.0), "negative", "search"),
    (lambda f, d: f.loc.__setitem__((2, "sales"), -1.0), "negative", "sales"),
    (lambda f, d: f.__setitem__("search_spend", 0.0), "zero_total_spend", "search"),
    (lambda f, d: f.__setitem__("tpr", 0.1), "invariant", "tpr"),
    (lambda f, d: f.__setitem__("acv", 5.0), "invariant", "acv"),
    (lambda f, d: f.__setitem__("tv_grps", 3.0), "invariant", "tv"),
])
def test_errors(mutate, code, variable):
    frame, dictionary = make_frame(), make_dict()
    mutate(frame, dictionary)
    report = validate(frame, dictionary)
    assert not report.ok
    assert code in codes(report, "error", variable)


def test_time_errors():
    frame = make_frame()
    frame.loc[4, "time"] = "not a date"
    assert "time_unparseable" in codes(validate(frame, make_dict()), "error")
    frame = make_frame()
    frame.loc[4, "time"] = frame.loc[3, "time"]
    assert "time_duplicate" in codes(validate(frame, make_dict()), "error")
    assert "missing_column" in codes(validate(make_frame().drop(columns="time"), make_dict()))


def test_geo_time_unique_per_geo():
    a, b = make_frame(), make_frame()
    a["geo"], b["geo"] = "A", "B"
    frame = pd.concat([a, b], ignore_index=True)
    assert validate(frame, make_dict()).ok
    frame.loc[1, "time"] = frame.loc[0, "time"]
    assert "time_duplicate" in codes(validate(frame, make_dict()), "error")


def test_excluded_and_other_only_need_their_column():
    frame = make_frame()
    frame["base_sales"] = np.nan  # NaN / constant in excluded columns is fine
    dictionary = make_dict() + [VariableDef(id="store", name="store", role="other", column="tpr")]
    report = validate(frame, dictionary)
    assert report.ok and codes(report) == set()


@pytest.mark.parametrize("mutate, code, variable", [
    (lambda f: f.__setitem__("acv", f["acv"].where(f.index != 5)), "nan", "acv"),
    (lambda f: f.__setitem__("price", f["price"].where(f.index != 5)), "nan", "price"),
    (lambda f: f.loc.__setitem__(([1, 2], "tv_spend"), 0.0), "zero_spend_with_exposure", "tv"),
    (lambda f: f.loc.__setitem__(([1, 2], "tv_grps"), 0.0), "spend_without_exposure", "tv"),
    (lambda f: f.__setitem__("search_spend", f["search_clicks"]), "spend_equals_exposure", "search"),
    (lambda f: f.__setitem__("tv_grps", np.where(f.index < 5, f["tv_grps"], 0.0)), "sparse", "tv"),
    (lambda f: f.__setitem__("tpr", np.where(f.index < 9, f["tpr"], 0.0)), "sparse", "tpr"),
    (lambda f: f.__setitem__("search_clicks", f["tv_grps"] * 50 + 1), "high_correlation", None),
])
def test_warnings(mutate, code, variable):
    frame = make_frame()
    mutate(frame)
    report = validate(frame, make_dict())
    assert report.ok, report.issues
    assert code in codes(report, "warning", variable)


def test_zero_spend_count_in_message():
    frame = make_frame()
    frame.loc[[1, 2, 7], "tv_spend"] = 0.0
    issue = next(i for i in validate(frame, make_dict()).issues
                 if i.code == "zero_spend_with_exposure")
    assert "3 week" in issue.message


def test_cadence_gap_and_mixed_units():
    frame = make_frame().drop(index=[6, 7])
    report = validate(frame, make_dict())
    assert "cadence" in codes(report, "warning") and report.ok
    dictionary = make_dict()
    dictionary[3] = dictionary[3].model_copy(update={"unit": "clicks"})
    report = validate(make_frame(), dictionary)
    assert codes(report, "info") == {"mixed_units"}


# ---- save / load --------------------------------------------------------------------------------

def save(tmp_path, frame=None, dictionary=None, **kw):
    kw = {"name": "test", "variant": "v", "recipe": "r", "prep_script": "print('hi')\n", **kw}
    return save_package(tmp_path / "packages", project_id="prj_1",
                        frame=make_frame() if frame is None else frame,
                        dictionary=dictionary or make_dict(), **kw)


def test_save_writes_folder(tmp_path):
    pkg = save(tmp_path)
    assert pkg.meta.id.startswith("pkg_") and len(pkg.meta.id) == 16
    folder = tmp_path / "packages" / pkg.meta.id
    assert pkg.path == str(folder)
    for name in ("data.parquet", "dictionary.json", "validation.json", "package.json", "prep.py"):
        assert (folder / name).is_file()
    assert (folder / "prep.py").read_text() == "print('hi')\n"
    assert json.loads((folder / "dictionary.json").read_text())[0]["id"] == "sales"
    meta = pkg.meta
    assert (meta.n_times, meta.start, meta.end, meta.geo_column, meta.n_geos) == (
        N, "2024-01-07", "2024-05-19", None, 1)
    assert pkg.validation.ok and [p.name for p in (tmp_path / "packages").iterdir()] == [meta.id]


def test_save_is_idempotent(tmp_path):
    first = save(tmp_path)
    again = save(tmp_path, name="other name", prep_script="")
    assert again.meta == first.meta  # existing folder is loaded, not rewritten
    shuffled = make_frame().sample(frac=1, random_state=1)
    assert save(tmp_path, frame=shuffled).meta.id == first.meta.id  # canonical row order
    changed = make_frame()
    changed.loc[0, "sales"] += 1
    assert save(tmp_path, frame=changed).meta.id != first.meta.id
    d = make_dict()
    d[0] = d[0].model_copy(update={"unit": "lbs"})
    assert save(tmp_path, dictionary=d).meta.id != first.meta.id
    assert len(list((tmp_path / "packages").iterdir())) == 3


def test_round_trip(tmp_path):
    frame = make_frame().iloc[::-1]
    frame["time"] = pd.to_datetime(frame["time"])  # datetimes are normalized to YYYY-MM-DD
    pkg = save(tmp_path, frame=frame)
    loaded = load_package(pkg.path)
    assert loaded == pkg
    got = loaded.frame()
    assert list(got.columns) == list(make_frame().columns)
    assert got["time"].tolist() == sorted(got["time"]) and got["time"].dtype == object
    pd.testing.assert_frame_equal(got, make_frame())
    assert package_id(got, loaded.dictionary) == pkg.meta.id
    assert loaded.var("tv").spend_column == "tv_spend"
    assert [v.id for v in loaded.by_role("media")] == ["tv", "search"]


def test_save_records_errors(tmp_path):
    frame = make_frame()
    frame["search_spend"] = 0.0
    pkg = save(tmp_path, frame=frame)
    assert not pkg.validation.ok
    assert not load_package(pkg.path).validation.ok


def test_geo_package_meta(tmp_path):
    a, b = make_frame(), make_frame()
    a["geo"], b["geo"] = "A", "B"
    pkg = save(tmp_path, frame=pd.concat([b, a]))
    assert (pkg.meta.geo_column, pkg.meta.n_geos, pkg.meta.n_times) == ("geo", 2, N)
    got = pkg.frame()
    assert list(got.columns[:2]) == ["time", "geo"] and got["geo"].iloc[0] == "A"
