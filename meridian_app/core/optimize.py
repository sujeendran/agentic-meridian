"""Budget optimization scenarios on a fitted run (Meridian BudgetOptimizer).

Request -> Meridian mapping (docs/ENHANCEMENT_PLAN.md §4 Goal 4):
- window: Window; "forward" plans default to latest_52 (that year's flighting
  stands in for the next), "historical" to the whole modeled period.
- objective fixed_budget (budget default = historical spend in the window, or
  scaled by budget_change_pct) | target_roi | target_mroi (flexible budget).
- Per-channel bounds are relative to the channel's center c = budget * share of
  historical spend: Meridian's spend_constraint_lower in [0, 1] and upper >= 0.
  Absolute [min_spend, max_spend] convert to lower = 1 - min/c, upper = max/c - 1.
  locked -> lower = upper = 0. excluded -> pct_of_spend 0 for that channel (its
  budget share is redistributed); the "current" side still uses historical spend.
- Precedence per channel: locked / excluded override everything else (both at
  once is an error); otherwise an absolute min_spend / max_spend overrides the
  percent bound on its side (lower_pct / upper_pct, else the request defaults).
  Locked keeps the channel at its historical spend in the window. The remaining
  budget is shared by the optimized channels in historical proportion (the
  centers c); when an absolute range does not bracket c, the centers are moved
  inside the ranges (others absorb the difference) before encoding for Meridian.
- "Current" is always the historical spend in the window, so with a budget change
  the lift includes the effect of the change.
- Units: spend and incremental outcome in the window (outcome = revenue, or KPI
  units without revenue_per_kpi); every *_pct is in percent (6.8 = +6.8%), as
  budget_change_pct, lower_pct and upper_pct.
- Channels with zero spend in the window are auto-excluded (Meridian pins them).
- Flexible objectives (target_roi / target_mroi) default to Meridian's +/-100%
  bounds when the request leaves default_lower_pct / default_upper_pct unset
  (with_objective_defaults; the stored request shows what was applied).
- Group constraints (e.g. TV total <= $X): Meridian has no grouped bounds, so
  when any are given the allocation is an app-side greedy search over the
  OptimizationGrid arrays (spend_grid / incremental_outcome_grid): start every
  channel at its lower bound, satisfy group minimums, then repeatedly add one
  grid step to the channel with the best marginal incremental outcome per dollar
  that keeps every channel/group bound and the budget (fixed) or target
  (flexible). Otherwise grid.optimize(...) is used directly.
- Grid reuse: one "envelope" grid per (run, window, use_kpi), sized to the
  widest bounds the request family allows, cached in the warm CPU worker; a
  request outside it rebuilds the grid (noted in `notes`).

How it is built:
- Envelope: every channel from 0 to max(2x its historical spend, 1.25x the
  largest upper bound requested), on Meridian's own spend step (gtol 1e-4 ->
  $10k for a ~$22M budget). That covers fixed-budget what-ifs, exclusions and
  Meridian's flexible-budget default (+/-100%). Meridian's create_optimization_grid
  evaluates the posterior mean once per grid row (799 rows, ~45 s for +/-30%
  alone); here only ANCHORS spend levels per channel (quadratically spaced, dense
  near zero) are evaluated exactly with the same computation
  (Analyzer.incremental_outcome on scaled media, posterior mean) and the rest is
  PCHIP-interpolated (channels with <= ANCHORS grid points are exact). A [0, 2x]
  envelope   builds in a few seconds; every build checks the interpolation against
  exact values at anchor midpoints (the error tolerance is checked against the
  above INTERP_TOL the anchors double), and the allocation matched Meridian's
  exact grid to the dollar.
- Allocation: Meridian's own OptimizationGrid.optimize (hill climbing) on the
  cached grid, or greedy_allocate (the same climb plus group caps).
- Metrics: exact, on the full posterior, at the current and optimized spend:
  Analyzer.incremental_outcome with media scaled by spend/historical (the same
  math as BudgetOptimizer._create_budget_dataset, verified equal to its
  optimized_data), so every number has a CI, including the optimized total.
"""
import math
import time
import warnings
from dataclasses import dataclass
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from meridian_app import settings  # noqa: F401  sets MERIDIAN_BACKEND before Meridian loads
from meridian_app.core.window import ResolvedWindow, Window

Objective = Literal["fixed_budget", "target_roi", "target_mroi"]


class ChannelConstraint(BaseModel):
    channel: str = Field(description="Meridian channel name (as in the scorecard / curves)")
    lower_pct: float | None = Field(None, le=0, ge=-100, description="e.g. -30 = may drop 30% below center")
    upper_pct: float | None = Field(None, ge=0, description="e.g. 50 = may rise 50% above center")
    min_spend: float | None = Field(None, ge=0, description="absolute floor in the window")
    max_spend: float | None = Field(None, ge=0, description="absolute cap in the window")
    locked: bool = Field(False, description="keep at historical spend")
    excluded: bool = Field(False, description="force to zero spend")


class GroupConstraint(BaseModel):
    name: str = Field(description="label, e.g. 'TV' or a driver name")
    channels: list[str] = Field(min_length=1)
    min_spend: float | None = Field(None, ge=0)
    max_spend: float | None = Field(None, ge=0)


class OptimizationRequest(BaseModel):
    run_id: int
    name: str = ""
    mode: Literal["forward", "historical"] = "forward"
    window: Window | None = Field(None, description="override; default latest_52 (forward) or all (historical)")
    objective: Objective = "fixed_budget"
    budget: float | None = Field(None, gt=0, description="fixed_budget total for the window")
    budget_change_pct: float | None = Field(None, description="fixed_budget: historical spend scaled by this %")
    target_value: float | None = Field(None, gt=0, description="target_roi / target_mroi value")
    default_lower_pct: float = Field(-30, le=0, ge=-100)
    default_upper_pct: float = Field(30, ge=0)
    channel_constraints: list[ChannelConstraint] = Field(default_factory=list)
    group_constraints: list[GroupConstraint] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self):
        if self.objective != "fixed_budget" and self.target_value is None:
            raise ValueError(f"{self.objective} needs target_value")
        if self.budget is not None and self.budget_change_pct is not None:
            raise ValueError("give budget or budget_change_pct, not both")
        names = [c.channel for c in self.channel_constraints]
        if len(names) != len(set(names)):
            raise ValueError("one channel_constraint per channel")
        return self

    def resolved_window(self) -> Window:
        return self.window or Window(mode="latest_52" if self.mode == "forward" else "all")


class ChannelAllocation(BaseModel):
    channel: str
    variable: str | None = None
    current_spend: float
    optimized_spend: float
    delta_spend: float
    delta_pct: float | None = Field(None, description="percent: 6.8 = +6.8% vs current")
    lower_bound: float  # absolute spend bounds actually applied
    upper_bound: float
    current_incremental: float
    optimized_incremental: float
    current_roas: float | None = None
    optimized_roas: float | None = None
    optimized_mroas: float | None = None
    optimized_cpik: float | None = None
    status: Literal["optimized", "locked", "excluded", "no_spend"] = "optimized"


class OptimizationTotals(BaseModel):
    current_spend: float
    optimized_spend: float
    current_incremental: float
    optimized_incremental: float
    lift: float
    lift_pct: float | None = Field(None, description="percent: 6.8 = +6.8% vs current")
    current_roas: float | None = None
    optimized_roas: float | None = None
    optimized_incremental_lo: float | None = None
    optimized_incremental_hi: float | None = None
    # Second baseline, only when the budget changes: the historical channel mix scaled to the
    # new budget (Meridian's own comparison). lift_pct above includes what the budget change
    # itself buys; lift_vs_scaled_mix_pct isolates the reallocation.
    scaled_mix_incremental: float | None = None
    lift_vs_scaled_mix: float | None = None
    lift_vs_scaled_mix_pct: float | None = Field(None, description="percent, vs the scaled historical mix")


class GroupResult(BaseModel):
    name: str
    channels: list[str]
    current_spend: float
    optimized_spend: float
    min_spend: float | None = None
    max_spend: float | None = None
    binding: bool = Field(False, description="the optimized total sits at the min or max "
                                             "(within half a grid step)")


class OptimizationResult(BaseModel):
    run_id: int
    request: OptimizationRequest
    window: ResolvedWindow
    outcome: Literal["revenue", "kpi"]
    method: Literal["meridian", "group_greedy"]
    totals: OptimizationTotals
    channels: list[ChannelAllocation]
    groups: list[GroupResult] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    seconds: float | None = None
    fake: bool = False


GTOL = 1e-4  # Meridian's default grid tolerance (BudgetOptimizer.optimize)
ENVELOPE_UPPER = 2.0  # envelope covers each channel from 0 to at least 2x its historical spend
ENVELOPE_HEADROOM = 1.25  # ... and this much above the largest upper bound requested
REBUILD_HEADROOM = 1.5  # growth when a request falls outside a cached envelope
ANCHORS = 64  # exact posterior-mean evaluations per channel (denser near 0); PCHIP in between
INTERP_TOL = 1e-4  # max interpolation error / channel outcome before the anchors double
FLEXIBLE_DEFAULT_PCT = 100.0  # Meridian's flexible default (SPEND_CONSTRAINT_DEFAULT_FLEXIBLE_BUDGET)
_EPS = 1e-6


def with_objective_defaults(request: OptimizationRequest) -> OptimizationRequest:
    """Flexible objectives get Meridian's +/-100% default bounds unless the request set them.

    Apply before storing a request: its JSON then carries the bounds that were used.
    """
    if request.objective == "fixed_budget":
        return request
    update = {f: sign * FLEXIBLE_DEFAULT_PCT
              for f, sign in (("default_lower_pct", -1), ("default_upper_pct", 1))
              if f not in request.model_fields_set}
    if not update:
        return request
    return OptimizationRequest.model_validate({**request.model_dump(), **update})


# --- grid arithmetic mirrored from Meridian 2.0 (pure numpy, no Meridian import) ----------

def round_factor(budget: float, gtol: float = GTOL) -> int:
    """Digits to round spend to (optimizer.get_round_factor, optimizer.py:3019): step = 10**-rf."""
    tolerance = budget * gtol
    if budget <= 0:
        raise ValueError("budget must be greater than zero")
    return 0 if tolerance < 1.0 else -int(math.log10(tolerance)) - 1


def rounded_bounds(spend: np.ndarray, rf: int, lower: np.ndarray, upper: np.ndarray
                   ) -> tuple[np.ndarray, np.ndarray]:
    """Integer spend bounds Meridian applies (optimizer.get_optimization_bounds, optimizer.py:2978)."""
    rounded = np.round(spend, rf).astype(int)
    lo = np.round(np.maximum(1 - np.asarray(lower, float), 0) * rounded, rf).astype(int)
    hi = np.round((1 + np.asarray(upper, float)) * rounded, rf).astype(int)
    return lo, hi


def trim(spend_grid: np.ndarray, inc_grid: np.ndarray, lo: np.ndarray, hi: np.ndarray
         ) -> tuple[np.ndarray, np.ndarray]:
    """Grid rows inside [lo, hi] per channel, shifted to start at row 0 (NaN-padded).

    Mirrors OptimizationGrid.trim_grids/check_optimization_bounds (optimizer.py:278-373),
    including its ValueError when a bound falls outside the grid.
    """
    errors = []
    cols = []
    for j in range(spend_grid.shape[1]):
        col = spend_grid[:, j]
        if lo[j] < np.nanmin(col) or hi[j] > np.nanmax(col):
            errors.append(f"channel {j}: bounds [{lo[j]}, {hi[j]}] outside "
                          f"[{np.nanmin(col):.0f}, {np.nanmax(col):.0f}]")
            continue
        idx = np.where((col >= lo[j]) & (col <= hi[j]))[0]
        if len(idx) == 0:
            errors.append(f"channel {j}: no grid point in [{lo[j]}, {hi[j]}]")
            continue
        cols.append((col[idx], inc_grid[idx, j]))
    if errors:
        raise ValueError("Spend allocation is not within the grid coverage:\n" + "\n".join(errors))
    rows = max(len(c[0]) for c in cols)
    s_out = np.full((rows, len(cols)), np.nan)
    i_out = np.full((rows, len(cols)), np.nan)
    for j, (sv, iv) in enumerate(cols):
        s_out[:len(sv), j], i_out[:len(iv), j] = sv, iv
    return s_out, i_out


@dataclass
class Group:
    name: str
    idx: np.ndarray  # channel indices
    min_spend: float | None = None
    max_spend: float | None = None


def greedy_allocate(spend_grid: np.ndarray, inc_grid: np.ndarray, *, budget: float | None = None,
                    target_roi: float | None = None, target_mroi: float | None = None,
                    groups: list[Group] = ()) -> np.ndarray:
    """Meridian's hill climbing (OptimizationGrid._grid_search, optimizer.py:375) plus group caps.

    Grids are trimmed (row 0 = each channel's lower bound). Each step moves one channel
    to the later grid point with the best incremental outcome per added dollar (ROI
    rounded to 8 decimals, first maximum in row-major order, as Meridian). Moves that
    would break the budget (fixed) or a group maximum are skipped rather than ending
    the search, so with concave curves and no groups the result equals Meridian's.
    Group minimums are met first (best moves inside the short groups). Flexible stops
    as Meridian: target_mroi when the best move's ROI < target; target_roi when total
    ROI would fall below the target and the move's ROI below the total.
    """
    S = np.asarray(spend_grid, dtype=np.float64)
    inc_g = np.asarray(inc_grid, dtype=np.float64)
    rows, n = S.shape
    pos = np.zeros(n, dtype=int)
    spend, inc = S[0].copy(), inc_g[0].copy()
    if np.isnan(spend).any():
        raise ValueError("every channel needs a lower bound on the grid")
    row_ix = np.arange(rows)[:, None]

    def roi_col(j: int) -> np.ndarray:
        num, den = inc_g[:, j] - inc[j], S[:, j] - spend[j]
        out = np.divide(num, den, out=np.full(rows, np.nan), where=(row_ix[:, 0] > pos[j]) & (den != 0))
        return np.round(out, 8)

    roi = np.column_stack([roi_col(j) for j in range(n)]) if n else np.zeros((rows, 0))
    for g in groups:
        if g.max_spend is not None and spend[g.idx].sum() > g.max_spend + _EPS:
            raise ValueError(f"group {g.name!r}: its channels' minimum spend "
                             f"{spend[g.idx].sum():,.0f} is above the group maximum {g.max_spend:,.0f}")
        if g.min_spend is not None and np.nanmax(S[:, g.idx], axis=0).sum() < g.min_spend - _EPS:
            raise ValueError(f"group {g.name!r}: its channels' maximum spend "
                             f"{np.nanmax(S[:, g.idx], axis=0).sum():,.0f} is below the group minimum "
                             f"{g.min_spend:,.0f}")
    if budget is not None and spend.sum() > budget + _EPS:
        raise ValueError(f"the channel minimums add up to {spend.sum():,.0f}, above the budget "
                         f"{budget:,.0f}")

    def candidates(only: np.ndarray | None = None) -> np.ndarray:
        ok = ~np.isnan(roi)
        if budget is not None:
            ok &= S <= (spend + (budget - spend.sum()) + _EPS)[None, :]
        for g in groups:
            if g.max_spend is not None:
                room = g.max_spend - spend[g.idx].sum()
                ok[:, g.idx] &= S[:, g.idx] <= (spend[g.idx] + room + _EPS)[None, :]
        if only is not None:
            ok[:, ~only] = False
        return np.where(ok, roi, np.nan)

    def best(cand: np.ndarray):
        if np.isnan(cand).all():
            return None
        k, j = np.unravel_index(np.nanargmax(cand), cand.shape)
        return int(k), int(j), float(cand[k, j])

    def move(k: int, j: int):
        spend[j], inc[j], pos[j] = S[k, j], inc_g[k, j], k
        roi[:, j] = roi_col(j)

    while True:  # group minimums first
        short = [g for g in groups if g.min_spend is not None
                 and spend[g.idx].sum() < g.min_spend - _EPS]
        if not short:
            break
        only = np.zeros(n, dtype=bool)
        for g in short:
            only[g.idx] = True
        b = best(candidates(only))
        if b is None:
            names = ", ".join(repr(g.name) for g in short)
            raise ValueError(f"group minimum for {names} cannot be met within the channel bounds"
                             + (", group caps and budget" if budget is not None else " and group caps"))
        move(b[0], b[1])

    while (b := best(candidates())) is not None:
        k, j, r = b
        if target_mroi is not None and r < target_mroi:
            break
        if target_roi is not None:
            new_spend = spend.sum() - spend[j] + S[k, j]
            new_inc = inc.sum() - inc[j] + inc_g[k, j]
            total_roi = new_inc / new_spend if new_spend else 0.0
            if total_roi < target_roi and r < total_roi:
                break
        move(k, j)
    return spend.astype(int)


# --- request -> absolute bounds ------------------------------------------------------------

@dataclass
class Plan:
    """A request resolved against one window's channels and historical spend."""
    channels: list[str]
    hist: np.ndarray  # historical spend in the window: the "current" side
    status: list[str]  # optimized | locked | excluded | no_spend
    budget: float  # fixed: the total to place; flexible: historical total (Meridian's encoding)
    lower: np.ndarray  # absolute bounds requested (not yet rounded to the grid step)
    upper: np.ndarray
    notes: list[str]

    def encode(self) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
        """(pct_of_spend, spend_constraint_lower, spend_constraint_upper) that make Meridian
        apply these absolute bounds, or None if no centers inside the bounds sum to the budget.

        Center c_i is the plan's split of the budget, moved into [lower_i, upper_i] when an
        absolute range does not bracket it (plan §4: "pct_of_spend is adjusted"); the
        others absorb the difference within their own bounds.
        """
        B = self.budget
        fixed = np.array([s != "optimized" for s in self.status])
        free_hist = self.hist[~fixed].sum()
        c = np.where(fixed, self.lower, 0.0)
        if free_hist > 0:
            c[~fixed] = (B - c[fixed].sum()) * self.hist[~fixed] / free_hist
        c = np.clip(c, self.lower, self.upper)
        for _ in range(100):
            gap = B - c.sum()
            if abs(gap) <= _EPS * max(B, 1.0):
                break
            room = (self.upper - c) if gap > 0 else (c - self.lower)
            movable = ~fixed & (room > _EPS)
            if not movable.any():
                return None
            w = np.where(movable, np.maximum(c, 1.0), 0.0)
            c = np.clip(c + gap * w / w.sum(), self.lower, self.upper)
        else:
            return None
        pct = c / B
        with np.errstate(divide="ignore", invalid="ignore"):
            lo = np.where(c > 0, 1 - self.lower / c, 0.0)
            up = np.where(c > 0, self.upper / c - 1, 0.0)
        return pct, np.clip(lo, 0.0, 1.0), np.maximum(up, 0.0)


def plan_bounds(channels: list[str], hist: np.ndarray, request: OptimizationRequest) -> Plan:
    """Absolute per-channel bounds for a request (see the module docstring for the rules)."""
    hist = np.asarray(hist, dtype=np.float64)
    known = set(channels)
    asked = [c.channel for c in request.channel_constraints] + [
        ch for g in request.group_constraints for ch in g.channels]
    unknown = sorted({ch for ch in asked if ch not in known})
    if unknown:
        raise ValueError(f"unknown channel(s) {unknown}; the run's paid channels are {channels}")
    total = float(hist.sum())
    if total <= 0:
        raise ValueError("no paid media spend in this window")
    notes: list[str] = []
    fixed_budget = request.objective == "fixed_budget"
    if not fixed_budget and request.budget is not None:
        raise ValueError("budget only applies to the fixed_budget objective")
    if fixed_budget:
        budget = request.budget or total * (1 + (request.budget_change_pct or 0.0) / 100)
        if budget <= 0:
            raise ValueError("the budget must be positive")
    else:
        budget = total

    by_channel = {c.channel: c for c in request.channel_constraints}
    status = []
    for ch, h in zip(channels, hist):
        con = by_channel.get(ch)
        if con is not None and con.locked and con.excluded:
            raise ValueError(f"{ch}: locked and excluded are exclusive")
        if h <= 0:
            status.append("no_spend")
        elif con is not None and con.excluded:
            status.append("excluded")
        elif con is not None and con.locked:
            status.append("locked")
        else:
            status.append("optimized")
    no_spend = [ch for ch, s in zip(channels, status) if s == "no_spend"]
    if no_spend:
        notes.append(f"No spend in this window, kept at 0 (Meridian scales historical flighting, "
                     f"so these cannot be planned here): {', '.join(no_spend)}.")
    opt = np.array([s == "optimized" for s in status])
    if not opt.any():
        raise ValueError("every channel is locked, excluded or has no spend: nothing to optimize")

    locked = np.array([s == "locked" for s in status])
    lower = np.where(locked, hist, 0.0)
    upper = lower.copy()
    remaining = budget - hist[locked].sum()
    if fixed_budget and remaining <= 0:
        raise ValueError(f"locked channels use {hist[locked].sum():,.0f}, the whole budget "
                         f"{budget:,.0f}")
    # Centers: the optimized channels share what the locked ones leave, in historical
    # proportion (an excluded channel's share is redistributed). Flexible: historical.
    center = np.zeros_like(hist)
    center[opt] = (remaining * hist[opt] / hist[opt].sum()) if fixed_budget else hist[opt]
    for i, ch in enumerate(channels):
        if not opt[i]:
            continue
        con = by_channel.get(ch)
        lo_pct = con.lower_pct if con is not None and con.lower_pct is not None else request.default_lower_pct
        up_pct = con.upper_pct if con is not None and con.upper_pct is not None else request.default_upper_pct
        lower[i] = center[i] * (1 + lo_pct / 100)
        upper[i] = center[i] * (1 + up_pct / 100)
        if con is not None and con.min_spend is not None:
            lower[i] = con.min_spend
        if con is not None and con.max_spend is not None:
            upper[i] = con.max_spend
        if lower[i] > upper[i]:
            raise ValueError(
                f"{ch}: minimum {lower[i]:,.0f} is above maximum {upper[i]:,.0f} (percent bounds "
                f"are around the channel's center {center[i]:,.0f}; give both min_spend and "
                "max_spend, or widen the percent side)")
    if fixed_budget:
        if lower.sum() > budget * (1 + _EPS):
            raise ValueError(f"channel minimums add up to {lower.sum():,.0f}, above the budget "
                             f"{budget:,.0f}: lower the minimums or raise the budget")
        if upper.sum() < budget * (1 - _EPS):
            raise ValueError(f"channel maximums add up to {upper.sum():,.0f}, below the budget "
                             f"{budget:,.0f}: widen the bounds or lower the budget")
    return Plan(channels=list(channels), hist=hist, status=status, budget=float(budget),
                lower=lower, upper=upper, notes=notes)


@dataclass
class Bounds:
    """A plan on the grid: integer bounds, the fixed-budget total and Meridian's encoding."""
    lo: np.ndarray
    hi: np.ndarray
    total: float | None  # fixed budget total on the grid (Meridian: sum of rounded centers)
    encoded: tuple[np.ndarray, np.ndarray, np.ndarray] | None


def grid_bounds(plan: Plan, request: OptimizationRequest, rf: int) -> Bounds:
    enc = plan.encode()
    fixed = request.objective == "fixed_budget"
    if enc is not None:
        pct, lo_c, up_c = enc
        spend = plan.budget * pct
        lo, hi = rounded_bounds(spend, rf, lo_c, up_c)
        total = float(np.round(spend, rf).astype(int).sum()) if fixed else None
    else:
        lo = np.round(plan.lower, rf).astype(int)
        hi = np.round(plan.upper, rf).astype(int)
        total = float(np.round(plan.budget, rf)) if fixed else None
    return Bounds(lo=lo, hi=hi, total=total, encoded=enc)


def _groups(plan: Plan, request: OptimizationRequest) -> list[Group]:
    ix = {ch: i for i, ch in enumerate(plan.channels)}
    out = []
    for g in request.group_constraints:
        if g.min_spend is not None and g.max_spend is not None and g.min_spend > g.max_spend:
            raise ValueError(f"group {g.name!r}: min_spend is above max_spend")
        out.append(Group(name=g.name, idx=np.array(sorted({ix[c] for c in g.channels})),
                         min_spend=g.min_spend, max_spend=g.max_spend))
    return out


def _solve(plan: Plan, request: OptimizationRequest, bounds: Bounds, spend_grid: np.ndarray,
           inc_grid: np.ndarray, meridian_grid=None) -> tuple[np.ndarray, str, list[str]]:
    """Allocate on the grid -> (optimized spend, method, notes). Raises ValueError
    "...not within the grid coverage..." when the bounds leave the grid."""
    notes = []
    target_roi = request.target_value if request.objective == "target_roi" else None
    target_mroi = request.target_value if request.objective == "target_mroi" else None
    if not request.group_constraints and bounds.encoded is not None and meridian_grid is not None:
        from meridian import constants as c
        from meridian.analysis import optimizer
        pct, lo_c, up_c = bounds.encoded
        if request.objective == "fixed_budget":
            scenario = optimizer.FixedBudgetScenario(total_budget=plan.budget)
        else:
            scenario = optimizer.FlexibleBudgetScenario(
                target_metric=c.ROI if target_roi is not None else c.MROI,
                target_value=request.target_value)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = meridian_grid.optimize(scenario=scenario, pct_of_spend=pct,
                                         spend_constraint_lower=lo_c, spend_constraint_upper=up_c)
        notes += sorted({str(w.message).split(".")[0] + "." for w in caught
                         if "accuracy" in str(w.message)})
        return np.asarray(out["optimized"].values, dtype=int), "meridian", notes
    if bounds.encoded is None and not request.group_constraints:
        notes.append("These bounds cannot be expressed as Meridian's relative constraints around "
                     "the historical budget, so the app-side grid search ran (same algorithm).")
    s_trim, i_trim = trim(spend_grid, inc_grid, bounds.lo, bounds.hi)
    spend = greedy_allocate(s_trim, i_trim, budget=bounds.total, target_roi=target_roi,
                            target_mroi=target_mroi, groups=_groups(plan, request))
    return spend, ("group_greedy" if request.group_constraints else "meridian"), notes


@dataclass
class Metrics:
    """Per-channel posterior summaries at one allocation (current or optimized)."""
    mean: np.ndarray
    lo: np.ndarray
    hi: np.ndarray
    mroi: np.ndarray
    cpik: np.ndarray
    total: tuple[float, float, float]


def _safe(x: float) -> float | None:
    return float(x) if x is not None and np.isfinite(x) else None


def _assemble(request: OptimizationRequest, plan: Plan, bounds: Bounds, optimized: np.ndarray,
              cur: Metrics, opt: Metrics, *, window: ResolvedWindow, outcome: str, method: str,
              notes: list[str], names: dict[str, str], seconds: float, rf: int,
              fake: bool = False, scaled: Metrics | None = None) -> OptimizationResult:
    hist = plan.hist
    half_step = 0.5 * 10.0 ** -rf
    rows = []
    for i, ch in enumerate(plan.channels):
        cs, os_ = float(hist[i]), float(optimized[i])
        rows.append(ChannelAllocation(
            channel=ch, variable=names.get(ch), current_spend=cs, optimized_spend=os_,
            delta_spend=os_ - cs, delta_pct=(os_ / cs - 1) * 100 if cs > 0 else None,
            lower_bound=float(bounds.lo[i]), upper_bound=float(bounds.hi[i]),
            current_incremental=float(cur.mean[i]), optimized_incremental=float(opt.mean[i]),
            current_roas=float(cur.mean[i] / cs) if cs > 0 else None,
            optimized_roas=float(opt.mean[i] / os_) if os_ > 0 else None,
            optimized_mroas=_safe(opt.mroi[i]) if os_ > 0 else None,
            optimized_cpik=_safe(opt.cpik[i]) if os_ > 0 else None,
            status=plan.status[i]))
    rows.sort(key=lambda r: (-r.current_spend, r.channel))
    cur_spend, opt_spend = float(hist.sum()), float(optimized.sum())
    cur_inc, opt_inc = float(cur.mean.sum()), float(opt.mean.sum())
    totals = OptimizationTotals(
        current_spend=cur_spend, optimized_spend=opt_spend, current_incremental=cur_inc,
        optimized_incremental=opt_inc, lift=opt_inc - cur_inc,
        lift_pct=(opt_inc / cur_inc - 1) * 100 if cur_inc else None,
        current_roas=cur_inc / cur_spend if cur_spend else None,
        optimized_roas=opt_inc / opt_spend if opt_spend else None,
        optimized_incremental_lo=opt.total[1], optimized_incremental_hi=opt.total[2])
    if scaled is not None:
        base = float(scaled.mean.sum())
        totals.scaled_mix_incremental = base
        totals.lift_vs_scaled_mix = opt_inc - base
        totals.lift_vs_scaled_mix_pct = (opt_inc / base - 1) * 100 if base else None
    groups = []
    for g in request.group_constraints:
        idx = [plan.channels.index(c) for c in g.channels]
        got = float(optimized[idx].sum())
        binding = ((g.max_spend is not None and got >= g.max_spend - half_step)
                   or (g.min_spend is not None and got <= g.min_spend + half_step))
        groups.append(GroupResult(name=g.name, channels=list(g.channels),
                                  current_spend=float(hist[idx].sum()), optimized_spend=got,
                                  min_spend=g.min_spend, max_spend=g.max_spend, binding=binding))
    if request.objective == "target_roi" and totals.optimized_roas is not None \
            and totals.optimized_roas < request.target_value:
        notes.append(f"Target ROI {request.target_value:g} not met: the best total ROI within the "
                     f"bounds is {totals.optimized_roas:.3g}.")
    if request.objective == "target_mroi":  # the search stops just past the target everywhere;
        # only channels held up by their floor are meaningfully below it
        below = [r.channel for r in rows if r.optimized_mroas is not None and r.status == "optimized"
                 and r.optimized_spend <= r.lower_bound + half_step
                 and r.optimized_mroas < 0.98 * request.target_value]
        if below:
            notes.append(f"At their lower bound with marginal ROI below the target "
                         f"{request.target_value:g}: {', '.join(below)}.")
    if bounds.total is not None and opt_spend < bounds.total - 1:
        notes.append(f"Only {opt_spend:,.0f} of the {bounds.total:,.0f} budget could be placed "
                     "within the bounds and group caps.")
    return OptimizationResult(
        run_id=request.run_id, request=request, window=window, outcome=outcome, method=method,
        totals=totals, channels=rows, groups=groups, notes=notes, seconds=seconds, fake=fake)


def _context_notes(request: OptimizationRequest, plan: Plan, window: ResolvedWindow, rf: int,
                   bounds: Bounds) -> list[str]:
    total = float(plan.hist.sum())
    if request.mode == "forward":
        head = (f"Forward plan: the flighting of {window.start}..{window.end} ({window.n_weeks} "
                "weeks) stands in for the next year.")
    else:
        head = f"Historical reallocation over {window.start}..{window.end} ({window.n_weeks} weeks)."
    notes = [head]
    if request.objective == "fixed_budget":
        change = (plan.budget / total - 1) * 100
        notes.append(f"Budget {plan.budget:,.0f} (historical spend in the window {total:,.0f}"
                     + (f", {change:+.1f}%" if abs(change) > 0.05 else "") + ")."
                     + (" Lift is measured against historical spend, so it includes the budget "
                        "change." if abs(change) > 0.05 else ""))
    else:
        notes.append(f"Flexible budget ({request.objective} {request.target_value:g}): the total "
                     "spend is whatever meets the target within the bounds.")
    notes.append("Incremental outcome counts the window's weeks; it includes lagged effects of media "
                 "aired before the window (scaled with each channel's new spend, as Meridian "
                 "assumes) and excludes effects after it ends.")
    step = 10 ** -rf
    notes.append(f"Spend moves in steps of {step:,.0f} (Meridian grid, gtol {GTOL:g}); bounds are "
                 "rounded to that step.")
    pinned = [ch for i, ch in enumerate(plan.channels)
              if plan.status[i] == "optimized" and bounds.hi[i] == 0]
    if pinned:
        notes.append(f"Below half a step, so pinned at 0 by the grid: {', '.join(pinned)}.")
    for status, label in (("excluded", "Excluded (forced to 0; the current side keeps historical "
                                       "spend)"), ("locked", "Locked at historical spend")):
        chans = [ch for ch, s in zip(plan.channels, plan.status) if s == status]
        if chans:
            notes.append(f"{label}: {', '.join(chans)}.")
    return notes + plan.notes


# --- Meridian path ---------------------------------------------------------------------------

def _filled(mmm):
    from meridian import constants as c
    from meridian.analysis import tensors
    # Unscaled paid media + revenue_per_kpi + time, as BudgetOptimizer uses them.
    return tensors.DataTensorsBuilder(mmm.model_context).build_unscaled_inputs(
        required_tensors_names=c.PAID_DATA + (c.TIME,)).tensors


def _incremental(an, filled, multipliers: np.ndarray, times: list[str], use_kpi: bool, bs: int,
                 scaling: tuple[float, float] = (0.0, 1.0)) -> np.ndarray:
    """(chains, draws, channel) incremental outcome with each channel's media x multiplier."""
    from meridian.analysis import tensors
    new = tensors.DataTensors(media=filled.media * np.asarray(multipliers, dtype=np.float32),
                              revenue_per_kpi=filled.revenue_per_kpi, time=filled.time)
    return np.asarray(an.incremental_outcome(
        new_data=new, selected_times=times, use_kpi=use_kpi, include_non_paid_channels=False,
        scaling_factor0=scaling[0], scaling_factor1=scaling[1], batch_size=bs))


def _multipliers(spend: np.ndarray, hist: np.ndarray) -> np.ndarray:
    return np.divide(spend, hist, out=np.zeros_like(hist, dtype=np.float64), where=hist > 0)


def evaluate(an, filled, hist: np.ndarray, spend: np.ndarray, times: list[str], use_kpi: bool,
             confidence_level: float, bs: int) -> Metrics:
    """Exact posterior metrics at an allocation (BudgetOptimizer._create_budget_dataset's math)."""
    from meridian.analysis.analyzer import get_central_tendency_and_ci
    mult = _multipliers(spend, hist)
    inc = _incremental(an, filled, mult, times, use_kpi, bs)
    bumped = _incremental(an, filled, mult, times, use_kpi, bs, scaling=(1.0, 1.01))
    ci = get_central_tendency_and_ci(inc, confidence_level)
    sp = np.asarray(spend, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        mroi = np.mean(bumped / (sp * 0.01), axis=(0, 1))
        cpik = np.mean(sp / inc, axis=(0, 1))
    tot = get_central_tendency_and_ci(inc.sum(axis=-1), confidence_level)
    return Metrics(mean=ci[:, 0], lo=ci[:, 1], hi=ci[:, 2], mroi=mroi, cpik=cpik,
                   total=tuple(float(v) for v in tot))


def build_grid(an, mmm, filled, hist: np.ndarray, window: ResolvedWindow, use_kpi: bool,
               rf: int, hi: np.ndarray, bs: int, anchors: int = ANCHORS) -> dict:
    """Envelope OptimizationGrid: spend 0..hi per channel on Meridian's step, posterior-mean
    incremental outcome exact at <= `anchors` points per channel, PCHIP in between."""
    from meridian import constants as c
    from meridian.analysis import optimizer
    from scipy.interpolate import PchipInterpolator
    import xarray as xr

    t0 = time.time()
    step = 10.0 ** -rf
    n_ch = len(hist)
    counts = np.rint(hi / step).astype(int) + 1
    rows = int(counts.max())
    S = np.full((rows, n_ch), np.nan)
    for j in range(n_ch):
        S[:counts[j], j] = np.arange(counts[j]) * step
    exact = counts <= anchors
    K = int(min(anchors, rows))
    A = np.full((K, n_ch), np.nan)
    for j in range(n_ch):
        # Quadratic spacing gives more anchors where response curves bend most, near zero spend.
        A[:min(counts[j], K), j] = (S[:counts[j], j] if exact[j]
                                    else hi[j] * np.linspace(0.0, 1.0, K) ** 2)

    def mean_rows(spends: np.ndarray) -> np.ndarray:
        out = np.zeros(spends.shape)
        for k in range(spends.shape[0]):
            mult = _multipliers(np.nan_to_num(spends[k]), hist)
            if mult.any():
                out[k] = _incremental(an, filled, mult, window.times, use_kpi, bs).mean(
                    axis=(0, 1), dtype=np.float64)
        return out

    V = mean_rows(A)
    I = np.full_like(S, np.nan)
    interp = {}
    for j in range(n_ch):
        if exact[j]:
            I[:counts[j], j] = V[:counts[j], j]
        else:
            interp[j] = PchipInterpolator(A[:, j], V[:, j])
            I[:counts[j], j] = interp[j](S[:counts[j], j])
    max_err = 0.0
    if interp:  # check: exact posterior mean at anchor midpoints vs the interpolant
        ks = np.unique(np.linspace(0, K - 2, 6).astype(int))
        mids = np.zeros((len(ks), n_ch))
        for j in interp:
            mids[:, j] = (A[ks, j] + A[ks + 1, j]) / 2
        got = mean_rows(mids)
        for j, f in interp.items():
            scale = max(np.abs(V[:, j]).max(), 1e-9)
            max_err = max(max_err, float(np.abs(got[:, j] - f(mids[:, j])).max() / scale))
    ds = xr.Dataset(
        data_vars={c.SPEND_GRID: ([c.GRID_SPEND_INDEX, c.CHANNEL], S),
                   c.INCREMENTAL_OUTCOME_GRID: ([c.GRID_SPEND_INDEX, c.CHANNEL], I)},
        coords={c.GRID_SPEND_INDEX: np.arange(rows),
                c.CHANNEL: list(mmm.input_data.get_all_paid_channels())},
        attrs={c.SPEND_STEP_SIZE: step})
    grid = optimizer.OptimizationGrid(
        _grid_dataset=ds, historical_spend=hist, use_kpi=use_kpi, use_posterior=True,
        use_optimal_frequency=True, start_date=window.start, end_date=window.end, gtol=GTOL,
        round_factor=rf, optimal_frequency=None, selected_geos=None, selected_times=window.times)
    return {"grid": grid, "hi": hi, "rf": rf, "anchors": K, "rows": rows,
            "max_interp_err": max_err, "seconds": time.time() - t0}


def _envelope_hi(hist: np.ndarray, need: np.ndarray, step: float, old: np.ndarray | None,
                 headroom: float) -> np.ndarray:
    target = np.maximum(ENVELOPE_UPPER * hist, headroom * need)
    if old is not None:
        target = np.maximum(target, old)
    hi = np.ceil(target / step - 1e-9) * step
    return np.where(hist > 0, hi, 0.0)


def _grid_for(cache: dict, key, build, hist, need, step, *, grow: bool) -> tuple[dict, str]:
    """Cached envelope grid for key, (re)built when missing or `grow`; returns (entry, note)."""
    entry = cache.get(key)
    if entry is not None and not grow:
        return entry, f"Reused the cached envelope grid ({entry['rows']} rows)."
    old = entry["hi"] if entry is not None else None
    hi = _envelope_hi(hist, need, step, old, REBUILD_HEADROOM if grow else ENVELOPE_HEADROOM)
    entry = build(hi, ANCHORS)
    if entry["max_interp_err"] > INTERP_TOL:
        entry = build(hi, 2 * ANCHORS)
    cache[key] = entry
    verb = "Rebuilt the envelope grid (the request fell outside the cached one)" if grow else \
        "Built the envelope grid"
    return entry, (f"{verb}: {entry['rows']} rows, {entry['anchors']} exact evaluations per "
                   f"channel, max interpolation error {entry['max_interp_err']:.1e} of a channel's "
                   f"outcome, {entry['seconds']:.1f} s.")


def run_optimization(mmm, request: OptimizationRequest, *, use_kpi: bool = False,
                     name_to_variable: dict[str, str] | None = None, grid_cache: dict | None = None
                     ) -> OptimizationResult:
    """Optimize one scenario on a fitted model; reuses/extends the envelope grid in grid_cache."""
    from meridian.analysis import analyzer
    from meridian_app.core.curves import batch_size

    t0 = time.time()
    request = with_objective_defaults(request)
    if mmm.input_data.rf_channel is not None:
        raise ValueError("reach & frequency channels are not supported by the app optimizer yet")
    an = analyzer.Analyzer(model_context=mmm.model_context, inference_data=mmm.inference_data)
    window = request.resolved_window().resolve([str(t) for t in mmm.input_data.time.values])
    channels = [str(c) for c in mmm.input_data.get_all_paid_channels()]
    hist = np.asarray(an.get_aggregated_spend(selected_times=window.times).values, dtype=np.float64)
    plan = plan_bounds(channels, hist, request)
    organic = mmm.input_data.organic_media_channel
    if organic is not None and len(organic.values):
        plan.notes.append(f"Organic media ({', '.join(str(c) for c in organic.values)}) have no spend to "
                          "reallocate; they stay at their historical levels.")
    rf = round_factor(float(hist.sum()), GTOL)  # the grid's step comes from the historical budget
    bounds = grid_bounds(plan, request, rf)
    bs = batch_size(mmm)
    filled = _filled(mmm)
    cache = grid_cache if grid_cache is not None else {}
    key = (window.start, window.end, bool(use_kpi))
    need = np.maximum(bounds.hi, plan.upper).astype(np.float64)

    def build(hi, anchors):
        return build_grid(an, mmm, filled, hist, window, use_kpi, rf, hi, bs, anchors)

    step = 10.0 ** -rf
    entry, grid_note = _grid_for(cache, key, build, hist, need, step, grow=False)
    try:
        sg, ig = (entry["grid"].spend_grid.values, entry["grid"].incremental_outcome_grid.values)
        optimized, method, solve_notes = _solve(plan, request, bounds, sg, ig, entry["grid"])
    except ValueError as e:
        if "grid coverage" not in str(e):
            raise
        entry, grid_note = _grid_for(cache, key, build, hist, need, step, grow=True)
        sg, ig = (entry["grid"].spend_grid.values, entry["grid"].incremental_outcome_grid.values)
        optimized, method, solve_notes = _solve(plan, request, bounds, sg, ig, entry["grid"])
    cl = 0.9
    cur = evaluate(an, filled, hist, hist, window.times, use_kpi, cl, bs)
    opt = evaluate(an, filled, hist, optimized.astype(np.float64), window.times, use_kpi, cl, bs)
    mix = _scaled_mix(request, hist, float(optimized.sum()), rf)
    scaled = evaluate(an, filled, hist, mix, window.times, use_kpi, cl, bs) if mix is not None else None
    notes = _context_notes(request, plan, window, rf, bounds) + solve_notes + [grid_note]
    return _assemble(request, plan, bounds, optimized, cur, opt, window=window,
                     outcome="kpi" if use_kpi else "revenue", method=method, notes=notes,
                     names=name_to_variable or {}, seconds=time.time() - t0, rf=rf, scaled=scaled)


def _scaled_mix(request: OptimizationRequest, hist: np.ndarray, budget: float, rf: int
                ) -> np.ndarray | None:
    """Historical mix scaled to the optimized `budget`, when the request changes the budget.

    Decided from the request, not the totals: a fixed budget is still rounded to the grid
    step, which alone is not a budget change.
    """
    total = float(hist.sum())
    changed = (request.objective != "fixed_budget" or bool(request.budget_change_pct)
               or (request.budget is not None and abs(request.budget - total) > 10.0 ** -rf))
    if total <= 0 or not changed:
        return None
    return hist * (budget / total)


# --- fake path (no Meridian) -----------------------------------------------------------------

def fake_optimization(scorecard: dict, request: OptimizationRequest) -> OptimizationResult:
    """Deterministic plausible result for fake fits (no Meridian)."""
    from datetime import date, timedelta
    from meridian_app.core.curves import FAKE_TIMES, _fake_k

    t0 = time.time()
    request = with_objective_defaults(request)
    times = [(date(2022, 11, 6) + timedelta(weeks=i)).isoformat() for i in range(FAKE_TIMES)]
    window = request.resolved_window().resolve(times)
    scale = window.n_weeks / FAKE_TIMES
    rows = scorecard.get("channels", [])
    channels = [r["channel"] for r in rows]
    hist = np.array([(r.get("spend") or 0.0) * scale for r in rows], dtype=np.float64)
    roas = np.array([r.get("roas") or 1.5 for r in rows], dtype=np.float64)
    ks = np.array([_fake_k((r.get("mroas") / r["roas"]) if r.get("mroas") is not None and r.get("roas")
                           else None) for r in rows])
    plan = plan_bounds(channels, hist, request)
    rf = round_factor(float(hist.sum()), GTOL)
    bounds = grid_bounds(plan, request, rf)
    step = 10.0 ** -rf

    def curve(spend: np.ndarray) -> np.ndarray:
        m = _multipliers(spend, hist)
        return roas * hist * -np.expm1(-ks * m) / -np.expm1(-ks)

    hi = _envelope_hi(hist, np.maximum(bounds.hi, plan.upper), step, None, ENVELOPE_HEADROOM)
    counts = np.rint(hi / step).astype(int) + 1
    S = np.full((int(counts.max()), len(hist)), np.nan)
    for j in range(len(hist)):
        S[:counts[j], j] = np.arange(counts[j]) * step
    I = np.where(np.isnan(S), np.nan, np.vstack([curve(np.nan_to_num(r)) for r in S]))
    optimized, method, solve_notes = _solve(plan, request, bounds, S, I)

    def metrics(spend: np.ndarray) -> Metrics:
        mean = curve(spend)
        with np.errstate(divide="ignore", invalid="ignore"):
            mroi = (curve(spend * 1.01) - mean) / (spend * 0.01)
            cpik = spend / mean
        t = float(mean.sum())
        return Metrics(mean=mean, lo=mean * 0.85, hi=mean * 1.15, mroi=mroi, cpik=cpik,
                       total=(t, t * 0.9, t * 1.1))

    names = {r["channel"]: r.get("variable") for r in rows if r.get("variable")}
    notes = (["Fake fit: synthetic concave curves from the scorecard, not a Meridian result."]
             + _context_notes(request, plan, window, rf, bounds) + solve_notes)
    mix = _scaled_mix(request, hist, float(optimized.sum()), rf)
    return _assemble(request, plan, bounds, optimized, metrics(hist), metrics(optimized.astype(float)),
                     window=window, outcome=scorecard.get("outcome", "revenue"), method=method,
                     notes=notes, names=names, seconds=time.time() - t0, rf=rf, fake=True,
                     scaled=metrics(mix) if mix is not None else None)
