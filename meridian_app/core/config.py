"""ModelConfig: the declarative, versioned source of truth for one Meridian model.

A config names variables by their DataPackage dictionary ids, never by column.
It is content-hashed (`config_id`), so identical configs dedupe and every run
points at exactly what was fitted. Package-dependent checks (variables exist,
knots < n_times, ...) live in core.compiler.validate_config; the validators here
are the static ones.

Priors: one `ParamPrior` per (parameter, variable). `variable=None` is the
default for every variable of that parameter. All entries for one parameter
share a family, because Meridian takes one batched distribution per parameter.
For lognormal, `loc`/`scale` are the log-space mu/sigma (Meridian's
LogNormal(0.2, 0.9) default is loc=0.2, scale=0.9); use `ParamPrior.lognormal`
to build one from a natural-scale mean and sd.
"""
import hashlib
import json
import math
from typing import Literal

from pydantic import BaseModel, Field, model_validator

MEDIA_PARAMS = ("roi_m", "mroi_m", "contribution_m", "beta_m", "ec_m", "slope_m", "alpha_m")
NON_MEDIA_PARAMS = ("contribution_n", "gamma_n")
CONTROL_PARAMS = ("gamma_c",)
ORGANIC_PARAMS = ("contribution_om", "beta_om", "ec_om", "slope_om", "alpha_om")
SCALAR_PARAMS = ("sigma",)

PriorParameter = Literal["roi_m", "mroi_m", "contribution_m", "beta_m", "ec_m", "slope_m",
                         "alpha_m", "contribution_n", "gamma_n", "gamma_c", "sigma",
                         "contribution_om", "beta_om", "ec_om", "slope_om", "alpha_om"]
Family = Literal["lognormal", "truncated_normal", "normal", "half_normal", "deterministic"]
PriorSource = Literal["meridian_default", "company_default", "user", "agent", "llm", "library", "brief"]


class ParamPrior(BaseModel):
    parameter: PriorParameter
    variable: str | None = Field(None, description="Dictionary variable id; null = default for all variables")
    family: Family
    loc: float | None = Field(None, description="lognormal: log-space mu; normal/truncated_normal: mean")
    scale: float | None = Field(None, description="lognormal: log-space sigma; normal/truncated_normal/half_normal: sd")
    low: float | None = Field(None, description="truncated_normal lower bound")
    high: float | None = Field(None, description="truncated_normal upper bound")
    value: float | None = Field(None, description="deterministic value")
    source: PriorSource = "user"
    rationale: str = ""

    @model_validator(mode="after")
    def _check_family_fields(self):
        need = {
            "lognormal": ("loc", "scale"),
            "normal": ("loc", "scale"),
            "truncated_normal": ("loc", "scale", "low", "high"),
            "half_normal": ("scale",),
            "deterministic": ("value",),
        }[self.family]
        missing = [f for f in need if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.family} prior for {self.parameter} needs {', '.join(missing)}")
        if self.scale is not None and self.family != "deterministic" and self.scale <= 0:
            raise ValueError(f"{self.parameter}: scale must be > 0")
        if self.family == "truncated_normal" and not self.low < self.high:
            raise ValueError(f"{self.parameter}: low must be < high")
        return self

    @classmethod
    def lognormal(cls, parameter: str, mean: float, sd: float, variable: str | None = None, **kw):
        """LogNormal from a natural-scale mean and sd (e.g. ROI 2.0 ± 1.0)."""
        if mean <= 0 or sd <= 0:
            raise ValueError("lognormal mean and sd must be > 0")
        sigma2 = math.log(1 + (sd / mean) ** 2)
        return cls(parameter=parameter, variable=variable, family="lognormal",
                   loc=math.log(mean) - sigma2 / 2, scale=math.sqrt(sigma2), **kw)

    def natural_mean_sd(self) -> tuple[float, float] | None:
        """(mean, sd) on the natural scale, for display; None if undefined."""
        if self.family == "lognormal":
            mean = math.exp(self.loc + self.scale ** 2 / 2)
            return mean, mean * math.sqrt(math.exp(self.scale ** 2) - 1)
        if self.family in ("normal", "truncated_normal"):
            return self.loc, self.scale  # truncated: pre-truncation values
        if self.family == "deterministic":
            return self.value, 0.0
        return None


class TimeEffect(BaseModel):
    """How the baseline varies over time. Meridian: knots and enable_aks are exclusive."""
    mode: Literal["aks", "n_knots", "knot_list"] = "aks"
    n_knots: int | None = Field(None, ge=1)
    knot_locations: list[int] | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.mode == "n_knots" and self.n_knots is None:
            raise ValueError("time_effect mode n_knots needs n_knots")
        if self.mode == "knot_list" and not self.knot_locations:
            raise ValueError("time_effect mode knot_list needs knot_locations")
        if self.knot_locations:
            # Meridian counts len(knots) but places np.unique(knots): duplicates break the shapes.
            dupes = sorted({k for k in self.knot_locations if self.knot_locations.count(k) > 1})
            if dupes:
                raise ValueError(f"knot_locations has duplicate knots: {dupes}")
        return self


class Holdout(BaseModel):
    mode: Literal["none", "last_n_weeks"] = "none"
    n_weeks: int | None = Field(None, ge=1)

    @model_validator(mode="after")
    def _check(self):
        if self.mode == "last_n_weeks" and self.n_weeks is None:
            raise ValueError("holdout last_n_weeks needs n_weeks")
        return self


SamplerPreset = Literal["quick", "full", "custom"]
PRESETS = {  # S1 defaults; re-tuned from the first-fit gate measurements
    "quick": dict(n_chains=4, n_adapt=500, n_burnin=500, n_keep=500),
    "full": dict(n_chains=4, n_adapt=1000, n_burnin=1000, n_keep=1000),
}


class Sampler(BaseModel):
    n_chains: int = Field(4, ge=1)
    n_adapt: int = Field(500, ge=1)
    n_burnin: int = Field(500, ge=0)
    n_keep: int = Field(500, ge=1)
    n_prior_draws: int = Field(500, ge=1)
    max_tree_depth: int = Field(10, ge=1)

    @classmethod
    def preset(cls, name: SamplerPreset) -> "Sampler":
        return cls(**PRESETS[name]) if name in PRESETS else cls()


class ModelConfig(BaseModel):
    schema_version: Literal[1] = 1
    name: str = "model"
    package_id: str
    # data roles (dictionary variable ids)
    kpi: str
    kpi_type: Literal["revenue", "non_revenue"] = "non_revenue"
    revenue_per_kpi: str | None = None
    media: list[str] = Field(default_factory=list)
    media_input: Literal["exposure", "spend"] = Field(
        "exposure", description="Use exposure (impressions/GRPs) or spend as Meridian's media tensor")
    non_media_treatments: list[str] = Field(default_factory=list)
    controls: list[str] = Field(default_factory=list)
    organic_media: list[str] = Field(default_factory=list, description=(
        "Media without spend (synergy terms, competitor activity, PR, owned channels): carry-over and "
        "saturation like paid media, but no ROAS, curves or optimization"))
    # spec
    media_prior_type: Literal["roi", "mroi", "contribution", "coefficient"] = "roi"
    non_media_treatments_prior_type: Literal["contribution", "coefficient"] = "contribution"
    organic_media_prior_type: Literal["contribution", "coefficient"] = "contribution"
    non_media_baseline: Literal["min", "max"] = "min"
    time_effect: TimeEffect = Field(default_factory=TimeEffect)
    max_lag: int = Field(8, ge=0)
    adstock_decay: Literal["geometric", "binomial"] = "geometric"
    hill_before_adstock: bool = False
    holdout: Holdout = Field(default_factory=Holdout)
    priors: list[ParamPrior] = Field(default_factory=list)
    # sampling (not part of the model identity, but part of the config hash so a
    # re-fit with different draws is a distinct, reproducible config)
    sampler: Sampler = Field(default_factory=Sampler)
    seed: int = 0
    notes: str = ""

    @model_validator(mode="after")
    def _check(self):
        roles = {"media": self.media, "non_media_treatments": self.non_media_treatments,
                 "controls": self.controls, "organic_media": self.organic_media}
        seen: dict[str, str] = {}
        for role, ids in roles.items():
            for vid in ids:
                if vid in seen:
                    raise ValueError(f"variable {vid} is in both {seen[vid]} and {role}")
                seen[vid] = role
        if self.kpi in seen:
            raise ValueError(f"kpi {self.kpi} is also listed as {seen[self.kpi]}")
        keys = [(p.parameter, p.variable) for p in self.priors]
        dupes = {k for k in keys if keys.count(k) > 1}
        if dupes:
            raise ValueError(f"duplicate priors for {sorted(dupes, key=str)}")
        families: dict[str, str] = {}
        for p in self.priors:
            if families.setdefault(p.parameter, p.family) != p.family:
                raise ValueError(f"all {p.parameter} priors must share one family "
                                 f"({families[p.parameter]} vs {p.family}); truncated_normal can still set "
                                 "each variable's sign with its bounds (low 0, high 1 positive; low -1, high 0 "
                                 "negative)")
        if self.kpi_type == "revenue" and self.revenue_per_kpi:
            raise ValueError("revenue_per_kpi only applies to kpi_type non_revenue")
        return self

    def priors_for(self, parameter: str) -> list[ParamPrior]:
        return [p for p in self.priors if p.parameter == parameter]


def config_id(cfg: ModelConfig) -> str:
    """Content hash: identical models (ignoring name/notes) get the same id.

    Name, notes and prior rationale/source are metadata, not identity: re-adding a
    config that differs only in them updates that metadata on the existing row
    (Store.add_config) instead of creating a new config.
    """
    body = cfg.model_dump(mode="json", exclude={"name", "notes"})
    # Fields added after configs were stored stay out of the hash at their defaults, so
    # existing config ids don't change (S7: organic media).
    for field, default in (("organic_media", []), ("organic_media_prior_type", "contribution")):
        if body.get(field) == default:
            body.pop(field, None)
    for p in body["priors"]:  # provenance doesn't change the model
        p.pop("rationale", None)
        p.pop("source", None)
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return "cfg_" + hashlib.sha256(blob.encode()).hexdigest()[:12]
