/**
 * Scenario builder (S5): edits a list of scenario drafts (name, hypothesis, changes to the base
 * config). A draft keeps every field as form text; `toScenarios` sends only what was set, so an
 * untouched field keeps the base value. Booleans are tri-state (unchanged / true / false).
 */
import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api, type Raw, type S } from "../api/client";
import { useConfig, usePackage, usePackages } from "../lib";
import { ErrorBox } from "../ui";

type ScenarioIn = Raw["ScenarioIn"];
type ScenarioChanges = Raw["ScenarioChanges"];
type VarRole = Raw["VariableChange"]["role"];
type Tri = "" | "true" | "false";
type TimeMode = "" | "aks" | "n_knots" | "knot_list" | "spaced";
type HoldoutMode = "" | "none" | "last_n_weeks";

export interface ScenarioDraft {
  key: number;
  name: string;
  hypothesis: string;
  package_id: string;
  variables: { variable: string; role: VarRole }[];
  media_input: "" | "exposure" | "spend";
  max_lag: string;
  adstock_decay: "" | "geometric" | "binomial";
  hill_before_adstock: Tri;
  media_prior_type: "" | "roi" | "mroi" | "contribution" | "coefficient";
  organic_media_prior_type: "" | "contribution" | "coefficient";
  non_media_baseline: "" | "min" | "max";
  time_mode: TimeMode;
  n_knots: string;
  knot_list: string;
  spaced_knots: string;
  avoid_spikes: boolean;
  holdout_mode: HoldoutMode;
  holdout_weeks: string;
  prior_width: string;
  s_curve: Tri;
  roi_priors: { variable: string; lo: string; hi: string }[];
  contribution_priors: { variable: string; effect: "positive" | "negative" | "either"; pct: string }[];
}

let nextKey = 1;
export const newDraft = (): ScenarioDraft => ({
  key: nextKey++, name: "", hypothesis: "", package_id: "", variables: [],
  media_input: "", max_lag: "", adstock_decay: "", hill_before_adstock: "", media_prior_type: "", organic_media_prior_type: "", non_media_baseline: "",
  time_mode: "", n_knots: "", knot_list: "", spaced_knots: "", avoid_spikes: true,
  holdout_mode: "", holdout_weeks: "", prior_width: "", s_curve: "", roi_priors: [], contribution_priors: [],
});

const tri = (t: Tri): boolean | undefined => (t === "" ? undefined : t === "true");
const toInt = (s: string): number | undefined => (/^\s*-?\d+\s*$/.test(s) ? Number(s) : undefined);
const parseKnots = (s: string): number[] | undefined => {
  const parts = s.split(/[\s,;]+/).filter(Boolean);
  const nums = parts.map(toInt);
  return parts.length && nums.every((n): n is number => n != null && n >= 0) ? (nums as number[]) : undefined;
};

/** Drafts -> request bodies (only the fields the user set) plus per-scenario problems. */
export function toScenarios(drafts: ScenarioDraft[]): { scenarios: ScenarioIn[]; errors: string[] } {
  const errors: string[] = [];
  const scenarios = drafts.map((d, i) => {
    const label = d.name.trim() || `scenario ${i + 1}`;
    const bad = (m: string) => errors.push(`${label}: ${m}`);
    if (!d.name.trim()) bad("needs a name");
    // avoid_spikes is required by the generated request type; it only matters with spaced knots
    const c: ScenarioChanges = { avoid_spikes: d.avoid_spikes };
    if (d.package_id) c.package_id = d.package_id;
    const vars = d.variables.filter((v) => v.variable);
    if (new Set(vars.map((v) => v.variable)).size !== vars.length) bad("a variable is listed twice");
    if (vars.length) c.variables = vars;
    if (d.media_input) c.media_input = d.media_input;
    if (d.max_lag.trim()) {
      const n = toInt(d.max_lag);
      if (n == null || n < 0 || n > 52) bad("max lag must be a whole number from 0 to 52"); else c.max_lag = n;
    }
    if (d.adstock_decay) c.adstock_decay = d.adstock_decay;
    if (d.hill_before_adstock) c.hill_before_adstock = tri(d.hill_before_adstock);
    if (d.media_prior_type) c.media_prior_type = d.media_prior_type;
    if (d.organic_media_prior_type) c.organic_media_prior_type = d.organic_media_prior_type;
    if (d.non_media_baseline) c.non_media_baseline = d.non_media_baseline;
    if (d.time_mode === "aks") c.time_effect = { mode: "aks" };
    else if (d.time_mode === "n_knots") {
      const n = toInt(d.n_knots);
      if (n == null || n < 1) bad("number of knots must be 1 or more"); else c.time_effect = { mode: "n_knots", n_knots: n };
    } else if (d.time_mode === "knot_list") {
      const k = parseKnots(d.knot_list);
      if (!k) bad("knot list must be comma-separated week indexes");
      else if (new Set(k).size !== k.length) bad("knot list has duplicate knots");
      else c.time_effect = { mode: "knot_list", knot_locations: k };
    } else if (d.time_mode === "spaced") {
      const n = toInt(d.spaced_knots);
      if (n == null || n < 1) bad("spaced knots must be 1 or more"); else c.spaced_knots = n;
    }
    if (d.holdout_mode === "none") c.holdout = { mode: "none" };
    else if (d.holdout_mode === "last_n_weeks") {
      const n = toInt(d.holdout_weeks);
      if (n == null || n < 1) bad("holdout weeks must be 1 or more"); else c.holdout = { mode: "last_n_weeks", n_weeks: n };
    }
    if (d.prior_width.trim()) {
      const x = Number(d.prior_width);
      if (!Number.isFinite(x) || x <= 0 || x > 10) bad("prior width must be above 0 and at most 10"); else c.prior_width = x;
    }
    if (d.s_curve) c.s_curve = tri(d.s_curve);
    const roi: NonNullable<ScenarioChanges["roi_priors"]> = [];
    for (const r of d.roi_priors) {
      if (!r.variable) { bad("an ROI prior needs a media variable"); continue; }
      const lo = Number(r.lo), hi = Number(r.hi);
      if (!r.lo.trim() || !r.hi.trim() || !Number.isFinite(lo) || !Number.isFinite(hi) || lo <= 0 || hi <= lo) bad(`ROI prior for ${r.variable}: 5th percentile must be above 0 and below the 95th`);
      else roi.push({ variable: r.variable, lo, hi });
    }
    if (new Set(d.roi_priors.map((r) => r.variable).filter(Boolean)).size !== d.roi_priors.filter((r) => r.variable).length) bad("a variable has two ROI priors");
    if (roi.length) c.roi_priors = roi;
    const contrib: NonNullable<ScenarioChanges["contribution_priors"]> = [];
    for (const r of d.contribution_priors) {
      if (!r.variable) { bad("a contribution prior needs a variable"); continue; }
      if (!r.pct.trim()) { contrib.push({ variable: r.variable, effect: r.effect }); continue; }
      const pct = Number(r.pct);
      if (!Number.isFinite(pct) || pct < 0 || pct > 100) bad(`contribution prior for ${r.variable}: size must be from 0 to 100 %`);
      else contrib.push({ variable: r.variable, effect: r.effect, pct });
    }
    if (new Set(d.contribution_priors.map((r) => r.variable).filter(Boolean)).size !== d.contribution_priors.filter((r) => r.variable).length) bad("a variable has two contribution priors");
    if (contrib.length) c.contribution_priors = contrib;
    return { name: d.name.trim(), hypothesis: d.hypothesis.trim(), changes: c } satisfies ScenarioIn;
  });
  return { scenarios, errors };
}

const ROLE_LABEL: Record<string, string> = { media: "media", non_media: "non-media", organic_media: "organic media", control: "control", out: "out" };
const MODELABLE = new Set(["media", "non_media", "control", "organic_media", "excluded", "other"]);

export function ScenarioBuilder({ pid, baseConfigId, drafts, onChange, minCount = 0, lockMedia = false }: {
  pid: string; baseConfigId: string; drafts: ScenarioDraft[]; onChange: (d: ScenarioDraft[]) => void; minCount?: number; lockMedia?: boolean;
}) {
  const set = (key: number, patch: Partial<ScenarioDraft>) => onChange(drafts.map((d) => (d.key === key ? { ...d, ...patch } : d)));
  return (
    <div className="stack tight scenario-builder" data-testid="scenario-builder">
      {drafts.map((d, i) => (
        <ScenarioEditor key={d.key} pid={pid} baseConfigId={baseConfigId} index={i} draft={d} lockMedia={lockMedia}
                        set={(p) => set(d.key, p)}
                        onRemove={drafts.length > minCount ? () => onChange(drafts.filter((x) => x.key !== d.key)) : undefined} />
      ))}
      <div className="row gap">
        <button type="button" onClick={() => onChange([...drafts, newDraft()])} data-testid="add-scenario-row">+ Add scenario</button>
        {drafts.length === 0 && <span className="muted small">No scenarios yet.</span>}
      </div>
    </div>
  );
}

function ScenarioEditor({ pid, baseConfigId, index, draft: d, set, onRemove, lockMedia }: {
  pid: string; baseConfigId: string; index: number; draft: ScenarioDraft; set: (p: Partial<ScenarioDraft>) => void; onRemove?: () => void; lockMedia: boolean;
}) {
  const [more, setMore] = useState(
    () => !!(d.media_input || d.max_lag || d.adstock_decay || d.hill_before_adstock || d.media_prior_type || d.organic_media_prior_type || d.non_media_baseline || d.prior_width || d.s_curve),
  );
  const base = useConfig(pid, baseConfigId).data;
  const pkgs = (usePackages(pid).data ?? []).filter((p) => p.status !== "rejected" && p.status !== "draft");
  const bb = base?.body;
  const hint = (v: string | number | boolean | null | undefined) => (v == null ? "" : ` (base: ${String(v)})`);
  const selectHint = (v: string | number | boolean | null | undefined) => ({ title: v == null ? undefined : `Base config: ${String(v)}` });
  return (
    <div className="scenario-card" data-testid="scenario-card">
      <div className="row gap">
        <strong className="small">#{index + 1}</strong>
        <input className="grow" placeholder="Scenario name" value={d.name} onChange={(e) => set({ name: e.target.value })} aria-label="Scenario name" data-testid="scenario-name" />
        {onRemove && <button type="button" className="danger small" onClick={onRemove}>Remove</button>}
      </div>
      <textarea rows={2} placeholder="Hypothesis: what do you expect this change to show?" value={d.hypothesis}
                onChange={(e) => set({ hypothesis: e.target.value })} aria-label="Hypothesis" />

      <div className="form-grid">
        <label>Package{hint(bb?.package_id)}
          <select value={d.package_id} onChange={(e) => set({ package_id: e.target.value, variables: [] })} disabled={lockMedia}
                  title={lockMedia ? "Media locked: the package cannot change" : selectHint(bb?.package_id).title}>
            <option value="">unchanged</option>
            {pkgs.filter((p) => p.id !== bb?.package_id).map((p) => <option key={p.id} value={p.id}>{p.name} · {p.id}</option>)}
          </select>
        </label>
        <label>Time effect
          <select value={d.time_mode} onChange={(e) => set({ time_mode: e.target.value as TimeMode })} aria-label="Time effect">
            <option value="">unchanged{bb?.time_effect ? ` (base: ${bb.time_effect.mode})` : ""}</option>
            <option value="aks">AKS</option>
            <option value="n_knots">N knots</option>
            <option value="knot_list">knot list</option>
            <option value="spaced">spaced knots</option>
          </select>
        </label>
        <label>Holdout
          <select value={d.holdout_mode} onChange={(e) => set({ holdout_mode: e.target.value as HoldoutMode })} aria-label="Holdout">
            <option value="">unchanged{bb?.holdout ? ` (base: ${bb.holdout.mode === "none" ? "none" : `${bb.holdout.n_weeks}w`})` : ""}</option>
            <option value="none">none</option>
            <option value="last_n_weeks">last N weeks</option>
          </select>
        </label>
        {d.holdout_mode === "last_n_weeks" && (
          <label>Holdout weeks
            <input type="number" min={1} value={d.holdout_weeks} onChange={(e) => set({ holdout_weeks: e.target.value })} />
          </label>
        )}
      </div>

      <TimeEffectFields pid={pid} baseConfigId={baseConfigId} d={d} set={set} />
      <VariableRows pid={pid} baseConfig={base} d={d} set={set} lockMedia={lockMedia} />
      <PriorRows baseConfig={base} d={d} set={set} />

      <div>
        <button type="button" className="link small" onClick={() => setMore(!more)} aria-expanded={more}>
          {more ? "▾" : "▸"} Model settings, prior width, S-curve
        </button>
        {more && (
          <div className="form-grid scenario-more">
            <label>Media input
              <select value={d.media_input} onChange={(e) => set({ media_input: e.target.value as ScenarioDraft["media_input"] })} {...selectHint(bb?.media_input)}>
                <option value="">unchanged{hint(bb?.media_input)}</option><option value="exposure">exposure</option><option value="spend">spend</option>
              </select>
            </label>
            <label>Max lag
              <input type="number" min={0} max={52} value={d.max_lag} placeholder={bb ? `unchanged (${bb.max_lag})` : "unchanged"} onChange={(e) => set({ max_lag: e.target.value })} />
            </label>
            <label>Adstock decay
              <select value={d.adstock_decay} onChange={(e) => set({ adstock_decay: e.target.value as ScenarioDraft["adstock_decay"] })} {...selectHint(bb?.adstock_decay)}>
                <option value="">unchanged{hint(bb?.adstock_decay)}</option><option value="geometric">geometric</option><option value="binomial">binomial</option>
              </select>
            </label>
            <label>Hill before adstock
              <TriSelect value={d.hill_before_adstock} onChange={(v) => set({ hill_before_adstock: v })} base={bb?.hill_before_adstock} />
            </label>
            <label>Media prior type
              <select value={d.media_prior_type} onChange={(e) => set({ media_prior_type: e.target.value as ScenarioDraft["media_prior_type"] })} {...selectHint(bb?.media_prior_type)}>
                <option value="">unchanged{hint(bb?.media_prior_type)}</option>
                <option value="roi">roi</option><option value="mroi">mroi</option><option value="contribution">contribution</option><option value="coefficient">coefficient</option>
              </select>
            </label>
            <label title="Applies when the scenario has organic media variables">Organic media prior type
              <select value={d.organic_media_prior_type} data-testid="scenario-organic-prior-type"
                      onChange={(e) => set({ organic_media_prior_type: e.target.value as ScenarioDraft["organic_media_prior_type"] })} {...selectHint(bb?.organic_media_prior_type)}>
                <option value="">unchanged{hint(bb?.organic_media_prior_type)}</option>
                <option value="contribution">contribution</option><option value="coefficient">coefficient</option>
              </select>
            </label>
            <label>Non-media baseline
              <select value={d.non_media_baseline} onChange={(e) => set({ non_media_baseline: e.target.value as ScenarioDraft["non_media_baseline"] })} {...selectHint(bb?.non_media_baseline)}>
                <option value="">unchanged{hint(bb?.non_media_baseline)}</option><option value="min">min</option><option value="max">max</option>
              </select>
            </label>
            <label title="Multiplies the scale of every ROI and contribution prior (1 = unchanged)">Prior width ×
              <input type="number" step="0.1" min={0.1} max={10} value={d.prior_width} placeholder="unchanged" onChange={(e) => set({ prior_width: e.target.value })} />
            </label>
            <label>S-curve
              <TriSelect value={d.s_curve} onChange={(v) => set({ s_curve: v })} />
            </label>
            {d.s_curve === "true" && (
              <div className="warn-text small span-3">S-curves converge worse; scenario only. Do not make them the default.</div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function TriSelect({ value, onChange, base }: { value: Tri; onChange: (v: Tri) => void; base?: boolean | null }) {
  return (
    <select value={value} onChange={(e) => onChange(e.target.value as Tri)}>
      <option value="">unchanged{base == null ? "" : ` (base: ${base})`}</option>
      <option value="true">true</option>
      <option value="false">false</option>
    </select>
  );
}

function TimeEffectFields({ pid, baseConfigId, d, set }: { pid: string; baseConfigId: string; d: ScenarioDraft; set: (p: Partial<ScenarioDraft>) => void }) {
  const [info, setInfo] = useState<S["KnotSuggestion"] | null>(null);
  const holdoutWeeks = d.holdout_mode === "none" ? 0 : d.holdout_mode === "last_n_weeks" ? toInt(d.holdout_weeks) : undefined;
  const nk = toInt(d.n_knots);
  const suggest = useMutation({
    mutationFn: () => api.suggestKnots(pid, {
      config_id: baseConfigId, n_knots: nk!, avoid_spikes: d.avoid_spikes,
      ...(holdoutWeeks != null ? { holdout_weeks: holdoutWeeks } : {}),
    }),
    onSuccess: (r) => { setInfo(r); set({ knot_list: r.knot_locations.join(", ") }); },
  });
  if (d.time_mode === "n_knots") {
    return (
      <div className="row gap wrap small">
        <label className="row gap">Knots <input type="number" min={1} className="num-input" value={d.n_knots} onChange={(e) => set({ n_knots: e.target.value })} /></label>
        <span className="muted">evenly spaced by Meridian</span>
      </div>
    );
  }
  if (d.time_mode === "spaced") {
    return (
      <div className="row gap wrap small">
        <label className="row gap">Spaced knots <input type="number" min={1} className="num-input" value={d.spaced_knots} onChange={(e) => set({ spaced_knots: e.target.value })} /></label>
        <label className="check"><input type="checkbox" checked={d.avoid_spikes} onChange={(e) => set({ avoid_spikes: e.target.checked })} /> avoid spike weeks</label>
        <span className="muted">evenly over the training weeks; computed when the scenario is materialized</span>
      </div>
    );
  }
  if (d.time_mode === "knot_list") {
    return (
      <div className="stack tight small">
        <div className="row gap wrap">
          <label className="row gap grow">Knot weeks
            <input className="grow mono" placeholder="e.g. 0, 26, 52, 78, 104" value={d.knot_list} onChange={(e) => { setInfo(null); set({ knot_list: e.target.value }); }} data-testid="knot-list" />
          </label>
        </div>
        <div className="row gap wrap">
          <label className="row gap">Suggest <input type="number" min={1} className="num-input" value={d.n_knots} onChange={(e) => set({ n_knots: e.target.value })} aria-label="Number of knots to suggest" /> knots</label>
          <label className="check"><input type="checkbox" checked={d.avoid_spikes} onChange={(e) => set({ avoid_spikes: e.target.checked })} /> avoid spike weeks</label>
          <button type="button" disabled={nk == null || nk < 1 || suggest.isPending} onClick={() => suggest.mutate()} data-testid="suggest-knots"
                  title="Evenly spaced over the training weeks of the base config (uses this scenario's holdout when set)">
            {suggest.isPending ? "Suggesting…" : "Suggest knots"}
          </button>
        </div>
        {info && (
          <div className="muted" data-testid="knot-info">
            {info.knot_locations.length} knots over {info.training_weeks} of {info.n_times} weeks.{" "}
            {d.avoid_spikes
              ? info.spike_weeks.length ? <>Spike weeks avoided: {info.spike_weeks.join(", ")}.</> : "No spike weeks found."
              : "Spike weeks not avoided."}
          </div>
        )}
        <ErrorBox error={suggest.error} />
      </div>
    );
  }
  return null;
}

function VariableRows({ pid, baseConfig, d, set, lockMedia }: { pid: string; baseConfig?: S["ConfigOut"]; d: ScenarioDraft; set: (p: Partial<ScenarioDraft>) => void; lockMedia: boolean }) {
  const pkgId = d.package_id || baseConfig?.package_id;
  const dict = usePackage(pid, pkgId).data?.dictionary ?? [];
  const body = baseConfig?.body;
  const sameBase = !d.package_id || d.package_id === baseConfig?.package_id;
  /** Role in the base config (out = not in the model); only meaningful for the base package. */
  const current = (id: string): string => {
    if (!body || !sameBase) return "";
    if (body.media.includes(id)) return "media";
    if (body.non_media_treatments.includes(id)) return "non-media";
    if (body.controls.includes(id)) return "control";
    if ((body.organic_media ?? []).includes(id)) return "organic media";
    return "out";
  };
  // media locked: the base config's media channels cannot be dropped or moved
  const lockedIds = new Set(lockMedia ? body?.media ?? [] : []);
  const options = dict.filter((v) => MODELABLE.has(v.role) && !lockedIds.has(v.id));
  const used = new Set(d.variables.map((v) => v.variable));
  const dictRole = (id: string) => dict.find((x) => x.id === id)?.role;
  // organic media is a package-level role: only variables the package marks organic can take it
  const rolesFor = (id: string): VarRole[] =>
    dictRole(id) === "organic_media" ? ["organic_media", "out"] : ["media", "non_media", "control", "out"];
  const setRow = (i: number, patch: Partial<ScenarioDraft["variables"][number]>) =>
    set({ variables: d.variables.map((v, j) => (j === i ? { ...v, ...patch } : v)) });
  return (
    <div className="stack tight">
      <div className="row gap small">
        <span className="muted">Variables</span>
        <button type="button" className="small" disabled={!options.length || used.size >= options.length}
                onClick={() => set({ variables: [...d.variables, { variable: "", role: "out" }] })}>+ Variable change</button>
        {lockMedia && <span className="muted">media locked: base media channels are not offered</span>}
        {d.package_id && <span className="muted">moving to another package: variables map by id, then by driver</span>}
      </div>
      {d.variables.map((v, i) => (
        <div key={i} className="row gap small" data-testid="variable-row">
          <select className="grow" value={v.variable} onChange={(e) => {
            const roles = rolesFor(e.target.value);
            // keep the role when it still applies; an organic variable defaults to organic media
            setRow(i, { variable: e.target.value, role: !roles.includes(v.role) || dictRole(e.target.value) === "organic_media" ? roles[0] : v.role });
          }} aria-label="Variable">
            <option value="">choose variable…</option>
            {options.filter((o) => o.id === v.variable || !used.has(o.id)).map((o) => (
              <option key={o.id} value={o.id}>{o.name} ({o.id}){current(o.id) ? ` · now ${current(o.id)}` : ` · ${o.role}`}</option>
            ))}
          </select>
          <span className="muted">→</span>
          <select value={v.role} onChange={(e) => setRow(i, { role: e.target.value as VarRole })} aria-label="New role">
            {rolesFor(v.variable).map((r) => <option key={r} value={r}>{ROLE_LABEL[r]}</option>)}
          </select>
          <button type="button" className="ghost small" aria-label="Remove variable change"
                  onClick={() => set({ variables: d.variables.filter((_, j) => j !== i) })}>✕</button>
        </div>
      ))}
    </div>
  );
}

function PriorRows({ baseConfig, d, set }: { baseConfig?: S["ConfigOut"]; d: ScenarioDraft; set: (p: Partial<ScenarioDraft>) => void }) {
  const media = baseConfig?.body.media ?? [];
  const nonMedia = baseConfig?.body.non_media_treatments ?? [];
  // organic media (base config, or added by this scenario) take contribution priors too, always positive
  const organic = [...new Set([...(baseConfig?.body.organic_media ?? []),
    ...d.variables.filter((v) => v.role === "organic_media" && v.variable).map((v) => v.variable)])];
  const candidates = [...nonMedia, ...organic];
  const setRoi = (i: number, patch: Partial<ScenarioDraft["roi_priors"][number]>) =>
    set({ roi_priors: d.roi_priors.map((r, j) => (j === i ? { ...r, ...patch } : r)) });
  const setContrib = (i: number, patch: Partial<ScenarioDraft["contribution_priors"][number]>) =>
    set({ contribution_priors: d.contribution_priors.map((r, j) => (j === i ? { ...r, ...patch } : r)) });
  const roiUsed = new Set(d.roi_priors.map((r) => r.variable));
  const contribUsed = new Set(d.contribution_priors.map((r) => r.variable));
  const roiBad = (r: ScenarioDraft["roi_priors"][number]) => {
    const lo = Number(r.lo), hi = Number(r.hi);
    return !r.lo.trim() || !r.hi.trim() || !Number.isFinite(lo) || !Number.isFinite(hi) || lo <= 0 || hi <= lo;
  };
  return (
    <div className="stack tight" data-testid="prior-rows">
      <div className="row gap small">
        <span className="muted">Priors</span>
        <button type="button" className="small" disabled={!media.length || roiUsed.size >= media.length} data-testid="add-roi-prior"
                onClick={() => set({ roi_priors: [...d.roi_priors, { variable: "", lo: "", hi: "" }] })}>+ ROI prior</button>
        <button type="button" className="small" disabled={!candidates.length || contribUsed.size >= candidates.length} data-testid="add-contribution-prior"
                onClick={() => set({ contribution_priors: [...d.contribution_priors, { variable: "", effect: "positive", pct: "" }] })}>+ contribution prior</button>
        <span className="muted">ROI as a 90% interval; contribution size in % of total outcome</span>
      </div>
      {d.roi_priors.map((r, i) => (
        <div key={i} className="row gap wrap small" data-testid="roi-prior-row">
          <select className="grow" value={r.variable} onChange={(e) => setRoi(i, { variable: e.target.value })} aria-label="ROI prior media variable">
            <option value="">choose media channel…</option>
            {media.filter((m) => m === r.variable || !roiUsed.has(m)).map((m) => <option key={m} value={m}>{m}</option>)}
          </select>
          <label className="row gap">ROI 5th pct <input type="number" step="any" min={0} className="num-input" value={r.lo} onChange={(e) => setRoi(i, { lo: e.target.value })} /></label>
          <label className="row gap">95th pct <input type="number" step="any" min={0} className="num-input" value={r.hi} onChange={(e) => setRoi(i, { hi: e.target.value })} /></label>
          {r.variable && roiBad(r) && (r.lo || r.hi) && <span className="warn-text">needs 0 &lt; 5th &lt; 95th</span>}
          <button type="button" className="ghost small" aria-label="Remove ROI prior"
                  onClick={() => set({ roi_priors: d.roi_priors.filter((_, j) => j !== i) })}>✕</button>
        </div>
      ))}
      {d.contribution_priors.map((r, i) => {
        const pct = Number(r.pct);
        const isOrganic = organic.includes(r.variable);
        const pctBad = !!r.pct.trim() && (!Number.isFinite(pct) || pct < 0 || pct > 100);
        return (
          <div key={i} className="row gap wrap small" data-testid="contribution-prior-row">
            <select className="grow" value={r.variable} onChange={(e) => setContrib(i, { variable: e.target.value, ...(organic.includes(e.target.value) ? { effect: "positive" as const } : {}) })} aria-label="Contribution prior variable">
              <option value="">choose non-media or organic variable…</option>
              {candidates.filter((m) => m === r.variable || !contribUsed.has(m)).map((m) => <option key={m} value={m}>{m}{organic.includes(m) ? " (organic)" : ""}</option>)}
            </select>
            <select value={isOrganic ? "positive" : r.effect} disabled={isOrganic} onChange={(e) => setContrib(i, { effect: e.target.value as typeof r.effect })} aria-label="Effect">
              <option value="positive">positive</option><option value="negative">negative</option><option value="either">either</option>
            </select>
            {isOrganic && <span className="muted" data-testid="organic-effect-hint">organic media effects are always positive</span>}
            <label className="row gap">size % <input type="number" step="any" min={0} max={100} className="num-input" value={r.pct} placeholder="optional" onChange={(e) => setContrib(i, { pct: e.target.value })} /></label>
            {pctBad && <span className="warn-text">0 to 100</span>}
            <button type="button" className="ghost small" aria-label="Remove contribution prior"
                    onClick={() => set({ contribution_priors: d.contribution_priors.filter((_, j) => j !== i) })}>✕</button>
          </div>
        );
      })}
    </div>
  );
}
