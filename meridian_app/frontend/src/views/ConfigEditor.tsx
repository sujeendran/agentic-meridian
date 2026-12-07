import { useEffect, useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type Raw, type S } from "../api/client";
import { navigate, useMeta } from "../lib";
import { ErrorBox, Panel } from "../ui";

type Cfg = S["ModelConfig"];
type Changes = Raw["ConfigChanges"];
type Var = S["VariableDef"];

/** ConfigChanges keys: every top-level ModelConfig field except priors/package_id (and name, sent separately). */
const CHANGE_KEYS: (keyof Changes)[] = [
  "kpi", "kpi_type", "revenue_per_kpi", "media", "media_input", "non_media_treatments", "controls", "organic_media",
  "media_prior_type", "non_media_treatments_prior_type", "organic_media_prior_type", "non_media_baseline", "time_effect", "max_lag",
  "adstock_decay", "hill_before_adstock", "holdout", "sampler", "seed", "notes",
];

type Presets = Record<string, Partial<S["Sampler"]>>;

/** The preset (core/config.py PRESETS, via get_meta) these sampler settings match, else "custom". */
function presetOf(s: S["Sampler"], presets: Presets): string {
  for (const [name, p] of Object.entries(presets))
    if (Object.entries(p).every(([k, v]) => s[k as keyof S["Sampler"]] === v)) return name;
  return "custom";
}

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

export function ConfigEditor({ pid, config, dictionary, knots }: {
  pid: string; config: S["ConfigOut"]; dictionary: Var[]; knots?: number[];
}) {
  const qc = useQueryClient();
  const presets: Presets = useMeta().data?.presets ?? {};
  const [draft, setDraft] = useState<Cfg>(config.body);
  const [name, setName] = useState(config.name);
  useEffect(() => { setDraft(config.body); setName(config.name); }, [config.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const changes = useMemo(() => {
    const out: Changes = {};
    for (const k of CHANGE_KEYS) if (!same(draft[k as keyof Cfg], config.body[k as keyof Cfg])) (out as Record<string, unknown>)[k] = draft[k as keyof Cfg];
    return out;
  }, [draft, config.body]);
  const dirty = Object.keys(changes).length > 0 || name !== config.name;

  const save = useMutation({
    mutationFn: () => api.updateConfig(pid, { config_id: config.id, name: name !== config.name ? name : null, changes }),
    onSuccess: (c) => {
      qc.invalidateQueries({ queryKey: ["configs", pid] });
      navigate({ pid, tab: "model", item: c.id, q: { tab: "settings" } });
    },
  });

  const byRole = useMemo(() => {
    const m: Record<string, Var[]> = {};
    for (const v of dictionary) (m[v.role] ??= []).push(v);
    return m;
  }, [dictionary]);

  const set = <K extends keyof Cfg>(k: K, v: Cfg[K]) => setDraft((d) => ({ ...d, [k]: v }));
  const num = (s: string) => (s === "" ? null : Number(s));

  return (
    <Panel title="Config settings" actions={<>
      {dirty && <span className="warn-text small">unsaved changes</span>}
      <button onClick={() => { setDraft(config.body); setName(config.name); }} disabled={!dirty}>Reset</button>
      <button className="primary" onClick={() => save.mutate()} disabled={!dirty || save.isPending}>Save as new config</button>
    </>}>
      <ErrorBox error={save.error} />
      <div className="form-grid">
        <label>Name<input value={name} onChange={(e) => setName(e.target.value)} /></label>
        <label>KPI
          <select value={draft.kpi} onChange={(e) => set("kpi", e.target.value)}>
            {(byRole.kpi ?? [{ id: draft.kpi, name: draft.kpi } as Var]).map((v) => <option key={v.id} value={v.id}>{v.name}</option>)}
          </select>
        </label>
        <label>KPI type
          <select value={draft.kpi_type} onChange={(e) => {
            const t = e.target.value as Cfg["kpi_type"];
            setDraft((d) => ({ ...d, kpi_type: t, revenue_per_kpi: t === "revenue" ? null : d.revenue_per_kpi }));
          }}>
            <option value="non_revenue">non_revenue</option><option value="revenue">revenue</option>
          </select>
        </label>
        <label>Revenue per KPI
          <select value={draft.revenue_per_kpi ?? ""} disabled={draft.kpi_type === "revenue"}
                  onChange={(e) => set("revenue_per_kpi", e.target.value || null)}>
            <option value="">none</option>
            {(byRole.revenue_per_kpi ?? []).map((v) => <option key={v.id} value={v.id}>{v.name}</option>)}
          </select>
        </label>
        <label>Media input
          <select value={draft.media_input} onChange={(e) => set("media_input", e.target.value as Cfg["media_input"])}>
            <option value="exposure">exposure</option><option value="spend">spend</option>
          </select>
        </label>
        <label>Media prior type
          <select value={draft.media_prior_type} onChange={(e) => set("media_prior_type", e.target.value as Cfg["media_prior_type"])}>
            {["roi", "mroi", "contribution", "coefficient"].map((x) => <option key={x}>{x}</option>)}
          </select>
        </label>
        <label>Non-media prior type
          <select value={draft.non_media_treatments_prior_type} onChange={(e) => set("non_media_treatments_prior_type", e.target.value as Cfg["non_media_treatments_prior_type"])}>
            {["contribution", "coefficient"].map((x) => <option key={x}>{x}</option>)}
          </select>
        </label>
        <label>Organic media prior type
          <select value={draft.organic_media_prior_type} data-testid="organic-prior-type"
                  onChange={(e) => set("organic_media_prior_type", e.target.value as Cfg["organic_media_prior_type"])}
                  title="contribution: a share of the outcome (default). coefficient: the raw effect size.">
            {["contribution", "coefficient"].map((x) => <option key={x}>{x}</option>)}
          </select>
        </label>
        <label>Non-media baseline
          <select value={draft.non_media_baseline} onChange={(e) => set("non_media_baseline", e.target.value as Cfg["non_media_baseline"])}>
            <option>min</option><option>max</option>
          </select>
        </label>
        <label>Time effect
          <select value={draft.time_effect.mode} onChange={(e) => set("time_effect", { ...draft.time_effect, mode: e.target.value as S["TimeEffect"]["mode"] })}>
            <option value="aks">AKS (automatic knots)</option><option value="n_knots">n knots</option><option value="knot_list">knot list</option>
          </select>
        </label>
        {draft.time_effect.mode === "n_knots" && (
          <label>Knots
            <input type="number" min={1} value={draft.time_effect.n_knots ?? ""}
                   onChange={(e) => set("time_effect", { ...draft.time_effect, n_knots: num(e.target.value) })} />
          </label>
        )}
        {draft.time_effect.mode === "knot_list" && (
          <label className="span-2">Knot locations (week index)
            <div className="row gap">
              <input className="grow mono" value={(draft.time_effect.knot_locations ?? []).join(", ")}
                     onChange={(e) => set("time_effect", { ...draft.time_effect,
                       knot_locations: e.target.value.split(/[\s,]+/).filter(Boolean).map(Number).filter((n) => Number.isFinite(n)) })} />
              {!!knots?.length && <button type="button" onClick={() => set("time_effect", { ...draft.time_effect, knot_locations: knots })}>Use stage-0 AKS knots</button>}
            </div>
          </label>
        )}
        <label>Max lag<input type="number" min={0} value={draft.max_lag} onChange={(e) => set("max_lag", Number(e.target.value))} /></label>
        <label>Adstock decay
          <select value={draft.adstock_decay} onChange={(e) => set("adstock_decay", e.target.value as Cfg["adstock_decay"])}>
            <option>geometric</option><option>binomial</option>
          </select>
        </label>
        <label className="check"><input type="checkbox" checked={draft.hill_before_adstock} onChange={(e) => set("hill_before_adstock", e.target.checked)} /> Hill before adstock</label>
        <label>Holdout
          <select value={draft.holdout.mode} onChange={(e) => {
            const mode = e.target.value as S["Holdout"]["mode"];
            set("holdout", { mode, n_weeks: mode === "none" ? null : draft.holdout.n_weeks ?? 13 });
          }}>
            <option value="none">none</option><option value="last_n_weeks">last n weeks</option>
          </select>
        </label>
        {draft.holdout.mode === "last_n_weeks" && (
          <label>Holdout weeks<input type="number" min={1} value={draft.holdout.n_weeks ?? ""} onChange={(e) => set("holdout", { ...draft.holdout, n_weeks: num(e.target.value) })} /></label>
        )}
        <label>Sampler preset
          <select value={presetOf(draft.sampler, presets)} onChange={(e) => {
            const p = presets[e.target.value];
            if (p) set("sampler", { ...draft.sampler, ...p });
          }}>
            {Object.keys(presets).map((name) => <option key={name} value={name}>{name}</option>)}
            <option value="custom">custom</option>
          </select>
        </label>
        {(["n_chains", "n_adapt", "n_burnin", "n_keep", "n_prior_draws", "max_tree_depth"] as const).map((k) => (
          <label key={k} className="small-label">{k}
            <input type="number" min={k === "n_burnin" ? 0 : 1} value={draft.sampler[k] ?? ""}
                   onChange={(e) => set("sampler", { ...draft.sampler, [k]: Number(e.target.value) })} />
          </label>
        ))}
        <label>Seed<input type="number" value={draft.seed} onChange={(e) => set("seed", Number(e.target.value))} /></label>
        <label className="span-3">Notes<textarea rows={2} value={draft.notes} onChange={(e) => set("notes", e.target.value)} /></label>
      </div>
      <p className="muted small">Fit quick / Fit full replace chains, adapt, burn-in and keep with that preset; Fit custom uses these values as saved.</p>
      <RoleChecks title="Media" vars={byRole.media ?? []} value={draft.media} onChange={(v) => set("media", v)} />
      <RoleChecks title="Non-media treatments" vars={byRole.non_media ?? []} value={draft.non_media_treatments} onChange={(v) => set("non_media_treatments", v)} />
      <RoleChecks title="Organic media" testid="organic-media" vars={byRole.organic_media ?? []} value={draft.organic_media ?? []} onChange={(v) => set("organic_media", v)}
                  hint="Media without spend (synergy terms, competitor activity, PR, owned channels). They get carry-over and saturation like paid media, but no ROAS, curves or optimization."
                  empty="None in this package. To add one, set a variable's role to organic media in the import wizard (or ask the data-prep agent) and build a new package version." />
      <RoleChecks title="Controls" vars={byRole.control ?? []} value={draft.controls} onChange={(v) => set("controls", v)} />
    </Panel>
  );
}

function RoleChecks({ title, vars, value, onChange, hint, testid, empty }: {
  title: string; vars: Var[]; value: string[]; onChange: (v: string[]) => void; hint?: string; testid?: string;
  /** shown when the package has no variable with this role */
  empty?: string;
}) {
  const on = new Set(value);
  // Variables the config references but the dictionary role list lacks still show (so they can be unticked).
  const extra = value.filter((id) => !vars.some((v) => v.id === id)).map((id) => ({ id, name: id, role: "?" }) as unknown as Var);
  const all = [...vars, ...extra];
  const groups = useMemo(() => {
    const g = new Map<string, Var[]>();
    for (const v of all) {
      const key = v.driver || v.channel_type || "";
      g.set(key, [...(g.get(key) ?? []), v]);
    }
    // Only multi-variable groups (e.g. a driver's FY23/FY24 pair) get a heading.
    const multi = [...g.entries()].filter(([, vs]) => vs.length > 1);
    const singles = [...g.values()].filter((vs) => vs.length === 1).flat();
    return singles.length ? [["", singles] as [string, Var[]], ...multi] : multi;
  }, [all]);
  const toggle = (id: string) => onChange(on.has(id) ? value.filter((x) => x !== id) : [...value, id]);
  return (
    <fieldset className="role-checks" data-testid={testid}>
      <legend>
        {title} <span className="muted">{value.length}/{all.length}</span>
        <button type="button" className="link" onClick={() => onChange(all.map((v) => v.id))}>all</button>
        <button type="button" className="link" onClick={() => onChange([])}>none</button>
      </legend>
      {hint && <div className="muted small">{hint}</div>}
      {all.length === 0 && <span className="muted small">{empty ?? "No variables with this role in the package."}</span>}
      {groups.map(([group, vs]) => (
        <div key={group} className="check-group">
          {group && <div className="check-group-head small muted">{group}</div>}
          <div className="check-grid">
            {vs.map((v) => (
              <label key={v.id} className="check" title={`${v.id}${v.unit ? ` · ${v.unit}` : ""}`}>
                <input type="checkbox" checked={on.has(v.id)} onChange={() => toggle(v.id)} />
                <span>{v.name}</span>{v.period && <span className="muted small"> {v.period}</span>}
              </label>
            ))}
          </div>
        </div>
      ))}
    </fieldset>
  );
}
