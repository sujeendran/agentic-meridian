/**
 * Expectation helpers (no React): labels, units, per-type field rules and a client-side
 * mirror of the backend validators (core/business.py Expectation._check; the server stays
 * authoritative and its 400/422 errors are shown as well).
 */
import type { S } from "./api/client";

export type Exp = S["Expectation"];
export type ExpType = Exp["type"];
export type TargetKind = Exp["target_kind"];

export const EXP_TYPES: { id: ExpType; label: string; help: string }[] = [
  { id: "roas_range", label: "ROAS range", help: "ROAS (outcome per unit spend) of a channel, driver or type lies in a band" },
  { id: "roas_order", label: "ROAS order", help: "ROAS of one side is above ROAS of the other" },
  { id: "mroas_floor", label: "mROAS floor", help: "marginal ROAS at least this (needs a fitted model)" },
  { id: "contribution_band", label: "Contribution band", help: "share of total outcome, in %" },
  { id: "coef_sign", label: "Effect sign", help: "direction of a non-media effect" },
  { id: "fit_target", label: "Fit target", help: "R² (fraction) or MAPE/wMAPE (%)" },
  { id: "convergence_target", label: "Convergence", help: "max R-hat of a fit" },
];
export const TYPE_LABEL = Object.fromEntries(EXP_TYPES.map((t) => [t.id, t.label])) as Record<ExpType, string>;

/** Target kinds each type accepts (first = default); mirrors _TARGETS in core/business.py. */
export const TARGET_KINDS: Record<ExpType, TargetKind[]> = {
  roas_range: ["variable", "driver", "channel_type", "all_media"],
  roas_order: ["variable", "driver", "channel_type"],
  mroas_floor: ["all_media", "variable", "driver", "channel_type"],
  contribution_band: ["group", "variable", "driver", "channel_type", "all_media"],
  coef_sign: ["variable", "driver", "channel_type"],
  fit_target: ["model"],
  convergence_target: ["model"],
};
export const KIND_LABEL: Record<TargetKind, string> = {
  variable: "variable", driver: "driver", channel_type: "channel type", all_media: "all media", group: "group", model: "model",
};
export const GROUPS = ["baseline", "media", "non_media", "promo_price"] as const;
export const GROUP_LABEL: Record<string, string> = { baseline: "baseline", media: "media", non_media: "non-media", promo_price: "promo + price" };
export const SOURCES: Exp["source"][] = ["user", "brief", "llm", "company_default"];
export const SOURCE_LABEL: Record<Exp["source"], string> = { user: "user", brief: "brief", llm: "LLM", company_default: "company default" };

export const needsTarget = (k: TargetKind) => k !== "all_media" && k !== "model";

/** Python's `{x:g}`: up to 6 significant digits, trailing zeros dropped. */
export function g(x: number): string {
  return String(Number(x.toPrecision(6)));
}

export function describeBounds(low?: number | null, high?: number | null, unit = ""): string {
  const f = (x: number) => `${g(x)}${unit}`;
  if (low != null && high != null) return `${f(low)}–${f(high)}`;
  if (low != null) return `≥ ${f(low)}`;
  if (high != null) return `≤ ${f(high)}`;
  return "any";
}

type NameOf = (variableId: string) => string | undefined;

/** "variable TV", "channel type linear_tv", "all media", "promo + price". */
export function subject(kind: TargetKind | null | undefined, target: string | null | undefined, nameOf?: NameOf): string {
  if (kind == null || kind === "model") return "model";
  if (kind === "all_media") return "all media";
  if (kind === "group") return GROUP_LABEL[target ?? ""] ?? target ?? "";
  const t = kind === "variable" && target ? nameOf?.(target) ?? target : target;
  return `${KIND_LABEL[kind]} ${t ?? "?"}`;
}

/** Bounds with units: ROAS plain, contribution and MAPE/wMAPE in %, R² as a fraction. */
export function boundsText(e: Exp, nameOf?: NameOf): string {
  switch (e.type) {
    case "roas_range": return describeBounds(e.low, e.high);
    case "contribution_band": return describeBounds(e.low, e.high, "%");
    case "mroas_floor": return e.low != null ? `≥ ${g(e.low)}` : "—";
    case "coef_sign": return e.sign ?? "—";
    case "roas_order": return `> ROAS of ${subject(e.other_kind, e.other, nameOf)}`;
    case "fit_target": return describeBounds(e.low, e.high, e.metric === "r2" ? "" : "%");
    case "convergence_target": return describeBounds(e.low, e.high);
  }
}

/** Short human label, e.g. "ROAS of channel type linear_tv 1.5–4" (as core/business.py describe). */
export function describe(e: Exp, nameOf?: NameOf): string {
  const s = subject(e.target_kind, e.target, nameOf);
  switch (e.type) {
    case "roas_range": return `ROAS of ${s} ${describeBounds(e.low, e.high)}`;
    case "roas_order": return `ROAS of ${s} > ROAS of ${subject(e.other_kind, e.other, nameOf)}`;
    case "mroas_floor": return `mROAS of ${s} ≥ ${e.low != null ? g(e.low) : "?"}`;
    case "contribution_band": return `contribution of ${s} ${describeBounds(e.low, e.high, "%")}`;
    case "coef_sign": return `effect of ${s} is ${e.sign ?? "?"}`;
    case "fit_target": return `${(e.metric ?? "?").toUpperCase()} (${e.eval_set}) ${describeBounds(e.low, e.high, e.metric === "r2" ? "" : "%")}`;
    case "convergence_target": return `max R-hat ${describeBounds(e.low, e.high)}`;
  }
}

/** What the target column shows. */
export const targetText = (e: Exp, nameOf?: NameOf) => (e.type === "fit_target" ? `${e.metric ?? "?"} (${e.eval_set})` : subject(e.target_kind, e.target, nameOf));

export function blankExpectation(type: ExpType = "roas_range", source: Exp["source"] = "user"): Exp {
  return normalize({
    type, target_kind: TARGET_KINDS[type][0], target: null, other_kind: null, other: null, low: null, high: null,
    sign: type === "coef_sign" ? "positive" : null, metric: type === "fit_target" ? "r2" : null, eval_set: "all",
    severity: "soft", weight: 1, source, statement: "", rationale: "",
  });
}

/** Keep only the fields `e.type` uses (target kind defaulted per type, others cleared). */
export function normalize(e: Exp): Exp {
  const kinds = TARGET_KINDS[e.type];
  const target_kind = kinds.includes(e.target_kind) ? e.target_kind : kinds[0];
  const out: Exp = { ...e, target_kind, target: needsTarget(target_kind) ? e.target?.trim() || null : null,
    other_kind: null, other: null, sign: null, metric: null };
  switch (e.type) {
    case "roas_order":
      out.other_kind = e.other_kind && kinds.includes(e.other_kind) ? e.other_kind : "variable";
      out.other = e.other?.trim() || null;
      out.low = out.high = null;
      break;
    case "mroas_floor": out.high = null; break;
    case "coef_sign": out.sign = e.sign ?? "positive"; out.low = out.high = null; break;
    case "fit_target":
      out.metric = e.metric ?? "r2";
      if (out.metric === "r2") out.high = null; else out.low = null;
      break;
    case "convergence_target": out.low = null; break;
  }
  if (e.type !== "fit_target") out.eval_set = "all";
  return out;
}

/** Only the Expectation fields (drops id/active/timestamps of an ExpectationOut). */
export function toExpectation(e: Exp): Exp {
  return {
    type: e.type, target_kind: e.target_kind, target: e.target ?? null, other_kind: e.other_kind ?? null, other: e.other ?? null,
    low: e.low ?? null, high: e.high ?? null, sign: e.sign ?? null, metric: e.metric ?? null, eval_set: e.eval_set,
    severity: e.severity, weight: e.weight, source: e.source, statement: e.statement, rationale: e.rationale,
  };
}

/** Problems the server would reject (mirrors Expectation._check); empty = looks valid. */
export function issues(e: Exp): string[] {
  const out: string[] = [];
  if (needsTarget(e.target_kind) && !e.target?.trim()) out.push(`pick a ${KIND_LABEL[e.target_kind]} as target`);
  if (e.target_kind === "group" && e.target && !(GROUPS as readonly string[]).includes(e.target)) out.push(`group must be one of ${GROUPS.join(", ")}`);
  if (e.low != null && e.high != null && e.low > e.high) out.push("low must be ≤ high");
  if ((e.type === "roas_range" || e.type === "contribution_band") && e.low == null && e.high == null) out.push("give low and/or high");
  if (e.type === "mroas_floor" && e.low == null) out.push("give the floor (low)");
  if (e.type === "roas_order" && !e.other?.trim()) out.push("pick the lower-ROAS side");
  if (e.type === "coef_sign" && !e.sign) out.push("pick a sign");
  if (e.type === "fit_target") {
    if (!e.metric) out.push("pick a metric");
    else if (e.metric === "r2" && e.low == null) out.push("R² needs a minimum (e.g. 0.8)");
    else if (e.metric !== "r2" && e.high == null) out.push(`${e.metric.toUpperCase()} needs a maximum in % (e.g. 10)`);
  }
  if (e.type === "convergence_target" && e.high == null) out.push("give the max R-hat (e.g. 1.1)");
  if (!(e.weight >= 0)) out.push("weight must be ≥ 0");
  return out;
}

/** A model variable as targets see it (a taxonomy row). */
export interface VarLike { variable: string; name: string; role: string; driver?: string | null; channel_type?: string | null }

/** Does (kind, target) name this variable? (as resolve() in core/expectations.py) */
export function targets(kind: TargetKind | null | undefined, target: string | null | undefined, v: VarLike): boolean {
  switch (kind) {
    case "all_media": return v.role === "media";
    case "variable": return target === v.variable || target === v.name;
    case "driver": return !!v.driver && v.driver.toUpperCase() === (target ?? "").toUpperCase();
    case "channel_type": return !!target && v.channel_type === target;
    default: return false;
  }
}

/** Most specific first: variable > driver > channel type > all media. */
export const KIND_RANK: Partial<Record<TargetKind, number>> = { variable: 0, driver: 1, channel_type: 2, all_media: 3 };

/** Loose parse of agent-provided args (ChatDock cards): a best-effort Expectation or null. */
export function asExpectation(x: unknown): Exp | null {
  if (!x || typeof x !== "object") return null;
  const o = x as Partial<Exp>;
  if (!o.type || !(o.type in TARGET_KINDS)) return null;
  const kinds = TARGET_KINDS[o.type];
  return {
    type: o.type, target_kind: o.target_kind && kinds.includes(o.target_kind) ? o.target_kind : kinds[0],
    target: o.target ?? null, other_kind: o.other_kind ?? null, other: o.other ?? null, low: o.low ?? null, high: o.high ?? null,
    sign: o.sign ?? null, metric: o.metric ?? null, eval_set: o.eval_set ?? "all", severity: o.severity ?? "soft",
    weight: o.weight ?? 1, source: o.source ?? "user", statement: o.statement ?? "", rationale: o.rationale ?? "",
  };
}
