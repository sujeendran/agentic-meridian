"""Organic media (docs/S7_SPEC.md): config, validation, compiler, warnings, scenarios, priors."""
import json
from pathlib import Path

import numpy as np
import pytest

from meridian_app.core import compiler, datapkg
from meridian_app.core import experiment as xp
from meridian_app.core.config import ModelConfig, ParamPrior, config_id
from meridian_app.core.datapkg import VariableDef
from meridian_app.core.expectations import Evidence, ChannelEv, VarInfo, evaluate
from meridian_app.core.business import Expectation
from meridian_app.core.priors import PriorContext, apply_precedence
from meridian_app.tests.helpers import make_synthetic_package


def organic_package(tmp_path, *, sparse=False, overlap=False):
    """The synthetic package plus organic variables: competitor GRPs (column), a sparse synergy
    term, one that copies a paid channel, and one moved over from paid media (exposure only)."""
    pkg = make_synthetic_package(tmp_path)
    folder, df = Path(pkg.path), pkg.frame()
    rng = np.random.default_rng(3)
    df["competitor_grps"] = rng.gamma(2.0, 50, len(df))
    df["syn_sparse"] = np.where(np.arange(len(df)) % 40 == 0, 2.0, 0.0)
    media0 = pkg.by_role("media")[0]
    df["syn_copy"] = df[media0.exposure_column] * 1.01
    df["pr_exposure"] = rng.gamma(3.0, 10, len(df))
    df.to_parquet(folder / "data.parquet", index=False)
    extra = [VariableDef(id="var_o0", name="Competitor TV", role="organic_media", column="competitor_grps"),
             VariableDef(id="var_o1", name="Synergy sparse", role="organic_media", column="syn_sparse"),
             VariableDef(id="var_o2", name="Synergy copy", role="organic_media", column="syn_copy"),
             VariableDef(id="var_o3", name="PR", role="organic_media", exposure_column="pr_exposure"),
             VariableDef(id="var_n_as_om", name="tpr_raw", role="non_media", column="competitor_grps")]
    dic = pkg.dictionary + extra
    (folder / "dictionary.json").write_text(json.dumps([v.model_dump(mode="json") for v in dic]))
    return datapkg.load_package(folder)


def base_cfg(pkg, **kw) -> ModelConfig:
    body = dict(package_id=pkg.meta.id, kpi="var_volume", revenue_per_kpi="var_price",
                media=[v.id for v in pkg.by_role("media")],
                non_media_treatments=[v.id for v in pkg.by_role("non_media") if v.id != "var_n_as_om"],
                controls=[v.id for v in pkg.by_role("control")])
    body.update(kw)
    return ModelConfig(**body)


def test_config_ids_stay_stable_and_organic_counts(tmp_path):
    pkg = organic_package(tmp_path)
    plain = base_cfg(pkg)
    legacy = plain.model_dump(mode="json")
    legacy.pop("organic_media")
    legacy.pop("organic_media_prior_type")
    assert config_id(plain) == config_id(ModelConfig.model_validate(legacy))  # old stored configs keep their ids
    assert config_id(base_cfg(pkg, organic_media=["var_o0"])) != config_id(plain)
    assert config_id(base_cfg(pkg, organic_media_prior_type="coefficient")) != config_id(plain)
    with pytest.raises(ValueError, match="both"):
        base_cfg(pkg, organic_media=["var_o0"], controls=["var_o0"])


def test_validation_roles_and_columns(tmp_path):
    pkg = organic_package(tmp_path)
    assert compiler.validate_config(base_cfg(pkg, organic_media=["var_o0", "var_o3"]), pkg) == []
    errs = compiler.validate_config(base_cfg(pkg, organic_media=["var_n_as_om"]), pkg)
    assert any("cannot be used as organic_media" in e for e in errs)
    errs = compiler.validate_config(base_cfg(pkg, controls=["var_o0"]), pkg)
    assert any("cannot be used as control" in e for e in errs)
    issues = datapkg.validate(pkg.frame(), pkg.dictionary).issues
    assert not any(i.variable == "var_o3" and i.severity == "error" for i in issues)  # exposure column only: fine
    assert any(i.variable == "var_o1" and i.code == "sparse" for i in issues)


def test_input_data_and_spec_have_organic(tmp_path):
    pkg = organic_package(tmp_path)
    cfg = base_cfg(pkg, organic_media=["var_o0", "var_o3"], organic_media_prior_type="coefficient")
    data = compiler.build_input_data(cfg, pkg)
    assert [str(c) for c in data.organic_media_channel.values] == ["Competitor TV", "PR"]
    spec = compiler.build_model_spec(cfg, data, pkg=pkg)
    assert spec.organic_media_prior_type == "coefficient"
    assert compiler.name_to_variable(cfg, pkg)["PR"] == "var_o3"


def test_contribution_om_priors_need_a_default(tmp_path):
    pkg = organic_package(tmp_path)
    one = ParamPrior(parameter="contribution_om", variable="var_o0", family="truncated_normal", loc=0.02,
                     scale=0.02, low=0.0, high=1.0)
    cfg = base_cfg(pkg, organic_media=["var_o0", "var_o3"], priors=[one])
    assert any("no default entry" in e for e in compiler.validate_config(cfg, pkg))
    default = one.model_copy(update={"variable": None, "loc": 0.0, "scale": 0.05})
    cfg = base_cfg(pkg, organic_media=["var_o0", "var_o3"], priors=[one, default])
    assert compiler.validate_config(cfg, pkg) == []
    spec = compiler.build_model_spec(cfg, compiler.build_input_data(cfg, pkg), pkg=pkg)
    assert np.allclose(np.asarray(spec.prior.contribution_om.loc), [0.02, 0.0])
    warn = compiler.config_warnings(base_cfg(pkg, organic_media=["var_o0"], organic_media_prior_type="coefficient",
                                             priors=[one, default]), pkg)
    assert any("contribution_om priors are ignored" in w for w in warn)


def test_organic_warnings(tmp_path):
    pkg = organic_package(tmp_path)
    warn = compiler.config_warnings(base_cfg(pkg, organic_media=["var_o0", "var_o1", "var_o2"]), pkg)
    assert any("var_o1 (Synergy sparse) is active in only 3 week(s)" in w for w in warn)
    assert any(w.startswith("var_o2 (Synergy copy) moves with paid channel var_m0") for w in warn)
    assert not any(w.startswith("var_o0") for w in warn)
    coef = compiler.config_warnings(base_cfg(pkg, organic_media=["var_o1"], organic_media_prior_type="coefficient"), pkg)
    assert not any("active in only" in w for w in coef)  # the sparse risk is the share-of-outcome prior


@pytest.mark.slow
def test_stage0_reports_organic_prior_shares(tmp_path):
    pkg = organic_package(tmp_path)
    r = compiler.stage0(base_cfg(pkg, organic_media=["var_o0", "var_o3"]), pkg, n_prior_draws=60)
    assert r.ok, r.errors
    assert [(o.name, o.variable) for o in r.prior_organic] == [("Competitor TV", "var_o0"), ("PR", "var_o3")]
    assert r.prior_organic_pct_mean == pytest.approx(sum(o.pct_mean for o in r.prior_organic))
    assert r.prior_baseline_pct_mean < 100 - r.prior_media_pct_mean


def test_scenarios_add_organic_and_route_priors(tmp_path):
    pkg = organic_package(tmp_path)
    base = base_cfg(pkg)
    ch = xp.ScenarioChanges(variables=[xp.VariableChange(variable="var_o0", role="organic_media"),
                                       xp.VariableChange(variable="var_o3", role="organic_media")],
                            contribution_priors=[xp.ContributionPrior(variable="var_o0", effect="positive", pct=2)])
    body, notes = xp.materialize(base, ch, pkg, name="s")
    assert body["organic_media"] == ["var_o0", "var_o3"]
    om = {p["variable"]: p for p in body["priors"] if p["parameter"] == "contribution_om"}
    assert om["var_o0"]["loc"] == pytest.approx(0.02) and om["var_o0"]["low"] == 0.0
    assert om[None]["loc"] == 0.0 and any("default contribution_om" in n for n in notes)
    assert compiler.validate_config(ModelConfig(**body), pkg) == []
    assert "var_o0 → organic_media" in ch.describe()
    with pytest.raises(xp.ChangeError, match="positive"):
        xp.materialize(base, ch.model_copy(update={"contribution_priors": [
            xp.ContributionPrior(variable="var_o0", effect="negative")]}), pkg, name="s")
    with pytest.raises(xp.ChangeError, match="organic_media_prior_type contribution"):
        xp.materialize(base, ch.model_copy(update={"organic_media_prior_type": "coefficient"}), pkg, name="s")
    with pytest.raises(xp.ChangeError, match="can't be organic_media"):
        xp.materialize(base, xp.ScenarioChanges(variables=[xp.VariableChange(variable="var_n0", role="organic_media")]),
                       pkg, name="s")
    out, _ = xp.materialize(ModelConfig(**body), xp.ScenarioChanges(
        variables=[xp.VariableChange(variable="var_o0", role="out")]), pkg, name="s")
    assert out["organic_media"] == ["var_o3"] and not any(p["variable"] == "var_o0" for p in out["priors"])


def test_contribution_band_counts_organic():
    variables = [VarInfo(id="tv", name="TV", role="media", driver="TV"),
                 VarInfo(id="comp", name="Competitor TV", role="organic_media", driver="COMP TV")]
    ev = Evidence(basis="posterior", channels={"tv": ChannelEv(variable="tv", name="TV", roas=1.2, pct=5.0),
                                               "comp": ChannelEv(variable="comp", name="Competitor TV", pct=1.5)})
    items = [(1, Expectation(type="contribution_band", target_kind="variable", target="comp", low=0, high=3)),
             (2, Expectation(type="contribution_band", target_kind="all_media", low=1, high=10)),
             (3, Expectation(type="roas_range", target_kind="variable", target="comp", low=1, high=3))]
    rep = evaluate(items, ev, variables)
    by = {c.expectation_id: c for c in rep.checks}
    assert (by[1].status, by[1].value) == ("pass", 1.5)
    assert by[2].value == 5.0  # "all media" is the paid channels
    assert 3 not in by or by[3].status == "na"


def test_proposals_give_organic_a_sign_only_default():
    ctx = PriorContext(config_id="cfg_x", media_prior_type="roi", non_media_prior_type="contribution",
                       non_media_baseline="min", kpi="units", kpi_unit="units", outcome_unit="revenue", n_weeks=104,
                       variables=[], organic_media=["var_o0"])
    items, notes = apply_precedence(ctx, [])
    om = [i for i in items if i.parameter == "contribution_om"]
    assert len(om) == 1 and om[0].variable is None and om[0].low == 0.0 and any("organic" in n for n in notes)
    have = ctx.model_copy(update={"existing_priors": [ParamPrior(parameter="contribution_om", family="truncated_normal",
                                                                 loc=0.0, scale=0.05, low=0.0, high=1.0)]})
    assert apply_precedence(have, [])[0] == []
    assert apply_precedence(ctx.model_copy(update={"organic_prior_type": "coefficient"}), [])[0] == []
