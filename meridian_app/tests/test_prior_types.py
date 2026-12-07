"""A prior for an unused parameter type must not block a config; actions explain the mismatch."""
from meridian_app.core import compiler
from meridian_app.core.config import ModelConfig, ParamPrior
from meridian_app.tests.helpers import make_synthetic_package
from meridian_app.tests.test_api import act, client, config, project  # noqa: F401  (fixtures)


def _cfg(pkg, **kw) -> ModelConfig:
    body = dict(package_id=pkg.meta.id, kpi="var_volume", revenue_per_kpi="var_price",
                media=[v.id for v in pkg.by_role("media")],
                non_media_treatments=[v.id for v in pkg.by_role("non_media")],
                controls=[v.id for v in pkg.by_role("control")])
    body.update(kw)
    return ModelConfig(**body)


def _gamma(variable, loc=-0.15) -> ParamPrior:
    return ParamPrior(parameter="gamma_n", variable=variable, family="truncated_normal", loc=loc, scale=0.1,
                      low=-1.0, high=0.0)


def test_unused_prior_kind_does_not_block_the_config(tmp_path):
    pkg = make_synthetic_package(tmp_path)
    nm = [v.id for v in pkg.by_role("non_media")]
    cfg = _cfg(pkg, priors=[_gamma(nm[0])])  # contribution priors (default): gamma_n is unused
    assert compiler.unused_prior_params(cfg) == {"gamma_n"}
    assert compiler.used_prior_param(cfg, "gamma_n") == "contribution_n"
    assert compiler.validate_config(cfg, pkg) == []  # was: "gamma_n: no prior for ... and no default entry"
    warn = compiler.config_warnings(cfg, pkg)
    assert any(w.startswith("gamma_n priors are ignored when non_media_treatments_prior_type is 'contribution'")
               and "set contribution_n instead" in w for w in warn)
    spec = compiler.build_model_spec(cfg, compiler.build_input_data(cfg, pkg), pkg=pkg)  # builds without it
    assert spec.non_media_treatments_prior_type == "contribution"
    coef = _cfg(pkg, non_media_treatments_prior_type="coefficient", priors=[_gamma(nm[0])])
    assert compiler.unused_prior_params(coef) == set()
    assert any("gamma_n: no prior for" in e for e in compiler.validate_config(coef, pkg))  # used: still checked


def test_media_and_organic_prior_kinds():
    cfg = ModelConfig(package_id="p", kpi="k", media=["m"], media_prior_type="roi")
    assert compiler.used_prior_param(cfg, "beta_m") == "roi_m"
    assert compiler.used_prior_param(cfg, "roi_m") is None
    assert compiler.used_prior_param(cfg, "beta_om") == "contribution_om"
    assert compiler.used_prior_param(cfg, "ec_m") is None  # not a prior-type parameter


def test_set_priors_refuses_an_unused_kind(client, project, config):  # noqa: F811
    r = client.post(f"/api/projects/{project.id}/actions/set_priors", json={
        "config_id": config["id"], "priors": [_gamma("tpr").model_dump()]})
    assert r.status_code == 400, r.text
    msg = r.json()["detail"]
    assert "gamma_n is not used by this config" in msg and "set contribution_n instead" in msg and "0.05 = 5%" in msg
    ok = act(client, "set_priors", project.id, config_id=config["id"], priors=[ParamPrior(
        parameter="contribution_n", variable="tpr", family="truncated_normal", loc=0.05, scale=0.02,
        low=0.0, high=1.0).model_dump()])
    assert [p["parameter"] for p in ok["body"]["priors"]] == ["contribution_n"]


def test_excluded_without_a_reason_is_flagged(tmp_path):
    from meridian_app.core import datapkg
    pkg = make_synthetic_package(tmp_path)
    nm = pkg.by_role("non_media")[0]
    dic = [v.model_copy(update={"role": "excluded", "excluded_reason": ""}) if v.id == nm.id else v
           for v in pkg.dictionary]
    issues = datapkg.validate(pkg.frame(), dic).issues
    hit = [i for i in issues if i.code == "excluded_without_reason"]
    assert [(i.variable, i.severity) for i in hit] == [(nm.id, "warning")]
    dic = [v.model_copy(update={"excluded_reason": "duplicate of x"}) if v.id == nm.id else v for v in dic]
    assert not any(i.code == "excluded_without_reason" for i in datapkg.validate(pkg.frame(), dic).issues)


def test_held_by_prior_measure_and_warning():
    import numpy as np
    from meridian_app.core.scorecard import ChannelResult, PriorShift, Scorecard, _beyond_prior, \
        held_by_prior_warnings
    rng = np.random.default_rng(0)
    prior = np.exp(rng.normal(0.58, 0.49, 4000))  # median ~1.8, 90% ~0.8-4.0 (rehearsal TV prior)
    pinned = np.exp(rng.normal(0.0, 0.35, 4000))  # data pulling it down (about 26% below the prior range)
    agree = np.exp(rng.normal(0.58, 0.25, 4000))
    e = _beyond_prior(prior, pinned)
    assert e["beyond_side"] == "below" and e["beyond"] > 0.15 and 0.7 < e["prior_lo"] < 0.9
    assert _beyond_prior(prior, agree)["beyond"] < 0.05
    sc = Scorecard(outcome="revenue",
                   channels=[ChannelResult(channel="TV", spend=900.0), ChannelResult(channel="Tiny", spend=10.0),
                             ChannelResult(channel="Search", spend=90.0)],
                   prior_shift=[PriorShift(parameter="roi_m", variable="TV", **e),
                                PriorShift(parameter="roi_m", variable="Tiny", **e),  # < 2% of spend
                                PriorShift(parameter="roi_m", variable="Search", **_beyond_prior(prior, agree))])
    warns = held_by_prior_warnings(sc)
    assert len(warns) == 1 and warns[0].startswith("TV: ") and "pull it lower than the prior allows" in warns[0]
    # non-media treatments too (rehearsal 3: ACV fitted 1.6% against an 8% prior went unflagged)
    from meridian_app.core.scorecard import NonMediaResult
    sc = Scorecard(outcome="revenue",
                   non_media=[NonMediaResult(name="ACV", pct_of_outcome=1.6), NonMediaResult(name="Tiny", pct_of_outcome=0.4),
                              NonMediaResult(name="Price", pct_of_outcome=-5.8)],
                   prior_shift=[PriorShift(parameter="gamma_n", variable="ACV", **e),
                                PriorShift(parameter="gamma_n", variable="Tiny", **e),  # < 1% of the outcome
                                PriorShift(parameter="gamma_n", variable="Price", **_beyond_prior(prior, agree))])
    warns = held_by_prior_warnings(sc)
    assert len(warns) == 1 and warns[0].startswith("ACV (non-media, +1.6% of the outcome): ")
    assert "re-centre its contribution prior lower" in warns[0]


def test_price_driver_warnings(tmp_path):
    """Rehearsal 2: data prep kept a sales-derived average price next to the base price."""
    from meridian_app.core import datapkg
    from meridian_app.core.datapkg import VariableDef, price_driver_issues
    base = VariableDef(id="baseprice", name="Base Price", role="non_media", column="baseprice", channel_type="price")
    avg = VariableDef(id="price", name="Average Price", role="non_media", column="price", channel_type="price",
                      excluded_reason="Average price (dollars/units) computed from sales; kept as a driver")
    codes = [(c, v) for c, _, v in price_driver_issues([base, avg])]
    assert codes == [("multiple_price_drivers", None), ("sales_price_driver", "price")]
    split = [base.model_copy(update={"id": f"bp{i}", "name": f"Base Price Y{i}", "driver": "baseprice"}) for i in (1, 2)]
    assert price_driver_issues(split) == []  # year splits of one price are one driver
    assert price_driver_issues([base]) == []
    comp = VariableDef(id="comp_price", name="Competitor Price", role="control", column="cp")
    assert price_driver_issues([base, comp]) == []  # a competitor's price is its own driver
    untyped = VariableDef(id="avgprice", name="avg price", role="non_media", column="ap")
    assert [c for c, _, _ in price_driver_issues([base, untyped])] == ["multiple_price_drivers"]
    # in package validation, and only for variables that enter the model
    pkg = make_synthetic_package(tmp_path)
    col = pkg.by_role("non_media")[0].column
    dic = [*pkg.dictionary, base.model_copy(update={"column": col}), avg.model_copy(update={"column": col})]
    issues = datapkg.validate(pkg.frame(), dic).issues
    assert {"multiple_price_drivers", "sales_price_driver"} <= {i.code for i in issues}
    dic = [*pkg.dictionary, base.model_copy(update={"column": col}),
           avg.model_copy(update={"column": col, "role": "other"})]
    assert not {"multiple_price_drivers", "sales_price_driver"} & {i.code for i in datapkg.validate(pkg.frame(), dic).issues}
