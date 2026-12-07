/**
 * Expectation editor and list, shared by the Brief view (project expectations, saved per row)
 * and the Settings page (company defaults, edited as a local copy).
 */
import { useState, type ReactNode } from "react";
import { useMutation } from "@tanstack/react-query";
import type { S } from "../api/client";
import {
  blankExpectation, boundsText, describe, EXP_TYPES, GROUP_LABEL, GROUPS, issues, KIND_LABEL, needsTarget, normalize,
  SOURCE_LABEL, SOURCES, TARGET_KINDS, targetText, TYPE_LABEL, type Exp, type TargetKind,
} from "../expectations";
import { Badge, Empty, ErrorBox } from "../ui";

export interface TargetOptions {
  variables: { id: string; name: string; role: string; channel_type?: string | null }[];
  drivers: { id: string; roles: string[] }[];
  channelTypes: { id: string; label: string }[];
}

/** Target pickers from the project's taxonomy (variables, drivers) and the channel-type vocabulary. */
export function targetOptions(tax?: S["TaxonomyOut"] | null, channelTypes?: S["ChannelTypeDef"][]): TargetOptions {
  const rows = tax?.rows ?? [];
  const drivers = new Map<string, Set<string>>();
  for (const r of rows) {
    if (!r.driver) continue;
    if (!drivers.has(r.driver)) drivers.set(r.driver, new Set());
    drivers.get(r.driver)!.add(r.role);
  }
  return {
    variables: rows.map((r) => ({ id: r.variable, name: r.name, role: r.role, channel_type: r.channel_type })),
    drivers: [...drivers].map(([id, roles]) => ({ id, roles: [...roles] })).sort((a, b) => a.id.localeCompare(b.id)),
    channelTypes: (channelTypes ?? tax?.channel_types ?? []).map((t) => ({ id: t.id, label: t.label })),
  };
}

/** Variable roles each type's targets come from. */
const ROLES: Record<Exp["type"], string[]> = {
  roas_range: ["media"], roas_order: ["media"], mroas_floor: ["media"], contribution_band: ["media", "non_media"],
  coef_sign: ["non_media", "control"], fit_target: [], convergence_target: [],
};

const OTHER = "\u0000other";

/** Select from the project's variables / drivers / types, with a free-text fallback. */
function TargetPicker({ kind, value, onChange, options, roles, label }: {
  kind: TargetKind; value: string | null; onChange: (v: string | null) => void; options: TargetOptions; roles: string[]; label: string;
}) {
  const [free, setFree] = useState(false);
  if (kind === "group") {
    return (
      <select aria-label={label} value={value ?? ""} onChange={(e) => onChange(e.target.value || null)}>
        <option value="" disabled>pick…</option>
        {GROUPS.map((g) => <option key={g} value={g}>{GROUP_LABEL[g]}</option>)}
      </select>
    );
  }
  const inRole = (r: string) => roles.length === 0 || roles.includes(r);
  let opts: { id: string; label: string }[] = [];
  if (kind === "variable") opts = options.variables.filter((v) => inRole(v.role)).map((v) => ({ id: v.id, label: v.name === v.id ? v.id : `${v.name} · ${v.id}` }));
  else if (kind === "driver") opts = options.drivers.filter((d) => d.roles.some(inRole)).map((d) => ({ id: d.id, label: d.id }));
  else if (kind === "channel_type") {
    opts = options.channelTypes.map((t) => {
      const n = options.variables.filter((v) => inRole(v.role) && v.channel_type === t.id).length;
      return { id: t.id, label: `${t.label} (${t.id})${n ? ` · ${n} var${n > 1 ? "s" : ""}` : ""}` };
    });
  }
  if (free || opts.length === 0) {
    return (
      <span className="row gap">
        <input className="grow" aria-label={label} value={value ?? ""} placeholder={kind === "variable" ? "variable id" : kind === "driver" ? "driver" : "channel type id"}
               onChange={(e) => onChange(e.target.value || null)} />
        {opts.length > 0 && <button type="button" className="link small" onClick={() => setFree(false)}>list</button>}
      </span>
    );
  }
  const known = opts.some((o) => o.id === value);
  return (
    <select aria-label={label} value={value ?? ""} onChange={(e) => (e.target.value === OTHER ? setFree(true) : onChange(e.target.value || null))}>
      <option value="">pick…</option>
      {!known && value && <option value={value}>{value} (not in data)</option>}
      {opts.map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
      <option value={OTHER}>other (type it)…</option>
    </select>
  );
}

const numIn = (v: string) => (v === "" ? null : Number(v));

function NumField({ label, value, onChange, step = "any" }: { label: ReactNode; value: number | null; onChange: (v: number | null) => void; step?: string }) {
  return (
    <label>{label}
      <input type="number" step={step} className="num-input" value={value ?? ""} onChange={(e) => onChange(numIn(e.target.value))} />
    </label>
  );
}

export function ExpectationEditor({ initial, options, fixedSource, onSave, onCancel, pending, error, saveLabel = "Save" }: {
  initial: Exp; options: TargetOptions; fixedSource?: Exp["source"]; onSave: (e: Exp) => void; onCancel: () => void;
  pending?: boolean; error?: unknown; saveLabel?: string;
}) {
  const [e, setE] = useState<Exp>(initial);
  const set = (patch: Partial<Exp>) => setE((x) => ({ ...x, ...patch }));
  const out = normalize(fixedSource ? { ...e, source: fixedSource } : e);
  const problems = issues(out);
  const kinds = TARGET_KINDS[e.type];
  const roles = ROLES[e.type];
  const setType = (t: Exp["type"]) => setE((x) => normalize({
    ...x, type: t, sign: x.sign ?? (t === "coef_sign" ? "positive" : null), metric: x.metric ?? (t === "fit_target" ? "r2" : null),
  }));
  const pct = e.type === "contribution_band" || (e.type === "fit_target" && e.metric !== "r2");
  return (
    <form className="group-edit" data-testid="expectation-editor"
          onSubmit={(ev) => { ev.preventDefault(); if (!problems.length) onSave(out); }}>
      <div className="form-grid">
        <label>Type
          <select value={e.type} onChange={(ev) => setType(ev.target.value as Exp["type"])}>
            {EXP_TYPES.map((t) => <option key={t.id} value={t.id}>{t.label}</option>)}
          </select>
        </label>
        {kinds.length > 1 && (
          <label>Target kind
            <select value={e.target_kind} onChange={(ev) => set({ target_kind: ev.target.value as TargetKind, target: null })}>
              {kinds.map((k) => <option key={k} value={k}>{KIND_LABEL[k]}</option>)}
            </select>
          </label>
        )}
        {needsTarget(out.target_kind) && (
          <label className={e.type === "roas_order" ? "" : "span-2"}>{e.type === "roas_order" ? "Higher ROAS" : "Target"}
            <TargetPicker key={out.target_kind} kind={out.target_kind} value={e.target ?? null} onChange={(v) => set({ target: v })}
                          options={options} roles={roles} label="Target" />
          </label>
        )}
        {e.type === "roas_order" && (
          <>
            <label>Lower side kind
              <select value={out.other_kind ?? "variable"} onChange={(ev) => set({ other_kind: ev.target.value as TargetKind, other: null })}>
                {kinds.map((k) => <option key={k} value={k}>{KIND_LABEL[k]}</option>)}
              </select>
            </label>
            <label>Lower ROAS
              <TargetPicker key={`o-${out.other_kind}`} kind={out.other_kind ?? "variable"} value={e.other ?? null} onChange={(v) => set({ other: v })}
                            options={options} roles={roles} label="Lower side" />
            </label>
          </>
        )}
        {e.type === "coef_sign" && (
          <label>Sign
            <select value={e.sign ?? "positive"} onChange={(ev) => set({ sign: ev.target.value as "positive" | "negative" })}>
              <option value="positive">positive</option><option value="negative">negative</option>
            </select>
          </label>
        )}
        {e.type === "fit_target" && (
          <>
            <label>Metric
              <select value={e.metric ?? "r2"} onChange={(ev) => set({ metric: ev.target.value as "r2" | "mape" | "wmape" })}>
                <option value="r2">R²</option><option value="mape">MAPE</option><option value="wmape">wMAPE</option>
              </select>
            </label>
            <label>Eval set
              <select value={e.eval_set} onChange={(ev) => set({ eval_set: ev.target.value as Exp["eval_set"] })}>
                <option value="all">all</option><option value="train">train</option><option value="test">test</option>
              </select>
            </label>
          </>
        )}
        {(e.type === "roas_range" || e.type === "contribution_band") && (
          <>
            <NumField label={pct ? "Low (%)" : "ROAS low"} value={e.low ?? null} onChange={(v) => set({ low: v })} />
            <NumField label={pct ? "High (%)" : "ROAS high"} value={e.high ?? null} onChange={(v) => set({ high: v })} />
          </>
        )}
        {e.type === "mroas_floor" && <NumField label="mROAS at least" value={e.low ?? null} onChange={(v) => set({ low: v })} />}
        {e.type === "fit_target" && (out.metric === "r2"
          ? <NumField label="R² at least (fraction, e.g. 0.8)" value={e.low ?? null} onChange={(v) => set({ low: v })} />
          : <NumField label={`${(out.metric ?? "").toUpperCase()} at most (%)`} value={e.high ?? null} onChange={(v) => set({ high: v })} />)}
        {e.type === "convergence_target" && <NumField label="max R-hat at most" value={e.high ?? null} onChange={(v) => set({ high: v })} />}
        <label>Severity
          <select value={e.severity} onChange={(ev) => set({ severity: ev.target.value as Exp["severity"] })}>
            <option value="soft">soft</option><option value="hard">hard</option>
          </select>
        </label>
        <NumField label="Weight" value={Number.isFinite(e.weight) ? e.weight : null} onChange={(v) => set({ weight: v ?? NaN })} />
        {fixedSource ? (
          <label>Source <span className="muted">{SOURCE_LABEL[fixedSource]}</span></label>
        ) : (
          <label>Source
            <select value={e.source} onChange={(ev) => set({ source: ev.target.value as Exp["source"] })}>
              {SOURCES.map((s) => <option key={s} value={s}>{SOURCE_LABEL[s]}</option>)}
            </select>
          </label>
        )}
        <label className="span-3">Statement (your words)
          <input value={e.statement} placeholder="e.g. TV ROAS should be 1.5–4" onChange={(ev) => set({ statement: ev.target.value })} />
        </label>
        <label className="span-3">Rationale
          <input value={e.rationale} placeholder="why (optional)" onChange={(ev) => set({ rationale: ev.target.value })} />
        </label>
      </div>
      <div className="small muted">{EXP_TYPES.find((t) => t.id === e.type)?.help}</div>
      <div className="row gap wrap">
        <span className="small">Reads as: <b>{describe(out)}</b></span>
        <span className="grow" />
        <button type="button" onClick={onCancel}>Cancel</button>
        <button className="primary" type="submit" disabled={pending || problems.length > 0}>{saveLabel}</button>
      </div>
      {problems.length > 0 && <div className="small warn-text">⚠ {problems.join("; ")}</div>}
      <ErrorBox error={error} />
    </form>
  );
}

const SOURCE_TONE: Record<string, string> = { user: "run", brief: "ok", llm: "warn", company_default: "muted" };

export function SourceBadge({ source }: { source: string }) {
  return <span className={`badge ${SOURCE_TONE[source] ?? "muted"}`}>{SOURCE_LABEL[source as Exp["source"]] ?? source}</span>;
}

export function SeverityBadge({ severity }: { severity: string }) {
  return severity === "hard" ? <Badge status="failed">hard</Badge> : <span className="small muted">soft</span>;
}

export interface ExpRow { key: string; e: Exp; active?: boolean; title?: string }

/** Table of expectations with inline edit, remove/restore and add. */
export function ExpectationList({ rows, options, nameOf, fixedSource, save, remove, restore, toolbar, emptyText, newSource = "user" }: {
  rows: ExpRow[]; options: TargetOptions; nameOf?: (id: string) => string | undefined; fixedSource?: Exp["source"];
  save: (key: string | null, e: Exp) => unknown; remove: (key: string) => unknown; restore?: (key: string) => unknown;
  toolbar?: ReactNode; emptyText?: ReactNode; newSource?: Exp["source"];
}) {
  const [editing, setEditing] = useState<string | null>(null); // a row key, or "\u0000new"
  const saveM = useMutation({ mutationFn: async (v: { key: string | null; e: Exp }) => save(v.key, v.e), onSuccess: () => setEditing(null) });
  const rowM = useMutation({ mutationFn: async (v: { key: string; op: "remove" | "restore" }) => (v.op === "remove" ? remove(v.key) : restore?.(v.key)) });
  const open = (k: string | null) => { saveM.reset(); setEditing(k); };
  const NEW = "\u0000new";
  const editor = (key: string | null, initial: Exp) => (
    <ExpectationEditor key={key ?? NEW} initial={initial} options={options} fixedSource={fixedSource} pending={saveM.isPending}
                       error={saveM.error} saveLabel={key == null ? "Add" : "Save"}
                       onSave={(e) => saveM.mutate({ key, e })} onCancel={() => open(null)} />
  );
  return (
    <div className="stack tight">
      <div className="row gap wrap">
        <button className="primary" onClick={() => open(NEW)} disabled={editing === NEW}>Add expectation</button>
        {toolbar}
      </div>
      {editing === NEW && editor(null, blankExpectation("roas_range", fixedSource ?? newSource))}
      <ErrorBox error={rowM.error} />
      {rows.length === 0 ? <Empty>{emptyText ?? "No expectations."}</Empty> : (
        <div className="scroll-x">
          <table className="grid dense" data-testid="expectations-table">
            <thead>
              <tr><th>Expectation</th><th>Type</th><th>Target</th><th>Bounds</th><th>Severity</th><th>Source</th><th>Statement</th><th /></tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const inactive = r.active === false;
                return [
                  <tr key={r.key} className={inactive ? "dim" : editing === r.key ? "selected" : ""} title={r.title}>
                    <td><b>{describe(r.e, nameOf)}</b>{inactive && <span className="muted small"> (removed)</span>}</td>
                    <td className="small">{TYPE_LABEL[r.e.type]}</td>
                    <td className="small">{targetText(r.e, nameOf)}</td>
                    <td className="small nowrap">{boundsText(r.e, nameOf)}</td>
                    <td><SeverityBadge severity={r.e.severity} />{r.e.weight !== 1 && <span className="small muted"> ×{r.e.weight}</span>}</td>
                    <td><SourceBadge source={r.e.source} /></td>
                    <td className="small" title={r.e.rationale || undefined}>{r.e.statement}{r.e.rationale && <div className="muted ellipsis">{r.e.rationale}</div>}</td>
                    <td className="nowrap">
                      {inactive ? (
                        restore && <button className="small" disabled={rowM.isPending} onClick={() => rowM.mutate({ key: r.key, op: "restore" })}>Restore</button>
                      ) : (
                        <>
                          <button className="ghost small" onClick={() => open(editing === r.key ? null : r.key)}>{editing === r.key ? "Close" : "Edit"}</button>
                          <button className="ghost small danger" title="Remove" disabled={rowM.isPending}
                                  onClick={() => { if (editing === r.key) open(null); rowM.mutate({ key: r.key, op: "remove" }); }}>✕</button>
                        </>
                      )}
                    </td>
                  </tr>,
                  editing === r.key && (
                    <tr key={`${r.key}-edit`} className="helper-row">
                      <td colSpan={8}>{editor(r.key, r.e)}</td>
                    </tr>
                  ),
                ];
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
