/** Shared Vega-Lite plumbing: chart theme, axis config, and an embed component.
 *  Charts stay on white surfaces in both themes and their
 *  container (.chart) stays a white card in dark mode. */
import { useEffect, useRef } from "react";
import { isChunkLoadError, markStale } from "./staleChunk";

export const VL_SCHEMA = "https://vega.github.io/schema/vega-lite/v6.json";

const token = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

export const CHART_ORDER = Array.from({ length: 12 }, (_, i) => token(`--chart-${i + 1}`));

const FONT = token("--font-body") || "system-ui, sans-serif";

export function theme() {
  const color = (name: string) => token(`--chart-${name}`);
  return {
    fg: color("fg"), label: color("label"), grid: color("grid"), domain: color("domain"), muted: color("label"),
    // fitted vs actual
    actual: color("actual"), expected: color("expected"), band: color("band"),
    baseline: color("baseline"), holdout: color("holdout"),
    // contribution kinds
    media: color("media"), nonMedia: color("non-media"), organic: color("organic"),
    // curves / optimization
    curve: color("expected"), current: color("current"), saturation: color("saturation"),
    peak: color("peak"), optimized: color("optimized"), breakeven: color("breakeven"),
    pos: color("optimized"), neg: color("breakeven"),
    // Diverging -1..1 (correlations): blue to red through a pale neutral.
    divLo: color("div-low"), divMid: color("div-mid"), divHi: color("div-high"),
    palette: CHART_ORDER,
  };
}
export type Theme = ReturnType<typeof theme>;

export const vlConfig = (t: Theme) => ({
  font: FONT,
  view: { stroke: null },
  range: { category: t.palette },
  axis: { labelColor: t.label, titleColor: t.fg, gridColor: t.grid, domainColor: t.domain, tickColor: t.domain,
          labelLimit: 180, labelFontSize: 11, titleFontSize: 12, titleFontWeight: 700 as const },
  legend: { labelColor: t.fg, titleColor: t.fg, orient: "bottom" as const, labelLimit: 200, labelFontSize: 11, titleFontSize: 12 },
  title: { font: FONT, fontWeight: 600 as const, color: t.fg, fontSize: 14 },
});

/** Renders a Vega-Lite spec into a div (svg); re-renders when the spec changes. */
export function VegaChart({ spec, testid, className }: { spec: object; testid: string; className?: string }) {
  const el = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!el.current) return;
    const target = el.current;
    const res = import("vega-embed")
      .then((m) => m.default(target, spec as never, { actions: false, renderer: "svg" }))
      .catch((err) => {
        if (isChunkLoadError(err)) markStale(); // a rebuild replaced the chart code: offer a reload
        else console.error(err);
        return null;
      });
    return () => { res.then((r) => r?.finalize()).catch(() => {}); };
  }, [spec]);
  return <div ref={el} className={`chart ${className ?? ""}`} data-testid={testid} />;
}
