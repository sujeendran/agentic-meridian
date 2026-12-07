/**
 * Prior preview chart: per media channel the candidate's prior ROAS 90% interval and mean,
 * the base config's prior interval for comparison, and the ROAS-range expectation band
 * (most specific one: variable > driver > channel type > all media). One row per channel.
 */
import { useMemo, useState } from "react";
import type { S } from "../api/client";
import { theme, VegaChart, vlConfig, VL_SCHEMA } from "../charts";
import { describe, KIND_RANK, targets, toExpectation, type VarLike } from "../expectations";
import { useConfig, useExpectations, useTaxonomy } from "../lib";
import { Empty, Toggle } from "../ui";

interface Row {
  channel: string; variable: string; spend: number | null;
  mean: number | null; lo: number | null; hi: number | null;
  base_mean: number | null; base_lo: number | null; base_hi: number | null;
  band_lo: number | null; band_hi: number | null; band_label: string | null;
}

export function buildRows(cand: S["PriorChannel"][], base: S["PriorChannel"][] | null, exps: S["ExpectationOut"][], tax: S["TaxonomyRow"][]): Row[] {
  const vars = new Map(tax.map((r) => [r.variable, r]));
  const bands = exps.filter((e) => e.active && e.type === "roas_range")
    .sort((a, b) => (KIND_RANK[a.target_kind] ?? 9) - (KIND_RANK[b.target_kind] ?? 9));
  const rows = cand.map((c): Row => {
    const vid = c.variable ?? c.channel;
    const v: VarLike = vars.get(vid) ?? { variable: vid, name: c.channel, role: "media" };
    const band = bands.find((e) => targets(e.target_kind, e.target, { ...v, role: "media" }));
    const b = base?.find((x) => (x.variable ?? x.channel) === vid) ?? base?.find((x) => x.channel === c.channel);
    return {
      channel: c.channel, variable: vid, spend: c.spend ?? null, mean: c.roas_mean ?? null, lo: c.roas_lo ?? null, hi: c.roas_hi ?? null,
      base_mean: b?.roas_mean ?? null, base_lo: b?.roas_lo ?? null, base_hi: b?.roas_hi ?? null,
      band_lo: band ? band.low ?? 0 : null, band_hi: band ? band.high ?? null : null,
      band_label: band ? `${band.statement || describe(toExpectation(band))} (#${band.id})` : null,
    };
  });
  const hasSpend = rows.some((r) => r.spend != null);
  return rows.sort((a, b) => (hasSpend ? (b.spend ?? -1) - (a.spend ?? -1) : (b.mean ?? -1) - (a.mean ?? -1)));
}

function spec(rows: Row[], log: boolean) {
  const t = theme();
  const finite = (xs: (number | null)[]) => xs.filter((x): x is number => x != null && Number.isFinite(x));
  const his = finite(rows.flatMap((r) => [r.hi, r.base_hi, r.band_hi, r.band_lo != null ? r.band_lo * 1.2 : null, r.mean]));
  const xMax = Math.max(1, ...his) * 1.05;
  const pos = finite(rows.flatMap((r) => [r.lo, r.base_lo, r.band_lo])).filter((x) => x > 0);
  const xMin = log ? Math.max(1e-3, Math.min(0.5, ...pos) / 1.5) : 0;
  const data = rows.map((r) => ({
    ...r,
    band_x: r.band_lo == null ? null : Math.max(xMin, r.band_lo),
    band_x2: r.band_lo == null ? null : Math.min(xMax, r.band_hi ?? xMax),
  }));
  const y = { field: "channel", type: "nominal" as const, sort: rows.map((r) => r.channel), title: null, axis: { labelLimit: 220 } };
  const title = `Prior ROAS (mean and 90% interval)${log ? ", log scale" : ""}`;
  const x = (field: string) => ({
    field, type: "quantitative" as const, title, scale: { type: log ? "log" : "linear", domain: [xMin, xMax], nice: false, zero: false },
  });
  const tip = [
    { field: "channel", title: "Channel" },
    { field: "mean", title: "Candidate mean", format: ".2f" }, { field: "lo", title: "Candidate 5%", format: ".2f" }, { field: "hi", title: "Candidate 95%", format: ".2f" },
    { field: "base_mean", title: "Base mean", format: ".2f" }, { field: "base_lo", title: "Base 5%", format: ".2f" }, { field: "base_hi", title: "Base 95%", format: ".2f" },
    { field: "band_label", title: "Expectation" },
  ];
  const valid = (f: string) => [{ filter: `isValid(datum.${f}) && isFinite(datum.${f})${log ? ` && datum.${f} > 0` : ""}` }];
  return {
    $schema: VL_SCHEMA, width: "container", height: Math.max(80, rows.length * 24), background: "transparent",
    config: vlConfig(t), data: { values: data },
    layer: [
      { transform: valid("band_x"), mark: { type: "rect", color: t.pos, opacity: 0.16, clip: true },
        encoding: { y, x: x("band_x"), x2: { field: "band_x2" }, tooltip: tip } },
      { transform: valid("base_lo"), mark: { type: "rule", color: t.baseline, strokeWidth: 2, yOffset: 5, clip: true },
        encoding: { y, x: x("base_lo"), x2: { field: "base_hi" }, tooltip: tip } },
      { transform: valid("base_mean"), mark: { type: "point", color: t.baseline, filled: false, size: 30, yOffset: 5, clip: true },
        encoding: { y, x: x("base_mean"), tooltip: tip } },
      { transform: valid("lo"), mark: { type: "rule", color: t.curve, strokeWidth: 3, yOffset: -2, clip: true },
        encoding: { y, x: x("lo"), x2: { field: "hi" }, tooltip: tip } },
      { transform: valid("mean"), mark: { type: "point", color: t.curve, filled: true, size: 55, yOffset: -2, clip: true },
        encoding: { y, x: x("mean"), tooltip: tip } },
    ],
  };
}

/** Candidate vs base prior ROAS per channel, with expectation bands. */
export function ProposalChart({ pid, proposal }: { pid: string; proposal: S["PriorProposalOut"] }) {
  const cand = useConfig(pid, proposal.candidate_config_id ?? undefined).data;
  const base = useConfig(pid, proposal.config_id).data;
  const exps = useExpectations(pid).data;
  const tax = useTaxonomy(pid, cand?.package_id).data;
  const [scale, setScale] = useState<"linear" | "log">("linear");
  const rows = useMemo(() => (cand?.stage0?.prior_channels?.length
    ? buildRows(cand.stage0.prior_channels, base?.stage0?.prior_channels ?? null, exps ?? [], tax?.rows ?? [])
    : []), [cand, base, exps, tax]);
  const s = useMemo(() => spec(rows, scale === "log"), [rows, scale]);
  if (!cand) return <div className="muted small">Loading the candidate config…</div>;
  if (!rows.length) return <Empty>The candidate's stage-0 report has no prior ROAS by channel.</Empty>;
  const t = theme();
  const hasBase = rows.some((r) => r.base_lo != null);
  return (
    <div className="stack tight">
      <div className="row between wrap">
        <div className="legend-row">
          <span><i className="lg lg-line" style={{ ["--c" as string]: t.curve }} /><i className="lg lg-dot" style={{ ["--c" as string]: t.curve }} /> proposed prior (90%, mean)</span>
          {hasBase && <span><i className="lg lg-line" style={{ ["--c" as string]: t.baseline }} /> base config prior</span>}
          <span><i className="lg lg-band" style={{ ["--c" as string]: t.pos }} /> ROAS expectation band</span>
          {!hasBase && <span>(base config has no stage-0 to compare)</span>}
        </div>
        <Toggle label="Scale" value={scale} options={[{ id: "linear", label: "linear" }, { id: "log", label: "log" }]} onChange={setScale} />
      </div>
      <VegaChart spec={s} testid="proposal-chart" />
    </div>
  );
}
