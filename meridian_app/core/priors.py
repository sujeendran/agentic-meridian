"""Prior proposals and the approved-prior envelope (docs/S3_SPEC.md).

PriorSource.propose(context) -> (items, summary). Sources:
  ExpectationsPriorSource  deterministic: ROAS bands and sign expectations -> priors
  LLMPriorSource           one structured LLM call (agents.llm_json), run as an io-lane job
  FakeLLMPriorSource       deterministic stand-in when MERIDIAN_APP_FAKE_LLM=1
`apply_precedence` then makes user priors and user/brief expectations win.

All maths here is plain Python; nothing imports Meridian.
"""
import math
from statistics import NormalDist
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from meridian_app.core.business import ClientBrief, Expectation, PriorEnvelope, describe
from meridian_app.core.config import ModelConfig, ParamPrior

Z90 = 1.6448536269514722  # 95th percentile of the standard normal: 90% two-sided
Confidence = Literal["low", "medium", "high"]


# ------------------------------------------------------------------------ conversions


def lognormal_from_interval(lo: float, hi: float) -> tuple[float, float]:
    """(mu, sigma) of the LogNormal whose 5th/95th percentiles are lo/hi."""
    if not 0 < lo < hi:
        raise ValueError(f"need 0 < lo < hi, got {lo}, {hi}")
    mu = (math.log(lo) + math.log(hi)) / 2
    return mu, (math.log(hi) - math.log(lo)) / (2 * Z90)


def lognormal_interval(mu: float, sigma: float) -> tuple[float, float]:
    return math.exp(mu - Z90 * sigma), math.exp(mu + Z90 * sigma)


def band_interval(low: float | None, high: float | None) -> tuple[float, float] | None:
    """A ROAS band as a 90% interval; an open side is ×3 from the other one."""
    if low is not None and low <= 0:
        low = None
    if low is None and high is None:
        return None
    if low is None:
        low = high / 3
    if high is None:
        high = low * 3
    if not low < high:
        high = low * 1.5
    return low, high


_N = NormalDist()


def truncated_normal_stats(loc: float, scale: float, low: float, high: float) -> tuple[float, float, float, float]:
    """(mean, sd, 5th, 95th percentile) of Normal(loc, scale) truncated to [low, high]."""
    a, b = (low - loc) / scale, (high - loc) / scale
    pa, pb = _N.cdf(a), _N.cdf(b)
    z = pb - pa
    if z < 1e-12:  # all mass beyond one bound: a point at that bound
        x = min(max(loc, low), high)
        return x, 0.0, x, x
    da, db = _N.pdf(a), _N.pdf(b)
    mean = loc + scale * (da - db) / z
    var = scale ** 2 * (1 + (a * da - b * db) / z - ((da - db) / z) ** 2)

    def q(u: float) -> float:
        return min(max(loc + scale * _N.inv_cdf(min(max(pa + u * z, 1e-12), 1 - 1e-12)), low), high)
    return mean, math.sqrt(max(var, 0.0)), q(0.05), q(0.95)


def natural_stats(p: ParamPrior) -> tuple[float | None, float | None, float | None, float | None]:
    """(mean, sd, lo90, hi90) on the natural scale; None where undefined.

    Truncated normals report the truncated distribution's own moments and
    percentiles (a TruncatedNormal(0, 0.1) on [-1, 0] has mean -0.08, not 0)."""
    if p.family == "lognormal":
        mean, sd = p.natural_mean_sd()
        lo, hi = lognormal_interval(p.loc, p.scale)
        return mean, sd, lo, hi
    if p.family == "normal":
        return p.loc, p.scale, p.loc - Z90 * p.scale, p.loc + Z90 * p.scale
    if p.family == "truncated_normal":
        return truncated_normal_stats(p.loc, p.scale, p.low, p.high)
    if p.family == "half_normal":
        return p.scale * math.sqrt(2 / math.pi), p.scale * math.sqrt(1 - 2 / math.pi), 0.0, p.scale * 1.96
    return p.value, 0.0, p.value, p.value


class ProposalItem(ParamPrior):
    """A proposed prior plus how sure the source is and its natural-scale summary."""
    confidence: Confidence = "medium"
    mean: float | None = Field(None, description="Natural-scale mean (display)")
    lo90: float | None = Field(None, description="Natural-scale 5th percentile (display)")
    hi90: float | None = Field(None, description="Natural-scale 95th percentile (display)")

    def to_prior(self) -> ParamPrior:
        return ParamPrior.model_validate(self.model_dump(include=set(ParamPrior.model_fields)))

    @classmethod
    def of(cls, prior: ParamPrior, confidence: Confidence = "medium") -> "ProposalItem":
        mean, _, lo, hi = natural_stats(prior)
        return cls(**prior.model_dump(), confidence=confidence, mean=mean, lo90=lo, hi90=hi)


def roi_item(variable: str, lo: float, hi: float, *, source: str, rationale: str,
             confidence: Confidence = "medium") -> ProposalItem:
    mu, sigma = lognormal_from_interval(lo, hi)
    return ProposalItem.of(ParamPrior(parameter="roi_m", variable=variable, family="lognormal", loc=mu,
                                      scale=sigma, source=source, rationale=rationale), confidence)


SIGN_ONLY_SCALE = 0.05


def contribution_item(variable: str | None, sign: str, *, abs_pct: float | None = None,
                      abs_lo: float | None = None, abs_hi: float | None = None, source: str,
                      rationale: str, confidence: Confidence = "medium",
                      parameter: str = "contribution_n") -> ProposalItem:
    """contribution_n TruncatedNormal on one side of 0 (fractions of total outcome).

    `sign` is the sign of the contribution (not the coefficient). With no
    magnitude it is TruncatedNormal(0, SIGN_ONLY_SCALE) on that side: mean about
    ±4% of outcome. (Meridian's symmetric default, scale 0.1, would put the
    one-sided mean at ±8%, a large share for a pure sign constraint.) A 90% range
    without a typical size centres on the range's midpoint.
    """
    loc, scale = 0.0, SIGN_ONLY_SCALE
    if abs_pct is None and abs_lo is not None and abs_hi is not None and abs_hi > abs_lo:
        abs_pct = (abs(abs_lo) + abs(abs_hi)) / 2
    if abs_pct is not None:
        loc = abs(abs_pct) / 100
        if abs_lo is not None and abs_hi is not None and abs_hi > abs_lo:
            scale = max((abs(abs_hi) - abs(abs_lo)) / 100 / (2 * Z90), 1e-4)
        else:
            scale = max(loc / 2, 0.005)
    if sign == "negative":
        loc, low, high = -loc, -1.0, 0.0
    elif sign == "positive":
        low, high = 0.0, 1.0
    else:
        low, high = -1.0, 1.0
    return ProposalItem.of(ParamPrior(parameter=parameter, variable=variable,
                                      family="truncated_normal", loc=loc, scale=scale, low=low, high=high,
                                      source=source, rationale=rationale), confidence)


def contribution_sign(effect_sign: str, non_media_baseline: str) -> str:
    """Contribution sign from the coefficient sign: flipped with a 'max' baseline."""
    if effect_sign not in ("positive", "negative") or non_media_baseline == "min":
        return effect_sign
    return "negative" if effect_sign == "positive" else "positive"


# -------------------------------------------------------------------------- envelope


def _stats_for_envelope(p: ParamPrior) -> tuple[float | None, float | None]:
    mean, sd, _, _ = natural_stats(p)
    return mean, sd


def envelope_violations(base: list[ParamPrior], new: list[ParamPrior], env: PriorEnvelope) -> list[str]:
    """Why `new` priors fall outside the envelope around the approved `base` (empty = inside)."""
    b = {(p.parameter, p.variable): p for p in base}
    n = {(p.parameter, p.variable): p for p in new}
    out = []
    for key in sorted(set(b) - set(n), key=str):
        out.append(f"{_key(key)}: removing an approved prior")
    for key, p in n.items():
        old = b.get(key)
        if old is None:
            old = b.get((key[0], None)) if key[1] is not None else None
            if old is None:
                out.append(f"{_key(key)}: no approved prior to compare with")
                continue
        if _same(old, p):
            continue
        if old.family != p.family:
            out.append(f"{_key(key)}: family {old.family} -> {p.family}")
            continue
        if p.family == "deterministic":
            out.append(f"{_key(key)}: deterministic value {old.value} -> {p.value}")
            continue
        if p.family == "truncated_normal" and (old.low != p.low or old.high != p.high):
            out.append(f"{_key(key)}: truncation bounds changed")
            continue
        m0, s0 = _stats_for_envelope(old)
        m1, s1 = _stats_for_envelope(p)
        if m0 is not None and m1 is not None:
            ref = abs(m0) if abs(m0) > 1e-9 else (s0 or 0.0)
            if ref > 0 and abs(m1 - m0) > env.mean_pct / 100 * ref + 1e-12:
                out.append(f"{_key(key)}: mean {m0:.4g} -> {m1:.4g} (more than ±{env.mean_pct:g}%)")
        if s0 and s1 is not None:
            ratio = s1 / s0
            if not env.sd_ratio_min - 1e-9 <= ratio <= env.sd_ratio_max + 1e-9:
                out.append(f"{_key(key)}: sd ×{ratio:.2f} (allowed ×{env.sd_ratio_min:g}–×{env.sd_ratio_max:g})")
    return out


def _key(key: tuple) -> str:
    return f"{key[0]}[{key[1] or 'all'}]"


def _same(a: ParamPrior, b: ParamPrior) -> bool:
    fields = ("family", "loc", "scale", "low", "high", "value")
    return all(getattr(a, f) == getattr(b, f) for f in fields)


def changed_priors(old: list[ParamPrior], new: list[ParamPrior]) -> bool:
    a = {(p.parameter, p.variable): p for p in old}
    b = {(p.parameter, p.variable): p for p in new}
    return a.keys() != b.keys() or any(not _same(a[k], b[k]) for k in a)


# --------------------------------------------------------------------------- context


class VariableContext(BaseModel):
    id: str
    name: str
    role: Literal["media", "non_media", "control"]
    driver: str | None = None
    channel_type: str | None = None
    unit: str = ""
    spend: float | None = Field(None, description="Media: total spend in the modeling window")
    spend_share_pct: float | None = None
    active_weeks: int | None = None
    mean: float | None = Field(None, description="Non-media/control: mean weekly value")
    min: float | None = None
    max: float | None = None
    current_prior: str = Field("", description="Current prior on this variable, if any")


class PriorContext(BaseModel):
    config_id: str
    media_prior_type: str
    non_media_prior_type: str
    non_media_baseline: str
    kpi: str
    kpi_unit: str
    outcome_unit: str = Field(description="What ROAS is measured in, e.g. revenue ($) or KPI units")
    n_weeks: int
    total_outcome: float | None = None
    total_media_spend: float | None = None
    variables: list[VariableContext]
    brief: ClientBrief | None = None
    brief_status: str | None = None
    expectations: list[tuple[int, Expectation]] = Field(default_factory=list)
    instructions: str = ""
    existing_priors: list[ParamPrior] = Field(default_factory=list)
    organic_media: list[str] = Field(default_factory=list, description="Organic media variable ids")
    organic_prior_type: str = "contribution"


class PriorSource(Protocol):
    name: str

    def propose(self, ctx: PriorContext) -> tuple[list[ProposalItem], str]: ...


def _expectation_matches(e: Expectation, v: VariableContext) -> bool:
    if e.target_kind == "variable":
        return e.target in (v.id, v.name)
    if e.target_kind == "driver":
        return (v.driver or "").upper() == (e.target or "").upper()
    if e.target_kind == "channel_type":
        return v.channel_type == e.target
    if e.target_kind == "all_media":
        return v.role == "media"
    return False


def _expectation_rank(e: Expectation) -> int:
    """Most specific target first: variable > driver > channel_type > all_media."""
    return {"variable": 0, "driver": 1, "channel_type": 2, "all_media": 3}.get(e.target_kind, 9)


def binding(e: Expectation) -> bool:
    """Expectations a proposal must respect: the user's, the brief's, hard company defaults."""
    return e.source in ("user", "brief") or (e.source == "company_default" and e.severity == "hard")


def expectation_items(ctx: PriorContext, accept=lambda e: True) -> dict[str, ProposalItem]:
    """Items implied by ROAS-band and sign expectations that `accept`, by variable id."""
    out: dict[str, ProposalItem] = {}
    ranked = sorted(ctx.expectations, key=lambda x: _expectation_rank(x[1]))
    for v in ctx.variables:
        for eid, e in ranked:
            if not accept(e) or not _expectation_matches(e, v):
                continue
            why = f"from expectation #{eid}: {e.statement or describe(e)} ({e.source})"
            prov = e.source  # ParamPrior.source has the same names
            if (e.type == "roas_range" and v.role == "media" and ctx.media_prior_type == "roi"
                    and v.id not in out):
                band = band_interval(e.low, e.high)
                if band:
                    out[v.id] = roi_item(v.id, *band, source=prov, rationale=why, confidence="high")
            elif (e.type == "coef_sign" and v.role == "non_media"
                  and ctx.non_media_prior_type == "contribution" and v.id not in out):
                sign = contribution_sign(e.sign, ctx.non_media_baseline)
                out[v.id] = contribution_item(v.id, sign, source=prov, rationale=why, confidence="high")
    return out


class ExpectationsPriorSource:
    """Priors straight from ROAS-band and sign expectations; other variables keep their prior."""
    name = "expectations"

    def propose(self, ctx: PriorContext) -> tuple[list[ProposalItem], str]:
        items = expectation_items(ctx)
        n_media = sum(1 for i in items.values() if i.parameter == "roi_m")
        summary = (f"{n_media} ROI priors from ROAS-band expectations and "
                   f"{len(items) - n_media} sign-constrained non-media priors from sign expectations. "
                   "Variables without a matching expectation keep their current prior.")
        return list(items.values()), summary


def apply_precedence(ctx: PriorContext, items: list[ProposalItem]) -> tuple[list[ProposalItem], list[str]]:
    """User priors in the base config are kept; binding expectations replace source items."""
    notes = []
    user_set = {(p.parameter, p.variable) for p in ctx.existing_priors
                if p.source == "user" and p.variable is not None}
    forced = expectation_items(ctx, binding)
    out: dict[tuple, ProposalItem] = {}
    for it in items:
        key = (it.parameter, it.variable)
        if key in user_set:
            notes.append(f"kept your prior on {it.parameter}[{it.variable}]")
            continue
        f = forced.get(it.variable or "")
        if f is not None and f.parameter == it.parameter:
            out[key] = f
            continue
        out[key] = it
    for vid, f in forced.items():  # expectations on variables the source skipped
        key = (f.parameter, vid)
        if key not in out and key not in user_set:
            out[key] = f
    if ctx.organic_media and ctx.organic_prior_type == "contribution":
        # Meridian's default contribution_om (a Beta) can't be expressed: give organic media a
        # sign-only positive default unless the config already has one.
        have = {(p.parameter, p.variable) for p in ctx.existing_priors}
        key = ("contribution_om", None)
        if key not in have and key not in out:
            out[key] = contribution_item(None, "positive", source="agent", confidence="low",
                                         parameter="contribution_om",
                                         rationale="organic media: positive, size unknown (sign only)")
            notes.append(f"organic media ({len(ctx.organic_media)}) get a sign-only positive prior")
    return list(out.values()), notes


MERIDIAN_DEFAULTS = {  # what Meridian uses when a config sets no prior (see compiler.MERIDIAN_DEFAULT_FAMILY)
    "roi_m": ParamPrior(parameter="roi_m", family="lognormal", loc=0.2, scale=0.9, source="meridian_default"),
    "contribution_n": ParamPrior(parameter="contribution_n", family="truncated_normal", loc=0.0, scale=0.1,
                                 low=-1.0, high=1.0, source="meridian_default"),
}


def implied_shares(ctx: PriorContext, items: list[ParamPrior]) -> dict[str, float] | None:
    """Rough shares of total outcome implied by prior means: media (ROAS x spend), non-media
    (contribution means) and the rest as baseline. A cheap check before the stage-0 preview."""
    if not ctx.total_outcome or ctx.media_prior_type != "roi":
        return None
    by = {(p.parameter, p.variable): p for p in ctx.existing_priors}
    by.update({(p.parameter, p.variable): p for p in items})

    def prior(param: str, vid: str) -> ParamPrior | None:
        return by.get((param, vid)) or by.get((param, None)) or MERIDIAN_DEFAULTS.get(param)

    media = 0.0
    for v in ctx.variables:
        if v.role == "media" and v.spend:
            mean = natural_stats(prior("roi_m", v.id))[0]
            media += (mean or 0.0) * v.spend
    media_pct = media / ctx.total_outcome * 100
    non_media_pct = 0.0
    if ctx.non_media_prior_type == "contribution":
        for v in ctx.variables:
            if v.role == "non_media":
                non_media_pct += (natural_stats(prior("contribution_n", v.id))[0] or 0.0) * 100
    return {"media": media_pct, "non_media": non_media_pct, "baseline": 100 - media_pct - non_media_pct}


def budget_note(ctx: PriorContext, items: list[ParamPrior]) -> str | None:
    """'Implied by these priors ...' plus any contribution-band expectation it misses."""
    shares = implied_shares(ctx, items)
    if shares is None:
        return None
    note = (f"Implied by the prior means: media {shares['media']:.0f}%, non-media {shares['non_media']:.0f}%, "
            f"baseline {shares['baseline']:.0f}% of total outcome (rough; the stage-0 preview is exact).")
    misses = []
    for eid, e in ctx.expectations:
        if e.type == "contribution_band" and e.target_kind == "group" and e.target in shares:
            x = shares[e.target]
            if (e.low is not None and x < e.low) or (e.high is not None and x > e.high):
                misses.append(f"#{eid} {e.statement or describe(e)}")
    if misses:
        note += " Outside expectation " + "; ".join(misses) + "."
    return note


def merged_priors(base: ModelConfig, items: list[ParamPrior]) -> list[dict]:
    """Base config priors with `items` upserted by (parameter, variable)."""
    priors = {(p.parameter, p.variable): p for p in base.priors}
    for p in items:
        priors[(p.parameter, p.variable)] = p
    return [p.model_dump() for p in priors.values()]


# --------------------------------------------------------------------------- LLM I/O

LLM_TOOL_NAME = "submit_prior_proposal"

LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "3-6 sentences: overall reasoning and caveats"},
        "media": {"type": "array", "items": {"type": "object", "properties": {
            "variable": {"type": "string", "description": "Variable id exactly as given"},
            "roas_low": {"type": "number", "description": "5th percentile of plausible ROAS"},
            "roas_high": {"type": "number", "description": "95th percentile of plausible ROAS"},
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "rationale": {"type": "string", "description": "One or two sentences"},
        }, "required": ["variable", "roas_low", "roas_high", "confidence", "rationale"]}},
        "non_media": {"type": "array", "items": {"type": "object", "properties": {
            "variable": {"type": "string"},
            "effect_sign": {"type": "string", "enum": ["positive", "negative", "either"],
                            "description": "Sign of the effect of a higher value on the KPI"},
            "abs_contribution_pct": {"type": "number",
                                     "description": "Typical |contribution| in % of total outcome"},
            "abs_contribution_low": {"type": "number"},
            "abs_contribution_high": {"type": "number"},
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "rationale": {"type": "string"},
        }, "required": ["variable", "effect_sign", "confidence", "rationale"]}},
    },
    "required": ["summary", "media", "non_media"],
}

LLM_SYSTEM = """\
You are a senior marketing mix modeling analyst setting Bayesian priors for a Google
Meridian model. Propose informative but honest priors from the client brief, the
variables' data summary, the analyst's expectations and your knowledge of typical
results for this category and channel type.

Rules:
- Media: give a 90% interval for ROAS (5th-95th percentile) in the outcome unit stated.
  ROAS = incremental outcome / spend. Keep intervals wide where evidence is thin
  (low confidence = roughly a 10x ratio between high and low; high confidence = 3x or less).
  Sanity-check the total: sum over channels of ROAS x spend should be a plausible share of
  total outcome for paid media in this category (usually single-digit to low-double-digit %).
- Expectations from the user or the brief are binding: stay inside their bands.
- Non-media: give the sign of the effect of a higher value on the KPI and, if you can,
  a typical |contribution| as % of total outcome with a 90% interval. Price is normally
  negative; promotion and distribution normally positive.
- Budget the shares: media contribution (sum of ROAS x spend) plus every non-media
  contribution add up, and the rest is the baseline. They must leave a baseline that fits
  the expectations (or a typical 50-85% for an established CPG brand if none is given).
  Overlapping variables (several measures of the same promotion, year splits of one
  driver) share one effect: split it between them rather than giving each the full size.
  Year-split variables (Year 1 / Year 2, _y1 / _y2) are zero outside their year, so each
  carries roughly half of a full-period effect.
- Use variable ids exactly as given. Cover every media and non-media variable.
- Never invent client facts; reason from what is given and general category knowledge.
"""


def llm_user_prompt(ctx: PriorContext) -> str:
    lines = [f"Outcome unit for ROAS: {ctx.outcome_unit}. KPI: {ctx.kpi} ({ctx.kpi_unit}). "
             f"{ctx.n_weeks} weeks."]
    if ctx.total_outcome is not None:
        lines.append(f"Total outcome over the window: {ctx.total_outcome:,.0f}.")
    if ctx.total_media_spend is not None:
        lines.append(f"Total media spend over the window: {ctx.total_media_spend:,.0f}.")
    lines.append(f"Non-media baseline: {ctx.non_media_baseline} (contribution is measured "
                 f"relative to each variable's {ctx.non_media_baseline} value).")
    if ctx.brief is not None:
        lines.append(f"\nClient brief ({ctx.brief_status}):\n"
                     + ctx.brief.model_dump_json(exclude_defaults=True, indent=1))
    else:
        lines.append("\nNo client brief yet.")
    if ctx.expectations:
        lines.append("\nExpectations:")
        lines += [f"- #{eid} [{e.source}, {e.severity}] {e.statement or describe(e)}"
                  for eid, e in ctx.expectations]
    lines.append("\nMedia variables (id | name | channel type | driver | spend | share of spend | "
                 "active weeks | current prior):")
    for v in ctx.variables:
        if v.role == "media":
            lines.append(f"- {v.id} | {v.name} | {v.channel_type or '?'} | {v.driver or ''} | "
                         f"{(v.spend or 0):,.0f} | {(v.spend_share_pct or 0):.1f}% | "
                         f"{v.active_weeks if v.active_weeks is not None else '?'} | {v.current_prior or 'default'}")
    nm = [v for v in ctx.variables if v.role == "non_media"]
    if nm:
        lines.append(f"\n{len(nm)} non-media variables; their contributions add up (see Budget the shares). "
                     "(id | name | channel type | unit | mean | min | max | current prior):")
        for v in nm:
            lines.append(f"- {v.id} | {v.name} | {v.channel_type or '?'} | {v.unit} | {_g(v.mean)} | "
                         f"{_g(v.min)} | {_g(v.max)} | {v.current_prior or 'default'}")
    if ctx.instructions:
        lines.append(f"\nAnalyst instructions: {ctx.instructions}")
    lines.append(f"\nCall {LLM_TOOL_NAME} with your proposal.")
    return "\n".join(lines)


def _g(x: float | None) -> str:
    return "?" if x is None else f"{x:.4g}"


def items_from_llm(ctx: PriorContext, data: dict) -> tuple[list[ProposalItem], list[str]]:
    """Parse the LLM's tool arguments; bad rows are skipped with a note."""
    by_id = {v.id: v for v in ctx.variables}
    by_name = {v.name: v for v in ctx.variables}
    items, notes = [], []
    for row in data.get("media") or []:
        v = by_id.get(str(row.get("variable"))) or by_name.get(str(row.get("variable")))
        if v is None or v.role != "media":
            notes.append(f"skipped unknown media variable {row.get('variable')!r}")
            continue
        try:
            lo, hi = float(row["roas_low"]), float(row["roas_high"])
            if not 0 < lo < hi:
                raise ValueError("need 0 < roas_low < roas_high")
            items.append(roi_item(v.id, lo, hi, source="llm", rationale=str(row.get("rationale", "")),
                                  confidence=_conf(row.get("confidence"))))
        except (KeyError, TypeError, ValueError) as e:
            notes.append(f"skipped media {v.id}: {e}")
    if ctx.non_media_prior_type == "contribution":
        for row in data.get("non_media") or []:
            v = by_id.get(str(row.get("variable"))) or by_name.get(str(row.get("variable")))
            if v is None or v.role != "non_media":
                notes.append(f"skipped unknown non-media variable {row.get('variable')!r}")
                continue
            sign = contribution_sign(str(row.get("effect_sign", "either")), ctx.non_media_baseline)
            try:
                items.append(contribution_item(
                    v.id, sign, abs_pct=_num(row.get("abs_contribution_pct")),
                    abs_lo=_num(row.get("abs_contribution_low")), abs_hi=_num(row.get("abs_contribution_high")),
                    source="llm", rationale=str(row.get("rationale", "")), confidence=_conf(row.get("confidence"))))
            except (TypeError, ValueError) as e:
                notes.append(f"skipped non-media {v.id}: {e}")
    elif data.get("non_media"):
        notes.append("non-media priors skipped: the config uses coefficient priors for non-media "
                     "treatments (proposals support contribution priors)")
    return items, notes


def _num(x) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _conf(x) -> Confidence:
    return x if x in ("low", "medium", "high") else "medium"


# rough, deliberately wide ROAS bands by channel type for the offline fake only
_FAKE_BANDS = {"linear_tv": (0.4, 3.0), "ott": (0.4, 3.0), "olv": (0.3, 2.5), "social": (0.3, 2.5),
               "search": (0.8, 5.0), "display": (0.2, 2.0), "retail_media": (0.8, 5.0),
               "sponsored_products": (0.8, 5.0)}


def fake_llm_response(ctx: PriorContext) -> dict:
    """What FakeLLMPriorSource 'answers': wide type bands, signs from channel type."""
    media = [{"variable": v.id, "roas_low": _FAKE_BANDS.get(v.channel_type or "", (0.2, 3.0))[0],
              "roas_high": _FAKE_BANDS.get(v.channel_type or "", (0.2, 3.0))[1], "confidence": "low",
              "rationale": f"fake: generic {v.channel_type or 'media'} band"}
             for v in ctx.variables if v.role == "media"]
    non_media = [{"variable": v.id,
                  "effect_sign": "negative" if v.channel_type == "price" else
                  ("positive" if v.channel_type in ("promo", "distribution") else "either"),
                  "abs_contribution_pct": 2.0, "abs_contribution_low": 0.5, "abs_contribution_high": 6.0,
                  "confidence": "low", "rationale": "fake: sign from channel type"}
                 for v in ctx.variables if v.role == "non_media"]
    return {"summary": "Offline fake proposal (MERIDIAN_APP_FAKE_LLM=1): generic bands by channel type.",
            "media": media, "non_media": non_media}


def propose_from_llm_data(ctx: PriorContext, data: dict) -> tuple[list[ProposalItem], str, list[str]]:
    items, notes = items_from_llm(ctx, data)
    items, prec = apply_precedence(ctx, items)
    budget = budget_note(ctx, items)
    return items, str(data.get("summary", "")), ([budget] if budget else []) + notes + prec
