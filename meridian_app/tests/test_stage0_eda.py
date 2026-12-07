"""Stage-0 EDA detail tables (VIF, correlations, KPI stdev) from Meridian's EDA analysis artifacts."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from meridian.model.eda import eda_outcome as eo

from meridian_app.core import compiler
from meridian_app.core.compiler import Stage0Report
from meridian_app.tests.helpers import make_synthetic_package
from meridian_app.tests.test_compiler import make_cfg


def _outcomes(vif_arts=(), corr_arts=(), kpi_arts=()):
    def out(arts):
        return SimpleNamespace(analysis_artifacts=list(arts))
    return SimpleNamespace(kpi_invariability=out(kpi_arts), multicollinearity=out(vif_arts),
                           pairwise_correlation=out(corr_arts))


def _vif(level, values: dict):
    da = xr.DataArray(list(values.values()), dims=("var",), coords={"var": list(values)})
    return eo.VIFArtifact(level=level, vif_da=da, outlier_df=pd.DataFrame())


def _corr(level, names, mat):
    da = xr.DataArray(np.asarray(mat, float), dims=("var1", "var2"), coords={"var1": names, "var2": names})
    return eo.PairwiseCorrArtifact(level=level, corr_matrix=da, extreme_corr_var_pairs=pd.DataFrame(),
                                   extreme_corr_threshold=0.9)


def test_fill_prefers_national_sorts_and_handles_nan():
    names = ["a", "b", "c"]
    mat = [[1, 0.5, np.nan], [0.5, 1, -0.9], [np.nan, -0.9, 1]]
    outcomes = _outcomes(
        vif_arts=[_vif(eo.AnalysisLevel.GEO, {"a": 99.0}),
                  _vif(eo.AnalysisLevel.NATIONAL, {"a": 2.0, "b": 30.0, "c": np.nan})],
        corr_arts=[_corr(eo.AnalysisLevel.GEO, ["x", "y"], [[1, 0], [0, 1]]),
                   _corr(eo.AnalysisLevel.OVERALL, names, mat)],
        kpi_arts=[eo.KpiInvariabilityArtifact(level=eo.AnalysisLevel.OVERALL, kpi_da=xr.DataArray([1.0]),
                                              kpi_stdev=xr.DataArray(1.00484264))])
    report = Stage0Report(config_id="cfg_x", ok=False)
    compiler.fill_eda_details(report, outcomes)
    assert [(r.variable, r.vif) for r in report.vif] == [("b", 30.0), ("a", 2.0)]  # NaN skipped, GEO ignored
    assert [(p.a, p.b, p.r) for p in report.top_correlations] == [("b", "c", -0.9), ("a", "b", 0.5)]
    assert report.correlation_matrix.variables == names
    assert report.correlation_matrix.values[0][2] == 0.0 and report.correlation_matrix.values[0][0] == 1.0
    assert report.kpi_stdev == pytest.approx(1.0048, abs=1e-4)
    assert not report.warnings


def test_fill_never_raises_and_warns():
    report = Stage0Report(config_id="cfg_x", ok=False)
    compiler.fill_eda_details(report, SimpleNamespace())  # no check attributes at all
    assert report.vif == [] and report.correlation_matrix is None and report.kpi_stdev is None
    assert len(report.warnings) == 3


def test_top_correlations_capped_and_rounded():
    n = 10
    rng = np.random.default_rng(1)
    m = np.corrcoef(rng.normal(size=(n, 50)))
    names = [f"v{i}" for i in range(n)]
    report = Stage0Report(config_id="cfg_x", ok=False)
    compiler.fill_eda_details(report, _outcomes(corr_arts=[_corr(eo.AnalysisLevel.NATIONAL, names, m)]))
    assert len(report.top_correlations) == compiler.MAX_TOP_CORRELATIONS  # 45 pairs -> 15
    assert all(abs(p.r) >= abs(q.r) for p, q in zip(report.top_correlations, report.top_correlations[1:]))
    assert report.correlation_matrix.values[3][4] == round(float(m[3, 4]), 4)


@pytest.mark.slow
def test_stage0_fills_eda_tables(tmp_path):
    pkg = make_synthetic_package(tmp_path)
    report = compiler.stage0(make_cfg(pkg), pkg, n_prior_draws=50)
    assert report.ok, (report.errors, report.eda)
    assert not [w for w in report.warnings if w.startswith("EDA ")]
    assert report.kpi_stdev is not None and report.kpi_stdev > 0
    assert report.vif and [r.vif for r in report.vif] == sorted((r.vif for r in report.vif), reverse=True)
    cm = report.correlation_matrix
    n = len(cm.variables)
    assert n >= 5 and len(cm.values) == n and all(len(row) == n for row in cm.values)
    mat = np.array(cm.values)
    assert np.allclose(mat, mat.T) and np.allclose(np.diag(mat), 1.0)
    assert report.top_correlations and len(report.top_correlations) <= compiler.MAX_TOP_CORRELATIONS
    rs = [abs(p.r) for p in report.top_correlations]
    assert rs == sorted(rs, reverse=True) and all(p.a != p.b for p in report.top_correlations)
    # S3 prior preview: spend, incremental and contribution shares per channel, baseline, signs
    assert report.total_outcome and report.total_outcome > 0
    for pc in report.prior_channels:
        assert pc.spend > 0 and pc.incremental_mean == pytest.approx(pc.roas_mean * pc.spend, rel=1e-3)
    assert [n.variable for n in report.prior_non_media] == ["var_n0", "var_n1"]
    assert all(0 <= n.prob_positive <= 1 and n.pct_lo < n.pct_mean < n.pct_hi for n in report.prior_non_media)
    shares = report.prior_media_pct_mean + report.prior_non_media_pct_mean + report.prior_baseline_pct_mean
    assert shares == pytest.approx(100, abs=1e-4)  # float32 draws
