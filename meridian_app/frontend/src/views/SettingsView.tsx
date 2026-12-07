/** Settings (global): company default expectations, channel-type vocabulary, prior envelope. */
import { useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { toExpectation, type Exp } from "../expectations";
import { fmtTime, useCompanyDefaults, useDocumentTitle, usePublicSourceCatalog } from "../lib";
import { ErrorBox } from "../ui";
import { Card, Fieldset, useDensity, useSystemScheme, useTheme, type Density, type Theme } from "../components";
import { ExpectationList, targetOptions } from "./ExpectationEditor";
import { AppHeader, MainRegion } from "./shell/AppHeader";

type Defaults = S["CompanyDefaults"];
interface Local { exps: { key: string; e: Exp }[]; types: S["ChannelTypeDef"][]; envelope: S["PriorEnvelope"]; disabled: string[] }

let seq = 0;
const nextKey = () => `x${++seq}`;
const toLocal = (d: Defaults): Local => ({
  exps: d.expectations.map((e) => ({ key: nextKey(), e: toExpectation(e) })),
  types: d.channel_types.map((t) => ({ ...t })),
  envelope: { ...d.envelope },
  disabled: [...(d.disabled_sources ?? [])],
});
// Fields this page doesn't edit (e.g. disabled_sources) are kept from the loaded copy.
const toDefaults = (l: Local, from: Defaults, updated_at: string | null): Defaults => ({
  ...from, expectations: l.exps.map((x) => x.e), channel_types: l.types, envelope: l.envelope, disabled_sources: l.disabled, updated_at,
});

export function SettingsView() {
  useDocumentTitle("Settings");
  const qc = useQueryClient();
  const q = useCompanyDefaults();
  const catalog = usePublicSourceCatalog(); // the allowlisted public data sources (list_public_source_catalog)
  const publicSources = (catalog.data ?? []).map((s) => ({ id: s.id, title: s.title, detail: `${s.domain}: ${s.description}` }));
  const [local, setLocal] = useState<{ from: Defaults; l: Local } | null>(null);
  // Start from the server copy (memoized: row keys must stay stable); keep local edits until saved or reset.
  const fresh = useMemo(() => (q.data ? { from: q.data, l: toLocal(q.data) } : null), [q.data]);
  const cur = local && (local.from === q.data || dirtyOf(local)) ? local : fresh;
  const dirty = !!cur && dirtyOf(cur);
  const set = (patch: Partial<Local>) => cur && setLocal({ from: cur.from, l: { ...cur.l, ...patch } });

  const save = useMutation({
    mutationFn: () => api.saveCompanyDefaults(toDefaults(cur!.l, cur!.from, cur!.from.updated_at)),
    onSuccess: (out) => { qc.setQueryData(["company-defaults"], out); setLocal(null); },
  });
  const options = useMemo(() => targetOptions(null, cur?.l.types), [cur?.l.types]);
  const typeIds = cur?.l.types.map((t) => t.id.trim()) ?? [];
  const typeProblems = [
    typeIds.some((x) => !x) && "every channel type needs an id",
    new Set(typeIds).size !== typeIds.length && "channel type ids must be unique",
  ].filter(Boolean) as string[];
  const env = cur?.l.envelope;
  const envProblems = env ? [
    !(env.mean_pct > 0) && "mean change must be > 0%",
    !(env.sd_ratio_min > 0 && env.sd_ratio_min <= 1) && "min sd ratio must be in (0, 1]",
    !(env.sd_ratio_max >= 1) && "max sd ratio must be ≥ 1",
  ].filter(Boolean) as string[] : [];

  return (
    <div className="app">
      <AppHeader crumbs={[{ label: "Projects", href: "#/" }, { label: "Settings", href: "#/settings", current: true }]} />
      <MainRegion className="page-main" testid="settings-view">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Settings</h1>
        <Appearance />
        <Card title="Company defaults" actions={<>
          {dirty && <span className="warn-text small">unsaved changes</span>}
          <button onClick={() => setLocal(null)} disabled={!dirty || save.isPending}>Reset</button>
          <button className="primary" onClick={() => save.mutate()} disabled={!dirty || save.isPending || typeProblems.length > 0 || envProblems.length > 0}>Save</button>
        </>}>
          <p className="small">Copied into new projects; existing projects keep their copy (Brief → Restore company defaults adds missing ones).</p>
          {cur?.from.updated_at && <div className="small muted">Last saved {fmtTime(cur.from.updated_at)}</div>}
          {!cur?.from.updated_at && q.data && <div className="small muted">Built-in defaults (never saved).</div>}
          <ErrorBox error={q.error || save.error} />
          {q.isPending && <div className="muted small">Loading…</div>}
        </Card>
        {cur && (
          <>
            <Card title={`Default expectations (${cur.l.exps.length})`}>
              <ExpectationList
                rows={cur.l.exps} options={options} fixedSource="company_default"
                save={(key, e) => set({ exps: key == null ? [...cur.l.exps, { key: nextKey(), e }] : cur.l.exps.map((x) => (x.key === key ? { ...x, e } : x)) })}
                remove={(key) => set({ exps: cur.l.exps.filter((x) => x.key !== key) })}
                emptyText="No default expectations."
              />
              <p className="muted small">Targets here can't be project variables; use drivers, channel types, groups or all media. Edits apply when you Save.</p>
            </Card>
            <Card title={`Channel types (${cur.l.types.length})`} actions={
              <button onClick={() => set({ types: [...cur.l.types, { id: "", label: "", description: "" }] })}>Add type</button>
            }>
              <table className="grid dense" data-testid="channel-types">
                <thead><tr><th>Id</th><th>Label</th><th>Description</th><th /></tr></thead>
                <tbody>
                  {cur.l.types.map((t, i) => {
                    const upd = (patch: Partial<S["ChannelTypeDef"]>) => set({ types: cur.l.types.map((x, j) => (j === i ? { ...x, ...patch } : x)) });
                    return (
                      <tr key={i}>
                        <td><input className="mono" value={t.id} placeholder="e.g. linear_tv" onChange={(e) => upd({ id: e.target.value })} /></td>
                        <td><input value={t.label} placeholder="e.g. Linear TV" onChange={(e) => upd({ label: e.target.value })} /></td>
                        <td style={{ width: "50%" }}><input style={{ width: "100%" }} value={t.description} onChange={(e) => upd({ description: e.target.value })} /></td>
                        <td><button className="ghost small danger" title="Remove" onClick={() => set({ types: cur.l.types.filter((_, j) => j !== i) })}>✕</button></td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              {typeProblems.length > 0 && <div className="small warn-text">⚠ {typeProblems.join("; ")}</div>}
              <p className="muted small">The vocabulary for the Brief tab's taxonomy. Removing a type doesn't change existing overrides.</p>
            </Card>
            <Card title="Prior envelope">
              <div className="form-grid">
                <EnvField label="Max change of the natural mean (% of the approved mean)" value={cur.l.envelope.mean_pct}
                          onChange={(v) => set({ envelope: { ...cur.l.envelope, mean_pct: v } })} />
                <EnvField label="Min sd ratio (new / approved, ≤ 1)" value={cur.l.envelope.sd_ratio_min}
                          onChange={(v) => set({ envelope: { ...cur.l.envelope, sd_ratio_min: v } })} />
                <EnvField label="Max sd ratio (new / approved, ≥ 1)" value={cur.l.envelope.sd_ratio_max}
                          onChange={(v) => set({ envelope: { ...cur.l.envelope, sd_ratio_max: v } })} />
              </div>
              {envProblems.length > 0 && <div className="small warn-text">⚠ {envProblems.join("; ")}</div>}
              <p className="muted small">
                How far the co-pilot may move approved priors without asking. Changes outside it (or a different family, new
                truncation bounds, added or removed priors) need your approval on a card.
              </p>
            </Card>
            <Card title="Public data sources" testid="public-sources-settings">
              <ErrorBox error={catalog.error} />
              <div className="stack tight">
                {[...publicSources, ...cur.l.disabled.filter((id) => catalog.isSuccess && !publicSources.some((p) => p.id === id)).map((id) => ({ id, title: id, detail: "unknown source" }))].map((src) => {
                  const off = cur.l.disabled.includes(src.id);
                  return (
                    <label key={src.id} className="check" data-testid={`disable-source-${src.id}`}>
                      <input type="checkbox" checked={off}
                             onChange={() => set({ disabled: off ? cur.l.disabled.filter((x) => x !== src.id) : [...cur.l.disabled, src.id] })} />
                      <span><b>{src.title}</b> <span className="muted small">{src.detail}</span></span>
                      {off && <span className="badge warn">disabled</span>}
                    </label>
                  );
                })}
              </div>
              <p className="muted small">
                Tick a source to switch it off for every project: fetches from it are refused, for you and for the agents. Unticked sources
                still ask for approval the first time a project uses them. A request carries only a series id (or station ids or coordinates) and dates, never project data. Open-Meteo is off by default: its free API is for non-commercial use only.
              </p>
            </Card>
          </>
        )}
      </MainRegion>
    </div>
  );
}

const canon = (d: Defaults) => JSON.stringify({ e: d.expectations.map(toExpectation), t: d.channel_types, v: d.envelope, s: [...(d.disabled_sources ?? [])].sort() });

function dirtyOf(x: { from: Defaults; l: Local }): boolean {
  return canon(toDefaults(x.l, x.from, null)) !== canon(x.from);
}

function EnvField({ label, value, onChange }: { label: string; value: number; onChange: (v: number) => void }) {
  return (
    <label className="span-2">{label}
      <input type="number" step="any" className="num-input" value={Number.isFinite(value) ? value : ""} onChange={(e) => onChange(e.target.value === "" ? NaN : Number(e.target.value))} />
    </label>
  );
}

/** This browser's display preferences (kept in localStorage, not on the server). */
function Appearance() {
  const [theme, setTheme] = useTheme();
  const [density, setDensity] = useDensity();
  const system = useSystemScheme();
  const themes: { id: Theme; label: string }[] = [
    { id: "system", label: `Same as this computer (now ${system})` },
    { id: "light", label: "Light" },
    { id: "dark", label: "Dark" },
  ];
  const densities: { id: Density; label: string; hint: string }[] = [
    { id: "comfortable", label: "Comfortable", hint: "more space, easier to scan" },
    { id: "compact", label: "Compact", hint: "smaller text and rows, more on screen" },
  ];
  return (
    <Card title="Appearance" testid="appearance">
      <p className="ui-muted settings-note">These apply to this browser only.</p>
      <div className="settings-choices">
        <Fieldset legend="Theme" testid="theme-choice">
          {themes.map((t) => (
            <label key={t.id} className="ui-check">
              <input type="radio" name="theme" value={t.id} checked={theme === t.id} onChange={() => setTheme(t.id)} data-testid={`theme-${t.id}`} />
              {t.label}
            </label>
          ))}
        </Fieldset>
        <Fieldset legend="Density" testid="density-choice">
          {densities.map((d) => (
            <label key={d.id} className="ui-check">
              <input type="radio" name="density" value={d.id} checked={density === d.id} onChange={() => setDensity(d.id)} data-testid={`density-${d.id}`} />
              {d.label} <span className="ui-muted">({d.hint})</span>
            </label>
          ))}
        </Fieldset>
      </div>
    </Card>
  );
}
