import { useMemo } from "react";
import type { S } from "../api/client";
import { theme, VegaChart, vlConfig, VL_SCHEMA } from "../charts";
import { fmt, fmtFrac, fmtPct } from "../lib";
import { Badge, Collapsible } from "../ui";

type Stage0Report = S["Stage0Report"];

export function Stage0View({ report: r }: { report: Stage0Report }) {
  const t = r.timings ?? {};
  const total = t.total ?? Object.values(t).reduce((a, b) => a + b, 0);
  const eda = [...(r.eda ?? [])].sort((a, b) => sevRank(a.severity) - sevRank(b.severity));
  return (
    <div className="stack tight" data-testid="stage0-report">
      <div className="kv-row">
        <Badge status={r.ok ? "ok" : "failed"}>{r.ok ? "stage-0 ok" : "stage-0 failed"}</Badge>
        <span><b>{r.n_times ?? "—"}</b> weeks</span>
        <span><b>{r.n_media ?? "—"}</b> media</span>
        <span><b>{r.n_non_media ?? "—"}</b> non-media</span>
        <span><b>{r.n_controls ?? "—"}</b> controls</span>
        <span>prior media share <b>{fmtPct(r.prior_media_pct_mean)}</b></span>
        <span>prior P(neg. baseline) <b>{fmtFrac(r.prior_negative_baseline_probability)}</b></span>
        {r.kpi_stdev != null && <span title="standard deviation of the KPI (national)">KPI stdev <b>{fmt(r.kpi_stdev, 3)}</b></span>}
        <span className="muted">{fmt(total, 1)} s total</span>
      </div>
      {r.errors?.length > 0 && <div className="stack tight">{r.errors.map((e, i) => <div key={i} className="bad-text">✗ {e}</div>)}</div>}
      {r.warnings?.length > 0 && <div className="stack tight">{r.warnings.map((w, i) => <div key={i} className="warn-text">⚠ {w}</div>)}</div>}
      <div className="stage0-cols">
        <div>
          <h4>EDA findings ({eda.length})</h4>
          {eda.length === 0 ? <div className="muted small">None.</div> : (
            <div className="scroll-x"><table className="grid dense">
              <thead><tr><th>Severity</th><th>Check</th><th>Message</th></tr></thead>
              <tbody>
                {eda.map((f, i) => (
                  <tr key={i}><td><Badge status={f.severity} /></td><td className="mono small">{f.check}</td>
                    <td className="small"><Clamp text={f.message} /></td></tr>
                ))}
              </tbody>
            </table></div>
          )}
          <h4>Knots ({r.knot_locations?.length ?? 0})</h4>
          <div className="mono small wrap-text">{r.knot_locations?.join(", ") || "—"}</div>
          <h4>Timings</h4>
          <div className="kv-row small">
            {Object.entries(r.timings ?? {}).map(([k, v]) => <span key={k}>{k} <b>{fmt(v, 2)}</b>s</span>)}
          </div>
        </div>
        <div>
          <h4>Prior ROAS by channel (90% CI)</h4>
          <div className="scroll-x"><table className="grid dense">
            <thead><tr><th>Channel</th><th className="num">ROAS mean</th><th className="num">CI</th><th className="num">% outcome</th></tr></thead>
            <tbody>
              {(r.prior_channels ?? []).map((c) => (
                <tr key={c.channel}>
                  <td>{c.channel}</td><td className="num">{fmt(c.roas_mean)}</td>
                  <td className="num muted">{c.roas_lo != null ? `[${fmt(c.roas_lo)}, ${fmt(c.roas_hi)}]` : "—"}</td>
                  <td className="num">{fmtPct(c.pct_of_outcome_mean)}</td>
                </tr>
              ))}
            </tbody>
          </table></div>
          {(r.prior_organic ?? []).length > 0 && (
            <div data-testid="prior-organic">
              <h4>Prior: organic media{r.prior_organic_pct_mean != null && <span className="muted small"> · {fmtPct(r.prior_organic_pct_mean)} of outcome in all</span>}</h4>
              <div className="scroll-x"><table className="grid dense">
                <thead><tr><th>Variable</th><th className="num">% outcome (mean)</th><th className="num">90% interval</th></tr></thead>
                <tbody>
                  {r.prior_organic.map((c) => (
                    <tr key={c.name} title={c.variable ?? ""}>
                      <td>{c.name}</td><td className="num">{fmtPct(c.pct_mean, 2)}</td>
                      <td className="num muted">{c.pct_lo != null ? `[${fmt(c.pct_lo)}, ${fmt(c.pct_hi)}]` : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table></div>
            </div>
          )}
        </div>
      </div>
      <EdaDetails r={r} />
    </div>
  );
}

const VIF_WARN = 10;
const VIF_BAD = 1000;
const CORR_HIGH = 0.8;

/** VIFs, top correlated pairs and the correlation heatmap (reports from before S2 lack them). */
function EdaDetails({ r }: { r: Stage0Report }) {
  const vif = useMemo(() => [...(r.vif ?? [])].sort((a, b) => b.vif - a.vif), [r.vif]);
  const pairs = useMemo(() => [...(r.top_correlations ?? [])].sort((a, b) => Math.abs(b.r) - Math.abs(a.r)), [r.top_correlations]);
  const m = r.correlation_matrix;
  if (!vif.length && !pairs.length && !m?.variables?.length) {
    return <div className="muted small" data-testid="eda-details-missing">Re-run stage-0 to see VIFs and correlations.</div>;
  }
  const nWarn = vif.filter((v) => v.vif > VIF_WARN).length;
  const nBad = vif.filter((v) => v.vif > VIF_BAD).length;
  const nHigh = pairs.filter((p) => Math.abs(p.r) >= CORR_HIGH).length;
  return (
    <div className="stack tight" data-testid="eda-details">
      <div className="stage0-cols">
        <div>
          <h4>Variance inflation (VIF){nWarn > 0 && <span className={nBad ? "bad-text" : "warn-text"}> · {nWarn} &gt; {VIF_WARN}{nBad ? `, ${nBad} > ${VIF_BAD}` : ""}</span>}</h4>
          {vif.length === 0 ? <div className="muted small">No VIFs in this report.</div> : (
            <div className="scroll-y">
              <div className="scroll-x"><table className="grid dense" data-testid="vif-table">
                <thead><tr><th>Variable</th><th className="num">VIF</th></tr></thead>
                <tbody>
                  {vif.map((v) => (
                    <tr key={v.variable}>
                      <td>{v.variable}</td>
                      <td className={`num ${v.vif > VIF_BAD ? "bad-text" : v.vif > VIF_WARN ? "warn-text" : ""}`}
                          title={v.vif > VIF_BAD ? "Meridian fails above 1000" : v.vif > VIF_WARN ? "worth a look (> 10)" : undefined}>
                        {v.vif > VIF_WARN && <b>{fmt(v.vif, 1)}</b>}{v.vif <= VIF_WARN && fmt(v.vif, 2)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table></div>
            </div>
          )}
          <div className="muted small">&gt; {VIF_WARN} worth a look; Meridian's EDA fails above {VIF_BAD}.</div>
        </div>
        <div>
          <h4>Top correlated pairs{nHigh > 0 && <span className="warn-text"> · {nHigh} with |r| ≥ {CORR_HIGH}</span>}</h4>
          {pairs.length === 0 ? <div className="muted small">No pairs in this report.</div> : (
            <div className="scroll-y">
              <div className="scroll-x"><table className="grid dense" data-testid="corr-pairs">
                <thead><tr><th>Variable A</th><th>Variable B</th><th className="num">r</th></tr></thead>
                <tbody>
                  {pairs.map((p) => {
                    const high = Math.abs(p.r) >= CORR_HIGH;
                    return (
                      <tr key={`${p.a}|${p.b}`} className={high ? "hl-warn" : ""}>
                        <td>{p.a}</td><td>{p.b}</td>
                        <td className={`num ${high ? "warn-text" : ""}`}>{high ? <b>{fmt(p.r, 3)}</b> : fmt(p.r, 3)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table></div>
            </div>
          )}
        </div>
      </div>
      {m && m.variables.length > 0 && (
        <Collapsible open title={<span className="small">Correlation heatmap ({m.variables.length} variables)</span>}>
          <CorrHeatmap m={m} />
        </Collapsible>
      )}
    </div>
  );
}

export function corrSpec(m: NonNullable<Stage0Report["correlation_matrix"]>) {
  const t = theme();
  const vars = m.variables;
  const rows = vars.flatMap((a, i) => vars.map((b, j) => ({ a, b, r: m.values[i]?.[j] ?? null })));
  const n = vars.length;
  return {
    $schema: VL_SCHEMA, width: "container", height: Math.min(900, Math.max(200, n * 16)), background: "transparent",
    config: { ...vlConfig(t), legend: { ...vlConfig(t).legend, orient: "right" as const } },
    data: { values: rows }, mark: { type: "rect" },
    encoding: {
      x: { field: "b", type: "nominal", sort: vars, title: null, axis: { labelAngle: -55, labelLimit: 130, labelFontSize: n > 40 ? 9 : 10 } },
      y: { field: "a", type: "nominal", sort: vars, title: null, axis: { labelLimit: 160, labelFontSize: n > 40 ? 9 : 10 } },
      color: { field: "r", type: "quantitative", title: "r", scale: { domain: [-1, 0, 1], range: [t.divLo, t.divMid, t.divHi] } },
      tooltip: [{ field: "a", title: "Variable A" }, { field: "b", title: "Variable B" }, { field: "r", format: ".3f" }],
    },
  };
}

function CorrHeatmap({ m }: { m: NonNullable<Stage0Report["correlation_matrix"]> }) {
  const spec = useMemo(() => corrSpec(m), [m]);
  return <VegaChart spec={spec} testid="corr-heatmap" />;
}

function sevRank(s: string) {
  return ({ FAIL: 0, ERROR: 0, REVIEW: 1, WARNING: 1, INFO: 2 } as Record<string, number>)[s.toUpperCase()] ?? 3;
}

function Clamp({ text }: { text: string }) {
  if (text.length < 220) return <>{text}</>;
  return <Collapsible title={text.slice(0, 160) + "…"}><div className="wrap-text">{text}</div></Collapsible>;
}
