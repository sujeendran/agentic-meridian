"""Scorecard: everything we report about one fitted model, as plain data.

Computed once per run in the fit worker (model already in memory) and stored as
JSON on the run; the UI and the agent both read it. Every fit metric names its
evaluation set ("all", "train", "test"), so in-sample numbers are never
mislabelled as holdout.

Owner: scorecard agent (implements compute_scorecard).
"""
import math
import time
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field

from meridian_app import settings  # noqa: F401  sets MERIDIAN_BACKEND=tensorflow before Meridian loads


class FitMetric(BaseModel):
    eval_set: Literal["all", "train", "test"]
    r2: float | None = None
    mape: float | None = None
    wmape: float | None = None


class Convergence(BaseModel):
    max_rhat: float | None = None
    by_parameter: dict[str, float] = Field(default_factory=dict, description="max R-hat per parameter")
    n_over_1_1: int = 0
    n_over_1_2: int = 0
    converged: bool | None = None  # max_rhat <= 1.2 (Meridian's reviewer threshold)


class HealthCheck(BaseModel):
    name: str
    status: str  # Meridian check status, e.g. PASS / REVIEW / FAIL
    message: str = ""


class Health(BaseModel):
    score: float | None = None
    status: str = ""
    checks: list[HealthCheck] = Field(default_factory=list)


class ChannelResult(BaseModel):
    channel: str  # Meridian channel name (= VariableDef.name)
    kind: Literal["paid", "organic"] = Field("paid", description="organic media have no spend, ROAS or curves")
    variable: str | None = None  # dictionary id
    spend: float | None = None
    incremental_outcome: float | None = None
    incremental_outcome_lo: float | None = None
    incremental_outcome_hi: float | None = None
    pct_of_outcome: float | None = None
    roas: float | None = None
    roas_lo: float | None = None
    roas_hi: float | None = None
    mroas: float | None = None
    cpik: float | None = None
    effectiveness: float | None = None


class NonMediaResult(BaseModel):
    name: str
    variable: str | None = None
    incremental_outcome: float | None = None
    pct_of_outcome: float | None = None
    pct_lo: float | None = None
    pct_hi: float | None = None
    coefficient: float | None = None  # posterior mean of gamma_n


class Contributions(BaseModel):
    total_outcome: float | None = None
    baseline_pct: float | None = None
    media_pct: float | None = Field(None, description="paid media")
    non_media_pct: float | None = None
    organic_pct: float | None = Field(None, description="organic media (0 when the model has none)")


class PriorShift(BaseModel):
    parameter: str
    variable: str  # channel / treatment name
    prior_mean: float | None = None
    prior_sd: float | None = None
    posterior_mean: float | None = None
    posterior_sd: float | None = None
    shift_sd: float | None = Field(None, description="|post_mean - prior_mean| / prior_sd")
    sd_ratio: float | None = Field(None, description="post_sd / prior_sd (≈1 = data added little)")
    prior_lo: float | None = Field(None, description="prior 5th percentile")
    prior_hi: float | None = Field(None, description="prior 95th percentile")
    beyond: float | None = Field(None, description="share of posterior draws outside the prior's 5-95% range, "
                                 "on the side with more (the data pulling against the prior)")
    beyond_side: Literal["below", "above"] | None = None


class Scorecard(BaseModel):
    outcome: Literal["revenue", "kpi"]  # unit of incremental outcome / ROAS
    confidence_level: float = 0.9
    fit: list[FitMetric] = Field(default_factory=list)
    convergence: Convergence = Field(default_factory=Convergence)
    health: Health = Field(default_factory=Health)
    channels: list[ChannelResult] = Field(default_factory=list)
    non_media: list[NonMediaResult] = Field(default_factory=list)
    contributions: Contributions = Field(default_factory=Contributions)
    negative_baseline_probability: float | None = None
    prior_shift: list[PriorShift] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)  # sections that failed to compute
    seconds: float | None = None

    def fit_for(self, eval_set: str) -> FitMetric | None:
        return next((f for f in self.fit if f.eval_set == eval_set), None)


HELD_MIN_BEYOND = 0.15  # share of the posterior outside the prior's 90% range on one side
HELD_MIN_SPEND_SHARE = 0.02  # channels below 2% of media spend are not worth a warning
HELD_MIN_PCT = 1.0  # non-media treatments below 1% of the outcome (either sign) are not worth one


def _beyond_prior(prior_draws, posterior_draws) -> dict:
    """{prior_lo, prior_hi, beyond, beyond_side}: how much of the posterior falls outside the
    prior's 5-95% range, on the side with more."""
    p = np.asarray(prior_draws, dtype=float).reshape(-1)
    q = np.asarray(posterior_draws, dtype=float).reshape(-1)
    p, q = p[np.isfinite(p)], q[np.isfinite(q)]
    if p.size < 20 or q.size < 20:
        return {}
    lo, hi = (float(x) for x in np.quantile(p, [0.05, 0.95]))
    below, above = float((q < lo).mean()), float((q > hi).mean())
    return {"prior_lo": lo, "prior_hi": hi, "beyond": max(below, above),
            "beyond_side": "below" if below >= above else "above"}


def held_by_prior_warnings(sc: "Scorecard") -> list[str]:
    """Paid channels (at least 2% of media spend) whose ROAS, and non-media treatments (at least 1%
    of the outcome) whose effect, the data pull past the prior's 90% range: the number shown is
    then partly the prior's, and a wider or re-centred prior should be tested."""
    spend = {c.channel: c.spend or 0.0 for c in sc.channels if c.kind == "paid"}
    total = sum(spend.values())
    share = {n.name: abs(n.pct_of_outcome or 0.0) for n in sc.non_media}
    pct = {n.name: n.pct_of_outcome for n in sc.non_media}
    out = []
    for ps in sc.prior_shift:
        if ps.beyond is None or ps.beyond < HELD_MIN_BEYOND:
            continue
        way = "lower" if ps.beyond_side == "below" else "higher"
        if ps.parameter == "roi_m":
            if not total or spend.get(ps.variable, 0.0) / total < HELD_MIN_SPEND_SHARE:
                continue
            out.append(f"{ps.variable}: {ps.beyond:.0%} of its fitted ROAS lies {ps.beyond_side} its prior's 90% range "
                       f"({ps.prior_lo:.2f}-{ps.prior_hi:.2f}): the data pull it {way} than the prior allows, so the "
                       f"ROAS shown is partly the prior's; test a wider ROI prior, or one centred {way}")
        elif ps.parameter == "gamma_n" and share.get(ps.variable, 0.0) >= HELD_MIN_PCT:
            out.append(f"{ps.variable} (non-media, {pct[ps.variable]:+.1f}% of the outcome): {ps.beyond:.0%} of its fitted "
                       f"effect lies {ps.beyond_side} its prior's 90% range: the data pull it {way} than the prior "
                       f"allows, so its share is partly the prior's; re-centre its contribution prior {way} or keep "
                       "only its sign")
    return out


def compute_scorecard(mmm, *, name_to_variable: dict[str, str] | None = None,
                      confidence_level: float = 0.9) -> Scorecard:
    """Compute the scorecard for a fitted Meridian model (posterior required).

    Each section is computed independently; a section that raises is recorded
    in `warnings` instead of failing the whole scorecard. Percentages
    (`pct_*`) are on Meridian's 0-100 scale; MAPE/wMAPE are fractions.
    """
    from meridian.analysis import analyzer  # heavy; only import inside workers

    idata = mmm.inference_data
    if "posterior" not in idata.groups():
        raise ValueError("model has no posterior")
    t0 = time.time()
    names = name_to_variable or {}
    data = mmm.input_data
    outcome = "kpi" if data.kpi_type == "non_revenue" and data.revenue_per_kpi is None else "revenue"
    use_kpi = outcome == "kpi"
    an = analyzer.Analyzer(model_context=mmm.model_context, inference_data=idata)
    sc = Scorecard(outcome=outcome, confidence_level=confidence_level)

    def section(name, fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - recorded, not raised
            sc.warnings.append(f"{name}: {type(e).__name__}: {str(e)[:300]}")

    def fit():
        pa = an.predictive_accuracy(use_kpi=use_kpi)["value"].sel(geo_granularity="national")
        sets = ({"All Data": "all", "Train": "train", "Test": "test"}
                if "evaluation_set" in pa.dims else {None: "all"})
        for src, dst in sets.items():
            v = pa.sel(evaluation_set=src) if src else pa
            sc.fit.append(FitMetric(eval_set=dst, r2=_f(v.sel(metric="R_Squared")),
                                    mape=_f(v.sel(metric="MAPE")), wmape=_f(v.sel(metric="wMAPE"))))

    def convergence():
        # Mirrors Analyzer.rhat_summary: skip params that are deterministic in the prior.
        prior = mmm.model_context.prior_broadcast
        rhats = {k: np.asarray(v, dtype=float) for k, v in an.get_rhat().items()
                 if not prior.has_deterministic_param("tau_g_excl_baseline" if k == "tau_g" else k)}
        conv = Convergence()
        for k, r in rhats.items():
            r = r[np.isfinite(r)]
            if r.size:
                conv.by_parameter[k] = float(r.max())
                conv.n_over_1_1 += int((r > 1.1).sum())
                conv.n_over_1_2 += int((r > 1.2).sum())
        if conv.by_parameter:
            conv.max_rhat = max(conv.by_parameter.values())
            conv.converged = conv.max_rhat <= 1.2
        sc.convergence = conv
        if conv.max_rhat is not None and conv.max_rhat > 10:
            sc.warnings.append(f"sampler failed: the chains did not mix (max R-hat {conv.max_rhat:.3g}), so the "
                               "posterior numbers in this run are not estimates")

    def health():
        rs = mmm.review()
        sc.health = Health(score=_f(rs.health_score), status=rs.overall_status.name, checks=[
            HealthCheck(name=type(r).__name__.removesuffix("CheckResult"), status=r.case.status.name,
                        message=_safe(lambda: r.recommendation))
            for r in rs.results])

    def channels():
        sm = an.summary_metrics(use_kpi=use_kpi, confidence_level=confidence_level)
        post = sm.sel(distribution="posterior")
        for ch in data.get_all_paid_channels():
            p = post.sel(channel=ch)
            inc, roi = p["incremental_outcome"], p["roi"]
            sc.channels.append(ChannelResult(
                channel=str(ch), variable=names.get(str(ch)), spend=_f(p["spend"]),
                incremental_outcome=_f(inc.sel(metric="mean")),
                incremental_outcome_lo=_f(inc.sel(metric="ci_lo")),
                incremental_outcome_hi=_f(inc.sel(metric="ci_hi")),
                pct_of_outcome=_f(p["pct_of_contribution"].sel(metric="mean")),
                roas=_f(roi.sel(metric="mean")), roas_lo=_f(roi.sel(metric="ci_lo")),
                roas_hi=_f(roi.sel(metric="ci_hi")), mroas=_f(p["mroi"].sel(metric="mean")),
                cpik=_f(p["cpik"].sel(metric="mean")),
                effectiveness=_f(p["effectiveness"].sel(metric="mean"))))

    organic = [str(c) for c in _coords(data.organic_media_channel) + _coords(data.organic_rf_channel)]
    non_media = [str(c) for c in _coords(data.non_media_channel)]

    def non_paid():
        # include_non_paid_channels=True drops the spend-based metrics, hence a second call.
        sm = an.summary_metrics(use_kpi=use_kpi, confidence_level=confidence_level,
                                include_non_paid_channels=True)
        post = sm.sel(distribution="posterior")
        for ch in organic:
            p = post.sel(channel=ch)
            inc = p["incremental_outcome"]
            sc.channels.append(ChannelResult(
                channel=ch, variable=names.get(ch), kind="organic", incremental_outcome=_f(inc.sel(metric="mean")),
                incremental_outcome_lo=_f(inc.sel(metric="ci_lo")),
                incremental_outcome_hi=_f(inc.sel(metric="ci_hi")),
                pct_of_outcome=_f(p["pct_of_contribution"].sel(metric="mean")),
                effectiveness=_f(p["effectiveness"].sel(metric="mean"))))
        gamma = idata.posterior["gamma_n"].mean(("chain", "draw")) if "gamma_n" in idata.posterior else None
        for ch in non_media:
            p = post.sel(channel=ch)
            pct = p["pct_of_contribution"]
            sc.non_media.append(NonMediaResult(
                name=ch, variable=names.get(ch),
                incremental_outcome=_f(p["incremental_outcome"].sel(metric="mean")),
                pct_of_outcome=_f(pct.sel(metric="mean")), pct_lo=_f(pct.sel(metric="ci_lo")),
                pct_hi=_f(pct.sel(metric="ci_hi")),
                coefficient=_f(gamma.sel(non_media_channel=ch)) if gamma is not None else None))

    def contributions():
        kpi = np.asarray(mmm.model_context.kpi, dtype=float)
        if not use_kpi:
            kpi = kpi * np.asarray(mmm.model_context.revenue_per_kpi, dtype=float)
        bl = an.baseline_summary_metrics(use_kpi=use_kpi, confidence_level=confidence_level)
        media = [c.pct_of_outcome for c in sc.channels if c.kind == "paid"]
        om = [c.pct_of_outcome for c in sc.channels if c.kind == "organic"]
        nm = [n.pct_of_outcome for n in sc.non_media]
        sc.contributions = Contributions(
            total_outcome=_f(kpi.sum()),
            baseline_pct=_f(bl["pct_of_contribution"].sel(distribution="posterior", metric="mean")),
            media_pct=_sum(media), non_media_pct=_sum(nm) if non_media else 0.0,
            organic_pct=_sum(om) if om else 0.0)

    def negative_baseline():
        sc.negative_baseline_probability = _f(an.negative_baseline_probability(use_kpi=use_kpi))

    def prior_shift():
        if "prior" not in idata.groups():
            return
        organic_param = "contribution_om" if "contribution_om" in idata.posterior else "beta_om"
        for param, dim in (("roi_m", "media_channel"), ("roi_rf", "rf_channel"),
                           ("gamma_n", "non_media_channel"), (organic_param, "organic_media_channel")):
            if param not in idata.posterior or param not in idata.prior:
                continue
            pr, po = idata.prior[param], idata.posterior[param]
            pm, ps = pr.mean(("chain", "draw")), pr.std(("chain", "draw"))
            qm, qs = po.mean(("chain", "draw")), po.std(("chain", "draw"))
            for ch in po[dim].values:
                sel = {dim: ch}
                a, b, c, d = (_f(x.sel(sel)) for x in (pm, ps, qm, qs))
                ok = a is not None and c is not None and b
                edge = _beyond_prior(pr.sel(sel).values, po.sel(sel).values)
                sc.prior_shift.append(PriorShift(
                    parameter=param, variable=str(ch), prior_mean=a, prior_sd=b,
                    posterior_mean=c, posterior_sd=d,
                    shift_sd=abs(c - a) / b if ok else None,
                    sd_ratio=d / b if b and d is not None else None, **edge))
        sc.warnings.extend(held_by_prior_warnings(sc))

    section("fit", fit)
    section("convergence", convergence)
    section("health", health)
    section("channels", channels)
    if organic or non_media:
        section("non_media", non_paid)
    section("contributions", contributions)
    section("negative_baseline", negative_baseline)
    section("prior_shift", prior_shift)
    sc.seconds = round(time.time() - t0, 2)
    return sc


def _f(x) -> float | None:
    """Scalar (numpy / xarray / tensor) -> float, None for NaN/inf."""
    try:
        v = float(np.asarray(getattr(x, "values", x)))
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _sum(xs: list[float | None]) -> float | None:
    return None if not xs or any(x is None for x in xs) else float(sum(xs))


def _coords(da) -> list:
    return [] if da is None else list(da.values)


def _safe(fn) -> str:
    try:
        return str(fn())
    except Exception:  # noqa: BLE001 - message templates can lack details
        return ""
