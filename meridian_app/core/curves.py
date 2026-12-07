"""Response curves: incremental outcome vs spend per paid channel, over a Window.

Computed in the CPU worker from a fitted run (cached as
`<run_dir>/curves/<window.key>.json`); the fit job also writes the default
`latest_52` window. Source: Analyzer.response_curves(spend_multipliers,
selected_times=window.times, confidence_level), whose spend axis is the
channel's historical spend in the window times the multiplier.

Derived per point: ROAS = incremental / spend, mROAS = d(incremental)/d(spend)
by finite differences of the mean curve. Per channel: the current point
(multiplier 1), the multiplier with peak ROAS, the saturation (breakeven)
multiplier: the highest spend level where the next dollar still returns at
least one (mROAS >= 1), for revenue outcomes; it can be below the current spend
(a channel already past breakeven), and the curve shape. Channels with zero spend in the
window (e.g. FY23-only channels in an FY24 window) are listed in `excluded`.
"""
import math
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from meridian_app import settings  # noqa: F401  sets MERIDIAN_BACKEND before Meridian loads
from meridian_app.core.window import ResolvedWindow, Window

DEFAULT_MULTIPLIERS = [round(0.05 * i, 2) for i in range(41)]  # 0.00 .. 2.00
CURVES_DIR = "curves"  # under the run dir: curves/<window.key>.json
# Analyzer batch size: draws per chain per batch. Meridian's default (100) runs a
# 4x1000-draw national posterior in 10 batches; one batch is ~3x faster. Capped so
# chains x batch x geos x media weeks x channels stays near this many elements.
BATCH_ELEMENTS = 12_000_000


class CurvePoint(BaseModel):
    multiplier: float
    spend: float
    incremental: float  # posterior mean
    incremental_lo: float
    incremental_hi: float
    roas: float | None = None  # None at spend 0
    mroas: float | None = None


class AdstockPoint(BaseModel):
    lag: int
    weight: float  # posterior mean decay weight
    weight_lo: float | None = None
    weight_hi: float | None = None


class ChannelCurve(BaseModel):
    channel: str  # Meridian channel name (= VariableDef.name)
    variable: str | None = None
    current_spend: float
    current_incremental: float
    current_roas: float | None = None
    current_mroas: float | None = None
    peak_roas_multiplier: float | None = None
    saturation_multiplier: float | None = Field(
        None, description="breakeven: highest multiplier with mROAS >= 1 (beyond it the next dollar "
                          "returns < 1); 0 = mROAS < 1 at every spend level; None = mROAS >= 1 up to "
                          "2x, or a KPI outcome")
    shape: Literal["concave", "s_shaped", "linear"] = "concave"
    points: list[CurvePoint]
    adstock: list[AdstockPoint] = Field(default_factory=list)


class ExcludedChannel(BaseModel):
    channel: str
    reason: str


class RunCurves(BaseModel):
    run_id: int
    window: ResolvedWindow
    outcome: Literal["revenue", "kpi"]
    confidence_level: float = 0.9
    channels: list[ChannelCurve]
    excluded: list[ExcludedChannel] = Field(default_factory=list)
    seconds: float | None = None


class CurveSummary(BaseModel):
    """Compact per-channel read-out for the agent (no point arrays)."""
    channel: str
    current_spend: float
    current_roas: float | None
    current_mroas: float | None
    roas_at_plus_20pct: float | None = None
    mroas_at_plus_20pct: float | None = None
    peak_roas_multiplier: float | None
    saturation_multiplier: float | None
    shape: str


CURVES_VERSION = 2  # bump when derived fields change meaning (v2: saturation = breakeven)


def cache_path(run_dir: str | Path, window: Window) -> Path:
    """Where a run's curves for a window are cached (versioned: stale caches are ignored)."""
    return Path(run_dir) / CURVES_DIR / f"v{CURVES_VERSION}_{window.key}.json"


def batch_size(mmm) -> int:
    """Draws per chain per Analyzer batch: as large as BATCH_ELEMENTS allows (speed),
    never more than the posterior has."""
    post = mmm.inference_data.posterior
    n_chains, n_draws = int(post.sizes["chain"]), int(post.sizes["draw"])
    data = mmm.input_data
    n_times = int(data.media.shape[1]) if data.media is not None else len(data.time)
    n_channels = len(data.get_all_paid_channels())
    per_draw = max(1, n_chains * len(data.geo) * n_times * n_channels)
    return int(max(25, min(n_draws, BATCH_ELEMENTS // per_draw)))


def _shape(mroas: list[float]) -> str:
    """Curve shape from the marginal-return profile of the mean curve."""
    vals = [m for m in mroas if m is not None and math.isfinite(m)]
    if len(vals) < 3 or max(vals) <= 0:
        return "concave"
    top = max(vals)
    if vals.index(top) > 0 and top > 1.1 * max(vals[0], 0.0):
        return "s_shaped"  # marginal return rises before it falls
    if min(vals) / top > 0.9:
        return "linear"  # barely saturates within the 0-2x range
    return "concave"


def _gradient(y: list[float], x: list[float]) -> list[float]:
    """dy/dx on a (possibly uneven) grid: central differences inside, one-sided at the ends."""
    n = len(y)
    if n < 2:
        return [float("nan")] * n
    out = []
    for i in range(n):
        lo, hi = max(i - 1, 0), min(i + 1, n - 1)
        dx = x[hi] - x[lo]
        out.append((y[hi] - y[lo]) / dx if dx else float("nan"))
    return out


def _channel_curve(channel: str, variable: str | None, mults: list[float], spend: list[float],
                   mean: list[float], lo: list[float], hi: list[float], revenue: bool,
                   adstock: list[AdstockPoint]) -> ChannelCurve:
    mroas = _gradient(mean, spend)
    points = [CurvePoint(multiplier=m, spend=s, incremental=y, incremental_lo=a, incremental_hi=b,
                         roas=(y / s if s > 0 else None),
                         mroas=(d if math.isfinite(d) else None))
              for m, s, y, a, b, d in zip(mults, spend, mean, lo, hi, mroas)]
    cur = min(range(len(mults)), key=lambda i: abs(mults[i] - 1.0))
    roas = [(p.roas, p.multiplier) for p in points if p.roas is not None]
    peak = max(roas)[1] if roas else None
    saturation = None
    if revenue:
        valued = [p for p in points if p.mroas is not None]
        paying = [p.multiplier for p in valued if p.mroas >= 1.0]
        if not paying:
            saturation = 0.0  # never pays back at the margin within 0-2x
        elif max(paying) < max(p.multiplier for p in valued):
            saturation = max(paying)  # else: still >= 1 at 2x, not reached
    return ChannelCurve(
        channel=channel, variable=variable, current_spend=spend[cur], current_incremental=mean[cur],
        current_roas=points[cur].roas, current_mroas=points[cur].mroas,
        peak_roas_multiplier=peak, saturation_multiplier=saturation, shape=_shape(mroas),
        points=points, adstock=adstock)


def _adstock(an, confidence_level: float) -> dict[str, list[AdstockPoint]]:
    """Posterior adstock decay weights at whole lags, per channel (Analyzer.adstock_decay)."""
    df = an.adstock_decay(confidence_level=confidence_level)
    df = df[(df["distribution"] == "posterior") & df["is_int_time_unit"]]
    out: dict[str, list[AdstockPoint]] = {}
    for row in df.itertuples(index=False):
        out.setdefault(str(row.channel), []).append(AdstockPoint(
            lag=int(round(row.time_units)), weight=float(row.mean), weight_lo=float(row.ci_lo),
            weight_hi=float(row.ci_hi)))
    return out


def compute_curves(mmm, *, run_id: int, window: Window, use_kpi: bool = False,
                   name_to_variable: dict[str, str] | None = None,
                   multipliers: list[float] = DEFAULT_MULTIPLIERS,
                   confidence_level: float = 0.9) -> RunCurves:
    """Response curves for every paid channel of a fitted model over a window.

    Meridian 2.0 Analyzer.response_curves (analysis/analyzer.py:3581): spend axis =
    the channel's spend in `selected_times` x multiplier; media before the window
    is scaled too, so the window's outcome includes scaled carryover.
    """
    from meridian.analysis import analyzer

    t0 = time.time()
    an = analyzer.Analyzer(model_context=mmm.model_context, inference_data=mmm.inference_data)
    resolved = window.resolve([str(t) for t in mmm.input_data.time.values])
    mults = sorted({round(float(m), 6) for m in multipliers} | {0.0, 1.0})
    ds = an.response_curves(spend_multipliers=mults, selected_times=resolved.times,
                            confidence_level=confidence_level, use_kpi=use_kpi,
                            batch_size=batch_size(mmm))
    try:
        adstock = _adstock(an, confidence_level)
    except Exception:  # noqa: BLE001  needs prior + posterior groups; curves stand without it
        adstock = {}
    names = name_to_variable or {}
    spend = ds["spend"].values  # (multiplier, channel)
    inc = ds["incremental_outcome"]
    mean, lo, hi = (inc.sel(metric=m).values for m in ("mean", "ci_lo", "ci_hi"))
    i1 = mults.index(1.0)
    channels, excluded = [], []
    organic = mmm.input_data.organic_media_channel
    for ch in ([] if organic is None else [str(c) for c in organic.values]):
        excluded.append(ExcludedChannel(channel=ch, reason="organic media: no spend, so no response curve"))
    for j, ch in enumerate(str(c) for c in ds.coords["channel"].values):
        if not spend[i1, j] > 0:
            excluded.append(ExcludedChannel(channel=ch, reason="no spend in the window"))
            continue
        channels.append(_channel_curve(
            ch, names.get(ch), mults, [float(v) for v in spend[:, j]],
            [float(v) for v in mean[:, j]], [float(v) for v in lo[:, j]],
            [float(v) for v in hi[:, j]], revenue=not use_kpi, adstock=adstock.get(ch, [])))
    return RunCurves(run_id=run_id, window=resolved, outcome="kpi" if use_kpi else "revenue",
                     confidence_level=confidence_level, channels=channels, excluded=excluded,
                     seconds=time.time() - t0)


def _at(curve: ChannelCurve, multiplier: float) -> CurvePoint | None:
    return next((p for p in curve.points if abs(p.multiplier - multiplier) < 1e-6), None)


def summarize(curves: RunCurves) -> list[CurveSummary]:
    """Agent read-out per channel, largest current spend first."""
    out = []
    for c in sorted(curves.channels, key=lambda c: -c.current_spend):
        up = _at(c, 1.2)
        out.append(CurveSummary(
            channel=c.channel, current_spend=c.current_spend, current_roas=c.current_roas,
            current_mroas=c.current_mroas, roas_at_plus_20pct=up.roas if up else None,
            mroas_at_plus_20pct=up.mroas if up else None,
            peak_roas_multiplier=c.peak_roas_multiplier,
            saturation_multiplier=c.saturation_multiplier, shape=c.shape))
    return out


FAKE_TIMES = 104  # matches timeseries.fake_timeseries


def _fake_k(ratio: float | None) -> float:
    """k for y = (1 - e^(-k m)) / (1 - e^(-k)) with mROAS/ROAS at m=1 = k / (e^k - 1)."""
    if ratio is None or not 0.02 < ratio < 0.98:
        return 1.0
    lo, hi = 1e-6, 50.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if mid / math.expm1(mid) > ratio:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def fake_curves(scorecard: dict, *, run_id: int, window: Window) -> RunCurves:
    """Plausible concave curves for fake fits (no Meridian), from the scorecard's channels."""
    from datetime import date, timedelta

    times = [(date(2022, 11, 6) + timedelta(weeks=i)).isoformat() for i in range(FAKE_TIMES)]
    resolved = window.resolve(times)
    scale = resolved.n_weeks / FAKE_TIMES
    outcome = scorecard.get("outcome", "revenue")
    channels, excluded = [], []
    for row in scorecard.get("channels", []):
        spend0 = (row.get("spend") or 0.0) * scale
        if spend0 <= 0:
            excluded.append(ExcludedChannel(channel=row["channel"], reason="no spend in the window"))
            continue
        roas0 = row.get("roas") or 1.5
        mroas0 = row.get("mroas")
        k = _fake_k(mroas0 / roas0 if mroas0 is not None and roas0 else None)
        norm = -math.expm1(-k)
        mults = list(DEFAULT_MULTIPLIERS)
        mean = [roas0 * spend0 * -math.expm1(-k * m) / norm for m in mults]
        spend = [spend0 * m for m in mults]
        adstock = [AdstockPoint(lag=lag, weight=0.6 ** lag, weight_lo=0.4 ** lag,
                                weight_hi=0.8 ** lag) for lag in range(8)]  # lags 0..max_lag-1, as Meridian
        channels.append(_channel_curve(
            row["channel"], row.get("variable"), mults, spend, mean, [y * 0.8 for y in mean],
            [y * 1.2 for y in mean], revenue=outcome == "revenue", adstock=adstock))
    return RunCurves(run_id=run_id, window=resolved, outcome=outcome, channels=channels,
                     excluded=excluded, seconds=0.0)
