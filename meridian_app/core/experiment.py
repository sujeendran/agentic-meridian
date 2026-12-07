"""Experiments (S5): scenario changes, materialization, knot suggestions and ranking.

Pure logic on configs, packages and stored results (docs/S5_SPEC.md). The engine that
runs scenarios lives in api/actions/experiments.py; package retargeting (pooled <-> year
split) happens there too, before `materialize` applies the remaining changes.
"""
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from meridian_app.core.config import (MEDIA_PARAMS, NON_MEDIA_PARAMS, CONTROL_PARAMS, ORGANIC_PARAMS, Holdout,
                                      ModelConfig, ParamPrior, TimeEffect)
from meridian_app.core.datapkg import DataPackage

ROLE_FIELDS = {"media": "media", "non_media": "non_media_treatments", "control": "controls",
               "organic_media": "organic_media"}
PACKAGE_ROLE = {"media": ("media",), "non_media": ("non_media", "control"), "control": ("non_media", "control"),
                "organic_media": ("organic_media",)}
WIDTH_PARAMS = ("roi_m", "contribution_n")
MERIDIAN_ROI_DEFAULT = (0.2, 0.9)  # LogNormal(0.2, 0.9), Meridian's default roi_m prior
S_CURVE_SLOPE = (0.7, 0.4)  # LogNormal slope_m prior that allows S-shaped Hill curves


class VariableChange(BaseModel):
    variable: str = Field(description="Dictionary variable id")
    role: Literal["media", "non_media", "control", "organic_media", "out"] = Field(
        description="media / non_media (treatment) / control / organic_media (no spend: synergy, competitor, "
                    "PR), or out to drop it from the model")


class RoiPrior(BaseModel):
    """A media channel's ROI prior as a 90% interval (S3's convention): LogNormal fitted to it."""
    variable: str = Field(description="Media variable id")
    lo: float = Field(gt=0, description="5th percentile of ROI (revenue per unit of spend)")
    hi: float = Field(gt=0, description="95th percentile of ROI")

    @model_validator(mode="after")
    def _check(self):
        if not self.lo < self.hi:
            raise ValueError(f"roi prior for {self.variable}: lo must be < hi")
        return self


class ContributionPrior(BaseModel):
    """A non-media treatment's or organic medium's contribution prior (S3's convention): sign,
    optional size. Organic media effects are positive in Meridian."""
    variable: str = Field(description="Non-media treatment or organic media id")
    effect: Literal["positive", "negative", "either"] = Field(description="Does it raise or lower the KPI")
    pct: float | None = Field(None, ge=0, le=100, description="Typical size, % of total outcome (absolute); "
                              "default: the middle of lo–hi")
    lo: float | None = Field(None, ge=0, le=100, description="5th percentile of the size, %")
    hi: float | None = Field(None, ge=0, le=100, description="95th percentile of the size, %")

    @model_validator(mode="after")
    def _check(self):
        if (self.lo is None) != (self.hi is None):
            raise ValueError(f"contribution prior for {self.variable}: give both lo and hi, or neither")
        if self.lo is not None and not self.lo < self.hi:
            raise ValueError(f"contribution prior for {self.variable}: lo must be < hi")
        return self


class ScenarioChanges(BaseModel):
    """Changes to the base config; omitted fields keep the base value."""
    package_id: str | None = Field(None, description="Move onto another package (e.g. pooled <-> year split)")
    variables: list[VariableChange] = Field(default_factory=list, description="Role changes / drops")
    media_input: Literal["exposure", "spend"] | None = None
    max_lag: int | None = Field(None, ge=0, le=52)
    adstock_decay: Literal["geometric", "binomial"] | None = None
    hill_before_adstock: bool | None = None
    media_prior_type: Literal["roi", "mroi", "contribution", "coefficient"] | None = None
    non_media_baseline: Literal["min", "max"] | None = None
    organic_media_prior_type: Literal["contribution", "coefficient"] | None = Field(
        None, description="contribution (share of outcome, the default) or coefficient (per-unit "
        "effect; check its implied share in stage-0)")
    time_effect: TimeEffect | None = Field(None, description="aks / n_knots / knot_list")
    spaced_knots: int | None = Field(None, ge=1, description="Instead of time_effect: this many knots "
                                     "spaced over the training weeks (see avoid_spikes)")
    avoid_spikes: bool = Field(True, description="spaced_knots: move knots off KPI spike weeks")
    holdout: Holdout | None = Field(None, description="none, or the last N weeks held out")
    prior_width: float | None = Field(None, gt=0, le=10, description="Multiply the scale of roi_m and "
                                      "contribution_n priors (agent: 0.5-2, the approved envelope)")
    s_curve: bool | None = Field(None, description="true: slope_m prior allowing S-shaped curves; "
                                 "false: back to concave (Meridian default)")
    roi_priors: list[RoiPrior] = Field(default_factory=list, description="Per-channel ROI priors as 90% intervals")
    contribution_priors: list[ContributionPrior] = Field(default_factory=list,
                                                         description="Per-variable non-media contribution priors")
    priors: list[ParamPrior] = Field(default_factory=list, description="Explicit prior overrides (upserted)")

    @model_validator(mode="after")
    def _check(self):
        if self.time_effect is not None and self.spaced_knots is not None:
            raise ValueError("give time_effect or spaced_knots, not both")
        for what, items in (("variables", self.variables), ("roi_priors", self.roi_priors),
                            ("contribution_priors", self.contribution_priors)):
            seen = [c.variable for c in items]
            dupes = sorted({v for v in seen if seen.count(v) > 1})
            if dupes:
                raise ValueError(f"{what} lists a variable twice: {dupes}")
        return self

    def describe(self) -> str:
        """Short human summary, e.g. 'package pkg_x; tv out; 12 spaced knots (avoid spikes)'."""
        parts = []
        if self.package_id:
            parts.append(f"package {self.package_id}")
        for c in self.variables:
            parts.append(f"{c.variable} {'out' if c.role == 'out' else '→ ' + c.role}")
        for f in ("media_input", "max_lag", "adstock_decay", "hill_before_adstock", "media_prior_type",
                  "non_media_baseline", "organic_media_prior_type"):
            v = getattr(self, f)
            if v is not None:
                parts.append(f"{f}={v}")
        if self.time_effect is not None:
            te = self.time_effect
            parts.append({"aks": "AKS", "n_knots": f"{te.n_knots} knots",
                          "knot_list": f"knots {te.knot_locations}"}[te.mode])
        if self.spaced_knots is not None:
            parts.append(f"{self.spaced_knots} spaced knots" + (" (avoid spikes)" if self.avoid_spikes else ""))
        if self.holdout is not None:
            parts.append("no holdout" if self.holdout.mode == "none" else f"holdout {self.holdout.n_weeks}w")
        if self.prior_width is not None:
            parts.append(f"prior width ×{self.prior_width:g}")
        if self.s_curve is not None:
            parts.append("S-curves" if self.s_curve else "concave curves")
        if self.roi_priors:
            parts.append("ROI priors: " + ", ".join(f"{p.variable} {p.lo:g}–{p.hi:g}" for p in self.roi_priors[:4])
                         + (f" (+{len(self.roi_priors) - 4})" if len(self.roi_priors) > 4 else ""))
        if self.contribution_priors:
            parts.append("contribution priors: " + ", ".join(
                f"{p.variable} {p.effect}" + (f" ~{p.pct:g}%" if p.pct is not None else "")
                + (f" ({p.lo:g}–{p.hi:g}%)" if p.lo is not None and p.hi is not None else "")
                for p in self.contribution_priors[:4])
                + (f" (+{len(self.contribution_priors) - 4})" if len(self.contribution_priors) > 4 else ""))
        if self.priors:
            parts.append(f"{len(self.priors)} prior override(s)")
        return "; ".join(parts) or "no changes (the base config)"


def prior_echo(shifts: list) -> int | None:
    """Variables whose posterior barely moved from the prior (sd ratio > 0.9 and shift < 0.2
    prior sd); None without prior-shift data. Takes PriorShift models or their dicts."""
    if not shifts:
        return None
    get = (lambda s, k: s.get(k)) if isinstance(shifts[0], dict) else getattr
    return sum(1 for s in shifts if get(s, "sd_ratio") is not None and get(s, "shift_sd") is not None
               and get(s, "sd_ratio") > 0.9 and get(s, "shift_sd") < 0.2)


def prior_overrides(changes: ScenarioChanges, *, non_media_baseline: str = "min",
                    organic: set[str] | frozenset = frozenset()) -> list[ParamPrior]:
    """The ParamPriors a scenario sets explicitly (natural-scale fields converted as S3 does).
    Contribution priors of organic media (`organic` ids) go to contribution_om."""
    from meridian_app.core.priors import contribution_item, contribution_sign, roi_item
    out = [roi_item(p.variable, p.lo, p.hi, source="agent", rationale=f"scenario: ROI {p.lo:g}–{p.hi:g}").to_prior()
           for p in changes.roi_priors]
    for p in changes.contribution_priors:
        if p.variable in organic:
            out.append(contribution_item(p.variable, "positive", abs_pct=p.pct, abs_lo=p.lo, abs_hi=p.hi,
                                         source="agent", rationale="scenario: organic effect",
                                         parameter="contribution_om").to_prior())
            continue
        sign = contribution_sign(p.effect, non_media_baseline) if p.effect != "either" else "either"
        out.append(contribution_item(p.variable, sign, abs_pct=p.pct, abs_lo=p.lo, abs_hi=p.hi, source="agent",
                                     rationale=f"scenario: {p.effect} effect").to_prior())
    return out + list(changes.priors)


def organic_default_prior(priors: dict) -> ParamPrior | None:
    """Meridian's default contribution_om prior (a Beta) can't be expressed, so per-variable
    contribution_om priors need a default entry for the other organic media: sign-only positive."""
    from meridian_app.core.priors import SIGN_ONLY_SCALE
    if any(k[0] == "contribution_om" and k[1] is not None for k in priors) and ("contribution_om", None) not in priors:
        return ParamPrior(parameter="contribution_om", family="truncated_normal", loc=0.0, scale=SIGN_ONLY_SCALE,
                          low=0.0, high=1.0, source="agent",
                          rationale="default for organic media without their own prior (sign only)")
    return None


# ---- knots ---------------------------------------------------------------------------------


def spike_weeks(kpi, threshold: float = 3.0) -> set[int]:
    """Weeks whose KPI is more than `threshold` scaled MADs from its 9-week rolling median
    (the kpi_outlier validator's rule, with a lower threshold)."""
    import pandas as pd
    k = pd.Series(np.asarray(kpi, dtype=float))
    if len(k) < 9:
        return set()
    dev = (k - k.rolling(9, center=True, min_periods=3).median()).abs()
    mad = float(dev.median())
    if not mad > 0:
        return set()
    return {int(i) for i in np.flatnonzero((dev > threshold * 1.4826 * mad).to_numpy())}


def suggest_knots(n_times: int, n_knots: int, kpi=None, *, holdout_weeks: int = 0,
                  avoid_spikes: bool = True) -> list[int]:
    """`n_knots` knot locations spaced evenly over the training weeks; with avoid_spikes,
    a knot on a KPI spike week moves to the nearest free non-spike week."""
    train = n_times - holdout_weeks
    if train < 2:
        raise ValueError("no training weeks left")
    if not 1 <= n_knots < train:
        raise ValueError(f"n_knots must be between 1 and {train - 1} (training weeks - 1)")
    knots = [int(round(x)) for x in np.linspace(0, train - 1, n_knots)] if n_knots > 1 else [0]
    if avoid_spikes and kpi is not None:
        spikes = spike_weeks(np.asarray(kpi, dtype=float)[:train])
        placed: list[int] = []
        for k in knots:
            for d in range(train):
                cands = [c for c in (k - d, k + d) if 0 <= c < train and c not in spikes and c not in placed]
                if cands:
                    placed.append(cands[0])
                    break
            else:
                placed.append(k)
        knots = placed
    return sorted(set(knots))


def knots_on_spikes_warning(knots, kpi, max_p: float = 0.05) -> str | None:
    """A stage-0 warning when automatic knots sit on KPI spike weeks far more often than
    chance: the time effect then follows those peaks instead of the drivers.

    Chance: if the knots were placed at random, each spike week would be a knot with
    probability knots / weeks; warn when at least 2 spikes are knots and the binomial tail
    P(X >= hits) is below max_p. None if not."""
    from math import comb
    kpi = np.asarray(kpi, dtype=float)
    n = len(kpi)
    spikes = sorted(spike_weeks(kpi))
    placed = {int(k) for k in knots}
    hit = [s for s in spikes if s in placed]
    if n == 0 or len(hit) < 2:
        return None
    p, m = min(len(placed) / n, 1.0), len(spikes)
    tail = sum(comb(m, i) * p ** i * (1 - p) ** (m - i) for i in range(len(hit), m + 1))
    if tail >= max_p:
        return None
    return (f"AKS put knots on {len(hit)} of the {len(spikes)} KPI spike weeks (weeks {', '.join(map(str, hit))}); "
            f"chance alone would put about {p * m:.0f} there. The time effect can then follow those peaks "
            "instead of the drivers, which shows as a high in-sample fit with a high baseline share, promotion "
            "effects near zero or a price effect with the wrong sign. Compare with knots spaced to avoid the "
            "spikes (suggest_knots) before trusting this fit")


def default_knot_count(train_weeks: int) -> int:
    """Knots used when a holdout replaces AKS: about one per 8 training weeks."""
    return max(2, min(train_weeks - 1, round(train_weeks / 8)))


# ---- materialize -----------------------------------------------------------------------------


class ChangeError(ValueError):
    pass


def _params_for(role: str) -> tuple[str, ...]:
    return {"media": MEDIA_PARAMS, "non_media": NON_MEDIA_PARAMS, "control": CONTROL_PARAMS,
            "organic_media": ORGANIC_PARAMS}[role]


def kpi_by_week(pkg: DataPackage, kpi: str):
    """(n_times, KPI summed over geos per week) for knot placement."""
    frame = pkg.frame()
    series = frame.groupby("time")[pkg.var(kpi).column].sum().sort_index()
    return len(series), series.to_numpy(dtype=float)


def materialize(base: ModelConfig, changes: ScenarioChanges, pkg: DataPackage, *, name: str,
                n_times: int | None = None, kpi_series=None) -> tuple[dict, list[str]]:
    """The scenario's config body (base already moved onto `pkg` if the package changed) and
    notes on automatic adjustments. Raises ChangeError for changes the package can't take.
    n_times / kpi_series (kpi_by_week) are needed for spaced knots and holdouts."""
    body = base.model_dump()
    notes: list[str] = []
    ids = {v.id: v for v in pkg.dictionary}
    roles = {r: list(body[f]) for r, f in ROLE_FIELDS.items()}
    for ch in changes.variables:
        v = ids.get(ch.variable)
        if v is None:
            raise ChangeError(f"variable {ch.variable!r} is not in package {pkg.meta.id}")
        for r in roles:
            roles[r] = [x for x in roles[r] if x != ch.variable]
        if ch.role == "out":
            continue
        if v.role not in PACKAGE_ROLE[ch.role]:
            raise ChangeError(f"{ch.variable} is '{v.role}' in the package"
                              + (f" ({v.excluded_reason})" if v.excluded_reason else "")
                              + f", so it can't be {ch.role}; edit the package dictionary to use it")
        roles[ch.role].append(ch.variable)
    for r, f in ROLE_FIELDS.items():
        body[f] = roles[r]
    # priors only for variables still in a role that takes that parameter
    keep = []
    for p in body["priors"]:
        if p["variable"] is None:
            keep.append(p)
            continue
        role = next((r for r, vs in roles.items() if p["variable"] in vs), None)
        if role is not None and p["parameter"] in _params_for(role):
            keep.append(p)
    if len(keep) < len(body["priors"]):
        notes.append(f"dropped {len(body['priors']) - len(keep)} prior(s) of variables that left their role")
    body["priors"] = keep

    for f in ("media_input", "max_lag", "adstock_decay", "hill_before_adstock", "media_prior_type",
              "non_media_baseline", "organic_media_prior_type"):
        v = getattr(changes, f)
        if v is not None:
            body[f] = v
    if changes.holdout is not None:
        body["holdout"] = changes.holdout.model_dump()
    if changes.time_effect is not None:
        body["time_effect"] = changes.time_effect.model_dump()

    hold = body["holdout"]["n_weeks"] if body["holdout"]["mode"] == "last_n_weeks" else 0
    if changes.spaced_knots is not None or (hold and body["time_effect"]["mode"] == "aks"):
        if n_times is None:
            raise ChangeError("n_times is needed for spaced knots and holdouts")
        n = changes.spaced_knots or default_knot_count(n_times - hold)
        knots = suggest_knots(n_times, n, kpi_series, holdout_weeks=hold,
                              avoid_spikes=changes.avoid_spikes)
        if changes.spaced_knots is None:
            notes.append(f"AKS sees holdout weeks, so it was replaced by {len(knots)} knots spaced over "
                         f"the {n_times - hold} training weeks")
        elif len(knots) < n:
            notes.append(f"{n - len(knots)} knot(s) merged while avoiding spike weeks")
        body["time_effect"] = {"mode": "knot_list", "n_knots": None, "knot_locations": knots}

    priors = {(p["parameter"], p["variable"]): p for p in body["priors"]}
    if changes.prior_width is not None:
        w = changes.prior_width
        if body["media_prior_type"] == "roi" and not any(p == "roi_m" for p, _ in priors):
            loc, scale = MERIDIAN_ROI_DEFAULT
            priors[("roi_m", None)] = ParamPrior(parameter="roi_m", family="lognormal", loc=loc, scale=scale,
                                                 source="meridian_default").model_dump()
        n = 0
        for (param, _), p in priors.items():
            if param in WIDTH_PARAMS and p["family"] != "deterministic" and p["scale"] is not None:
                p["scale"] = p["scale"] * w
                p["rationale"] = (p.get("rationale") or "") + f" [width ×{w:g}]"
                n += 1
        notes.append(f"scaled {n} prior(s) by ×{w:g}")
    if changes.s_curve is True:
        loc, scale = S_CURVE_SLOPE
        priors = {k: p for k, p in priors.items() if k[0] != "slope_m"}
        priors[("slope_m", None)] = ParamPrior(parameter="slope_m", family="lognormal", loc=loc, scale=scale,
                                               source="agent", rationale="S-curve scenario").model_dump()
        notes.append("S-curves: convergence is harder and the optimizer may miss the global optimum")
    elif changes.s_curve is False:
        priors = {k: p for k, p in priors.items() if k[0] != "slope_m"}
    for p in changes.roi_priors:
        if p.variable not in roles["media"]:
            raise ChangeError(f"ROI prior for {p.variable}: not a media variable of this model")
    if changes.roi_priors and body["media_prior_type"] != "roi":
        raise ChangeError(f"ROI priors need media_prior_type roi (this model uses {body['media_prior_type']})")
    for p in changes.contribution_priors:
        if p.variable in roles["organic_media"]:
            if p.effect != "positive":
                raise ChangeError(f"contribution prior for {p.variable}: organic media effects are positive in "
                                  "Meridian, so use effect positive")
            if body["organic_media_prior_type"] != "contribution":
                raise ChangeError("contribution priors for organic media need organic_media_prior_type contribution")
        elif p.variable not in roles["non_media"]:
            raise ChangeError(f"contribution prior for {p.variable}: not a non-media treatment or organic medium "
                              "of this model")
        elif body["non_media_treatments_prior_type"] != "contribution":
            raise ChangeError("contribution priors need non_media_treatments_prior_type contribution")
    for p in prior_overrides(changes, non_media_baseline=body["non_media_baseline"],
                             organic=set(roles["organic_media"])):
        priors[(p.parameter, p.variable)] = p.model_dump()
    if (default := organic_default_prior(priors)) is not None:
        priors[("contribution_om", None)] = default.model_dump()
        notes.append("added a sign-only default contribution_om prior for organic media without their own")
    body["priors"] = list(priors.values())
    body["name"] = name
    return body, notes


# ---- scoring and ranking ---------------------------------------------------------------------


class ScenarioScore(BaseModel):
    run_id: int
    stage: Literal["screen", "confirm"]
    gates_passed: bool = False
    gate_failures: list[str] = Field(default_factory=list)
    score: float | None = Field(None, description="Weighted pass rate over the expectations, 0-1")
    n_pass: int = 0
    n_fail: int = 0
    n_na: int = 0
    failed: list[str] = Field(default_factory=list, description="Failed checks (label: subject)")
    eval_set: str | None = None
    r2: float | None = None
    mape: float | None = None
    wmape: float | None = None
    baseline_pct: float | None = None
    max_rhat: float | None = None
    prior_echo: int | None = Field(None, description="Variables whose posterior barely moved from the prior")


def score_run(run_id: int, stage: str, report, scorecard, weights: dict[int, float]) -> ScenarioScore:
    """Score one run from its expectation report (core.expectations) and scorecard."""
    checks = [c for c in report.checks if not (stage == "screen" and c.type == "convergence_target")]
    out = ScenarioScore(run_id=run_id, stage=stage)
    by_exp: dict[object, list] = {}
    for c in checks:
        if c.status == "na":
            out.n_na += 1
            continue
        out.n_pass += c.status == "pass"
        out.n_fail += c.status == "fail"
        by_exp.setdefault(c.expectation_id, []).append(c)
        if c.status == "fail":
            out.failed.append(f"{c.label}: {c.subject}")
            if c.severity == "hard":
                out.gate_failures.append(f"hard expectation failed: {c.label} ({c.subject})")
            elif c.type == "fit_target":  # a model that misses the fit targets doesn't describe the data
                val = f" (got {c.value:.3g})" if c.value is not None else ""
                out.gate_failures.append(f"fit target missed: {c.label}{val}")
    num = den = 0.0
    for eid, cs in by_exp.items():
        w = weights.get(eid, 1.0) if eid is not None else 1.0
        num += w * sum(c.status == "pass" for c in cs) / len(cs)
        den += w
    out.score = round(num / den, 4) if den > 0 else None
    if scorecard is not None:
        fit = scorecard.fit_for("test") or scorecard.fit_for("all")
        if fit:
            out.eval_set, out.r2, out.mape, out.wmape = fit.eval_set, fit.r2, fit.mape, fit.wmape
        out.baseline_pct = scorecard.contributions.baseline_pct if scorecard.contributions else None
        out.max_rhat = scorecard.convergence.max_rhat
        out.prior_echo = prior_echo(scorecard.prior_shift or [])
    if out.r2 is not None and out.r2 < 0 and not any(g.startswith("fit target missed") for g in out.gate_failures):
        out.gate_failures.append(f"fit worse than the mean: {out.eval_set} R² {out.r2:.3g}")
    if stage == "confirm" and not any(c.type == "convergence_target" for c in checks) \
            and out.max_rhat is not None and out.max_rhat > 1.2:
        out.gate_failures.append(f"not converged: max R-hat {out.max_rhat:.2f} > 1.2")
    if stage == "confirm":
        for c in checks:
            if c.type == "convergence_target" and c.status == "fail" and c.severity != "hard":
                out.gate_failures.append(f"convergence target missed: {c.label} (got {c.value:.2f})")
    out.gates_passed = not out.gate_failures
    return out


def rank_key(score: ScenarioScore | None):
    """Sort key. Gates passed first, by score (desc) then wMAPE (asc). Then the gate failures:
    fewest failed gates, then best fit (wMAPE), then score, since business checks on a model
    that misses its fit targets mean little. Unscored last."""
    inf = float("inf")
    if score is None:
        return (2, 0, inf, 0.0)
    s = -(score.score if score.score is not None else -1.0)
    w = score.wmape if score.wmape is not None else inf
    if score.gates_passed:
        return (0, 0, s, w)
    return (1, len(score.gate_failures), w, s)
