/** Run charts: model fit over time, weekly decomposition, contribution by variable. */
import { useMemo, useState } from "react";
import { type S } from "../api/client";
import { theme, VegaChart, vlConfig, type Theme } from "../charts";
import { fmtPct, useRunTimeseries } from "../lib";
import { Empty, ErrorBox, Panel } from "../ui";

type Series = S["RunTimeseries"];
type Component = S["Component"];

const outcomeTitle = (ts: Series) => (ts.outcome === "revenue" ? "Revenue" : "KPI");

function FitChart({ ts }: { ts: Series }) {
  const spec = useMemo(() => {
    const t = theme();
    const band = ts.times.map((time, i) => ({ time, lo: ts.expected_lo[i], hi: ts.expected_hi[i] }));
    const lines = ts.times.flatMap((time, i) => [
      { time, series: "Actual", value: ts.actual[i] },
      { time, series: "Expected", value: ts.expected[i] },
      { time, series: "Baseline", value: ts.baseline[i] },
    ]);
    const x = { field: "time", type: "temporal" as const, title: null };
    const layers: object[] = [];
    const test = ts.holdout ? ts.times.filter((_, i) => ts.holdout![i]) : [];
    if (test.length) layers.push({
      data: { values: test.map((time) => ({ time })) },
      mark: { type: "rect", color: t.holdout, opacity: 0.12 },
      encoding: { x: { ...x, timeUnit: "yearmonthdate" }, x2: { field: "time", timeUnit: "yearmonthdate", offset: 6 } },
    });
    layers.push(
      { data: { values: band }, mark: { type: "area", color: t.band, opacity: 0.15 },
        encoding: { x, y: { field: "lo", type: "quantitative", title: outcomeTitle(ts) }, y2: { field: "hi" } } },
      { data: { values: lines }, mark: { type: "line", strokeWidth: 1.6 },
        encoding: {
          x, y: { field: "value", type: "quantitative" },
          color: { field: "series", type: "nominal", title: null,
            scale: { domain: ["Actual", "Expected", "Baseline"], range: [t.actual, t.expected, t.baseline] } },
          strokeDash: { field: "series", type: "nominal", legend: null,
            scale: { domain: ["Actual", "Expected", "Baseline"], range: [[1, 0], [1, 0], [4, 3]] } },
          tooltip: [{ field: "time", type: "temporal" }, { field: "series" }, { field: "value", format: ",.0f" }],
        } },
    );
    return {
      $schema: "https://vega.github.io/schema/vega-lite/v6.json",
      width: "container", height: 260, background: "transparent", layer: layers, config: vlConfig(t),
    };
  }, [ts]);
  return <VegaChart spec={spec} testid="fit-chart" />;
}

const KIND_COLOR = (t: Theme): Record<string, string> => ({ Media: t.media, "Promo & price": t.nonMedia, Organic: t.organic });
/** Legend only lists the kinds this run has. */
const kindScale = (kinds: string[], t: Theme) => {
  const domain = Object.keys(KIND_COLOR(t)).filter((k) => kinds.includes(k));
  return { domain, range: domain.map((k) => KIND_COLOR(t)[k]) };
};

const GROUP_LABEL: Record<string, string> = { media: "Media", rf: "Media", organic_media: "Organic", organic_rf: "Organic", non_media: "Promo & price" };
const TOP_N = 10;

/** Components for the stack: grouped by kind, or the top N by |total| plus "Other …" buckets. */
function stackComponents(ts: Series, mode: "grouped" | "variable") {
  const groups = new Map<string, { name: string; kind: string; values: number[] }>();
  const add = (name: string, kind: string, values: number[]) => {
    const g = groups.get(name) ?? { name, kind, values: values.map(() => 0) };
    values.forEach((v, i) => { g.values[i] += v; });
    groups.set(name, g);
  };
  const ranked = [...ts.components].sort((a, b) => Math.abs(b.total) - Math.abs(a.total));
  ranked.forEach((c: Component, rank) => {
    if (mode === "grouped") add(GROUP_LABEL[c.kind] ?? c.kind, c.kind, c.values);
    else if (rank < TOP_N) add(c.name, c.kind, c.values);
    else add(`Other ${(GROUP_LABEL[c.kind] ?? c.kind).toLowerCase()}`, c.kind, c.values);
  });
  return [{ name: "Baseline", kind: "baseline", values: ts.baseline }, ...groups.values()];
}

// brand chart order without its last colour, the grey reserved for the baseline
const PALETTE = theme().palette.slice(0, -1);

function DecompChart({ ts, mode }: { ts: Series; mode: "grouped" | "variable" }) {
  const spec = useMemo(() => {
    const t = theme();
    const comps = stackComponents(ts, mode);
    const order = comps.map((c) => c.name);
    const rows = comps.flatMap((c, k) => ts.times.map((time, i) => ({ time, component: c.name, value: c.values[i], order: k })));
    const color = mode === "grouped"
      ? { field: "component", type: "nominal", title: null, sort: order,
          scale: { domain: order, range: order.map((n) => n === "Baseline" ? t.baseline : n === "Media" ? t.media : n === "Promo & price" ? t.nonMedia : t.organic) } }
      : { field: "component", type: "nominal", title: null, sort: order,
          scale: { domain: order, range: order.map((n, i) => n === "Baseline" ? t.baseline : PALETTE[(i - 1) % PALETTE.length]) } };
    return {
      $schema: "https://vega.github.io/schema/vega-lite/v6.json",
      width: "container", height: 300, background: "transparent", config: vlConfig(t),
      layer: [
        { data: { values: rows }, mark: { type: "bar" },
          encoding: {
            x: { field: "time", type: "temporal", title: null },
            y: { field: "value", type: "quantitative", stack: "zero", title: `${outcomeTitle(ts)} by component` },
            color, order: { field: "order" },
            tooltip: [{ field: "time", type: "temporal" }, { field: "component" }, { field: "value", format: ",.0f" }],
          } },
        { data: { values: ts.times.map((time, i) => ({ time, actual: ts.actual[i] })) },
          mark: { type: "line", color: t.actual, strokeWidth: 1.4 },
          encoding: { x: { field: "time", type: "temporal" }, y: { field: "actual", type: "quantitative" },
            tooltip: [{ field: "time", type: "temporal" }, { field: "actual", format: ",.0f", title: "Actual" }] } },
      ],
    };
  }, [ts, mode]);
  return <VegaChart spec={spec} testid="decomp-chart" />;
}

function ContributionChart({ ts }: { ts: Series }) {
  const spec = useMemo(() => {
    const t = theme();
    const total = ts.actual.reduce((a, v) => a + v, 0) || 1;
    const rows = ts.components.map((c) => ({
      name: c.name, kind: GROUP_LABEL[c.kind] ?? c.kind, total: c.total, pct: (100 * c.total) / total,
    }));
    return {
      $schema: "https://vega.github.io/schema/vega-lite/v6.json",
      width: "container", height: Math.max(140, rows.length * 18), background: "transparent", config: vlConfig(t),
      data: { values: rows }, mark: { type: "bar" },
      encoding: {
        y: { field: "name", type: "nominal", sort: { field: "pct", order: "descending" }, title: null },
        x: { field: "pct", type: "quantitative", title: "% of actual outcome (baseline excluded)" },
        color: { field: "kind", type: "nominal", title: null, scale: kindScale(rows.map((r) => r.kind), t) },
        tooltip: [{ field: "name" }, { field: "kind" }, { field: "pct", format: ".2f", title: "% of outcome" },
          { field: "total", format: ",.0f", title: "Incremental" }],
      },
    };
  }, [ts]);
  return <VegaChart spec={spec} testid="contrib-chart" />;
}

export function RunCharts({ pid, runId, succeeded }: { pid: string; runId: number; succeeded: boolean }) {
  const q = useRunTimeseries(pid, runId, succeeded);
  const [mode, setMode] = useState<"grouped" | "variable">("grouped");
  if (!succeeded) return null;
  if (q.error) return <ErrorBox error={q.error} />;
  const out = q.data;
  if (!out) return <Panel title="Model fit"><div className="muted">Loading chart series…</div></Panel>;
  if (out.status === "computing") return <Panel title="Model fit"><div className="muted">Computing chart series from the saved model… (a few seconds)</div></Panel>;
  if (out.status === "unavailable" || !out.data) return <Panel title="Model fit"><Empty>Charts unavailable: {out.message || "no series"}.</Empty></Panel>;
  const ts = out.data;
  const testWeeks = ts.holdout?.filter(Boolean).length ?? 0;
  const baselinePct = (100 * ts.baseline.reduce((a, v) => a + v, 0)) / (ts.actual.reduce((a, v) => a + v, 0) || 1);
  return (
    <>
      <Panel title={<>Model fit <span className="muted small">actual vs expected ({Math.round(ts.confidence_level * 100)}% CI) and baseline{testWeeks ? ` · ${testWeeks} holdout weeks shaded` : ""}</span></>}>
        <FitChart ts={ts} />
      </Panel>
      <Panel title={<>Decomposition over time <span className="muted small">stacked weekly contributions; line = actual; baseline {fmtPct(baselinePct)} of outcome</span></>}>
        <div className="kv-row small">
          <label><input type="radio" checked={mode === "grouped"} onChange={() => setMode("grouped")} /> grouped</label>
          <label><input type="radio" checked={mode === "variable"} onChange={() => setMode("variable")} /> by variable (top {TOP_N})</label>
        </div>
        <DecompChart ts={ts} mode={mode} />
      </Panel>
      <Panel title="Contribution by variable">
        <ContributionChart ts={ts} />
      </Panel>
    </>
  );
}
