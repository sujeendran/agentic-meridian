"""prep.lib raw-extract helpers (align_weeks, join_weekly) and a round trip from raw-style files."""
import numpy as np
import pandas as pd
import pytest

from meridian_app.core.compare import compare
from meridian_app.core.datapkg import VariableDef, save_package
from meridian_app.prep import lib
from meridian_app.tests.raw_extracts import make_raw_extracts

# ---- align_weeks -----------------------------------------------------------------------------


def test_align_weeks_each_weekday_goes_to_the_sunday_on_or_after():
    days = pd.date_range("2024-01-01", "2024-01-07")  # Mon .. Sun
    got = lib.align_weeks(days)
    assert (got == pd.Timestamp("2024-01-07")).all()
    assert list(got.dt.day_name().unique()) == ["Sunday"]


def test_align_weeks_week_ending_day_maps_to_itself():
    sundays = pd.date_range("2024-01-07", periods=4, freq="W-SUN")
    assert (lib.align_weeks(sundays).to_numpy() == sundays.to_numpy()).all()
    saturdays = pd.date_range("2024-01-06", periods=4, freq="W-SAT")
    assert (lib.align_weeks(saturdays, "SAT").to_numpy() == saturdays.to_numpy()).all()


def test_align_weeks_saturday_pos_week_is_relabelled_to_the_sunday_after():
    got = lib.align_weeks(pd.Series(["2024-01-06", "2024-01-13"]))
    assert list(got.dt.strftime("%Y-%m-%d")) == ["2024-01-07", "2024-01-14"]


def test_align_weeks_other_week_ending_keeps_index_and_ignores_time_of_day():
    s = pd.Series([pd.Timestamp("2024-01-03 15:30"), pd.Timestamp("2024-01-05"), pd.Timestamp("2024-01-06")],
                  index=[5, 6, 7])
    got = lib.align_weeks(s, "fri")  # Wed -> Fri, Fri -> Fri, Sat -> next Fri
    assert list(got.index) == [5, 6, 7]
    assert list(got.dt.strftime("%Y-%m-%d")) == ["2024-01-05", "2024-01-05", "2024-01-12"]


def test_align_weeks_rejects_unknown_weekday():
    with pytest.raises(ValueError, match="week_ending"):
        lib.align_weeks(["2024-01-01"], "FUN")


# ---- join_weekly -----------------------------------------------------------------------------


def _weekly(start, n, **cols):
    t = pd.date_range(start, periods=n, freq="W-SUN")
    return pd.DataFrame({"time": t, **{k: np.arange(n, dtype=float) for k in cols}})


def test_join_weekly_coverage_report():
    a = _weekly("2024-01-07", 6, a=1)  # weeks 1..6
    b = _weekly("2024-01-14", 6, b=1).drop(index=2)  # weeks 2..7, week 4 missing inside
    c = _weekly("2024-01-21", 3, c=1)  # weeks 3..5
    joined, rep = lib.join_weekly({"a": a, "b": b, "c": c})
    assert list(joined.columns) == ["time", "a", "b", "c"]
    assert joined["time"].is_monotonic_increasing and len(joined) == 7
    assert rep["n_weeks"] == 7 and rep["start"] == "2024-01-07" and rep["end"] == "2024-02-18"
    assert rep["tables"]["a"] == {"first": "2024-01-07", "last": "2024-02-11", "n_weeks": 6,
                                  "missing_within": [], "not_covered": ["2024-02-18"]}
    assert rep["tables"]["b"]["missing_within"] == ["2024-01-28"]
    assert rep["tables"]["b"]["not_covered"] == ["2024-01-07", "2024-01-28"]
    assert rep["tables"]["c"]["not_covered"] == ["2024-01-07", "2024-01-14", "2024-02-11", "2024-02-18"]
    assert rep["common"] == {"start": "2024-01-21", "end": "2024-02-04", "n_weeks": 2}  # week 4 is not in b
    assert rep["same_weekday"] is True
    assert joined.loc[joined["time"] == "2024-01-28", "b"].isna().all()


def test_join_weekly_no_overlap_and_string_weeks():
    a = _weekly("2024-01-07", 2, a=1).assign(time=lambda d: d["time"].dt.strftime("%Y-%m-%d"))
    b = _weekly("2024-03-03", 2, b=1)
    joined, rep = lib.join_weekly({"a": a, "b": b})
    assert len(joined) == 4 and pd.api.types.is_datetime64_any_dtype(joined["time"])
    assert rep["common"] == {"start": None, "end": None, "n_weeks": 0}


def test_join_weekly_refuses_duplicate_weeks():
    a = pd.concat([_weekly("2024-01-07", 3, a=1), _weekly("2024-01-14", 1, a=1)], ignore_index=True)
    with pytest.raises(ValueError, match=r"table 'a' has duplicate weeks.*2024-01-14"):
        lib.join_weekly({"a": a, "b": _weekly("2024-01-07", 3, b=1)})


def test_join_weekly_refuses_column_clash():
    a, b = _weekly("2024-01-07", 3, x=1), _weekly("2024-01-07", 3, x=1)
    with pytest.raises(ValueError, match=r"column 'x' is in both 'a' and 'b'"):
        lib.join_weekly({"a": a, "b": b})


def test_join_weekly_refuses_missing_week_column():
    with pytest.raises(ValueError, match="no 'time' column"):
        lib.join_weekly({"a": pd.DataFrame({"x": [1]})})


# ---- round trips -----------------------------------------------------------------------------


def rebuild(paths, media, promo, pos_cols):
    """Weekly table from the raw extracts, as the data-prep agent would do it."""
    pos = pd.read_csv(paths["pos"])
    pos["time"] = lib.align_weeks(pos.pop("week_ending"))  # Saturday-ending weeks -> Sunday
    pos = pos[["time", *pos_cols]]

    daily = pd.read_csv(paths["media"])
    per_channel = []
    for channel, sub in daily.groupby("channel"):
        wk = lib.aggregate_weekly(sub.drop(columns="channel"), "date")  # weeks ending Sunday
        wk = wk.rename(columns={"date": "time", "impressions": f"{channel}_impressions",
                                "spend": f"{channel}_spend"})
        per_channel.append(wk.set_index("time"))
    wide = pd.concat(per_channel, axis=1).reset_index()
    wide = wide[["time", *[c for ch in media for c in (f"{ch}_impressions", f"{ch}_spend")]]]

    cal = pd.read_csv(paths["promo"])
    tables = {"pos": pos, "media": wide}
    if promo:
        weeks = pd.DataFrame({"time": wide["time"]})
        events = {}
        for event, rows in cal.groupby("event"):
            days = pd.concat([pd.Series(pd.date_range(r.start, r.end)) for r in rows.itertuples()])
            events[event] = lib.align_weeks(days).unique()  # every day of a run -> its week
        tables["promo"] = pd.concat([weeks, lib.make_dummies(weeks["time"], events)], axis=1)
    joined, report = lib.join_weekly(tables)
    return joined, report


def test_round_trip_synthetic_weekly_table(tmp_path):
    rng = np.random.default_rng(3)
    n = 60
    frame = pd.DataFrame({"time": pd.date_range("2022-01-02", periods=n, freq="W-SUN"),
                          "units": rng.gamma(5, 1e4, n), "price": 4 + rng.normal(0, 0.2, n)})
    media = {"tv": ("tv_impressions", "tv_spend"), "olv": ("olv_impressions", "olv_spend")}
    for ch, (imp, spend) in media.items():
        frame[imp] = rng.gamma(2, 1e5, n) * (rng.random(n) > 0.2)
        frame[spend] = frame[imp] * rng.uniform(0.005, 0.02)
    holiday = np.zeros(n, dtype=int)
    holiday[[4, 5, 6, 30, 51, 52, 53]] = 1  # a 3-week run, a single week, a 3-week run
    frame["holiday"] = holiday
    pos_cols = ["units", "price"]
    frame = frame[["time", *pos_cols, *[c for pair in media.values() for c in pair], "holiday"]]

    paths = make_raw_extracts(frame, tmp_path / "raw", media=media, promo={"holiday": "holiday"},
                              pos_cols=pos_cols)
    pos = pd.read_csv(paths["pos"])
    assert set(pd.to_datetime(pos["week_ending"]).dt.day_name()) == {"Saturday"}
    daily = pd.read_csv(paths["media"])
    assert len(daily) == n * 7 * 2 and list(daily.columns) == ["date", "channel", "impressions", "spend"]
    assert len(pd.read_csv(paths["promo"])) == 3

    joined, report = rebuild(paths, media, {"holiday": "holiday"}, pos_cols)
    pd.testing.assert_frame_equal(joined, frame, check_exact=False, rtol=1e-9, atol=1e-9)
    assert report["n_weeks"] == n and report["common"]["n_weeks"] == n
    assert all(not t["missing_within"] and not t["not_covered"] for t in report["tables"].values())


