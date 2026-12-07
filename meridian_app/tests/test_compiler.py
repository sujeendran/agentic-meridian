"""Compiler: validation, InputData/ModelSpec building, prior layout, stage-0 (CPU, no MCMC)."""
import random

import numpy as np
import pytest

from meridian_app.core import compiler
from meridian_app.core.config import Holdout, ModelConfig, ParamPrior, TimeEffect
from meridian_app.tests.helpers import make_synthetic_package


@pytest.fixture
def pkg(tmp_path):
    return make_synthetic_package(tmp_path)


def make_cfg(pkg, **kw) -> ModelConfig:
    media = [v.id for v in pkg.by_role("media")]
    rpk = pkg.by_role("revenue_per_kpi")
    body = dict(package_id=pkg.meta.id, kpi="var_volume", revenue_per_kpi=rpk[0].id if rpk else None,
                media=media, non_media_treatments=[v.id for v in pkg.by_role("non_media")],
                controls=[v.id for v in pkg.by_role("control")])
    body.update(kw)
    return ModelConfig(**body)


def lognormal(param, loc, scale=0.5, variable=None):
    return ParamPrior(parameter=param, variable=variable, family="lognormal", loc=loc, scale=scale)


def spec_for(cfg, pkg):
    data = compiler.build_input_data(cfg, pkg)
    return data, compiler.build_model_spec(cfg, data, pkg=pkg)


def arr(x):
    return np.asarray(x)


# --- priors ---------------------------------------------------------------------------------

def test_prior_arrays_follow_input_data_channel_order(tmp_path):
    pkg = make_synthetic_package(tmp_path, n_media=4, n_non_media=3, n_controls=2)
    random.Random(3).shuffle(pkg.dictionary)  # dictionary order must not matter
    media = ["var_m2", "var_m0", "var_m3", "var_m1"]
    non_media = ["var_n2", "var_n0", "var_n1"]
    controls = ["var_c1", "var_c0"]
    roi = {"var_m0": 0.1, "var_m1": 0.2, "var_m2": 0.3, "var_m3": 0.4}
    contrib = {"var_n0": 0.01, "var_n1": 0.02, "var_n2": 0.03}
    gamma = {"var_c0": -1.0, "var_c1": 1.0}
    priors = ([lognormal("roi_m", v, variable=k) for k, v in reversed(roi.items())]
              + [ParamPrior(parameter="contribution_n", variable=k, family="truncated_normal",
                            loc=v, scale=0.05, low=-0.5, high=0.5) for k, v in contrib.items()]
              + [ParamPrior(parameter="gamma_c", variable=k, family="normal", loc=v, scale=1.0)
                 for k, v in gamma.items()])
    cfg = make_cfg(pkg, media=media, non_media_treatments=non_media, controls=controls, priors=priors)
    data, ms = spec_for(cfg, pkg)
    names = compiler.name_to_variable(cfg, pkg)
    assert [names[c] for c in data.media_channel.values] == media  # cfg order, not dictionary order
    assert arr(ms.prior.roi_m.loc).tolist() == pytest.approx([roi[names[c]] for c in data.media_channel.values])
    assert arr(ms.prior.contribution_n.loc).tolist() == pytest.approx(
        [contrib[names[c]] for c in data.non_media_channel.values])
    assert arr(ms.prior.gamma_c.loc).tolist() == pytest.approx(
        [gamma[names[c]] for c in data.control_variable.values])


FAMILY_CASES = [
    (ParamPrior(parameter="roi_m", family="lognormal", loc=0.5, scale=0.4), "LogNormal", ("loc", "scale")),
    (ParamPrior(parameter="roi_m", family="truncated_normal", loc=2.0, scale=0.9, low=0.0, high=50.0),
     "TruncatedNormal", ("loc", "scale", "low", "high")),
    (ParamPrior(parameter="gamma_c", family="normal", loc=0.0, scale=2.0), "Normal", ("loc", "scale")),
    (ParamPrior(parameter="beta_m", family="half_normal", scale=3.0), "HalfNormal", ("scale",)),
    (ParamPrior(parameter="slope_m", family="deterministic", value=2.0), "Deterministic", ("loc",)),
    (ParamPrior(parameter="contribution_n", family="truncated_normal", loc=0.0, scale=0.1, low=-0.5, high=0.5),
     "TruncatedNormal", ("loc", "scale", "low", "high")),
    (ParamPrior(parameter="sigma", family="half_normal", scale=2.0), "HalfNormal", ("scale",)),
]


@pytest.mark.parametrize("prior,cls_name,args", FAMILY_CASES, ids=lambda x: getattr(x, "parameter", None))
def test_family_maps_to_tfd_distribution_and_dtype(pkg, prior, cls_name, args):
    from meridian import backend, constants

    # beta_m is only used (and so only passed to Meridian) under coefficient media priors
    kind = {"beta_m": {"media_prior_type": "coefficient"}}.get(prior.parameter, {})
    cfg = make_cfg(pkg, priors=[prior], **kind)
    data, ms = spec_for(cfg, pkg)
    dist = getattr(ms.prior, prior.parameter)
    assert type(dist).__name__ == cls_name
    assert dist.name == getattr(constants, prior.parameter.upper())
    n = {"media": 3, "non_media": 2, "control": 1, None: None}[compiler.PARAM_ROLE[prior.parameter]]
    for a in args:
        value = arr(dist.parameters[a])
        assert value.dtype == backend.np_float_dtype
        assert value.shape == (() if n is None else (n,))  # sigma is scalar for national data


def test_meridian_default_family_table_matches_meridian():
    from meridian.model.prior_distribution import PriorDistribution

    defaults = PriorDistribution()
    tfd_names = {fam: cls for fam, (cls, _) in compiler.FAMILY_TFD.items()}
    for param, family in compiler.MERIDIAN_DEFAULT_FAMILY.items():
        actual = type(getattr(defaults, param)).__name__
        if family is None:
            assert actual not in tfd_names.values(), param
        else:
            assert actual == tfd_names[family], param


def test_default_entry_fills_unset_variables(pkg):
    cfg = make_cfg(pkg, priors=[lognormal("roi_m", 0.5, 0.4), lognormal("roi_m", 1.0, 0.2, variable="var_m1")])
    data, ms = spec_for(cfg, pkg)
    names = compiler.name_to_variable(cfg, pkg)
    expect = {"var_m0": (0.5, 0.4), "var_m1": (1.0, 0.2), "var_m2": (0.5, 0.4)}
    order = [names[c] for c in data.media_channel.values]
    assert arr(ms.prior.roi_m.loc).tolist() == pytest.approx([expect[v][0] for v in order])
    assert arr(ms.prior.roi_m.scale).tolist() == pytest.approx([expect[v][1] for v in order])


def test_partial_priors_with_meridian_family_fill_meridian_defaults(pkg):
    cfg = make_cfg(pkg, priors=[lognormal("roi_m", 1.0, 0.2, variable="var_m2")])
    assert compiler.validate_config(cfg, pkg) == []
    data, ms = spec_for(cfg, pkg)
    names = compiler.name_to_variable(cfg, pkg)
    order = [names[c] for c in data.media_channel.values]
    loc = dict(zip(order, arr(ms.prior.roi_m.loc).tolist()))
    scale = dict(zip(order, arr(ms.prior.roi_m.scale).tolist()))
    assert loc == pytest.approx({"var_m0": 0.2, "var_m1": 0.2, "var_m2": 1.0})  # LogNormal(0.2, 0.9) default
    assert scale == pytest.approx({"var_m0": 0.9, "var_m1": 0.9, "var_m2": 0.2})


def test_partial_priors_with_other_family_need_default_entry(pkg):
    tn = ParamPrior(parameter="roi_m", variable="var_m0", family="truncated_normal",
                    loc=2.0, scale=0.9, low=0.0, high=50.0)
    cfg = make_cfg(pkg, priors=[tn])
    errors = compiler.validate_config(cfg, pkg)
    assert len(errors) == 1 and "roi_m" in errors[0] and "default entry" in errors[0]
    with pytest.raises(ValueError, match="roi_m"):
        compiler.build_input_data(cfg, pkg)
    # Covering every variable (or adding a default) makes it valid.
    full = [tn.model_copy(update={"variable": v}) for v in ("var_m0", "var_m1", "var_m2")]
    assert compiler.validate_config(make_cfg(pkg, priors=full), pkg) == []
    with_default = [tn, tn.model_copy(update={"variable": None})]
    assert compiler.validate_config(make_cfg(pkg, priors=with_default), pkg) == []


def test_unset_parameters_keep_meridian_defaults(pkg):
    from meridian.model.prior_distribution import PriorDistribution, distributions_are_equal

    _, ms = spec_for(make_cfg(pkg), pkg)
    defaults = PriorDistribution()
    for param in compiler.MERIDIAN_DEFAULT_FAMILY:
        assert distributions_are_equal(getattr(ms.prior, param), getattr(defaults, param)), param


def test_build_model_spec_needs_pkg_for_variable_priors(pkg):
    cfg = make_cfg(pkg, priors=[lognormal("roi_m", 1.0, variable="var_m0")])
    data = compiler.build_input_data(cfg, pkg)
    with pytest.raises(ValueError, match="pkg"):
        compiler.build_model_spec(cfg, data)


# --- validation ------------------------------------------------------------------------------

def test_valid_default_config(pkg):
    assert compiler.validate_config(make_cfg(pkg), pkg) == []


@pytest.mark.parametrize("kw,needle", [
    (dict(media=["var_m0", "var_m1"], non_media_treatments=["var_m2"]), "cannot be used as non_media"),
    (dict(controls=["var_units"]), "cannot be used as control"),
    (dict(kpi="var_price", revenue_per_kpi=None), "cannot be used as kpi"),
    (dict(revenue_per_kpi="var_volume", kpi="var_n0", non_media_treatments=["var_n1"]), "cannot be used as"),
    (dict(media=["var_m0", "var_nope"]), "unknown variable 'var_nope'"),
    (dict(media=[]), "at least one media"),
    (dict(time_effect=TimeEffect(mode="n_knots", n_knots=104)), "n_knots (104) must be < n_times (104)"),
    (dict(time_effect=TimeEffect(mode="knot_list", knot_locations=[0, 50, 104])), "knot_locations"),
    (dict(holdout=Holdout(mode="last_n_weeks", n_weeks=8)), "AKS sees holdout weeks"),
    (dict(holdout=Holdout(mode="last_n_weeks", n_weeks=35), time_effect=TimeEffect(mode="n_knots", n_knots=10)),
     "n_times // 3"),
    (dict(priors=[lognormal("roi_m", 1.0, variable="var_n0")]), "roi_m applies to media variables"),
    (dict(priors=[ParamPrior(parameter="gamma_c", variable="var_m0", family="normal", loc=0, scale=1)]),
     "gamma_c applies to control variables"),
    (dict(priors=[lognormal("contribution_n", -1.0, variable="var_c0")]), "contribution_n applies to non_media"),
    (dict(priors=[lognormal("roi_m", 1.0, variable="var_ghost")]), "unknown variable 'var_ghost'"),
    (dict(priors=[ParamPrior(parameter="sigma", variable="var_m0", family="half_normal", scale=1)]), "scalar"),
    (dict(package_id="pkg_other"), "config is for package"),
])
def test_validation_errors(pkg, kw, needle):
    errors = compiler.validate_config(make_cfg(pkg, **kw), pkg)
    assert any(needle in e for e in errors), errors


def test_validation_accepts_boundaries(pkg):
    ok = [dict(time_effect=TimeEffect(mode="n_knots", n_knots=103)),
          dict(time_effect=TimeEffect(mode="knot_list", knot_locations=[0, 103])),
          dict(holdout=Holdout(mode="last_n_weeks", n_weeks=34), time_effect=TimeEffect(mode="n_knots", n_knots=5))]
    for kw in ok:
        assert compiler.validate_config(make_cfg(pkg, **kw), pkg) == [], kw


def test_duplicate_names_rejected(pkg):
    pkg.var("var_n0").name = "TV"
    errors = compiler.validate_config(make_cfg(pkg), pkg)
    assert any("unique" in e and "TV" in e for e in errors)


def test_config_warnings(tmp_path):
    pkg = make_synthetic_package(tmp_path, with_rpk=False)
    cfg = make_cfg(pkg, media_prior_type="mroi", priors=[
        lognormal("roi_m", 1.0), lognormal("mroi_m", 0.0),
        ParamPrior(parameter="slope_m", family="lognormal", loc=0.7, scale=0.4)])
    warns = " | ".join(compiler.config_warnings(cfg, pkg))
    assert "slope_m prior is not deterministic" in warns
    assert "roi_m priors are ignored when media_prior_type is 'mroi'" in warns
    assert "KPI units per currency unit" in warns
    assert "mroi_m priors are ignored" not in warns


# --- InputData / ModelSpec -----------------------------------------------------------------------

def test_input_data_national_with_rpk(pkg):
    data = compiler.build_input_data(make_cfg(pkg), pkg)
    assert data.geo.values.tolist() == ["national_geo"]
    assert data.kpi.shape == (1, 104)
    assert data.revenue_per_kpi is not None
    assert list(data.media_channel.values) == ["TV", "Search", "Display"]
    assert not np.allclose(data.media.values, data.media_spend.values)


def test_input_data_without_rpk(tmp_path):
    pkg = make_synthetic_package(tmp_path, with_rpk=False, n_non_media=0, n_controls=0)
    data, ms = spec_for(make_cfg(pkg), pkg)
    assert data.revenue_per_kpi is None
    assert data.non_media_channel is None and data.control_variable is None
    assert ms.non_media_baseline_values is None


def test_media_input_spend_uses_spend_as_media(pkg):
    data = compiler.build_input_data(make_cfg(pkg, media_input="spend"), pkg)
    assert np.allclose(data.media.values, data.media_spend.values)


def test_holdout_id_is_national_shape(pkg):
    cfg = make_cfg(pkg, holdout=Holdout(mode="last_n_weeks", n_weeks=8),
                   time_effect=TimeEffect(mode="n_knots", n_knots=10))
    _, ms = spec_for(cfg, pkg)
    assert ms.holdout_id.shape == (104,)
    assert ms.holdout_id[-8:].all() and not ms.holdout_id[:-8].any()


@pytest.mark.parametrize("te,aks,knots", [
    (TimeEffect(), True, None),
    (TimeEffect(mode="n_knots", n_knots=10), False, 10),
    (TimeEffect(mode="knot_list", knot_locations=[0, 52, 103]), False, [0, 52, 103]),
])
def test_time_effect_maps_to_spec(pkg, te, aks, knots):
    _, ms = spec_for(make_cfg(pkg, time_effect=te), pkg)
    assert ms.enable_aks is aks and ms.knots == knots


def test_spec_fields(pkg):
    cfg = make_cfg(pkg, max_lag=4, adstock_decay="binomial", hill_before_adstock=True, non_media_baseline="max",
                   media_prior_type="contribution", non_media_treatments_prior_type="coefficient")
    _, ms = spec_for(cfg, pkg)
    assert ms.max_lag == 4 and ms.adstock_decay_spec == "binomial" and ms.hill_before_adstock
    assert ms.non_media_baseline_values == ["max", "max"]
    assert ms.media_prior_type == "contribution" and ms.non_media_treatments_prior_type == "coefficient"
    assert ms.holdout_id is None


# --- stage-0 ----------------------------------------------------------------------------------

def test_stage0_reports_validation_errors_without_building(pkg):
    report = compiler.stage0(make_cfg(pkg, media=["var_nope"]), pkg)
    assert not report.ok and any("var_nope" in e for e in report.errors)
    assert "build" not in report.timings and "total" in report.timings


def test_stage0_reports_build_errors(pkg):
    bad = ParamPrior(parameter="ec_m", family="truncated_normal", loc=0.5, scale=0.5, low=-1.0, high=5.0)
    report = compiler.stage0(make_cfg(pkg, priors=[bad]), pkg)
    assert not report.ok and any(e.startswith("build failed") and "ec_m" in e for e in report.errors)


@pytest.mark.slow
def test_stage0_on_synthetic_package(pkg):
    cfg = make_cfg(pkg, priors=[lognormal("roi_m", 1.0, 0.3, variable="var_m0")])
    report = compiler.stage0(cfg, pkg, n_prior_draws=100)
    assert report.ok, (report.errors, report.eda)
    assert report.config_id.startswith("cfg_")
    assert (report.n_times, report.n_media, report.n_non_media, report.n_controls) == (104, 3, 2, 1)
    assert report.knot_locations and all(0 <= k < 104 for k in report.knot_locations)
    assert {f.check for f in report.eda} >= {"KPI_INVARIABILITY", "MULTICOLLINEARITY", "PAIRWISE_CORRELATION"}
    assert [(c.channel, c.variable) for c in report.prior_channels] == [
        ("TV", "var_m0"), ("Search", "var_m1"), ("Display", "var_m2")]
    for c in report.prior_channels:
        assert 0 < c.roas_lo < c.roas_mean < c.roas_hi
        assert c.pct_of_outcome_mean is not None and c.pct_of_outcome_mean > 0
    # var_m0's LogNormal(1.0, 0.3) prior has mean exp(1.045) ~ 2.84.
    assert report.prior_channels[0].roas_mean == pytest.approx(2.84, rel=0.15)
    assert report.prior_media_pct_mean == pytest.approx(sum(c.pct_of_outcome_mean for c in report.prior_channels))
    assert 0.0 <= report.prior_negative_baseline_probability <= 1.0
    for step in ("validate", "build", "construct", "eda", "knots", "sample_prior", "prior_analysis", "total"):
        assert report.timings[step] >= 0
    assert not any("must be deterministically zero" in w for w in report.warnings)


@pytest.mark.slow
def test_stage0_knot_list_with_holdout(pkg):
    cfg = make_cfg(pkg, holdout=Holdout(mode="last_n_weeks", n_weeks=8),
                   time_effect=TimeEffect(mode="knot_list", knot_locations=[0, 30, 60, 95]))
    report = compiler.stage0(cfg, pkg, n_prior_draws=50)
    assert report.ok, report.errors
    assert report.knot_locations == [0, 30, 60, 95]
