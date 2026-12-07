"""Business knowledge: client brief, expectations, channel taxonomy, company defaults.

Plain records (not content-hashed). Schemas are flat and endpoint-safe: the
agent sends them as tool arguments (docs/ENHANCEMENT_PLAN.md §3.1).
Rules and flows: docs/S3_SPEC.md.
"""
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from meridian_app.core.datapkg import VariableDef

# ---------------------------------------------------------------------------- brief


class BriefEvent(BaseModel):
    name: str
    start: str | None = Field(None, description="ISO date, e.g. 2023-11-20")
    end: str | None = Field(None, description="ISO date; null for a one-week event")
    note: str = ""


class ChannelNote(BaseModel):
    target: str = Field(description="Variable id, driver or channel type the note is about")
    note: str


class ClientBrief(BaseModel):
    client: str = ""
    brand: str = ""
    category: str = Field("", description="Product category, e.g. shelf-stable meat")
    market: str = Field("", description="Geography and retailer universe, e.g. US MULO+")
    fiscal_calendar: str = Field("", description="e.g. 'FY Nov-Oct; FY23 = Nov 2022 - Oct 2023'")
    modeling_window: str = Field("", description="Weeks modeled, e.g. 'FY23-FY24, 104 weeks'")
    kpi_definition: str = Field("", description="KPI, its unit and how revenue is derived")
    product_facts: list[str] = Field(default_factory=list,
                                     description="Price point, distribution, seasonality, ...")
    known_events: list[BriefEvent] = Field(default_factory=list,
                                           description="Promotions, launches, supply issues, holidays")
    channel_notes: list[ChannelNote] = Field(default_factory=list)
    objectives: list[str] = Field(default_factory=list, description="Business questions to answer")
    notes: str = ""


BriefStatus = Literal["draft", "approved"]

# ---------------------------------------------------------------------- expectations

ExpectationType = Literal["roas_range", "roas_order", "mroas_floor", "contribution_band",
                          "coef_sign", "fit_target", "convergence_target"]
TargetKind = Literal["variable", "driver", "channel_type", "all_media", "group", "model"]
ContributionGroup = Literal["baseline", "media", "non_media", "promo_price"]
CONTRIBUTION_GROUPS: tuple[str, ...] = ContributionGroup.__args__
ExpectationSource = Literal["company_default", "brief", "user", "llm"]
Severity = Literal["hard", "soft"]

# target kinds each type accepts (first = default when the agent omits it)
_TARGETS: dict[str, tuple[str, ...]] = {
    "roas_range": ("variable", "driver", "channel_type", "all_media"),
    "roas_order": ("variable", "driver", "channel_type"),
    "mroas_floor": ("all_media", "variable", "driver", "channel_type"),
    "contribution_band": ("group", "variable", "driver", "channel_type", "all_media"),
    "coef_sign": ("variable", "driver", "channel_type"),
    "fit_target": ("model",),
    "convergence_target": ("model",),
}


class Expectation(BaseModel):
    """One testable business statement, e.g. 'TV ROAS 1.5-4' or 'baseline 50-85%'.

    Units: ROAS/mROAS in outcome units per unit of spend (revenue when the model
    has revenue_per_kpi); contribution in percent of total outcome; fit_target
    R2 as a fraction, MAPE/wMAPE in percent; convergence_target is max R-hat.
    """
    type: ExpectationType
    target_kind: TargetKind = Field("model", description="What `target` names")
    target: str | None = Field(None, description="Variable id, driver, channel type, or group "
                               "(baseline, media, non_media, promo_price); null for all_media/model")
    other_kind: TargetKind | None = Field(None, description="roas_order: kind of the lower side")
    other: str | None = Field(None, description="roas_order: ROAS(target) > ROAS(other)")
    low: float | None = Field(None, description="Lower bound (inclusive); null = open")
    high: float | None = Field(None, description="Upper bound (inclusive); null = open")
    sign: Literal["positive", "negative"] | None = Field(None, description="coef_sign only")
    metric: Literal["r2", "mape", "wmape"] | None = Field(None, description="fit_target only")
    eval_set: Literal["all", "train", "test"] = "all"
    severity: Severity = "soft"
    weight: float = Field(1.0, ge=0)
    source: ExpectationSource = "user"
    statement: str = Field("", description="The original wording, e.g. 'TV ROAS 1.5-4'")
    rationale: str = ""

    @model_validator(mode="after")
    def _check(self):
        allowed = _TARGETS[self.type]
        if self.target_kind not in allowed:
            if self.target_kind == "model" and "model" not in allowed:
                # omitted target_kind: default per type
                self.target_kind = allowed[0]
            else:
                raise ValueError(f"{self.type} targets {', '.join(allowed)}, not {self.target_kind}")
        needs_target = self.target_kind not in ("all_media", "model")
        if needs_target and not self.target:
            raise ValueError(f"{self.type} on a {self.target_kind} needs target")
        if self.target_kind == "group" and self.target not in CONTRIBUTION_GROUPS:
            raise ValueError(f"group must be one of {', '.join(CONTRIBUTION_GROUPS)}")
        if not needs_target:
            self.target = None
        if self.low is not None and self.high is not None and self.low > self.high:
            raise ValueError("low must be <= high")
        t = self.type
        if t in ("roas_range", "contribution_band") and self.low is None and self.high is None:
            raise ValueError(f"{t} needs low and/or high")
        if t == "mroas_floor" and self.low is None:
            raise ValueError("mroas_floor needs low")
        if t == "roas_order":
            if not self.other:
                raise ValueError("roas_order needs other (the side with the lower ROAS)")
            self.other_kind = self.other_kind or "variable"
            if self.other_kind not in _TARGETS["roas_order"]:
                raise ValueError(f"roas_order other_kind must be one of {_TARGETS['roas_order']}")
        if t == "coef_sign" and self.sign is None:
            raise ValueError("coef_sign needs sign")
        if t == "fit_target":
            if self.metric is None:
                raise ValueError("fit_target needs metric (r2, mape or wmape)")
            if self.metric == "r2" and self.low is None:
                raise ValueError("fit_target r2 needs low (e.g. 0.8)")
            if self.metric in ("mape", "wmape") and self.high is None:
                raise ValueError(f"fit_target {self.metric} needs high, in percent (e.g. 10)")
        if t == "convergence_target" and self.high is None:
            raise ValueError("convergence_target needs high (max R-hat, e.g. 1.1)")
        return self

    def identity(self) -> tuple:
        """What makes two expectations 'the same' (for de-duplicating defaults)."""
        return (self.type, self.target_kind, self.target, self.other_kind, self.other, self.low,
                self.high, self.sign, self.metric, self.eval_set)


def describe_bounds(low: float | None, high: float | None, unit: str = "") -> str:
    def f(x: float) -> str:
        return f"{x:g}{unit}"
    if low is not None and high is not None:
        return f"{f(low)}–{f(high)}"
    if low is not None:
        return f"≥ {f(low)}"
    if high is not None:
        return f"≤ {f(high)}"
    return "any"


def describe(e: Expectation) -> str:
    """Short human label, e.g. 'ROAS of channel type linear_tv 1.5–4'."""
    def subject(kind: str | None, target: str | None) -> str:
        if kind in ("all_media", None) or (kind == "model"):
            return "all media" if kind == "all_media" else "model"
        if kind == "group":
            return {"promo_price": "promo + price"}.get(target, target)
        return f"{kind.replace('_', ' ')} {target}"
    s = subject(e.target_kind, e.target)
    if e.type == "roas_range":
        return f"ROAS of {s} {describe_bounds(e.low, e.high)}"
    if e.type == "roas_order":
        return f"ROAS of {s} > ROAS of {subject(e.other_kind, e.other)}"
    if e.type == "mroas_floor":
        return f"mROAS of {s} ≥ {e.low:g}"
    if e.type == "contribution_band":
        return f"contribution of {s} {describe_bounds(e.low, e.high, '%')}"
    if e.type == "coef_sign":
        return f"effect of {s} is {e.sign}"
    if e.type == "fit_target":
        unit = "" if e.metric == "r2" else "%"
        return f"{e.metric.upper()} ({e.eval_set}) {describe_bounds(e.low, e.high, unit)}"
    return f"max R-hat {describe_bounds(e.low, e.high)}"


# ------------------------------------------------------------------------- taxonomy


class ChannelTypeDef(BaseModel):
    id: str
    label: str
    description: str = ""


class TaxonomyEntry(BaseModel):
    key: str = Field(description="Variable id or driver name")
    channel_type: str = Field(description="Channel type id; empty string removes the override")


def effective_types(dictionary: list[VariableDef], overrides: list[TaxonomyEntry]) -> dict[str, str | None]:
    """variable id -> channel type: override by id, else by driver, else the dictionary's."""
    by_key = {o.key: o.channel_type for o in overrides if o.channel_type}
    return {v.id: by_key.get(v.id) or (by_key.get(v.driver) if v.driver else None) or v.channel_type
            for v in dictionary}


# ------------------------------------------------------------------ company defaults


class PriorEnvelope(BaseModel):
    """How far the agent may move an approved prior without asking (plan §4 Goal 1)."""
    mean_pct: float = Field(25.0, gt=0, description="Max change of the natural mean, % of the approved mean")
    sd_ratio_min: float = Field(0.5, gt=0, le=1)
    sd_ratio_max: float = Field(2.0, ge=1)


DEFAULT_CHANNEL_TYPES = [
    ChannelTypeDef(id="linear_tv", label="Linear TV"),
    ChannelTypeDef(id="ott", label="OTT / CTV"),
    ChannelTypeDef(id="olv", label="Online video"),
    ChannelTypeDef(id="social", label="Social"),
    ChannelTypeDef(id="search", label="Search"),
    ChannelTypeDef(id="display", label="Display"),
    ChannelTypeDef(id="retail_media", label="Retail media"),
    ChannelTypeDef(id="sponsored_products", label="Sponsored products"),
    ChannelTypeDef(id="multicultural", label="Multicultural"),
    ChannelTypeDef(id="pr", label="PR"),
    ChannelTypeDef(id="synergy", label="Synergy / interaction"),
    ChannelTypeDef(id="competitor", label="Competitor"),
    ChannelTypeDef(id="promo", label="Trade promotion"),
    ChannelTypeDef(id="price", label="Price"),
    ChannelTypeDef(id="distribution", label="Distribution"),
    ChannelTypeDef(id="event", label="Event / holiday"),
    ChannelTypeDef(id="other", label="Other"),
]


def _default_expectations() -> list[Expectation]:
    cd = dict(source="company_default")
    return [
        Expectation(type="fit_target", metric="r2", low=0.8, statement="R² (all data) ≥ 0.80", **cd),
        Expectation(type="fit_target", metric="mape", high=10, statement="MAPE (all data) ≤ 10%", **cd),
        Expectation(type="convergence_target", high=1.1, statement="max R-hat ≤ 1.1 (full fits)", **cd),
        Expectation(type="contribution_band", target_kind="group", target="baseline", low=50, high=85,
                    statement="Baseline share 50–85%", **cd),
        Expectation(type="coef_sign", target_kind="channel_type", target="price", sign="negative",
                    severity="hard", statement="Price coefficient negative", **cd),
        Expectation(type="mroas_floor", target_kind="all_media", low=0,
                    statement="mROAS ≥ 0 for every channel", **cd),
    ]


class CompanyDefaults(BaseModel):
    expectations: list[Expectation] = Field(default_factory=_default_expectations)
    channel_types: list[ChannelTypeDef] = Field(default_factory=lambda: list(DEFAULT_CHANNEL_TYPES))
    envelope: PriorEnvelope = Field(default_factory=PriorEnvelope)
    disabled_sources: list[str] = Field(
        default_factory=lambda: ["open_meteo"], description="Public data sources switched off for every "
        "project (ids from list_public_sources, e.g. 'fred', 'open_meteo'). Open-Meteo is off by default: "
        "its free API is for non-commercial use only")
    updated_at: str | None = None

    @model_validator(mode="after")
    def _tag(self):
        for e in self.expectations:
            e.source = "company_default"
        return self


def load_company_defaults(path: Path) -> CompanyDefaults:
    if not path.exists():
        return CompanyDefaults()
    return CompanyDefaults.model_validate(json.loads(path.read_text(encoding="utf-8")))


def save_company_defaults(path: Path, defaults: CompanyDefaults) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(defaults.model_dump_json(indent=2), encoding="utf-8")
    tmp.replace(path)
