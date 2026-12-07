"""Reference models and run export (docs/S6_SPEC.md): readers, compare, export round trip."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from meridian_app.core import reference as rf
from meridian_app.core.curves import Window, fake_curves
from meridian_app.core.timeseries import FILENAME as TS_FILE, fake_timeseries
from meridian_app.jobs.protocol import JOB_KINDS
from meridian_app.tests.test_api import act, client, config, fake_scorecard, project  # noqa: F401

def make_results_workbook(path: Path) -> Path:
    """A small synthetic Meridian results workbook for the reference reader."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Input Data"
    for r in [["user_varname", "varname_org", "lmx_variable_type", "Driver"],
              ["TV_Year 1", "tv", "Media", "TV"], ["TV_Year 2", "tv2", "Media", "TV"],
              ["SEARCH_Year 1", "search", "Media", "SEARCH"], ["TPR", "tpr", "Dummy", "TPR"]]:
        ws.append(r)
    ws = wb.create_sheet("Model Spec")
    for r in [["Project Details", None, None], ["Project Name", "TOY", None], ["Product", "Example product", None],
              ["Time", "30 weeks (2023-01-01 - 2023-07-23)", None], ["Media", "Benchmark Priors", "Truncated Normal"],
              ["max_lag", 8, None], ["media_prior_type", "'roi'", None], ["holdout_id", "None", None],
              ["enable_aks", "TRUE (AKS=4)", None]]:
        ws.append(r)
    ws = wb.create_sheet("Statistics")
    for r in [["Product_id", "Statistics", "Meridian"], [1, "Rsquared", 0.8], [1, "MAPE", 0.07],
              [1, "Durbin_Watson", "NA"], [1, "wMAPE", 0.065]]:
        ws.append(r)
    ws = wb.create_sheet("r-hat")
    for r in [["parameter", "rhat"], ["roi_m", 1.002], ["sigma", 1.01]]:
        ws.append(r)
    ws = wb.create_sheet("ROAS & mROAS")
    ws.append([None, None, "MERIDIAN"])
    ws.append([None, None, "Output", None, "INPUT"])
    ws.append(["Channel", "Driver", "mROAS", "ROAS", "ROAS Mean", "ROAS Min", "ROAS Max", "Std Dev", None, None,
               "Spend", "Spend % Change", "MeridianOptimization"])
    for r in [["TV_Year 1", "TV", 1.0, 1.5, 2, 0, 50, 0.9, None, None, 300, None, -10],
              ["TV_Year 2", "TV", 1.2, 2.0, 2, 0, 50, 0.9, None, None, 200, None, 10],
              ["SEARCH_Year 1", "SEARCH", 2.5, 3.0, 3, 0, 50, 0.9, None, None, 80, None, 0]]:
        ws.append(r)
    ws = wb.create_sheet("Incremental Outcome")
    ws.append([None, "NonMediaPriors_meridian"])
    ws.append(["Channel", "%Contr Mean", "%Contr Min", "%Contr Max", "Std Dev", "Meridian %Contribution"])
    for r in [["TPR", 10, 5, 15, 5, 8.0], ["TV_Year 1", None, None, None, None, 3.0],
              ["TV_Year 2", None, None, None, None, 2.5], ["SEARCH_Year 1", None, None, None, None, 1.5],
              ["baseprice", -5, -7, -3, 5, -4.0]]:
        ws.append(r)
    ws = wb.create_sheet("Fixed Budget Optimization")
    ws.append(["Optimized budget allocation", None, None, None, "Change in Optimization", None, None,
               "Optimized Incremental Revenue"])
    ws.append(["channel", "non_optimized", "optimized", None, "channel", "spend", None, "channel",
               "incremental_outcome"])
    ws.append(["TV_Year 1", 0.5, 0.4, None, "TV_Year 1", -60, None, "non_optimized", 1000])
    ws.append(["TV_Year 2", 0.35, 0.45, None, "TV_Year 2", 60, None, "TV_Year 1", -30])
    ws.append(["SEARCH_Year 1", 0.15, 0.15, None, "SEARCH_Year 1", 0, None, "optimized", 1050])
    ws = wb.create_sheet("Response Curve Data")  # must not be read
    ws.append(["spend", "mean"])
    wb.save(path)
    return path


def test_read_results_workbook(tmp_path):
    ref, layout = rf.read_reference(make_results_workbook(tmp_path / "team.xlsx"))
    assert layout == "Meridian results workbook" and ref.name == "TOY · Example product"
    assert (ref.weeks, ref.start, ref.end) == (30, "2023-01-01", "2023-07-23")
    assert (ref.fit.r2, ref.fit.mape, ref.fit.wmape, ref.fit.max_rhat) == (0.8, 0.07, 0.065, 1.01)
    assert ref.fit.eval_set == "all data" and ref.spec["Media"] == "Benchmark Priors · Truncated Normal"
    tv1 = ref.channels[0]
    assert (tv1.name, tv1.variable, tv1.driver, tv1.period) == ("TV_Year 1", "tv", "TV", "Y1")
    assert tv1.incremental == pytest.approx(450) and tv1.pct_of_outcome == 3.0 and tv1.optimized_spend_change == -60
    assert "ROAS Mean 2" in tv1.notes
    assert [(n.name, n.variable, n.pct_of_outcome) for n in ref.non_media] == [("TPR", "tpr", 8.0),
                                                                               ("baseprice", None, -4.0)]
    c = ref.contributions
    assert (c.media_pct, c.non_media_pct, c.baseline_pct) == pytest.approx((7.0, 4.0, 89.0))
    o = ref.optimization
    assert (o.budget, o.incremental_before, o.incremental_after) == (580, 1000, 1050)
    assert o.lift_pct == pytest.approx(5.0) and o.spend_constraint is None
    assert ref.outcome.startswith("revenue")


def test_unknown_layouts_are_refused(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.title = "Sheet1"
    wb.save(tmp_path / "other.xlsx")
    with pytest.raises(rf.UnknownLayout, match="data prep"):
        rf.read_reference(tmp_path / "other.xlsx")
    (tmp_path / "x.csv").write_text("a,b\n1,2\n")
    with pytest.raises(rf.UnknownLayout):
        rf.read_reference(tmp_path / "x.csv")


def _run_side(**kw) -> rf.RunSide:
    base = dict(run_id=7, outcome="revenue", outcome_note="units as the KPI; ROAS in revenue",
                fit={"eval_set": "all", "r2": 0.85, "mape": 0.06, "wmape": 0.058}, max_rhat=1.01,
                contributions={"baseline_pct": 71.0, "media_pct": 7.0, "non_media_pct": 22.0},
                channels=[{"channel": "TV_Year 1", "variable": "tv", "name": "TV_Year 1", "driver": "TV", "period": "FY23",
                           "spend": 300.0, "incremental_outcome": 300.0, "roas": 1.0, "roas_lo": 0.5, "roas_hi": 1.6,
                           "mroas": 0.8, "pct_of_outcome": 2.0},
                          {"channel": "TV_Year 2", "variable": "tv2", "name": "TV_Year 2", "driver": "TV", "period": "FY24",
                           "spend": 200.0, "incremental_outcome": 500.0, "roas": 2.5, "mroas": 2.0, "pct_of_outcome": 3.0},
                          {"channel": "Radio", "variable": "radio", "name": "Radio", "driver": "RADIO",
                           "spend": 50.0, "incremental_outcome": 25.0, "roas": 0.5, "pct_of_outcome": 0.2}],
                non_media=[{"name": "TPR", "variable": "tpr", "label": "TPR", "pct_of_outcome": 6.0}],
                weeks=30, start="2023-01-01", end="2023-07-23", spec={"max_lag": "8", "enable_aks": "FALSE"})
    return rf.RunSide(**{**base, **kw})


def test_compare_matches_by_id_and_sums_drivers(tmp_path):
    ref, _ = rf.read_reference(make_results_workbook(tmp_path / "team.xlsx"))
    out = rf.compare(_run_side(), ref, reference_id=3)
    assert out.banners == []  # same weeks, revenue on both sides
    fit = {r.label: r for r in out.fit}
    assert fit["R²"].diff == pytest.approx(0.05) and fit["Max R-hat"].reference == 1.01
    assert {r.label: r.diff for r in out.contributions}["Baseline"] == pytest.approx(-18.0)
    matches = {c.key: c.match for c in out.channels}
    assert matches == {"tv": "both", "tv2": "both", "radio": "run_only", "search": "reference_only"}
    tv = next(d for d in out.drivers if d.key == "TV")
    assert (tv.run_spend, tv.ref_spend) == (500.0, 500.0)
    assert tv.run_roas == pytest.approx(800 / 500) and tv.ref_roas == pytest.approx((450 + 400) / 500)
    assert tv.run_mroas == pytest.approx((0.8 * 300 + 2.0 * 200) / 500) and tv.run_pct == pytest.approx(5.0)
    assert {d.key: d.match for d in out.drivers} == {"TV": "both", "SEARCH": "reference_only", "RADIO": "run_only"}
    assert [(n.name, n.match) for n in out.non_media] == [("TPR", "both"), ("baseprice", "reference_only")]
    spec = {s.label: s for s in out.spec}
    assert (spec["max_lag"].run, spec["max_lag"].reference) == ("8", "8")
    assert spec["enable_aks"].reference == "TRUE (AKS=4)" and out.spec[0].label in ("max_lag", "enable_aks")
    assert "no fixed-budget optimization" in out.optimization.note and out.optimization.ref_lift_pct == pytest.approx(5)


def test_compare_banners_and_optimization_pick(tmp_path):
    ref, _ = rf.read_reference(make_results_workbook(tmp_path / "team.xlsx"))
    ref.optimization.spend_constraint = 0.3
    opts = [{"id": 1, "request": {"name": "wide", "objective": "fixed_budget", "default_lower_pct": -50,
                                  "default_upper_pct": 50}, "totals": {"lift_pct": 9.0}},
            {"id": 2, "request": {"name": "std", "objective": "fixed_budget", "default_lower_pct": -30,
                                  "default_upper_pct": 30}, "totals": {"lift_pct": 4.0}}]
    out = rf.compare(_run_side(outcome="kpi", weeks=104, start="2022-11-06", end="2024-10-27", optimizations=opts),
                     ref, reference_id=3)
    assert any("ROAS is not like for like" in b for b in out.banners)
    assert any("Different weeks" in b for b in out.banners)
    o = out.optimization
    assert (o.run_optimization_id, o.run_lift_pct, o.note) == (2, 4.0, "")
    out = rf.compare(_run_side(optimizations=opts[:1]), ref, reference_id=3)
    assert out.optimization.run_optimization_id == 1 and "not like for like" in out.optimization.note


def _finished_run(client, project, config):  # noqa: F811
    pid, store = project.id, client.app.state.store
    fit = act(client, "submit_fit", pid, config_id=config["id"])
    sc = fake_scorecard()
    sc["contributions"] = {"total_outcome": 1000.0, "baseline_pct": 80.0, "media_pct": 12.0, "non_media_pct": 8.0}
    sc["non_media"] = [{"name": "TPR", "variable": "tpr", "pct_of_outcome": 8.0, "incremental_outcome": 80.0}]
    store.update_run(fit["run_id"], status="succeeded", scorecard=sc)
    run_dir = Path(store.get_run(fit["run_id"]).artifacts_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "scorecard.json").write_text(json.dumps(sc))
    (run_dir / TS_FILE).write_text(fake_timeseries(sc, n_times=30).model_dump_json())
    from meridian_app.core.curves import cache_path
    cache_path(run_dir, Window()).parent.mkdir(parents=True, exist_ok=True)
    cache_path(run_dir, Window()).write_text(fake_curves(sc, run_id=fit["run_id"], window=Window()).model_dump_json())
    return fit["run_id"], run_dir


def _run_job(client, job_id):
    job = client.app.state.store.get_job(job_id)
    ctx = SimpleNamespace(job_id=job.id, project_id=job.project_id, workdir=Path("."), progress=lambda *a, **k: None)
    return JOB_KINDS[job.kind].fn(job.payload, ctx)


def test_export_workbook_and_round_trip(client, project, config):  # noqa: F811
    pid = project.id
    run_id, run_dir = _finished_run(client, project, config)
    handle = act(client, "export_run", pid, run_id=run_id)
    result = _run_job(client, handle["job_id"])
    assert result["filename"] == f"run_{run_id}.xlsx" and result["missing"] == []
    r = client.get(result["url"])
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert client.get(f"/api/projects/{pid}/runs/{run_id}/exports/..%2Fscorecard.json").status_code == 404
    assert client.get(f"/api/projects/other/runs/{run_id}/exports/run_{run_id}.xlsx").status_code == 404

    import openpyxl
    wb = openpyxl.load_workbook(run_dir / "exports" / result["filename"], read_only=True)
    assert wb.sheetnames == ["Summary", "Model spec", "Priors", "Convergence", "Channels", "Contributions",
                             "Priors vs posterior", "Weekly", "Response curves", "Optimization", "Expectations",
                             "Config"]
    summary = {r[0]: r[1] for r in wb["Summary"].iter_rows(values_only=True)}
    assert summary["ROAS unit"] == "revenue per unit of spend" and summary["Weeks"] == 30
    assert wb["Weekly"].max_row == 32  # note, header, 30 weeks

    # export -> import as a reference -> compare with the same run: no differences
    up = client.post(f"/api/projects/{pid}/files", files=[("files", (result["filename"],
                                                                     (run_dir / "exports" / result["filename"]).read_bytes()))])
    ref = act(client, "import_reference", pid, file_id=up.json()[0]["id"], notes="round trip")
    assert ref["layout"] == "run export" and ref["reference"]["notes"] == "round trip"
    cmp = act(client, "compare_reference", pid, run_id=run_id, reference_id=ref["id"])
    assert cmp["banners"] == []
    assert all(r["diff"] in (0, None) for r in cmp["fit"] + cmp["contributions"])
    assert {c["match"] for c in cmp["channels"]} == {"both"} and len(cmp["channels"]) == 2
    assert all(c["run_roas"] == pytest.approx(c["ref_roas"]) for c in cmp["channels"])
    assert [(n["name"], n["match"]) for n in cmp["non_media"]] == [("TPR", "both")]


def test_export_bundle(client, project, config):  # noqa: F811
    import zipfile
    run_id, run_dir = _finished_run(client, project, config)
    result = _run_job(client, act(client, "export_run", project.id, run_id=run_id, kind="bundle")["job_id"])
    names = set(zipfile.ZipFile(run_dir / "exports" / result["filename"]).namelist())
    assert names == {f"run_{run_id}.xlsx", "config.json", "scorecard.json", "dictionary.json", "data.csv", "README.txt"}


def test_reference_actions(client, project, config):  # noqa: F811
    pid = project.id
    template = act(client, "reference_template")
    assert template["optimization"]["spend_constraint"] == 0.3
    saved = act(client, "save_reference", pid, reference=template)
    assert saved["layout"] == "entered" and saved["name"] == "Example model"
    edited = act(client, "save_reference", pid, reference_id=saved["id"], reference={**template, "name": "Edited"})
    assert edited["id"] == saved["id"] and edited["name"] == "Edited"
    up = client.post(f"/api/projects/{pid}/files", files=[("files", ("ref.json", json.dumps(template).encode()))])
    imported = act(client, "import_reference", pid, file_id=up.json()[0]["id"], name="From JSON")
    assert imported["layout"] == "JSON template" and imported["name"] == "From JSON"
    listing = act(client, "list_references", pid)["references"]
    assert [r["name"] for r in listing] == ["From JSON", "Edited"] and listing[0]["n_channels"] == 1
    assert act(client, "get_reference", pid, reference_id=saved["id"])["reference"]["fit"]["r2"] == 0.9
    assert [r["id"] for r in act(client, "delete_reference", pid, reference_id=saved["id"])["references"]] == [
        imported["id"]]
    bad = client.post(f"/api/projects/{pid}/files", files=[("files", ("x.csv", b"a,b\n1,2\n"))]).json()[0]
    r = client.post(f"/api/projects/{pid}/actions/import_reference", json={"file_id": bad["id"]})
    assert r.status_code == 400 and ".json" in r.text
    r = client.post(f"/api/projects/{pid}/actions/import_reference", json={"prep_output": "../../x.json"})
    assert r.status_code == 400 and "prep dir" in r.text
    r = client.post(f"/api/projects/{pid}/actions/compare_reference", json={"run_id": 99999, "reference_id": imported["id"]})
    assert r.status_code == 404


def test_export_notice_only_for_agent_exports(client, project):  # noqa: F811
    from meridian_app.agents.chat import ChatManager, job_summary
    store = client.app.state.store
    result = {"run_id": 3, "kind": "workbook", "filename": "run_3.xlsx", "url": "/api/projects/p/runs/3/exports/run_3.xlsx",
              "missing": ["response curves"]}
    sent = []
    fake = SimpleNamespace(notify_system=lambda pid, text: sent.append(text))
    for actor in ("user", "agent"):
        job = store.create_job(project.id, "export_run", "cpu", {"run_id": 3}, actor=actor)
        job = store.update_job(job.id, status="succeeded", result=result)
        ChatManager.on_job_finished(fake, job)
    assert len(sent) == 1 and "/runs/3/exports/run_3.xlsx" in sent[0] and "Not included: response curves" in sent[0]
    assert job_summary(job) == sent[0]
