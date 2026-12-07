/** Prior maths shared by the proposal panel and chat cards (mirrors core/priors.py). */
import type { S } from "./api/client";
import { fmt } from "./lib";

/** 95th percentile of the standard normal: a 90% two-sided interval is mean ± Z90·sd. */
export const Z90 = 1.6448536269514722;

type PriorLike = Pick<S["ParamPrior"], "family"> & Partial<Pick<S["ParamPrior"], "loc" | "scale" | "low" | "high" | "value">>;

/** LogNormal (mu, sigma) whose 5th/95th percentiles are lo/hi; null unless 0 < lo < hi. */
export function lognormalFromInterval(lo: number, hi: number): { loc: number; scale: number } | null {
  if (!(lo > 0 && hi > lo)) return null;
  return { loc: (Math.log(lo) + Math.log(hi)) / 2, scale: (Math.log(hi) - Math.log(lo)) / (2 * Z90) };
}

const SQRT2 = Math.SQRT2;
const normPdf = (x: number) => Math.exp(-0.5 * x * x) / Math.sqrt(2 * Math.PI);

/** Standard normal CDF via erf (Abramowitz–Stegun 7.1.26, |err| < 1.5e-7 — display precision). */
function normCdf(x: number): number {
  if (x === Infinity) return 1;
  if (x === -Infinity) return 0;
  const z = Math.abs(x) / SQRT2;
  const t = 1 / (1 + 0.3275911 * z);
  const erf = 1 - ((((1.061405429 * t - 1.453152027) * t + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-z * z);
  return x >= 0 ? 0.5 * (1 + erf) : 0.5 * (1 - erf);
}

/** Standard normal inverse CDF (Acklam's rational approximation, rel. err < 1.2e-9). */
function normInv(p: number): number {
  const a = [-39.69683028665376, 220.9460984245205, -275.9285104469687, 138.357751867269, -30.66479806614716, 2.506628277459239];
  const b = [-54.47609879822406, 161.5858368580409, -155.6989798598866, 66.80131188771972, -13.28068155288572];
  const c = [-0.007784894002430293, -0.3223964580411365, -2.400758277161838, -2.549732539343734, 4.374664141464968, 2.938163982698783];
  const d = [0.007784695709041462, 0.3224671290700398, 2.445134137142996, 3.754408661907416];
  const lo = 0.02425;
  if (p < lo) {
    const q = Math.sqrt(-2 * Math.log(p));
    return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1);
  }
  if (p > 1 - lo) return -normInv(1 - p);
  const q = p - 0.5, r = q * q;
  return ((((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q) / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1);
}

/** Mean and 5th/95th percentiles of Normal(loc, scale) truncated to [low, high] (truncated_normal_stats). */
export function truncatedNormalStats(loc: number, scale: number, low: number, high: number): { mean: number; lo: number; hi: number } {
  const a = (low - loc) / scale, b = (high - loc) / scale;
  const pa = normCdf(a), pb = normCdf(b), z = pb - pa;
  if (z < 1e-12) {
    const x = Math.min(Math.max(loc, low), high);
    return { mean: x, lo: x, hi: x };
  }
  const da = Number.isFinite(a) ? normPdf(a) : 0, db = Number.isFinite(b) ? normPdf(b) : 0;
  const q = (u: number) => Math.min(Math.max(loc + scale * normInv(Math.min(Math.max(pa + u * z, 1e-12), 1 - 1e-12)), low), high);
  return { mean: loc + (scale * (da - db)) / z, lo: q(0.05), hi: q(0.95) };
}

/** Natural-scale mean and 90% interval (null where undefined), as natural_stats in core/priors.py. */
export function naturalStats(p: PriorLike): { mean: number; lo: number; hi: number } | null {
  const { loc, scale, low, high, value } = p;
  switch (p.family) {
    case "lognormal":
      if (loc == null || scale == null) return null;
      return { mean: Math.exp(loc + (scale * scale) / 2), lo: Math.exp(loc - Z90 * scale), hi: Math.exp(loc + Z90 * scale) };
    case "normal":
      if (loc == null || scale == null) return null;
      return { mean: loc, lo: loc - Z90 * scale, hi: loc + Z90 * scale };
    case "truncated_normal":
      if (loc == null || scale == null) return null;
      return truncatedNormalStats(loc, scale, low ?? -Infinity, high ?? Infinity);
    case "half_normal":
      if (scale == null) return null;
      return { mean: scale * Math.sqrt(2 / Math.PI), lo: 0, hi: scale * 1.96 };
    case "deterministic":
      return value == null ? null : { mean: value, lo: value, hi: value };
  }
}

const FAMILY_LABEL: Record<S["ParamPrior"]["family"], string> = {
  lognormal: "LogNormal", truncated_normal: "TruncNormal", normal: "Normal", half_normal: "HalfNormal", deterministic: "fixed",
};

/** "LogNormal mean 1.2 (90%: 0.5–3)" / "TruncNormal loc 0.02, scale 0.01 [0, 1]". */
export function describePrior(p: PriorLike): string {
  const fam = FAMILY_LABEL[p.family] ?? p.family;
  const st = naturalStats(p);
  if (p.family === "truncated_normal")
    return `${fam} loc ${fmt(p.loc, 3)}, scale ${fmt(p.scale, 3)} [${p.low ?? "−∞"}, ${p.high ?? "∞"}]`;
  if (!st) return fam;
  if (p.family === "deterministic") return `${fam} ${fmt(st.mean, 3)}`;
  return `${fam} mean ${fmt(st.mean, 2)} (90%: ${fmt(st.lo, 2)}–${fmt(st.hi, 2)})`;
}
