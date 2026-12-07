"""S3 core (no store, no Meridian): expectation models, checks, envelope, prior sources."""
import math

import pytest
from pydantic import ValidationError

from meridian_app.core import business, priors
from meridian_app.core.business import (CompanyDefaults, Expectation, PriorEnvelope, TaxonomyEntry,
                                        describe, effective_types)
from meridian_app.core.config import ParamPrior
from meridian_app.core.datapkg import VariableDef
from meridian_app.core.expectations import (VarInfo, evaluate, evidence_from_scorecard,
                                            evidence_from_stage0)
from meridian_app.core.priors import PriorContext, VariableContext


# ------------------------------------------------------------------ expectation model

def test_expectation_validation_and_defaults():
    e = Expectation(type="roas_range", target="tv", low=1.5, high=4)
    assert e.target_kind == "variable"  # omitted kind: the type's default
    assert Expectation(type="mroas_floor", low=0).target_kind == "all_media"
    assert Expectation(type="fit_target", metric="r2", low=0.8).target is None
    for bad in (dict(type="roas_range", target="tv"),  # no bounds
                dict(type="roas_range", target_kind="variable"),  # no target
                dict(type="contribution_band", target_kind="group", target="tv", low=1),
                dict(type="roas_range", target="tv", low=4, high=1),
                dict(type="coef_sign", target="price"),
                dict(type="fit_target", metric="mape", low=5),
                dict(type="roas_order", target="tv"),
                dict(type="fit_target", target_kind="variable", target="x", metric="r2", low=1)):
        with pytest.raises(ValidationError):
            Expectation(**bad)
    o = Expectation(type="roas_order", target_kind="channel_type", target="linear_tv", other="display")
    assert o.other_kind == "variable"


def test_describe_labels():
    assert describe(Expectation(type="roas_range", target_kind="channel_type", target="linear_tv",
                                low=1.5, high=4)) == "ROAS of channel type linear_tv 1.5–4"
    assert describe(Expectation(type="contribution_band", target_kind="group", target="baseline",
                                low=50, high=85)) == "contribution of baseline 50%–85%"
    assert describe(Expectation(type="fit_target", metric="mape", high=10)) == "MAPE (all) ≤ 10%"


def test_company_defaults_are_tagged_and_cover_the_plan_targets():
    d = CompanyDefaults()
    assert all(e.source == "company_default" for e in d.expectations)
    types = {(e.type, e.metric or e.target) for e in d.expectations}
    assert {("fit_target", "r2"), ("fit_target", "mape"), ("contribution_band", "baseline"),
            ("coef_sign", "price"), ("convergence_target", None), ("mroas_floor", None)} <= types
    price = next(e for e in d.expectations if e.type == "coef_sign")
    assert price.severity == "hard" and price.sign == "negative"
    assert d.envelope == PriorEnvelope(mean_pct=25, sd_ratio_min=0.5, sd_ratio_max=2)
    raw = d.model_dump(mode="json")
    raw["expectations"][0]["source"] = "user"
    assert CompanyDefaults.model_validate(raw).expectations[0].source == "company_default"


def test_company_defaults_roundtrip(tmp_path):
    path = tmp_path / "company_defaults.json"
    assert business.load_company_defaults(path) == CompanyDefaults()  # missing file: built-ins
    d = CompanyDefaults(envelope=PriorEnvelope(mean_pct=10))
    business.save_company_defaults(path, d)
    assert business.load_company_defaults(path).envelope.mean_pct == 10


def test_effective_types_variable_beats_driver_beats_dictionary():
    d = [VariableDef(id="a", name="A", role="media", driver="TV", channel_type="other"),
         VariableDef(id="b", name="B", role="media", driver="TV", channel_type="other"),
         VariableDef(id="c", name="C", role="media", channel_type="display")]
    eff = effective_types(d, [TaxonomyEntry(key="TV", channel_type="linear_tv"),
                              TaxonomyEntry(key="b", channel_type="ott"),
                              TaxonomyEntry(key="c", channel_type="")])
    assert eff == {"a": "linear_tv", "b": "ott", "c": "display"}


# ----------------------------------------------------------------------------- checks

VARS = [VarInfo(id="tv", name="TV", role="media", driver="LINEAR TV", channel_type="linear_tv"),
        VarInfo(id="disp", name="Display", role="media", driver="DISPLAY", channel_type="display"),
        VarInfo(id="price", name="Price", role="non_media", channel_type="price"),
        VarInfo(id="tpr", name="TPR", role="non_media", channel_type="promo"),
        VarInfo(id="acv", name="ACV", role="control", channel_type="distribution")]

SCORECARD = {
    "outcome": "revenue",
    "fit": [{"eval_set": "all", "r2": 0.97, "mape": 0.04, "wmape": 0.035}],
    "convergence": {"max_rhat": 1.25},
    "channels": [
        {"channel": "TV", "variable": "tv", "spend": 100.0, "incremental_outcome": 250.0, "roas": 2.5,
         "roas_lo": 1.0, "roas_hi": 4.0, "mroas": 1.2, "pct_of_outcome": 3.0},
        {"channel": "Display", "variable": "disp", "spend": 50.0, "incremental_outcome": 150.0, "roas": 3.0,
         "roas_lo": 0.5, "roas_hi": 6.0, "mroas": -0.1, "pct_of_outcome": 1.5}],
    "non_media": [{"name": "Price", "variable": "price", "pct_of_outcome": -4.0, "pct_lo": -6, "pct_hi": -2,
                   "coefficient": -0.3},
                  {"name": "TPR", "variable": "tpr", "pct_of_outcome": 9.0, "pct_lo": 7, "pct_hi": 11,
                   "coefficient": 0.5}],
    "contributions": {"baseline_pct": 88.0, "media_pct": 4.5, "non_media_pct": 5.0},
}

STAGE0 = {
    "config_id": "cfg_x", "ok": True,
    "prior_channels": [
        {"channel": "TV", "variable": "tv", "roas_mean": 1.8, "roas_lo": 0.3, "roas_hi": 5.2,
         "pct_of_outcome_mean": 6.0, "spend": 100.0, "incremental_mean": 180.0},
        {"channel": "Display", "variable": "disp", "roas_mean": 1.8, "roas_lo": 0.3, "roas_hi": 5.2,
         "pct_of_outcome_mean": 3.0, "spend": 50.0, "incremental_mean": 90.0}],
    "prior_non_media": [{"name": "Price", "variable": "price", "pct_mean": 0.2, "pct_lo": -15, "pct_hi": 15,
                         "prob_positive": 0.52},
                        {"name": "TPR", "variable": "tpr", "pct_mean": 1.0, "pct_lo": -14, "pct_hi": 16,
                         "prob_positive": 0.6}],
    "prior_media_pct_mean": 9.0, "prior_non_media_pct_mean": 1.2, "prior_baseline_pct_mean": 89.8,
}

EXPS = [
    (1, Expectation(type="roas_range", target_kind="channel_type", target="linear_tv", low=1.5, high=4)),
    (2, Expectation(type="roas_order", target_kind="variable", target="tv", other="disp")),
    (3, Expectation(type="contribution_band", target_kind="group", target="baseline", low=50, high=85)),
    (4, Expectation(type="coef_sign", target_kind="channel_type", target="price", sign="negative",
                    severity="hard")),
    (5, Expectation(type="mroas_floor", low=0)),
    (6, Expectation(type="fit_target", metric="mape", high=10)),
    (7, Expectation(type="convergence_target", high=1.1)),
    (8, Expectation(type="contribution_band", target_kind="group", target="promo_price", low=2, high=10)),
    (9, Expectation(type="roas_range", target_kind="driver", target="radio", low=1)),
    (10, Expectation(type="contribution_band", target_kind="variable", target="tv", low=2, high=5)),
]


def by_id(rep, eid):
    return [c for c in rep.checks if c.expectation_id == eid]


def test_posterior_checks():
    rep = evaluate(EXPS, evidence_from_scorecard(SCORECARD), VARS)
    assert rep.basis == "posterior"
    assert [c.status for c in by_id(rep, 1)] == ["pass"] and by_id(rep, 1)[0].lo == 1.0
    order = by_id(rep, 2)[0]
    assert order.status == "fail" and order.value == pytest.approx(2.5)  # TV 2.5 < Display 3.0
    assert by_id(rep, 3)[0].status == "fail" and by_id(rep, 3)[0].value == 88.0
    assert by_id(rep, 4)[0].status == "pass" and by_id(rep, 4)[0].value == -0.3
    assert [(c.subject, c.status) for c in by_id(rep, 5)] == [("TV", "pass"), ("Display", "fail")]
    assert by_id(rep, 6)[0].status == "pass" and by_id(rep, 6)[0].value == pytest.approx(4.0)  # percent
    assert by_id(rep, 7)[0].status == "fail"
    promo = by_id(rep, 8)[0]
    assert promo.status == "pass" and promo.value == pytest.approx(5.0)  # -4 + 9
    assert by_id(rep, 9)[0].status == "na"  # no RADIO driver in the model
    assert by_id(rep, 10)[0].status == "pass" and by_id(rep, 10)[0].value == 3.0
    assert rep.hard_fail == 0 and rep.n_fail == 4 and rep.n_na == 1


def test_prior_checks():
    rep = evaluate(EXPS, evidence_from_stage0(STAGE0), VARS)
    tv = by_id(rep, 1)[0]
    assert tv.status == "pass" and tv.overlap is True  # mean 1.8 in 1.5-4
    order = by_id(rep, 2)[0]
    assert order.status == "fail"  # equal aggregate ROAS: not strictly greater
    base = by_id(rep, 3)[0]
    assert base.status == "fail" and base.value == pytest.approx(89.8)
    price = by_id(rep, 4)[0]
    assert price.status == "fail" and price.value == pytest.approx(0.48) and rep.hard_fail == 1
    for eid in (5, 6, 7):  # need a posterior
        assert {c.status for c in by_id(rep, eid)} == {"na"}
    assert by_id(rep, 10)[0].value == 6.0 and by_id(rep, 10)[0].status == "fail"


# ---------------------------------------------------------------------------- priors

def test_lognormal_from_interval_roundtrip():
    mu, sigma = priors.lognormal_from_interval(0.5, 4.0)
    lo, hi = priors.lognormal_interval(mu, sigma)
    assert lo == pytest.approx(0.5) and hi == pytest.approx(4.0)
    assert math.exp(mu) == pytest.approx(math.sqrt(2.0))  # median = geometric centre
    with pytest.raises(ValueError):
        priors.lognormal_from_interval(2, 1)
    assert priors.band_interval(1.5, None) == (1.5, 4.5)
    assert priors.band_interval(None, 3) == (1.0, 3)
    assert priors.band_interval(0, 3) == (1.0, 3)  # a 0 floor is no floor for a LogNormal


def test_contribution_item_signs_and_baseline_flip():
    neg = priors.contribution_item("p", "negative", source="user", rationale="")
    assert (neg.loc, neg.low, neg.high) == (0.0, -1.0, 0.0)
    pos = priors.contribution_item("t", "positive", abs_pct=2.0, abs_lo=0.5, abs_hi=6, source="llm", rationale="")
    assert pos.loc == pytest.approx(0.02) and pos.low == 0.0 and pos.scale == pytest.approx(0.055 / 3.29, rel=1e-3)
    assert priors.contribution_sign("negative", "min") == "negative"
    assert priors.contribution_sign("negative", "max") == "positive"
    assert priors.contribution_sign("either", "max") == "either"


def lp(mean, sd, var="tv", **kw):
    return ParamPrior.lognormal("roi_m", mean, sd, variable=var, **kw)


def test_envelope_rules():
    env = PriorEnvelope()
    base = [lp(2.0, 1.0), ParamPrior(parameter="contribution_n", variable="price", family="truncated_normal",
                                     loc=-0.02, scale=0.01, low=-1, high=0)]
    assert priors.envelope_violations(base, base, env) == []
    assert priors.envelope_violations(base, [lp(2.4, 1.2), base[1]], env) == []  # +20% mean, x1.2 sd
    v = priors.envelope_violations(base, [lp(2.6, 1.0), base[1]], env)
    assert len(v) == 1 and "mean" in v[0]
    assert "sd" in priors.envelope_violations(base, [lp(2.0, 2.5), base[1]], env)[0]
    flipped = base[1].model_copy(update={"low": 0.0, "high": 1.0, "loc": 0.02})
    assert "truncation" in priors.envelope_violations(base, [base[0], flipped], env)[0]
    assert "removing" in priors.envelope_violations(base, [base[0]], env)[0]
    new_var = priors.envelope_violations(base, [*base, lp(1.0, 0.5, var="search")], env)
    assert new_var == ["roi_m[search]: no approved prior to compare with"]
    # a per-variable prior is compared with the approved default for all variables
    default = [lp(2.0, 1.0, var=None)]
    assert priors.envelope_violations(default, [*default, lp(2.2, 1.0, var="search")], env) == []
    normal = ParamPrior(parameter="gamma_c", family="normal", loc=0.0, scale=1.0)
    near0 = normal.model_copy(update={"loc": 0.2})  # base mean 0: compared with the base sd
    assert priors.envelope_violations([normal], [near0], env) == []
    assert priors.envelope_violations([normal], [normal.model_copy(update={"loc": 0.3})], env)


def context(**kw) -> PriorContext:
    variables = [VariableContext(id="tv", name="TV", role="media", driver="LINEAR TV", channel_type="linear_tv",
                                 spend=100.0, spend_share_pct=66.7, active_weeks=40),
                 VariableContext(id="disp", name="Display", role="media", channel_type="display", spend=50.0),
                 VariableContext(id="price", name="Price", role="non_media", channel_type="price",
                                 mean=3.0, min=2.5, max=3.5),
                 VariableContext(id="tpr", name="TPR", role="non_media", channel_type="promo")]
    return PriorContext(**{**dict(config_id="cfg_x", media_prior_type="roi", non_media_prior_type="contribution",
                                  non_media_baseline="min", kpi="Volume", kpi_unit="lbs",
                                  outcome_unit="revenue ($)", n_weeks=104, total_outcome=1e6,
                                  total_media_spend=150.0, variables=variables), **kw})


def test_expectations_source_maps_bands_and_signs():
    ctx = context(expectations=[
        (1, Expectation(type="roas_range", target_kind="channel_type", target="linear_tv", low=1.5, high=4,
                        source="user", statement="TV ROAS 1.5-4")),
        (2, Expectation(type="roas_range", target_kind="variable", target="tv", low=2, high=3, source="brief")),
        (3, Expectation(type="coef_sign", target_kind="channel_type", target="price", sign="negative",
                        source="company_default", severity="hard"))])
    items, summary = priors.ExpectationsPriorSource().propose(ctx)
    by = {(i.parameter, i.variable): i for i in items}
    tv = by[("roi_m", "tv")]
    assert tv.lo90 == pytest.approx(2) and tv.hi90 == pytest.approx(3)  # the variable band beats the type band
    assert tv.source == "brief" and "expectation #2" in tv.rationale and tv.confidence == "high"
    price = by[("contribution_n", "price")]
    assert (price.low, price.high, price.source) == (-1.0, 0.0, "company_default")
    assert ("roi_m", "disp") not in by and "1 ROI priors" in summary


def test_precedence_user_priors_and_binding_expectations_win():
    user_prior = lp(5.0, 1.0, var="disp", source="user")
    ctx = context(existing_priors=[user_prior], expectations=[
        (1, Expectation(type="roas_range", target_kind="variable", target="tv", low=1.5, high=4, source="user")),
        (2, Expectation(type="roas_range", target_kind="variable", target="disp", low=9, high=10, source="llm")),
        (3, Expectation(type="coef_sign", target_kind="channel_type", target="price", sign="negative",
                        source="company_default", severity="hard"))])
    data = priors.fake_llm_response(ctx)
    items, summary, notes = priors.propose_from_llm_data(ctx, data)
    by = {(i.parameter, i.variable): i for i in items}
    assert ("roi_m", "disp") not in by and any("kept your prior" in n for n in notes)
    assert by[("roi_m", "tv")].lo90 == pytest.approx(1.5)  # user band replaced the LLM's
    assert by[("contribution_n", "price")].high == 0.0
    assert by[("contribution_n", "tpr")].low == 0.0  # fake: promo positive
    assert summary.startswith("Offline fake")


def test_llm_rows_are_validated():
    ctx = context()
    items, notes = priors.items_from_llm(ctx, {"media": [
        {"variable": "tv", "roas_low": 1, "roas_high": 3, "confidence": "high", "rationale": "x"},
        {"variable": "TV", "roas_low": 3, "roas_high": 1, "confidence": "high", "rationale": "x"},
        {"variable": "radio", "roas_low": 1, "roas_high": 2}], "non_media": [
        {"variable": "Price", "effect_sign": "negative", "confidence": "bogus", "rationale": "x"}]})
    assert [(i.parameter, i.variable) for i in items] == [("roi_m", "tv"), ("contribution_n", "price")]
    assert items[1].confidence == "medium" and len(notes) == 2
    coef = context(non_media_prior_type="coefficient")
    items, notes = priors.items_from_llm(coef, {"media": [], "non_media": [{"variable": "price",
                                                                             "effect_sign": "negative"}]})
    assert items == [] and "coefficient priors" in notes[0]


def test_llm_prompt_mentions_everything_the_model_needs():
    ctx = context(brief=business.ClientBrief(client="Example org", category="consumer goods"),
                  brief_status="approved", instructions="TV is the hero channel",
                  expectations=[(4, Expectation(type="roas_range", target="tv", low=1, high=3))])
    text = priors.llm_user_prompt(ctx)
    for needle in ("revenue ($)", "consumer goods", "#4", "tv | TV | linear_tv", "TV is the hero",
                   "price | Price | price", "submit_prior_proposal"):
        assert needle in text, needle


def test_parse_json_text():
    from meridian_app.agents.llm_json import LLMOutputError, parse_json_text
    assert parse_json_text('Here:\n```json\n{"a": {"b": "}"}, "c": 1}\n```') == {"a": {"b": "}"}, "c": 1}
    with pytest.raises(LLMOutputError):
        parse_json_text("no json")


def test_truncated_normal_stats():
    mean, sd, lo, hi = priors.truncated_normal_stats(0.0, 0.1, -1.0, 0.0)
    assert mean == pytest.approx(-0.1 * math.sqrt(2 / math.pi), rel=1e-6)  # half-normal mean
    assert lo == pytest.approx(-0.1 * 1.959964, rel=1e-4) and hi == pytest.approx(-0.1 * 0.062707, rel=1e-3)
    p = ParamPrior(parameter="contribution_n", family="truncated_normal", loc=0.0, scale=0.1, low=-1, high=0)
    assert priors.natural_stats(p)[0] == pytest.approx(mean)
    wide = priors.truncated_normal_stats(2.0, 0.5, -10, 10)  # truncation far away: plain normal
    assert wide[0] == pytest.approx(2.0) and wide[1] == pytest.approx(0.5, rel=1e-6)
    assert priors.truncated_normal_stats(5.0, 0.01, 0.0, 1.0)[0] == 1.0  # no mass inside: the bound


def test_budget_note_flags_baseline_outside_band():
    ctx = context(total_outcome=10_000.0, expectations=[
        (3, Expectation(type="contribution_band", target_kind="group", target="baseline", low=70, high=85,
                        statement="baseline 70-85%"))])
    items = [priors.roi_item("tv", 1.0, 3.0, source="llm", rationale=""),
             priors.contribution_item("tpr", "positive", abs_pct=30, abs_lo=25, abs_hi=35, source="llm",
                                      rationale="")]
    shares = priors.implied_shares(ctx, items)
    tv_mean = items[0].mean
    disp_default = math.exp(0.2 + 0.9 ** 2 / 2)  # Display keeps Meridian's default ROI prior
    assert shares["media"] == pytest.approx((tv_mean * 100 + disp_default * 50) / 100)
    assert shares["non_media"] == pytest.approx(30, abs=0.1)  # price keeps the symmetric default: 0
    note = priors.budget_note(ctx, items)
    assert "baseline 67%" in note and "Outside expectation #3 baseline 70-85%" in note
    smaller = priors.contribution_item("tpr", "positive", abs_pct=20, abs_lo=15, abs_hi=25, source="llm",
                                       rationale="")
    ok = priors.budget_note(ctx, [items[0], smaller])
    assert "baseline 77%" in ok and "Outside" not in ok
    assert priors.implied_shares(context(total_outcome=None), items) is None
