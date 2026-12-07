"""ImportSpec engine and prep library (docs/S4_SPEC.md)."""
import numpy as np
import pandas as pd
import pytest

from meridian_app.core.importspec import (FileRef, SourceRef, SplitGroup, TimeSpec,
                                          VariableEdit, VariantSpec, apply_edits, build_frame, rebase,
                                          preview, run_spec, spec_problems, suggest,
                                          variant_package)
from meridian_app.prep import lib

# ---- library ---------------------------------------------------------------------------------


def test_week_codes_and_cadence():
    t = lib.week_code_to_date(pd.Series([0, 1, 3]))
    assert list(t.dt.strftime("%Y-%m-%d")) == ["1970-01-04", "1970-01-11", "1970-01-25"]
    c = lib.check_cadence(t)
    assert c["steps"] == {7: 1, 14: 1} and not c["weekly"] and c["weekdays"] == {"Sunday": 3}
    assert lib.fiscal_year("2022-11-06") == 2023 and lib.fiscal_year("2023-10-29") == 2023


def test_pair_media_and_dictionary():
    cols = ["var_1_impressions", "var_1_spend", "TV_GRPs", "TV_Cost", "orphan_impressions", "x"]
    assert lib.pair_media(cols) == [("TV", "TV_GRPs", "TV_Cost"),
                                    ("var_1", "var_1_impressions", "var_1_spend")]
    table = pd.DataFrame({"code": ["a", "b", None], "label": ["A", np.nan, "C"], "drv": ["D", "", ""]})
    assert lib.map_dictionary(table, code="code", name="label", driver="drv") == {
        "a": {"name": "A", "driver": "D", "type": ""}, "b": {"name": "b", "driver": "", "type": ""}}


def test_split_groups_and_labels():
    df = pd.DataFrame({"tpr_y1": [1.0, 0, 0], "tpr_y2": [0, 2.0, 3.0], "tpr": [1.0, 2.0, 3.0],
                       "x_y1": [1, 2, 3], "x_y2": [0, 0, 1], "x": [9, 9, 9],
                       "wos_merch": [1.0, 2.0, 3.0], "merch_y1": [1.0, 0, 0], "merch_y2": [0, 2.0, 3.0]})
    assert lib.split_groups(df) == [{"total": "tpr", "parts": ["tpr_y1", "tpr_y2"]},
                                    {"total": "wos_merch", "parts": ["merch_y1", "merch_y2"]}]
    assert lib.split_index("LINEAR TV_Year 2") == 2 and lib.split_index("tv") is None
    assert lib.period_label("tpr_y1", 2023) == "FY23" and lib.period_label("tpr_y2", 2023) == "FY24"


def test_aggregate_weekly_and_dummies():
    daily = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=14), "spend": 1.0})
    weekly = lib.aggregate_weekly(daily, "date")
    assert list(weekly["date"].dt.day_name().unique()) == ["Sunday"] and weekly["spend"].sum() == 14
    d = lib.make_dummies(weekly["date"], {"xmas": ["2024-01-07"]})
    assert d["xmas"].tolist() == [1] + [0] * (len(weekly) - 1)


# ---- engine on a small synthetic table -------------------------------------------------------


def _table():
    n = 20
    rng = np.random.default_rng(0)
    t = pd.date_range("2022-11-06", periods=n, freq="7D")
    df = pd.DataFrame({"week": 2253 + np.arange(n), "volume": rng.uniform(100, 200, n),
                       "price": rng.uniform(4, 5, n), "store": 1})
    for code, yr in (("v1", 0), ("v2", 1)):  # one channel split into two years
        on = (np.arange(n) >= 10) == bool(yr)
        df[f"{code}_impressions"] = np.where(on, rng.uniform(10, 20, n), 0)
        df[f"{code}_spend"] = np.where(on, rng.uniform(1, 2, n), 0)
    df["tpr_y1"] = np.where(np.arange(n) < 10, rng.uniform(0, 0.3, n), 0)
    df["tpr_y2"] = np.where(np.arange(n) >= 10, rng.uniform(0, 0.3, n), 0)
    df["tpr"] = df["tpr_y1"] + df["tpr_y2"]
    df["basevol"] = df["volume"] * 0.8
    df["time"] = t
    return df.sample(frac=1, random_state=1)  # unsorted input


NAMES = {"v1": {"name": "TV_Year 1", "driver": "TV", "type": "Media"},
         "v2": {"name": "TV_Year 2", "driver": "TV", "type": "Media"}}


def test_suggest_and_variants():
    table = _table()
    spec = suggest(table, source=SourceRef(file_id=1), names=NAMES, title="Toy")
    assert spec.time == TimeSpec(column="time", kind="date")
    by = {v.id: v for v in spec.variables}
    assert by["volume"].role == "kpi" and by["price"].role == "revenue_per_kpi"
    assert by["v1"].role == "media" and by["v1"].driver == "TV" and by["v1"].period == "FY23"
    assert by["v2"].period == "FY24" and by["v1"].channel_type == "linear_tv"
    assert by["basevol"].role == "excluded" and "leakage" in by["basevol"].excluded_reason
    assert by["store"].role == "other" and by["week"].excluded_reason.startswith("week code")
    assert spec.split_groups == [SplitGroup(total="tpr", parts=["tpr_y1", "tpr_y2"])]
    assert [v.kind for v in spec.variants] == ["as_delivered"]  # pooled is opt-in
    spec = spec.model_copy(update={"variants": [*spec.variants, VariantSpec(kind="pooled", variant="pooled", name="Toy (pooled)")]})
    problems, previews = preview(spec, table, include_dictionary=True)
    assert problems == [] and all(p.validation.ok for p in previews), previews
    split, pooled = previews
    roles = {v.id: v.role for v in split.dictionary}
    assert roles["tpr"] == "excluded" and roles["tpr_y1"] == roles["tpr_y2"] == "non_media"
    proles = {v.id: v.role for v in pooled.dictionary}
    assert proles["tpr"] == "non_media" and proles["tpr_y1"] == "excluded"
    assert proles["TV"] == "media" and proles["v1"] == proles["v2"] == "excluded"
    frame = build_frame(table, spec)
    assert list(frame.columns[:2]) == ["time", "week"] and frame["time"].is_monotonic_increasing
    pf, _ = variant_package(frame, spec, spec.variants[1])
    assert np.allclose(pf["TV_spend"], frame["v1_spend"] + frame["v2_spend"])


def test_suggest_prefers_date_strings_over_week_codes():
    table = _table()
    table["time"] = table["time"].astype(str)

    spec = suggest(table, source=SourceRef(file_id=1), names=NAMES)

    assert spec.time == TimeSpec(column="time", kind="date")
    assert build_frame(table, spec)["time"].iloc[0] == "2022-11-06"


def test_spec_problems_and_edits():
    table = _table()
    spec = suggest(table, source=SourceRef(file_id=1), names=NAMES)
    partial = spec.model_copy(update={"variables": [v for v in spec.variables if v.id != "store"]})
    assert any("have no variable" in p and "store" in p for p in spec_problems(partial, table))
    edited = apply_edits(spec.variables, [VariableEdit(id="store", excluded_reason="unassigned: x")])
    probs = spec_problems(spec.model_copy(update={"variables": edited}), table)
    assert any("1 variable(s) still unassigned (store)" in p for p in probs)
    # a role change drops the "unassigned: ..." hint; excluded then needs a reason of its own
    for role in ("excluded", "non_media"):
        out = apply_edits(edited, [VariableEdit(id="store", role=role)])
        assert next(v for v in out if v.id == "store").excluded_reason == ""
    kept = apply_edits(edited, [VariableEdit(id="store", role="excluded", excluded_reason="not needed")])
    assert next(v for v in kept if v.id == "store").excluded_reason == "not needed"
    still = apply_edits(edited, [VariableEdit(id="store", role="other")])  # same role: hint stays
    assert next(v for v in still if v.id == "store").excluded_reason == "unassigned: x"
    moved = apply_edits(spec.variables, [VariableEdit(id="basevol", role="control")])
    assert next(v for v in moved if v.id == "basevol").excluded_reason == ""
    with pytest.raises(KeyError):
        apply_edits(spec.variables, [VariableEdit(id="nope", role="control")])
    two_kpis = apply_edits(spec.variables, [VariableEdit(id="price", role="kpi")])
    assert any("exactly one kpi" in p for p in spec_problems(spec.model_copy(update={"variables": two_kpis}), table))


def test_run_spec_saves_packages(tmp_path):
    table = _table()
    path = tmp_path / "toy.parquet"
    table.to_parquet(path, index=False)
    spec = suggest(table, source=SourceRef(file_id=7), names=NAMES, title="Toy")
    files = {7: FileRef(path, "abc123", "toy.parquet")}
    pkgs = run_spec(spec, files=files, prep_dir=tmp_path / "prep", packages_dir=tmp_path / "pk",
                    project_id="prj_t", created_by="user")
    assert [p.meta.variant for p in pkgs] == ["as_delivered"]
    _, previews = preview(spec, table)
    assert [p.meta.id for p in pkgs] == [v.package_id for v in previews]
    assert pkgs[0].meta.recipe == "import_spec" and pkgs[0].meta.raw_files[0].sha256 == "abc123"
    prep = (tmp_path / "pk" / pkgs[0].meta.id / "prep.py").read_text()
    assert "run_spec(" in prep and "abc123" in prep


def test_revenue_per_kpi_total_is_flagged():
    table = _table()
    table["dollars"] = table["volume"] * table["price"]
    spec = suggest(table, source=SourceRef(file_id=1), names=NAMES)
    ok = preview(spec, table)[1][0].validation
    assert not any(i.code == "revenue_per_kpi_not_price" for i in ok.issues)
    swapped = apply_edits(spec.variables, [VariableEdit(id="price", role="other", excluded_reason="x"),
                                           VariableEdit(id="dollars", role="revenue_per_kpi")])
    bad = preview(spec.model_copy(update={"variables": swapped}), table)[1][0].validation
    assert any(i.code == "revenue_per_kpi_not_price" and i.variable == "dollars" for i in bad.issues)


# ---- applying a spec to a newer delivery ---------------------------------------------------------


def next_delivery():
    """The toy table four weeks later: 'store' gone, a new channel v3, a third tpr year."""
    df = _table().sort_values("time").reset_index(drop=True)
    extra = df.tail(4).copy()
    extra["time"] += pd.Timedelta(weeks=4)
    extra["week"] += 4
    df = pd.concat([df, extra], ignore_index=True).drop(columns=["store"])
    n = len(df)
    df["v3_impressions"] = np.linspace(1, 2, n)
    df["v3_spend"] = np.linspace(0.1, 0.3, n)
    df["tpr_y3"] = np.where(np.arange(n) >= 20, 0.1, 0.0)
    df["tpr"] = df["tpr_y1"] + df["tpr_y2"] + df["tpr_y3"]
    return df


def test_rebase_onto_a_newer_delivery():
    old = _table()
    spec = suggest(old, source=SourceRef(file_id=1), names=NAMES, title="Toy")
    new_table = next_delivery()
    new, changes = rebase(spec, new_table, source=SourceRef(file_id=2), old=old, names=NAMES, title="Toy")
    text = " | ".join(changes)
    assert new.source == SourceRef(file_id=2) and new.variants == spec.variants
    by = {v.id: v for v in new.variables}
    assert "store" not in by and "dropped 1 variable(s)" in text and "store (other)" in text
    # kept decisions are untouched
    for v in spec.variables:
        if v.id in by and v.id != "tpr":
            assert by[v.id] == v
    # new columns: paired and named by the suggester, but undecided
    assert by["v3"].role == "other" and by["v3"].exposure_column == "v3_impressions"
    assert by["v3"].excluded_reason.startswith("unassigned: new in this file (suggested: media")
    assert by["tpr_y3"].role == "other" and by["tpr_y3"].excluded_reason.startswith("unassigned: new in this file")
    assert "3 new column(s), added as 2 variable(s)" in text
    # the split group picks up the new year part
    assert new.split_groups == [SplitGroup(total="tpr", parts=["tpr_y1", "tpr_y2", "tpr_y3"])]
    assert "split group tpr: parts now tpr_y1 + tpr_y2 + tpr_y3" in text
    assert "window 2022-11-06 … 2023-03-19 (20 weeks) → 2022-11-06 … 2023-04-16 (24 weeks)" in text
    probs = spec_problems(new, new_table)
    assert probs == ["2 variable(s) still unassigned (v3, tpr_y3): pick a role for each; to leave one "
                     "out, choose 'other' or 'excluded' and write your own reason"]
    decided = new.model_copy(update={"variables": apply_edits(new.variables, [
        VariableEdit(id="v3", role="media"), VariableEdit(id="tpr_y3", role="non_media")])})
    problems, previews = preview(decided, new_table)
    assert problems == [] and all(p.validation.ok for p in previews) and previews[0].n_times == 24


def test_rebase_same_layout_and_broken_groups():
    old = _table()
    spec = suggest(old, source=SourceRef(file_id=1), names=NAMES, title="Toy")
    same, changes = rebase(spec, old, source=SourceRef(file_id=2), old=old)
    assert changes[0] == "same columns: every decision carried over" and same.variables == spec.variables
    assert "same window" in changes[-1]
    broken = old.assign(tpr=old["tpr"] + 0.05)  # the total no longer adds up, and no new part explains it
    out, changes = rebase(spec, broken, source=SourceRef(file_id=2))
    assert out.split_groups == [] and any("split group tpr dropped" in c for c in changes)
    tpr = next(v for v in out.variables if v.id == "tpr")
    assert tpr.role == "other" and tpr.excluded_reason.startswith("unassigned: was the total")
    with pytest.raises(ValueError, match="no time column"):
        rebase(spec, old.drop(columns=["time"]), source=SourceRef(file_id=2))
