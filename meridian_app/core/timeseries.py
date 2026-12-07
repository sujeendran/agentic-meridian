"""Weekly series behind the run charts: model fit and decomposition.

Computed once per run (in the fit worker, or later by the `run_timeseries` CPU
job for older runs) and saved as `<run_dir>/timeseries.json`; the UI reads it
through the get_run_timeseries action.

Decomposition: expected(t) = baseline(t) + Σ components(t), where components
are the posterior-mean incremental outcome of every media and non-media
variable per week (Analyzer.incremental_outcome(aggregate_times=False)). The
identity holds to float precision; `max_decomposition_error` records how well.
"""
import time
from typing import Literal

from pydantic import BaseModel, Field

from meridian_app import settings  # noqa: F401  sets MERIDIAN_BACKEND before Meridian loads

FILENAME = "timeseries.json"


class Component(BaseModel):
    name: str  # Meridian channel/treatment name (= VariableDef.name)
    variable: str | None = None
    kind: Literal["media", "rf", "organic_media", "organic_rf", "non_media"]
    values: list[float]  # posterior-mean incremental outcome per week
    total: float


class RunTimeseries(BaseModel):
    outcome: Literal["revenue", "kpi"]
    confidence_level: float = 0.9
    times: list[str]
    actual: list[float]
    expected: list[float]
    expected_lo: list[float]
    expected_hi: list[float]
    baseline: list[float]
    holdout: list[bool] | None = Field(None, description="True for test weeks (national holdout)")
    components: list[Component]
    max_decomposition_error: float | None = Field(
        None, description="max |baseline + Σ components - expected| / mean(expected)")
    seconds: float | None = None


def compute_timeseries(mmm, *, use_kpi: bool = False, name_to_variable: dict[str, str] | None = None,
                       confidence_level: float = 0.9) -> RunTimeseries:
    """Fit and decomposition series for a fitted national Meridian model."""
    import numpy as np
    from meridian.analysis import analyzer

    t0 = time.time()
    an = analyzer.Analyzer(model_context=mmm.model_context, inference_data=mmm.inference_data)
    ds = an.expected_vs_actual_data(aggregate_geos=True, aggregate_times=False, use_kpi=use_kpi,
                                    confidence_level=confidence_level)
    expected = ds["expected"].sel(metric="mean").values
    baseline = ds["baseline"].sel(metric="mean").values
    inc = np.asarray(an.incremental_outcome(aggregate_geos=True, aggregate_times=False, use_kpi=use_kpi,
                                            include_non_paid_channels=True))
    comp = inc.mean(axis=(0, 1))  # (time, channel), channels in input_data.get_all_channels() order

    data = mmm.input_data
    kinds = []
    for kind, coord in (("media", data.media_channel), ("rf", data.rf_channel),
                        ("organic_media", data.organic_media_channel),
                        ("organic_rf", data.organic_rf_channel), ("non_media", data.non_media_channel)):
        if coord is not None:
            kinds += [(str(name), kind) for name in coord.values]
    if len(kinds) != comp.shape[1]:
        raise ValueError(f"channel count mismatch: {len(kinds)} names vs {comp.shape[1]} series")
    names = name_to_variable or {}
    components = [Component(name=n, variable=names.get(n), kind=k, values=comp[:, i].tolist(),
                            total=float(comp[:, i].sum())) for i, (n, k) in enumerate(kinds)]

    holdout = getattr(mmm.model_spec, "holdout_id", None)
    if holdout is not None:  # national (time,); geo (geo, time): a week is test if any geo is
        holdout = np.asarray(holdout)
        holdout = [bool(h) for h in (holdout.any(axis=0) if holdout.ndim == 2 else holdout)]
    err = float(np.abs(baseline + comp.sum(axis=1) - expected).max() / max(abs(expected.mean()), 1e-12))
    return RunTimeseries(
        outcome="kpi" if use_kpi else "revenue", confidence_level=confidence_level,
        times=[str(t) for t in ds.coords["time"].values], actual=ds["actual"].values.tolist(),
        expected=expected.tolist(), expected_lo=ds["expected"].sel(metric="ci_lo").values.tolist(),
        expected_hi=ds["expected"].sel(metric="ci_hi").values.tolist(), baseline=baseline.tolist(),
        holdout=holdout, components=components, max_decomposition_error=err,
        seconds=time.time() - t0)


def fake_timeseries(scorecard: dict, n_times: int = 104) -> RunTimeseries:
    """Plausible series for fake fits (MERIDIAN_APP_FAKE_FIT=1): no Meridian needed."""
    import math
    from datetime import date, timedelta

    times = [(date(2022, 11, 6) + timedelta(weeks=i)).isoformat() for i in range(n_times)]
    total = (scorecard.get("contributions") or {}).get("total_outcome") or 1e8
    weekly = total / n_times
    season = [1 + 0.15 * math.sin(2 * math.pi * i / 52) for i in range(n_times)]
    components = []
    for kind, rows, key in (("media", scorecard.get("channels", []), "channel"),
                            ("non_media", scorecard.get("non_media", []), "name")):
        for j, row in enumerate(rows):
            share = (row.get("pct_of_outcome") or 1.0) / 100
            values = [weekly * share * (1 + 0.5 * math.sin(i / 5 + j)) for i in range(n_times)]
            components.append(Component(name=row[key], variable=row.get("variable"), kind=kind,
                                        values=values, total=sum(values)))
    base_share = 1 - sum(c.total for c in components) / total
    baseline = [weekly * base_share * s for s in season]
    expected = [b + sum(c.values[i] for c in components) for i, b in enumerate(baseline)]
    actual = [e * (1 + 0.04 * math.sin(i * 1.7)) for i, e in enumerate(expected)]
    return RunTimeseries(outcome=scorecard.get("outcome", "revenue"), times=times, actual=actual,
                         expected=expected, expected_lo=[e * 0.95 for e in expected],
                         expected_hi=[e * 1.05 for e in expected], baseline=baseline,
                         components=components, max_decomposition_error=0.0)
