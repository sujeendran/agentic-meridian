"""Compile ModelConfig + DataPackage into Meridian objects, and run stage-0.

Stage-0 is the cheap pre-fit check (CPU, no MCMC): build, construct Meridian
(AKS), read EDA outcomes once, sample the prior and report what the priors imply.
Rules and Meridian gotchas: docs/S1_SPEC.md §Compiler.

Meridian and TensorFlow are imported lazily, so validate_config stays cheap in
the API process.
"""
import dataclasses
import re
import time
import warnings
from contextlib import contextmanager

from pydantic import BaseModel, Field

from meridian_app import settings  # noqa: F401  sets MERIDIAN_BACKEND=tensorflow before Meridian loads
from meridian_app.core.config import (CONTROL_PARAMS, MEDIA_PARAMS, NON_MEDIA_PARAMS, ORGANIC_PARAMS,
                                      ModelConfig, ParamPrior, config_id)
from meridian_app.core.datapkg import DataPackage, VariableDef, data_column, price_driver_issues


class EdaFinding(BaseModel):
    check: str
    severity: str  # Meridian EDA severity name, e.g. FAIL / REVIEW / INFO
    message: str


class PriorChannel(BaseModel):
    channel: str
    variable: str | None = None
    roas_mean: float | None = None
    roas_lo: float | None = None
    roas_hi: float | None = None
    pct_of_outcome_mean: float | None = None
    spend: float | None = None
    incremental_mean: float | None = None


class PriorNonMedia(BaseModel):
    name: str
    variable: str | None = None
    pct_mean: float | None = Field(None, description="Prior mean contribution, % of total outcome")
    pct_lo: float | None = None
    pct_hi: float | None = None
    prob_positive: float | None = Field(None, description="Prior P(gamma_n > 0)")


class VifRow(BaseModel):
    variable: str
    vif: float


class CorrPair(BaseModel):
    a: str
    b: str
    r: float


class CorrMatrix(BaseModel):
    variables: list[str]
    values: list[list[float]]  # row-major, same order as variables


class Stage0Report(BaseModel):
    config_id: str
    ok: bool  # no validation errors and no EDA FAIL findings
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    eda: list[EdaFinding] = Field(default_factory=list)
    n_times: int | None = None
    n_media: int | None = None
    n_non_media: int | None = None
    n_controls: int | None = None
    knot_locations: list[int] = Field(default_factory=list)
    prior_channels: list[PriorChannel] = Field(default_factory=list)
    prior_media_pct_mean: float | None = None
    prior_non_media: list[PriorNonMedia] = Field(default_factory=list)
    prior_non_media_pct_mean: float | None = None
    prior_organic: list[PriorNonMedia] = Field(default_factory=list, description="organic media prior shares")
    prior_organic_pct_mean: float | None = None
    prior_baseline_pct_mean: float | None = Field(
        None, description="100 - every channel's prior contribution (mean over draws)")
    prior_negative_baseline_probability: float | None = None
    total_outcome: float | None = None
    # EDA detail tables (from mmm.eda_outcomes analysis artifacts, national level)
    vif: list[VifRow] = Field(default_factory=list, description="descending; >10 worth a look, Meridian fails >1000")
    top_correlations: list[CorrPair] = Field(default_factory=list, description="top pairs by |r|")
    correlation_matrix: CorrMatrix | None = None
    kpi_stdev: float | None = None
    timings: dict[str, float] = Field(default_factory=dict)


# Dictionary role a prior parameter applies to (None = scalar, no variables).
PARAM_ROLE: dict[str, str | None] = {**{p: "media" for p in MEDIA_PARAMS},
                                     **{p: "non_media" for p in NON_MEDIA_PARAMS},
                                     **{p: "control" for p in CONTROL_PARAMS},
                                     **{p: "organic_media" for p in ORGANIC_PARAMS}, "sigma": None}

# Family of Meridian's default prior per parameter (meridian/model/prior_distribution.py
# PriorDistribution fields); None = a family the app can't express (Beta, Uniform).
# Kept here so validate_config needs no Meridian import; test_compiler checks it.
MERIDIAN_DEFAULT_FAMILY: dict[str, str | None] = {
    "roi_m": "lognormal", "mroi_m": "lognormal", "contribution_m": None, "beta_m": "half_normal",
    "ec_m": "truncated_normal", "slope_m": "deterministic", "alpha_m": None,
    "contribution_n": "truncated_normal", "gamma_n": "normal", "gamma_c": "normal", "sigma": "half_normal",
    "contribution_om": None, "beta_om": "half_normal", "ec_om": "truncated_normal", "slope_om": "deterministic",
    "alpha_om": None,
}

# family -> (tfd class name, {tfd argument: ParamPrior field})
FAMILY_TFD: dict[str, tuple[str, dict[str, str]]] = {
    "lognormal": ("LogNormal", {"loc": "loc", "scale": "scale"}),
    "truncated_normal": ("TruncatedNormal", {"loc": "loc", "scale": "scale", "low": "low", "high": "high"}),
    "normal": ("Normal", {"loc": "loc", "scale": "scale"}),
    "half_normal": ("HalfNormal", {"scale": "scale"}),
    "deterministic": ("Deterministic", {"loc": "value"}),
}

# Which prior type uses which parameter; Meridian ignores the others
# (constants.IGNORED_PRIORS_MEDIA, context.py _warn_setting_ignored_priors).
_MEDIA_PRIOR_PARAM = {"roi": "roi_m", "mroi": "mroi_m", "contribution": "contribution_m", "coefficient": "beta_m"}
_NON_MEDIA_PRIOR_PARAM = {"contribution": "contribution_n", "coefficient": "gamma_n"}
_ORGANIC_PRIOR_PARAM = {"contribution": "contribution_om", "coefficient": "beta_om"}

_RESERVED_NAMES = {"time", "geo", "kpi", "revenue_per_kpi", "population"}

# Meridian warnings that every national model emits; not worth surfacing.
_NOISE_WARNINGS = ("nationally aggregated model, the `media_effects_dist`",
                   "must be deterministically zero for national models")


# Config role -> package roles it accepts. Non-media treatments and controls have the same
# data shape (one column), so a scenario may model promo or price as either (S5); media
# needs exposure + spend columns.
_COMPATIBLE_ROLES = {"media": ("media",), "non_media": ("non_media", "control"),
                     "control": ("control", "non_media"), "organic_media": ("organic_media",)}


def _role_ids(cfg: ModelConfig) -> dict[str, list[str]]:
    return {"kpi": [cfg.kpi], "revenue_per_kpi": [cfg.revenue_per_kpi] if cfg.revenue_per_kpi else [],
            "media": cfg.media, "non_media": cfg.non_media_treatments, "control": cfg.controls,
            "organic_media": cfg.organic_media}


def _params_in_order(cfg: ModelConfig) -> list[str]:
    return list(dict.fromkeys(p.parameter for p in cfg.priors))


def used_prior_param(cfg: ModelConfig, param: str) -> str | None:
    """The parameter this config uses in place of `param` when the config's prior type for that
    role makes `param` unused (e.g. gamma_n -> contribution_n under contribution priors), else None."""
    for chosen, table in ((cfg.media_prior_type, _MEDIA_PRIOR_PARAM),
                          (cfg.non_media_treatments_prior_type, _NON_MEDIA_PRIOR_PARAM),
                          (cfg.organic_media_prior_type, _ORGANIC_PRIOR_PARAM)):
        if param in table.values() and param != table[chosen]:
            return table[chosen]
    return None


def unused_prior_params(cfg: ModelConfig) -> set[str]:
    """Prior parameters in the config that Meridian ignores under its prior types (they are
    neither checked for coverage nor passed to Meridian; config_warnings names them)."""
    return {param for param in _params_in_order(cfg) if used_prior_param(cfg, param)}


def validate_config(cfg: ModelConfig, pkg: DataPackage) -> list[str]:
    """Package-dependent checks; returns error messages (empty = valid)."""
    errors: list[str] = []
    known = {v.id: v for v in pkg.dictionary}
    roles = _role_ids(cfg)
    if cfg.package_id != pkg.meta.id:
        errors.append(f"config is for package {cfg.package_id}, not {pkg.meta.id}")
    selected: list[VariableDef] = []
    for role, ids in roles.items():
        for vid in ids:
            v = known.get(vid)
            if v is None:
                errors.append(f"unknown variable {vid!r} (listed as {role})")
            elif v.role not in _COMPATIBLE_ROLES.get(role, (role,)):
                errors.append(f"{vid} ({v.name}) has role {v.role!r}, cannot be used as {role}")
            elif role == "media" and not (v.exposure_column and v.spend_column):
                errors.append(f"media variable {vid} ({v.name}) needs exposure and spend columns")
            elif role != "media" and not data_column(v):
                errors.append(f"{vid} ({v.name}) has no data column")
            else:
                selected.append(v)
    names = [v.name for v in selected]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        errors.append(f"variable names must be unique (Meridian channel names): {', '.join(dupes)}")
    reserved = sorted({v.name for v in selected if v.role not in ("kpi", "revenue_per_kpi")} & _RESERVED_NAMES)
    if reserved:
        errors.append(f"reserved variable names: {', '.join(reserved)}")
    if not cfg.media:
        errors.append("at least one media variable is required")

    n_times = pkg.meta.n_times
    te = cfg.time_effect
    if te.mode == "n_knots" and te.n_knots >= n_times:
        errors.append(f"n_knots ({te.n_knots}) must be < n_times ({n_times})")
    if te.mode == "knot_list":
        bad = [k for k in te.knot_locations if not 0 <= k < n_times]
        if bad:
            errors.append(f"knot_locations must be within [0, {n_times}): {bad}")
    if cfg.holdout.mode == "last_n_weeks":
        if cfg.holdout.n_weeks > n_times // 3:
            errors.append(f"holdout n_weeks ({cfg.holdout.n_weeks}) must be <= n_times // 3 ({n_times // 3})")
        if te.mode == "aks":
            errors.append("AKS sees holdout weeks; use knot_list computed on training weeks")
        if te.mode == "knot_list":
            first = n_times - cfg.holdout.n_weeks
            inside = [k for k in te.knot_locations if k >= first]
            if inside:
                errors.append(f"knot_locations inside the holdout weeks (>= {first}): {inside}; "
                              "use knots computed on the training weeks only")

    unused = unused_prior_params(cfg)
    for param in _params_in_order(cfg):
        entries = cfg.priors_for(param)
        role = PARAM_ROLE[param]
        if param in unused:
            continue  # Meridian ignores it under this prior type; config_warnings says so
        if role is None:
            if any(e.variable is not None for e in entries):
                errors.append(f"{param} is a single scalar prior; set variable to null")
            continue
        for e in entries:
            if e.variable is None:
                continue
            v = known.get(e.variable)
            if v is None:
                errors.append(f"{param} prior: unknown variable {e.variable!r}")
            elif v.role != role:
                errors.append(f"{param} prior: {param} applies to {role} variables; "
                              f"{e.variable} ({v.name}) is {v.role}")
        targets = roles[role]
        covered = {e.variable for e in entries if e.variable in targets}
        has_default = any(e.variable is None for e in entries)
        family = entries[0].family
        if not has_default and covered and len(covered) < len(set(targets)) \
                and family != MERIDIAN_DEFAULT_FAMILY[param]:
            missing = [vid for vid in targets if vid not in covered]
            errors.append(f"{param}: no prior for {', '.join(missing)} and no default entry "
                          f"(variable=null); {family} is not Meridian's default family for {param} "
                          f"({MERIDIAN_DEFAULT_FAMILY[param] or 'not expressible'}), so add a default entry")
    return errors


_CURRENCY_UNIT = re.compile(r"\$|€|£|\b(usd|eur|gbp|dollars?|currency|revenue|sales value)\b", re.I)


def is_currency_unit(unit: str | None) -> bool:
    """Whether a dictionary unit looks like money (USD, $, dollars, revenue, sales value)."""
    return bool(unit and _CURRENCY_UNIT.search(unit))


def sparse_treatments(cfg: ModelConfig, pkg: DataPackage, max_share: float = 0.05) -> dict[str, int]:
    """Non-media treatments with a contribution prior that differ from their baseline value in
    only a few weeks ({id: active weeks}). A share-of-outcome prior squeezes that whole share
    into those weeks, so the estimate rests on them and mostly echoes the prior. (S5 blamed frozen
    chains on such dummies; the cause was Meridian's random sampler start, which the fit job now
    retries from prior draws: core/sampling.py.)"""
    if cfg.non_media_treatments_prior_type != "contribution" or not cfg.non_media_treatments:
        return {}
    known = {v.id: v for v in pkg.dictionary}
    frame = pkg.frame()
    n = len(frame["time"].unique()) if "time" in frame else len(frame)
    out = {}
    for vid in cfg.non_media_treatments:
        v = known.get(vid)
        if v is None or not v.column or v.column not in frame:
            continue
        x = frame.groupby("time")[v.column].sum() if "time" in frame else frame[v.column]
        base = x.min() if cfg.non_media_baseline == "min" else x.max()
        active = int((x != base).sum())
        if active <= max(3, max_share * n):
            out[vid] = active
    return out


def organic_warnings(cfg: ModelConfig, pkg: DataPackage, max_share: float = 0.05,
                     max_r: float = 0.9) -> list[str]:
    """Organic media that are active in only a few weeks under a share-of-outcome prior (the
    estimate rests on those weeks, as with sparse treatments), or that move with a paid channel
    (a synergy term A x B often tracks A or B, which blurs both effects)."""
    if not cfg.organic_media:
        return []
    import numpy as np
    known = {v.id: v for v in pkg.dictionary}
    frame = pkg.frame()
    weekly = (lambda col: frame.groupby("time")[col].sum()) if "time" in frame else (lambda col: frame[col])
    n = len(frame["time"].unique()) if "time" in frame else len(frame)
    paid = {vid: weekly(known[vid].exposure_column if cfg.media_input == "exposure" else known[vid].spend_column)
            for vid in cfg.media if vid in known and known[vid].exposure_column and known[vid].spend_column}
    out = []
    for vid in cfg.organic_media:
        v = known.get(vid)
        col = data_column(v) if v is not None else None
        if col is None or col not in frame:
            continue
        x = weekly(col)
        active = int((x != 0).sum())
        if cfg.organic_media_prior_type == "contribution" and active <= max(3, max_share * n):
            out.append(f"{vid} ({v.name}) is active in only {active} week(s): a share-of-outcome (contribution) "
                       "prior puts that whole share into those weeks, so its estimate rests on them and mostly "
                       "echoes the prior; leave it out unless those weeks matter, and compare its result with "
                       "the prior (prior shift)")
        for pid, y in paid.items():
            if x.std() > 0 and y.std() > 0:
                r = float(np.corrcoef(x.to_numpy(float), y.reindex(x.index).fillna(0).to_numpy(float))[0, 1])
                if abs(r) > max_r:
                    out.append(f"{vid} ({v.name}) moves with paid channel {pid} ({known[pid].name}), r = {r:.2f}: "
                               "the model can't separate their effects well")
    return out


def config_warnings(cfg: ModelConfig, pkg: DataPackage) -> list[str]:
    """Non-blocking issues for Stage0Report.warnings."""
    out: list[str] = []
    known = {v.id: v for v in pkg.dictionary}
    roles = _role_ids(cfg)
    for vid, active in sparse_treatments(cfg, pkg).items():
        out.append(f"{vid} ({known[vid].name}) is active in only {active} week(s): a share-of-outcome (contribution) "
                   "prior puts that whole share into those weeks, so its estimate rests on them and mostly "
                   "echoes the prior; give it a contribution prior from what the business knows, or model it as "
                   "a control")
    params = _params_in_order(cfg)
    if any(p.family != "deterministic" for p in cfg.priors_for("slope_m")):
        out.append("slope_m prior is not deterministic: Hill curves may be S-shaped, MCMC may converge "
                   "poorly and budget optimization may not find a global optimum")
    for param in params:
        role = PARAM_ROLE[param]
        if role is None:
            continue
        if not roles[role]:
            out.append(f"{param} priors are ignored: the config has no {role} variables")
            continue
        unused = [e.variable for e in cfg.priors_for(param)
                  if e.variable is not None and e.variable not in roles[role]
                  and known.get(e.variable) is not None and known[e.variable].role == role]
        if unused:
            out.append(f"{param} priors for {', '.join(unused)} are ignored: not selected in the config")
    for param in params:
        if (instead := used_prior_param(cfg, param)) is not None:
            field = {"m": "media_prior_type", "n": "non_media_treatments_prior_type",
                     "om": "organic_media_prior_type"}[param.rsplit("_", 1)[1]]
            out.append(f"{param} priors are ignored when {field} is {getattr(cfg, field)!r}: this config "
                       f"uses {instead}; remove the {param} entries or set {instead} instead")
    out.extend(organic_warnings(cfg, pkg))
    drivers = [known[vid] for vid in [*cfg.non_media_treatments, *cfg.controls] if vid in known]
    out.extend(message for _, message, _ in price_driver_issues(drivers))
    kpi = known.get(cfg.kpi)
    if cfg.kpi_type == "revenue" and kpi is not None and not is_currency_unit(kpi.unit):
        out.append(f"kpi_type is revenue but the KPI unit ({kpi.unit or 'not set'}) is not a currency: "
                   "Meridian reads the KPI as revenue, so ROI priors and results are revenue ROAS; "
                   "use kpi_type non_revenue unless the KPI really is money")
    if cfg.kpi_type == "non_revenue" and not cfg.revenue_per_kpi and "roi_m" in params:
        out.append("kpi_type is non_revenue with no revenue_per_kpi: roi_m priors are read as KPI units "
                   "per currency unit, not revenue ROAS")
    return out


def _working_frame(cfg: ModelConfig, pkg: DataPackage):
    """Package frame with Meridian-ready column names (see S1_SPEC §Compiler)."""
    import pandas as pd

    src = pkg.frame()
    cols = {"time": src["time"].astype(str)}
    if pkg.meta.geo_column:
        cols["geo"] = src[pkg.meta.geo_column].astype(str)
        pop = pkg.by_role("population")
        if pop:
            cols["population"] = src[pop[0].column].astype(float)
    cols["kpi"] = src[pkg.var(cfg.kpi).column].astype(float)
    if cfg.revenue_per_kpi:
        cols["revenue_per_kpi"] = src[pkg.var(cfg.revenue_per_kpi).column].astype(float)
    for vid in cfg.media:
        v = pkg.var(vid)
        cols[f"{v.name}__exposure"] = src[v.exposure_column].astype(float)
        cols[f"{v.name}__spend"] = src[v.spend_column].astype(float)
    for vid in [*cfg.non_media_treatments, *cfg.controls, *cfg.organic_media]:
        v = pkg.var(vid)
        cols[v.name] = src[data_column(v)].astype(float)
    return pd.DataFrame(cols)


def build_input_data(cfg: ModelConfig, pkg: DataPackage):
    """-> meridian.data.input_data.InputData"""
    from meridian.data.data_frame_input_data_builder import DataFrameInputDataBuilder

    errors = validate_config(cfg, pkg)
    if errors:
        raise ValueError("invalid config: " + "; ".join(errors))
    df = _working_frame(cfg, pkg)
    media = [pkg.var(vid).name for vid in cfg.media]
    b = DataFrameInputDataBuilder(kpi_type=cfg.kpi_type)
    b.with_kpi(df, kpi_col="kpi")
    if "population" in df:
        b.with_population(df, population_col="population")
    if cfg.revenue_per_kpi:
        b.with_revenue_per_kpi(df, revenue_per_kpi_col="revenue_per_kpi")
    if cfg.controls:
        b.with_controls(df, control_cols=[pkg.var(vid).name for vid in cfg.controls])
    if cfg.non_media_treatments:
        b.with_non_media_treatments(
            df, non_media_treatment_cols=[pkg.var(vid).name for vid in cfg.non_media_treatments])
    spend_cols = [f"{n}__spend" for n in media]
    media_cols = spend_cols if cfg.media_input == "spend" else [f"{n}__exposure" for n in media]
    b.with_media(df, media_cols=media_cols, media_spend_cols=spend_cols, media_channels=media)
    if cfg.organic_media:
        organic = [pkg.var(vid).name for vid in cfg.organic_media]
        b.with_organic_media(df, organic_media_cols=organic, organic_media_channels=organic)
    return b.build()


def _distribution(param: str, entries: list[ParamPrior], channels: list[str] | None,
                  id_to_name: dict[str, str]):
    """One batched tfd distribution for `param`, laid out in `channels` order (None = scalar)."""
    import numpy as np
    from meridian import backend, constants
    from meridian.model.prior_distribution import PriorDistribution

    family = entries[0].family
    cls_name, args = FAMILY_TFD[family]
    f = backend.np_float_dtype
    default = next((e for e in entries if e.variable is None), None)
    if channels is None:
        kwargs = {a: f(getattr(default, field)) for a, field in args.items()}
    else:
        by_name = {id_to_name[e.variable]: e for e in entries if e.variable in id_to_name}
        meridian_default = None
        if default is None and len(by_name) < len(channels):
            if family != MERIDIAN_DEFAULT_FAMILY[param]:
                raise ValueError(f"{param}: some variables have no prior and there is no default entry")
            meridian_default = getattr(PriorDistribution(), param).parameters
        values = {a: [] for a in args}
        for ch in channels:
            e = by_name.get(ch, default)
            for a, field in args.items():
                values[a].append(getattr(e, field) if e is not None else meridian_default[a])
        kwargs = {a: np.asarray(v, dtype=f) for a, v in values.items()}
    return getattr(backend.tfd, cls_name)(**kwargs, name=getattr(constants, param.upper()))


def _prior_distribution(cfg: ModelConfig, input_data, id_to_name: dict[str, str]):
    from meridian.model.prior_distribution import PriorDistribution

    coords = {"media": input_data.media_channel, "non_media": input_data.non_media_channel,
              "control": input_data.control_variable, "organic_media": input_data.organic_media_channel}
    kwargs = {}
    unused = unused_prior_params(cfg)
    for param in _params_in_order(cfg):
        if param in unused:
            continue  # not used under the config's prior type (Meridian would ignore it)
        entries = cfg.priors_for(param)
        role = PARAM_ROLE[param]
        if role is None:
            if any(e.variable is None for e in entries):
                kwargs[param] = _distribution(param, entries, None, id_to_name)
            continue
        coord = coords[role]
        if coord is None:
            continue  # no variables of that role: Meridian ignores the parameter
        channels = [str(c) for c in coord.values]
        if not any(e.variable is None or id_to_name.get(e.variable) in channels for e in entries):
            continue
        kwargs[param] = _distribution(param, entries, channels, id_to_name)
    return PriorDistribution(**kwargs)


def build_model_spec(cfg: ModelConfig, input_data, *, pkg: DataPackage | None = None):
    """-> meridian.model.spec.ModelSpec (priors ordered by input_data channels).

    `pkg` resolves per-variable prior ids to channel names; it is required when any
    prior names a variable.
    """
    import numpy as np
    from meridian.model.spec import ModelSpec

    if pkg is not None:
        id_to_name = {vid: pkg.var(vid).name for vid in
                      [*cfg.media, *cfg.non_media_treatments, *cfg.controls, *cfg.organic_media]}
    elif any(p.variable is not None for p in cfg.priors):
        raise ValueError("build_model_spec needs pkg to resolve per-variable priors")
    else:
        id_to_name = {}
    n_times = len(input_data.time)
    holdout_id = None
    if cfg.holdout.mode == "last_n_weeks":
        holdout_id = np.arange(n_times) >= n_times - cfg.holdout.n_weeks
        n_geos = len(input_data.geo)
        if n_geos > 1:  # geo models take (n_geos, n_times) (context.py holdout_id)
            holdout_id = np.broadcast_to(holdout_id, (n_geos, n_times)).copy()
    te = cfg.time_effect
    knots = {"aks": None, "n_knots": te.n_knots, "knot_list": te.knot_locations}[te.mode]
    n_non_media = 0 if input_data.non_media_channel is None else len(input_data.non_media_channel)
    return ModelSpec(
        prior=_prior_distribution(cfg, input_data, id_to_name),
        media_prior_type=cfg.media_prior_type,
        non_media_treatments_prior_type=cfg.non_media_treatments_prior_type,
        organic_media_prior_type=cfg.organic_media_prior_type,
        non_media_baseline_values=[cfg.non_media_baseline] * n_non_media if n_non_media else None,
        max_lag=cfg.max_lag,
        adstock_decay_spec=cfg.adstock_decay,
        hill_before_adstock=cfg.hill_before_adstock,
        holdout_id=holdout_id,
        knots=list(knots) if isinstance(knots, list) else knots,
        enable_aks=te.mode == "aks",  # spec.py: enable_aks and knots are exclusive
    )


def build_meridian(cfg: ModelConfig, pkg: DataPackage):
    """-> meridian.model.model.Meridian (not sampled)"""
    from meridian.model.model import Meridian

    input_data = build_input_data(cfg, pkg)
    return Meridian(input_data=input_data, model_spec=build_model_spec(cfg, input_data, pkg=pkg))


def use_kpi(cfg: ModelConfig) -> bool:
    """Analyzer outcome: KPI when there is no revenue (non_revenue, no revenue_per_kpi)."""
    return cfg.kpi_type == "non_revenue" and not cfg.revenue_per_kpi


@contextmanager
def _step(name: str, timings: dict[str, float], caught: list[str]):
    """Time a stage-0 step and collect the Python warnings Meridian emits during it."""
    start = time.perf_counter()
    with warnings.catch_warnings(record=True) as rec:
        warnings.simplefilter("always")
        try:
            yield
        finally:
            timings[name] = round(time.perf_counter() - start, 3)
            for w in rec:
                if issubclass(w.category, (UserWarning, RuntimeWarning)) \
                        and not any(n in str(w.message) for n in _NOISE_WARNINGS):
                    caught.append(f"meridian ({name}): {str(w.message)[:400]}")


MAX_TOP_CORRELATIONS = 15


def _national_artifact(outcome, kind: type):
    """First NATIONAL/OVERALL artifact of `kind` (eda_outcome.AnalysisLevel); geo models also carry GEO ones."""
    from meridian.model.eda import eda_outcome as eo

    for level in (eo.AnalysisLevel.NATIONAL, eo.AnalysisLevel.OVERALL):
        for art in outcome.analysis_artifacts:
            if isinstance(art, kind) and art.level == level:
                return art
    return None


def _finite(x) -> float | None:
    import math

    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def fill_eda_details(report: Stage0Report, outcomes) -> None:
    """Fill vif / top_correlations / correlation_matrix / kpi_stdev from the EDA analysis artifacts.

    VIFArtifact.vif_da has dim ('var',); PairwiseCorrArtifact.corr_matrix has dims ('var1', 'var2');
    KpiInvariabilityArtifact.kpi_stdev is a 0-d DataArray (meridian/model/eda/eda_outcome.py).
    Each part is independent: a failure adds a warning and leaves the other parts intact.
    """
    import numpy as np
    from meridian.model.eda import eda_outcome as eo

    try:
        art = _national_artifact(outcomes.kpi_invariability, eo.KpiInvariabilityArtifact)
        if art is not None:
            arr = np.asarray(art.kpi_stdev, dtype=float).ravel()
            report.kpi_stdev = _finite(arr[0]) if arr.size == 1 else None
    except Exception as e:  # noqa: BLE001
        report.warnings.append(f"EDA KPI stdev unavailable: {type(e).__name__}: {e}")
    try:
        art = _national_artifact(outcomes.multicollinearity, eo.VIFArtifact)
        if art is not None:
            rows = [VifRow(variable=str(v), vif=f) for v, x in zip(art.vif_da["var"].values, art.vif_da.values)
                    if (f := _finite(x)) is not None]
            report.vif = sorted(rows, key=lambda r: r.vif, reverse=True)
    except Exception as e:  # noqa: BLE001
        report.warnings.append(f"EDA VIF table unavailable: {type(e).__name__}: {e}")
    try:
        art = _national_artifact(outcomes.pairwise_correlation, eo.PairwiseCorrArtifact)
        if art is not None:
            cm = art.corr_matrix.transpose("var1", "var2")
            names = [str(v) for v in cm["var1"].values]
            mat = np.asarray(cm.values, dtype=float)
            pairs = [CorrPair(a=names[i], b=names[j], r=round(float(mat[i, j]), 4))
                     for i in range(len(names)) for j in range(i + 1, len(names)) if np.isfinite(mat[i, j])]
            pairs.sort(key=lambda p: abs(p.r), reverse=True)
            report.top_correlations = pairs[:MAX_TOP_CORRELATIONS]
            # JSON has no NaN: undefined cells (e.g. a constant variable) become 0.0 off-diagonal.
            clean = np.where(np.isfinite(mat), mat, np.where(np.eye(len(names), dtype=bool), 1.0, 0.0))
            report.correlation_matrix = CorrMatrix(variables=names, values=np.round(clean, 4).tolist())
    except Exception as e:  # noqa: BLE001
        report.warnings.append(f"EDA correlation tables unavailable: {type(e).__name__}: {e}")


def stage0(cfg: ModelConfig, pkg: DataPackage, *, n_prior_draws: int = 200) -> Stage0Report:
    """Build, construct, EDA, knots, prior sampling and prior implications. Never raises for model problems."""
    report = Stage0Report(config_id=config_id(cfg), ok=False)
    timings, caught = report.timings, []
    start = time.perf_counter()

    def finish() -> Stage0Report:
        report.warnings.extend(dict.fromkeys(caught))
        timings["total"] = round(time.perf_counter() - start, 3)
        report.ok = not report.errors and not any(f.severity == "FAIL" for f in report.eda)
        return report

    with _step("validate", timings, caught):
        report.errors = validate_config(cfg, pkg)
        report.warnings = config_warnings(cfg, pkg)
    if report.errors:
        return finish()
    try:
        import numpy as np
        from meridian.analysis.analyzer import Analyzer
        from meridian.model.model import Meridian

        with _step("build", timings, caught):
            input_data = build_input_data(cfg, pkg)
            model_spec = build_model_spec(cfg, input_data, pkg=pkg)
        with _step("construct", timings, caught):
            mmm = Meridian(input_data=input_data, model_spec=model_spec)
    except Exception as e:  # noqa: BLE001 - any build/construct failure is a model problem
        report.errors.append(f"build failed: {type(e).__name__}: {e}")
        return finish()
    report.n_times, report.n_media = mmm.n_times, mmm.n_media_channels
    report.n_non_media, report.n_controls = mmm.n_non_media_channels, mmm.n_controls

    try:
        with _step("eda", timings, caught):
            outcomes = mmm.eda_outcomes  # re-runs on every access (model.py eda_outcomes): read once
        # Same filter as Meridian._run_model_fitting_guardrail: FAIL findings block a fit.
        for field in dataclasses.fields(outcomes):
            outcome = getattr(outcomes, field.name)
            for finding in outcome.findings:
                report.eda.append(EdaFinding(check=outcome.check_type.name, severity=finding.severity.name,
                                             message=finding.explanation))
    except Exception as e:  # noqa: BLE001
        report.errors.append(f"EDA failed: {type(e).__name__}: {e}")
    else:
        try:
            fill_eda_details(report, outcomes)
        except Exception as e:  # noqa: BLE001 - detail tables never fail stage-0
            report.warnings.append(f"EDA detail tables unavailable: {type(e).__name__}: {e}")
    try:
        with _step("knots", timings, caught):
            report.knot_locations = [int(k) for k in mmm.knot_info.knot_locations]
            if cfg.time_effect.mode == "aks" and report.knot_locations:
                try:
                    from meridian_app.core.experiment import kpi_by_week, knots_on_spikes_warning
                    note = knots_on_spikes_warning(report.knot_locations, kpi_by_week(pkg, cfg.kpi)[1])
                except Exception:  # noqa: BLE001 - an advisory check never fails stage-0
                    note = None
                if note:
                    report.warnings.append(note)
        with _step("sample_prior", timings, caught):
            mmm.sample_prior(n_prior_draws, seed=cfg.seed)
    except Exception as e:  # noqa: BLE001
        report.errors.append(f"prior sampling failed: {type(e).__name__}: {e}")
        return finish()

    kpi_only = use_kpi(cfg)
    names = name_to_variable(cfg, pkg)
    with _step("prior_analysis", timings, caught):
        an = Analyzer(model_context=mmm.model_context, inference_data=mmm.inference_data)
        channels = [str(c) for c in input_data.media_channel.values]
        report.prior_channels = [PriorChannel(channel=c, variable=names.get(c)) for c in channels]
        try:
            roi = np.asarray(an.roi(use_posterior=False, use_kpi=kpi_only)).reshape(-1, len(channels))
            lo, hi = np.quantile(roi, [0.05, 0.95], axis=0)
            for i, pc in enumerate(report.prior_channels):
                pc.roas_mean, pc.roas_lo, pc.roas_hi = float(roi[:, i].mean()), float(lo[i]), float(hi[i])
        except Exception as e:  # noqa: BLE001
            report.warnings.append(f"prior ROAS failed: {type(e).__name__}: {e}")
        try:
            _prior_shares(report, mmm, an, input_data, channels, kpi_only, names)
        except Exception as e:  # noqa: BLE001
            report.warnings.append(f"prior media share failed: {type(e).__name__}: {e}")
        try:
            report.prior_negative_baseline_probability = float(
                an.negative_baseline_probability(use_posterior=False, use_kpi=kpi_only))
        except Exception as e:  # noqa: BLE001
            report.warnings.append(f"prior negative baseline probability failed: {type(e).__name__}: {e}")
    return finish()


def _prior_shares(report: Stage0Report, mmm, an, input_data, channels: list[str], kpi_only: bool,
                  names: dict[str, str]) -> None:
    """Prior contribution shares: media and non-media per channel, baseline, P(gamma_n > 0).

    One incremental_outcome call over every channel; Meridian orders them media,
    RF, organic media, organic RF, non-media treatments.
    """
    import numpy as np

    # Share of the observed total outcome (KPI, or KPI x revenue_per_kpi).
    outcome = input_data.kpi if kpi_only else input_data.kpi * input_data.revenue_per_kpi
    total = float(outcome.sum())
    report.total_outcome = total
    n_media = len(channels)
    nm_names = ([str(c) for c in input_data.non_media_channel.values]
                if input_data.non_media_treatments is not None else [])
    n_all = n_media + mmm.n_rf_channels + mmm.n_organic_media_channels + mmm.n_organic_rf_channels + len(nm_names)
    inc = np.asarray(an.incremental_outcome(use_posterior=False, use_kpi=kpi_only,
                                            include_non_paid_channels=bool(n_all > n_media)))
    inc = inc.reshape(-1, inc.shape[-1])
    if inc.shape[-1] != n_all and inc.shape[-1] != n_media:
        raise ValueError(f"incremental_outcome has {inc.shape[-1]} channels, expected {n_all}")
    pct = inc / total * 100
    spend = np.asarray(input_data.media_spend)
    spend = spend.reshape(-1, n_media).sum(axis=0) if spend.size % n_media == 0 else None
    for i, pc in enumerate(report.prior_channels):
        pc.pct_of_outcome_mean = float(pct[:, i].mean())
        pc.incremental_mean = float(inc[:, i].mean())
        if spend is not None:
            pc.spend = float(spend[i])
    report.prior_media_pct_mean = float(pct[:, :n_media].sum(axis=1).mean())
    if inc.shape[-1] == n_all:
        report.prior_baseline_pct_mean = float((100 - pct.sum(axis=1)).mean())
    if nm_names and inc.shape[-1] == n_all:
        nm = pct[:, n_all - len(nm_names):]
        lo, hi = np.quantile(nm, [0.05, 0.95], axis=0)
        gamma = mmm.inference_data.prior.get("gamma_n") if hasattr(mmm.inference_data, "prior") else None
        pos = (np.asarray(gamma).reshape(-1, len(nm_names)) > 0).mean(axis=0) if gamma is not None else None
        report.prior_non_media = [
            PriorNonMedia(name=n, variable=names.get(n), pct_mean=float(nm[:, j].mean()), pct_lo=float(lo[j]),
                          pct_hi=float(hi[j]), prob_positive=None if pos is None else float(pos[j]))
            for j, n in enumerate(nm_names)]
        report.prior_non_media_pct_mean = float(nm.sum(axis=1).mean())
    n_om = mmm.n_organic_media_channels
    if n_om and inc.shape[-1] == n_all:
        start = n_media + mmm.n_rf_channels
        om = pct[:, start:start + n_om]
        om_names = [str(c) for c in input_data.organic_media_channel.values]
        lo, hi = np.quantile(om, [0.05, 0.95], axis=0)
        report.prior_organic = [PriorNonMedia(name=n, variable=names.get(n), pct_mean=float(om[:, j].mean()),
                                              pct_lo=float(lo[j]), pct_hi=float(hi[j]))
                                for j, n in enumerate(om_names)]
        report.prior_organic_pct_mean = float(om.sum(axis=1).mean())


def name_to_variable(cfg: ModelConfig, pkg: DataPackage) -> dict[str, str]:
    """Meridian channel/treatment/control name -> dictionary variable id."""
    names = {}
    for vid in [*cfg.media, *cfg.non_media_treatments, *cfg.controls, *cfg.organic_media]:
        names[pkg.var(vid).name] = vid
    return names
