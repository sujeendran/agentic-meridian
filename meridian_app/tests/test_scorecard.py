"""Scorecard tests. CPU only, no MCMC: the geo fixture's posterior is thinned, and
the national fixture gets a stand-in posterior made from its prior draws."""
import json
import math
from pathlib import Path

import pytest

from meridian_app.core.scorecard import Scorecard, compute_scorecard
from meridian_app.tests.conftest import GEO_FIXTURE_MODEL, NATIONAL_TINY_MODEL, require_geo_fixture

FAKE_SCORECARD = Path(__file__).parent / "fixtures" / "fake_scorecard.json"


def _load(path):
    from meridian.schema.serde import meridian_serde
    return meridian_serde.load_meridian(str(path))


@pytest.fixture(scope="module")
def geo_scorecard():
    require_geo_fixture()
    mmm = _load(GEO_FIXTURE_MODEL)
    mmm.posterior_thinning(n_draws=13, seed=0)  # 4 chains x 13 ≈ 50 draws
    return compute_scorecard(mmm, name_to_variable={"Channel0": "tv"})


@pytest.fixture(scope="module")
def national_mmm():
    return _load(NATIONAL_TINY_MODEL)


@pytest.fixture(scope="module")
def national_with_posterior(national_mmm):
    """Prior draws reshaped to 2 chains x 25 and attached as the posterior."""
    import xarray as xr
    pr = national_mmm.inference_data.prior
    halves = [pr.isel(chain=0, draw=slice(i * 25, (i + 1) * 25)).assign_coords(draw=range(25))
              for i in range(2)]
    national_mmm.inference_data.add_groups(posterior=xr.concat(halves, dim="chain").assign_coords(chain=[0, 1]))
    return national_mmm


@pytest.fixture(scope="module")
def national_scorecard(national_with_posterior):
    return compute_scorecard(national_with_posterior, name_to_variable={"price": "avg_price", "TV": "tv"})


@pytest.mark.slow
def test_prior_only_model_raises():
    with pytest.raises(ValueError, match="model has no posterior"):
        compute_scorecard(_load(NATIONAL_TINY_MODEL))


@pytest.mark.slow
def test_geo_fit_and_convergence(geo_scorecard):
    sc = geo_scorecard
    assert sc.warnings == []
    assert sc.outcome == "revenue"  # non_revenue KPI with revenue_per_kpi
    assert [f.eval_set for f in sc.fit] == ["all", "train", "test"]  # fixture has a holdout
    assert all(f.r2 is not None and 0 < f.mape < 1 for f in sc.fit)
    c = sc.convergence
    assert c.max_rhat == max(c.by_parameter.values())
    assert "roi_m" in c.by_parameter
    assert c.n_over_1_1 >= c.n_over_1_2
    assert c.converged == (c.max_rhat <= 1.2)
    assert sc.health.status in ("PASS", "REVIEW", "FAIL")
    assert sc.health.checks and sc.health.checks[0].name == "Convergence"
    assert sc.health.checks[0].message


@pytest.mark.slow
def test_geo_channels_and_contributions(geo_scorecard):
    sc = geo_scorecard
    assert [c.channel for c in sc.channels] == [f"Channel{i}" for i in range(5)]
    assert sc.channels[0].variable == "tv" and sc.channels[1].variable is None
    for c in sc.channels:
        assert c.spend > 0
        assert c.roas_lo <= c.roas <= c.roas_hi
        assert c.incremental_outcome_lo <= c.incremental_outcome <= c.incremental_outcome_hi
        assert c.mroas is not None and c.cpik is not None and c.effectiveness is not None
        assert math.isclose(c.roas, c.incremental_outcome / c.spend, rel_tol=1e-3)
    assert sc.non_media == []  # geo fixture has no non-media treatments
    k = sc.contributions
    assert k.total_outcome > 0
    assert k.non_media_pct == 0.0
    assert math.isclose(k.baseline_pct + k.media_pct, 100.0, abs_tol=0.5)
    assert sc.negative_baseline_probability is not None
    assert {p.variable for p in sc.prior_shift} == {c.channel for c in sc.channels}
    for p in sc.prior_shift:
        assert p.parameter == "roi_m" and p.prior_sd > 0 and p.shift_sd >= 0 and p.sd_ratio > 0
    assert sc.seconds is not None
    Scorecard.model_validate_json(sc.model_dump_json())  # JSON round-trip


@pytest.mark.slow
def test_national_non_media(national_scorecard):
    sc = national_scorecard
    assert sc.warnings == []
    assert [f.eval_set for f in sc.fit] == ["all", "train", "test"]
    assert [c.channel for c in sc.channels] == ["TV", "SEARCH", "SOCIAL"]
    assert [n.name for n in sc.non_media] == ["price", "tpr"]
    price = sc.non_media[0]
    assert price.variable == "avg_price" and price.coefficient is not None
    assert price.pct_lo <= price.pct_of_outcome <= price.pct_hi
    k = sc.contributions
    assert math.isclose(k.baseline_pct + k.media_pct + k.non_media_pct, 100.0, abs_tol=0.5)
    assert {(p.parameter, p.variable) for p in sc.prior_shift} >= {("gamma_n", "price"), ("gamma_n", "tpr")}
    assert sc.convergence.max_rhat is not None  # 2 chains -> finite R-hat


@pytest.mark.slow
def test_failed_section_is_recorded(national_with_posterior, monkeypatch):
    from meridian.analysis import analyzer

    def boom(*a, **kw):
        raise RuntimeError("boom")

    # Only the contributions section calls this (the reviewer doesn't).
    monkeypatch.setattr(analyzer.Analyzer, "baseline_summary_metrics", boom)
    sc = compute_scorecard(national_with_posterior)
    assert sc.contributions.baseline_pct is None
    assert sc.warnings == ["contributions: RuntimeError: boom"]
    assert sc.channels and sc.fit and sc.negative_baseline_probability is not None


def test_fake_scorecard_fixture():
    raw = json.loads(FAKE_SCORECARD.read_text())
    sc = Scorecard.model_validate(raw)
    assert len(sc.channels) == 5 and len(sc.non_media) == 2
    assert all(c.spend and c.roas for c in sc.channels)
    assert sc.fit_for("all") and sc.fit_for("test")
    assert "beta_gm" not in sc.convergence.by_parameter  # national: no geo hierarchy
    k = sc.contributions
    assert math.isclose(k.baseline_pct + k.media_pct + k.non_media_pct, 100.0, abs_tol=0.01)
