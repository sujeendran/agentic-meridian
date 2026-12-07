"""Check Expectations against a model: the prior (stage-0) or the posterior (scorecard).

Both sources are first mapped into one `Evidence` shape, so every expectation
type is evaluated the same way. Pure Python on stored JSON: cheap enough to run
on every API call. Rules: docs/S3_SPEC.md §Expectation checks.
"""
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from meridian_app.core.business import Expectation, describe, describe_bounds

Basis = Literal["prior", "posterior"]
CheckStatus = Literal["pass", "fail", "na"]


@dataclass
class ChannelEv:
    variable: str
    name: str
    roas: float | None = None
    roas_lo: float | None = None
    roas_hi: float | None = None
    mroas: float | None = None
    spend: float | None = None
    incremental: float | None = None
    pct: float | None = None  # share of total outcome, %


@dataclass
class NonMediaEv:
    variable: str
    name: str
    pct: float | None = None
    pct_lo: float | None = None
    pct_hi: float | None = None
    coefficient: float | None = None  # posterior mean of gamma_n
    prob_positive: float | None = None  # prior P(gamma_n > 0)


@dataclass
class Evidence:
    basis: Basis
    channels: dict[str, ChannelEv] = field(default_factory=dict)  # by variable id
    non_media: dict[str, NonMediaEv] = field(default_factory=dict)
    groups: dict[str, float | None] = field(default_factory=dict)  # baseline/media/non_media pct
    fit: dict[tuple[str, str], float | None] = field(default_factory=dict)  # (metric, eval_set)
    max_rhat: float | None = None


class ExpectationCheck(BaseModel):
    expectation_id: int | None = None
    type: str
    label: str = Field(description="What was checked, e.g. 'ROAS of channel type linear_tv 1.5–4'")
    subject: str = Field(description="Channel, group or metric the value belongs to")
    status: CheckStatus
    value: float | None = None
    lo: float | None = None
    hi: float | None = None
    expected: str = ""
    overlap: bool | None = Field(None, description="Prior only: the 90% interval overlaps the band")
    severity: str = "soft"
    source: str = ""
    message: str = ""


class ExpectationReport(BaseModel):
    basis: Basis
    config_id: str | None = None
    run_id: int | None = None
    checks: list[ExpectationCheck] = Field(default_factory=list)
    n_pass: int = 0
    n_fail: int = 0
    n_na: int = 0
    hard_fail: int = 0
    note: str = ""


# ------------------------------------------------------------------ evidence builders


def _get(d: dict, key: str):
    return d.get(key) if isinstance(d, dict) else None


def evidence_from_stage0(report: dict) -> Evidence:
    """Prior evidence from a Stage0Report dict."""
    ev = Evidence(basis="prior")
    for c in report.get("prior_channels") or []:
        vid = c.get("variable") or c.get("channel")
        ev.channels[vid] = ChannelEv(variable=vid, name=c.get("channel") or vid, roas=c.get("roas_mean"),
                                     roas_lo=c.get("roas_lo"), roas_hi=c.get("roas_hi"),
                                     spend=c.get("spend"), incremental=c.get("incremental_mean"),
                                     pct=c.get("pct_of_outcome_mean"))
    for n in report.get("prior_non_media") or []:
        vid = n.get("variable") or n.get("name")
        ev.non_media[vid] = NonMediaEv(variable=vid, name=n.get("name") or vid, pct=n.get("pct_mean"),
                                       pct_lo=n.get("pct_lo"), pct_hi=n.get("pct_hi"),
                                       prob_positive=n.get("prob_positive"))
    ev.groups = {"media": report.get("prior_media_pct_mean"),
                 "non_media": report.get("prior_non_media_pct_mean"),
                 "baseline": report.get("prior_baseline_pct_mean")}
    return ev


def evidence_from_scorecard(sc: dict) -> Evidence:
    """Posterior evidence from a Scorecard dict."""
    ev = Evidence(basis="posterior")
    for c in sc.get("channels") or []:
        vid = c.get("variable") or c.get("channel")
        ev.channels[vid] = ChannelEv(variable=vid, name=c.get("channel") or vid, roas=c.get("roas"),
                                     roas_lo=c.get("roas_lo"), roas_hi=c.get("roas_hi"),
                                     mroas=c.get("mroas"), spend=c.get("spend"),
                                     incremental=c.get("incremental_outcome"),
                                     pct=c.get("pct_of_outcome"))
    for n in sc.get("non_media") or []:
        vid = n.get("variable") or n.get("name")
        ev.non_media[vid] = NonMediaEv(variable=vid, name=n.get("name") or vid, pct=n.get("pct_of_outcome"),
                                       pct_lo=n.get("pct_lo"), pct_hi=n.get("pct_hi"),
                                       coefficient=n.get("coefficient"))
    contrib = sc.get("contributions") or {}
    ev.groups = {"media": contrib.get("media_pct"), "non_media": contrib.get("non_media_pct"),
                 "baseline": contrib.get("baseline_pct")}
    for f in sc.get("fit") or []:
        for metric in ("r2", "mape", "wmape"):
            ev.fit[(metric, f.get("eval_set", "all"))] = f.get(metric)
    ev.max_rhat = _get(sc.get("convergence") or {}, "max_rhat")
    return ev


# ------------------------------------------------------------------------ resolution


@dataclass
class VarInfo:
    """What evaluation needs to know about a model variable."""
    id: str
    name: str
    role: str  # media / non_media / control / organic_media
    driver: str | None = None
    channel_type: str | None = None  # effective (taxonomy applied)


def resolve(kind: str | None, target: str | None, variables: list[VarInfo], role: str) -> list[VarInfo]:
    """Variables of `role` a target names."""
    pool = [v for v in variables if v.role == role]
    if kind == "all_media":
        return pool if role == "media" else []
    if kind == "variable":
        return [v for v in pool if v.id == target or v.name == target]
    if kind == "driver":
        t = (target or "").upper()
        return [v for v in pool if (v.driver or "").upper() == t]
    if kind == "channel_type":
        return [v for v in pool if v.channel_type == target]
    return []


def _in(x: float | None, low: float | None, high: float | None) -> bool | None:
    if x is None:
        return None
    return (low is None or x >= low) and (high is None or x <= high)


def _overlap(lo: float | None, hi: float | None, low: float | None, high: float | None) -> bool | None:
    if lo is None or hi is None:
        return None
    return (high is None or lo <= high) and (low is None or hi >= low)


def _aggregate_roas(chs: list[ChannelEv]) -> tuple[float | None, str]:
    spend = sum(c.spend or 0 for c in chs)
    inc = [c.incremental for c in chs]
    if not chs or spend <= 0 or any(i is None for i in inc):
        if len(chs) == 1 and chs[0].roas is not None:
            return chs[0].roas, chs[0].name
        return None, ", ".join(c.name for c in chs)
    return sum(inc) / spend, ", ".join(c.name for c in chs)


# ------------------------------------------------------------------------ evaluation


def evaluate(items: list[tuple[int | None, Expectation]], ev: Evidence, variables: list[VarInfo], *,
             non_media_baseline: str = "min") -> ExpectationReport:
    """Check each (id, expectation) against the evidence."""
    rep = ExpectationReport(basis=ev.basis)
    prior = ev.basis == "prior"

    def add(eid, e: Expectation, subject: str, status: CheckStatus, value=None, lo=None, hi=None,
            expected: str = "", overlap=None, message: str = ""):
        rep.checks.append(ExpectationCheck(
            expectation_id=eid, type=e.type, label=e.statement or describe(e), subject=subject,
            status=status, value=value, lo=lo, hi=hi, expected=expected, overlap=overlap,
            severity=e.severity, source=e.source, message=message))

    for eid, e in items:
        expected = describe_bounds(e.low, e.high)
        if e.type == "roas_range":
            vars_ = resolve(e.target_kind, e.target, variables, "media")
            if not vars_:
                add(eid, e, e.target or "all media", "na", expected=expected,
                    message="no media variable in this model matches")
            for v in vars_:
                c = ev.channels.get(v.id)
                if c is None or c.roas is None:
                    add(eid, e, v.name, "na", expected=expected, message="ROAS not available")
                    continue
                ok = _in(c.roas, e.low, e.high)
                ov = _overlap(c.roas_lo, c.roas_hi, e.low, e.high) if prior else None
                add(eid, e, v.name, "pass" if ok else "fail", c.roas, c.roas_lo, c.roas_hi, expected, ov)
        elif e.type == "mroas_floor":
            vars_ = resolve(e.target_kind, e.target, variables, "media")
            exp = f"≥ {e.low:g}"
            if prior:
                add(eid, e, e.target or "all media", "na", expected=exp,
                    message="mROAS needs a posterior (fit the model)")
                continue
            for v in vars_:
                c = ev.channels.get(v.id)
                if c is None or c.mroas is None:
                    add(eid, e, v.name, "na", expected=exp, message="mROAS not available")
                else:
                    add(eid, e, v.name, "pass" if c.mroas >= e.low else "fail", c.mroas, expected=exp)
        elif e.type == "roas_order":
            a = [ev.channels[v.id] for v in resolve(e.target_kind, e.target, variables, "media")
                 if v.id in ev.channels]
            b = [ev.channels[v.id] for v in resolve(e.other_kind, e.other, variables, "media")
                 if v.id in ev.channels]
            ra, na_ = _aggregate_roas(a)
            rb, nb = _aggregate_roas(b)
            subject = f"{e.target} vs {e.other}"
            if ra is None or rb is None:
                add(eid, e, subject, "na", expected=">", message="ROAS not available for one side")
            else:
                add(eid, e, subject, "pass" if ra > rb else "fail", ra, expected=f"> {rb:.3g}",
                    message=f"{na_}: {ra:.3g} vs {nb}: {rb:.3g}")
        elif e.type == "contribution_band":
            if e.target_kind == "group":
                value, lo, hi = _group_pct(e.target, ev, variables)
                subject = e.target
            else:
                role_vars = (resolve(e.target_kind, e.target, variables, "media")
                             + resolve(e.target_kind, e.target, variables, "non_media")
                             + resolve(e.target_kind, e.target, variables, "organic_media"))
                value, lo, hi = _sum_pct(role_vars, ev)
                subject = e.target or "all media"
            exp = describe_bounds(e.low, e.high, "%")
            if value is None:
                add(eid, e, subject, "na", expected=exp, message="contribution not available")
            else:
                ok = _in(value, e.low, e.high)
                ov = _overlap(lo, hi, e.low, e.high) if prior else None
                add(eid, e, subject, "pass" if ok else "fail", value, lo, hi, exp, ov)
        elif e.type == "coef_sign":
            vars_ = resolve(e.target_kind, e.target, variables, "non_media")
            if not vars_:
                vars_ = resolve(e.target_kind, e.target, variables, "control")
                if vars_:
                    add(eid, e, e.target, "na", expected=e.sign,
                        message="controls have no effect estimate in the scorecard")
                    continue
                add(eid, e, e.target, "na", expected=e.sign,
                    message="no non-media variable in this model matches")
            for v in vars_:
                n = ev.non_media.get(v.id)
                if n is None:
                    add(eid, e, v.name, "na", expected=e.sign, message="effect not available")
                elif prior:
                    if n.prob_positive is None:
                        add(eid, e, v.name, "na", expected=e.sign, message="prior sign not available")
                        continue
                    p = n.prob_positive if e.sign == "positive" else 1 - n.prob_positive
                    add(eid, e, v.name, "pass" if p >= 0.5 else "fail", p, expected=e.sign,
                        message=f"prior P({e.sign}) = {p:.0%}")
                else:
                    coef = n.coefficient
                    if coef is None:
                        add(eid, e, v.name, "na", expected=e.sign, message="coefficient not available")
                        continue
                    ok = coef < 0 if e.sign == "negative" else coef > 0
                    add(eid, e, v.name, "pass" if ok else "fail", coef, expected=e.sign,
                        message=f"posterior mean coefficient {coef:.3g}")
        elif e.type == "fit_target":
            unit = "" if e.metric == "r2" else "%"
            exp = describe_bounds(e.low, e.high, unit)
            subject = f"{e.metric} ({e.eval_set})"
            raw = None if prior else ev.fit.get((e.metric, e.eval_set))
            if raw is None:
                add(eid, e, subject, "na", expected=exp,
                    message="needs a fitted model" if prior else f"no {e.eval_set} fit metric")
            else:
                value = raw if e.metric == "r2" else raw * 100
                add(eid, e, subject, "pass" if _in(value, e.low, e.high) else "fail", value, expected=exp)
        elif e.type == "convergence_target":
            exp = describe_bounds(e.low, e.high)
            if prior or ev.max_rhat is None:
                add(eid, e, "max R-hat", "na", expected=exp,
                    message="needs a fitted model" if prior else "R-hat not available")
            else:
                add(eid, e, "max R-hat", "pass" if _in(ev.max_rhat, e.low, e.high) else "fail",
                    ev.max_rhat, expected=exp)

    for c in rep.checks:
        if c.status == "pass":
            rep.n_pass += 1
        elif c.status == "fail":
            rep.n_fail += 1
            rep.hard_fail += c.severity == "hard"
        else:
            rep.n_na += 1
    return rep


def _group_pct(group: str, ev: Evidence, variables: list[VarInfo]):
    if group == "promo_price":
        vars_ = [v for v in variables if v.role == "non_media" and v.channel_type in ("promo", "price")]
        return _sum_pct(vars_, ev)
    return ev.groups.get(group), None, None


def _sum_pct(vars_: list[VarInfo], ev: Evidence):
    """Summed contribution % of variables (media: incremental share; non-media: pct)."""
    total, lo, hi, any_ = 0.0, 0.0, 0.0, False
    have_ci = True
    for v in vars_:
        if v.role == "non_media" and v.id in ev.non_media and ev.non_media[v.id].pct is not None:
            n = ev.non_media[v.id]
            total += n.pct
            any_ = True
            if n.pct_lo is None or n.pct_hi is None:
                have_ci = False
            else:
                lo, hi = lo + n.pct_lo, hi + n.pct_hi
        elif v.role in ("media", "organic_media") and v.id in ev.channels and ev.channels[v.id].pct is not None:
            total += ev.channels[v.id].pct
            any_ = True
            have_ci = False  # channel shares carry no interval here
    if not any_:
        return None, None, None
    # summed interval bounds are conservative (not a joint interval); single-variable bands are exact
    return total, (lo if have_ci else None), (hi if have_ci else None)
