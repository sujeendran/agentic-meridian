import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { fmt, navigate, useMeta } from "../lib";
import { Empty, ErrorBox, Panel } from "../ui";
import { naturalStats } from "../priors";

type Prior = S["ParamPrior"];
type Param = Prior["parameter"];
type Family = Prior["family"];

const NUM_FIELDS = ["loc", "scale", "low", "high", "value"] as const;

/** LogNormal(mu, sigma) from the distribution's mean and sd. */
export function lognormalFromMeanSd(mean: number, sd: number): { loc: number; scale: number } {
  const s2 = Math.log(1 + (sd * sd) / (mean * mean));
  return { loc: Math.log(mean) - s2 / 2, scale: Math.sqrt(s2) };
}
function lognormalMeanSd(loc?: number | null, scale?: number | null) {
  if (loc == null || scale == null) return null;
  const mean = Math.exp(loc + (scale * scale) / 2);
  return { mean, sd: mean * Math.sqrt(Math.exp(scale * scale) - 1) };
}

export function PriorsEditor({ pid, config, dictionary }: { pid: string; config: S["ConfigOut"]; dictionary: S["VariableDef"][] }) {
  const qc = useQueryClient();
  // Parameter roles and family fields come from the backend (core/compiler.py, via get_meta).
  const meta = useMeta().data;
  const paramRole = (meta?.param_role ?? {}) as Partial<Record<Param, string | null>>;
  const familyFields = (meta?.family_fields ?? {}) as Partial<Record<Family, string[]>>;
  const defaultFamily = (meta?.meridian_default_family ?? {}) as Partial<Record<Param, string | null>>;
  const PARAMS = Object.keys(paramRole) as Param[];
  const FAMILIES = Object.keys(familyFields) as Family[];
  const [rows, setRows] = useState<Prior[]>(config.body.priors);
  const [helper, setHelper] = useState<number | null>(null);
  useEffect(() => { setRows(config.body.priors); setHelper(null); }, [config.id]); // eslint-disable-line react-hooks/exhaustive-deps
  const dirty = JSON.stringify(rows) !== JSON.stringify(config.body.priors);

  const save = useMutation({
    mutationFn: () => api.setPriors(pid, { config_id: config.id, priors: rows, replace: true }),
    onSuccess: (c) => {
      qc.invalidateQueries({ queryKey: ["configs", pid] });
      navigate({ pid, tab: "model", item: c.id, q: { tab: "priors" } });
    },
  });

  // Variables in the config, by role (priors must target variables the model uses).
  const inConfig: Record<string, string[]> = {
    media: config.body.media, non_media: config.body.non_media_treatments, control: config.body.controls,
    organic_media: config.body.organic_media ?? [],
  };
  // Parameters in sections by role: media, non-media, organic media, controls, then the scalar ones.
  const SECTIONS: { role: string | null; title: string }[] = [
    { role: "media", title: "Media" }, { role: "non_media", title: "Non-media treatments" },
    { role: "organic_media", title: "Organic media" }, { role: "control", title: "Controls" }, { role: null, title: "Other" },
  ];
  const secOf = (p: Param) => Math.max(0, SECTIONS.findIndex((sec) => sec.role === (paramRole[p] ?? null)));
  // Display order: by section (stable); `i` stays the index into rows.
  const order = rows.map((_, i) => i).sort((a, b) => secOf(rows[a].parameter) - secOf(rows[b].parameter) || a - b);
  const nSections = new Set(rows.map((r) => secOf(r.parameter))).size;
  const label = (id: string) => dictionary.find((v) => v.id === id)?.name ?? id;
  const update = (i: number, patch: Partial<Prior>) => setRows((rs) => rs.map((r, j) => (j === i ? { ...r, ...patch, source: "user" } : r)));

  return (
    <Panel title={`Priors (${rows.length})`} actions={<>
      {dirty && <span className="warn-text small">unsaved changes</span>}
      <button onClick={() => setRows([...rows, { parameter: "roi_m", variable: null, family: "lognormal", loc: 0.2, scale: 0.9, low: null, high: null, value: null, source: "user", rationale: "" }])}>Add prior</button>
      <button onClick={() => setRows(config.body.priors)} disabled={!dirty}>Reset</button>
      <button className="primary" onClick={() => save.mutate()} disabled={!dirty || save.isPending}>Save priors</button>
    </>}>
      <ErrorBox error={save.error} />
      {rows.length === 0 ? <Empty>No overrides: Meridian's default priors apply. Add a row to set a default (variable "all") or a per-variable prior.</Empty> : (
        <div className="scroll-x">
          <table className="grid dense priors">
            <thead>
              <tr><th>Parameter</th><th>Variable</th><th>Family</th>{NUM_FIELDS.map((f) => <th key={f} className="num">{f}</th>)}<th>Implied</th><th>Source</th><th>Rationale</th><th /></tr>
            </thead>
            <tbody>
              {order.map((i, k) => {
                const r = rows[i];
                const sec = secOf(r.parameter);
                const head = nSections > 1 && (k === 0 || secOf(rows[order[k - 1]].parameter) !== sec);
                const role = paramRole[r.parameter];
                const vars = role ? inConfig[role] ?? [] : [];
                const used = familyFields[r.family] ?? [];
                const metaDefault = defaultFamily[r.parameter];
                const ms = r.family === "lognormal" ? lognormalMeanSd(r.loc, r.scale) : null;
                const st = !ms && r.family !== "deterministic" ? naturalStats(r) : null;
                return [
                  head && <tr key={`s${i}`} className="section-row" data-testid={`priors-section-${SECTIONS[sec].role ?? "other"}`}><td colSpan={13}>{SECTIONS[sec].title}</td></tr>,
                  <tr key={`r${i}`}>
                    <td>
                      <select value={r.parameter} onChange={(e) => update(i, { parameter: e.target.value as Param, variable: null })}>
                        {SECTIONS.map((sec) => {
                          const ps = PARAMS.filter((p) => (paramRole[p] ?? null) === sec.role);
                          return ps.length > 0 && <optgroup key={sec.title} label={sec.title}>{ps.map((p) => <option key={p}>{p}</option>)}</optgroup>;
                        })}
                      </select>
                    </td>
                    <td>
                      <select value={r.variable ?? ""} disabled={!role} onChange={(e) => update(i, { variable: e.target.value || null })}>
                        <option value="">{role ? "all (default)" : "—"}</option>
                        {vars.map((v) => <option key={v} value={v}>{label(v)}</option>)}
                        {r.variable && !vars.includes(r.variable) && <option value={r.variable}>{r.variable} (not in config)</option>}
                      </select>
                    </td>
                    <td>
                      <select value={r.family} onChange={(e) => update(i, { family: e.target.value as Family })}
                              title={metaDefault ? `Meridian's default for ${r.parameter}: ${metaDefault}` : undefined}>
                        {FAMILIES.map((f) => <option key={f}>{f}</option>)}
                      </select>
                    </td>
                    {NUM_FIELDS.map((f) => (
                      <td key={f}>
                        <input type="number" step="any" className="num-input" disabled={!used.includes(f)}
                               value={used.includes(f) ? (r[f] ?? "") : ""}
                               onChange={(e) => update(i, { [f]: e.target.value === "" ? null : Number(e.target.value) })} />
                      </td>
                    ))}
                    <td className="small">
                      {ms && <>mean {fmt(ms.mean)} · sd {fmt(ms.sd)} </>}
                      {st && <span title="Mean and 90% interval of the distribution (truncation included)">mean {fmt(st.mean, 3)} (90%: {fmt(st.lo, 3)}–{fmt(st.hi, 3)})</span>}
                      {r.family === "lognormal" && <button className="link" onClick={() => setHelper(helper === i ? null : i)}>mean/sd…</button>}
                    </td>
                    <td className="small muted">{r.source}</td>
                    <td><input value={r.rationale} onChange={(e) => update(i, { rationale: e.target.value })} /></td>
                    <td><button className="ghost small danger" onClick={() => setRows(rows.filter((_, j) => j !== i))} title="Remove">✕</button></td>
                  </tr>,
                  helper === i && (
                    <tr key={`h${i}`} className="helper-row">
                      <td colSpan={13}><MeanSdHelper initial={ms} onApply={(v) => { update(i, v); setHelper(null); }} /></td>
                    </tr>
                  ),
                ];
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className="muted small">
        All priors of one parameter share a family. Saving replaces the config's priors, creates a new config and records your
        approval of its priors (you are the approver). To get informed priors with rationale, use Prior proposals above.
      </p>
    </Panel>
  );
}

function MeanSdHelper({ initial, onApply }: { initial: { mean: number; sd: number } | null; onApply: (v: { loc: number; scale: number }) => void }) {
  const [mean, setMean] = useState(initial ? +initial.mean.toFixed(3) : 1);
  const [sd, setSd] = useState(initial ? +initial.sd.toFixed(3) : 1);
  const ok = mean > 0 && sd > 0;
  const out = ok ? lognormalFromMeanSd(mean, sd) : null;
  return (
    <div className="row gap small">
      <span>LogNormal from</span>
      <label className="inline">mean <input type="number" step="any" className="num-input" value={mean} onChange={(e) => setMean(Number(e.target.value))} /></label>
      <label className="inline">sd <input type="number" step="any" className="num-input" value={sd} onChange={(e) => setSd(Number(e.target.value))} /></label>
      {out && <span className="mono">→ loc {out.loc.toFixed(4)}, scale {out.scale.toFixed(4)}</span>}
      <button className="primary small" disabled={!ok} onClick={() => out && onApply({ loc: +out.loc.toFixed(6), scale: +out.scale.toFixed(6) })}>Apply</button>
    </div>
  );
}
