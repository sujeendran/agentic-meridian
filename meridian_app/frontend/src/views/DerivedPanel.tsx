/**
 * Derived variables panel of the import wizard (S7): new columns the spec computes from the
 * table (synergy products, holiday weeks, event weeks, spike markers, shifted columns). The
 * wizard keeps the edited list as a draft and saves it with edit_import_spec (derived /
 * remove_derived), like its other edits; the preview then shows each one's transform text.
 */
import { useEffect, useMemo, useState } from "react";
import type { Raw, S } from "../api/client";
import { useHolidayCountries, useHolidays } from "../lib";
import { Badge, ErrorBox, Panel } from "../ui";

type Spec = S["ImportSpecView"];
export type Kind = NonNullable<Raw["DerivedEdit"]["kind"]>;
type Role = "organic_media" | "non_media" | "control" | "other" | "excluded";
type EventRange = { label: string; start: string; end?: string | null };

/** One derived variable as the form edits it: every kind's fields, only the kind's own are used. */
export interface DV {
  name: string;
  kind: Kind;
  role: Role | null;
  driver?: string | null;
  reason: string;
  a?: string; b?: string; how?: "product" | "min";
  country?: string; subdivision?: string | null; holidays?: string[]; lead_weeks?: number; combine?: boolean;
  events?: EventRange[];
  threshold?: number;
  column?: string; weeks?: number;
}

export const fromSpec = (d: Spec["derived"] | undefined): DV[] => (d ?? []).map((x) => ({ ...(x as unknown as DV) }));

const KIND_LABEL: Record<Kind, string> = {
  product: "product (synergy A × B)", holiday_weeks: "holiday weeks", event_weeks: "event weeks",
  spike_marker: "spike marker", shift: "shifted column",
};
const KINDS = Object.keys(KIND_LABEL) as Kind[];
const ROLE_LABEL: Record<Role, string> = {
  organic_media: "organic media", non_media: "non-media", control: "control", other: "other", excluded: "excluded",
};
const NAME_RE = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
export const SPIKE_WARNING = "Marking every spike explains it away with dummies. Use this only for known one-off anomalies "
  + "(data errors, stock-outs, strikes), never for promotion peaks.";

function blank(kind: Kind, base: Partial<DV> = {}): DV {
  const common = { name: base.name ?? "", driver: base.driver ?? null, reason: base.reason ?? "" };
  switch (kind) {
    case "product": return { ...common, kind, role: "organic_media", a: "", b: "", how: "product" };
    case "holiday_weeks": return { ...common, kind, role: "control", country: "US", subdivision: null, holidays: [], lead_weeks: 0, combine: true };
    case "event_weeks": return { ...common, kind, role: "control", events: [{ label: "", start: "", end: "" }] };
    case "spike_marker": return { ...common, kind, role: "control", threshold: 3 };
    case "shift": return { ...common, kind, role: null, column: "", weeks: 1 };
  }
}

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

/** Problems the form can see before saving (the server checks the rest and reports them as spec problems). */
export function derivedProblems(draft: DV[], takenIds: Set<string>): string[] {
  const out: string[] = [];
  const names = draft.map((d) => d.name);
  draft.forEach((d) => {
    const w = `${d.name || "(unnamed)"}`;
    if (!NAME_RE.test(d.name)) out.push(`${w}: the name starts with a letter and has only letters, digits and _`);
    else if (names.filter((n) => n === d.name).length > 1) out.push(`${w}: the name is used twice`);
    else if (takenIds.has(d.name)) out.push(`${w}: a variable with this id already exists`);
    if ((d.role === "other" || d.role === "excluded") && !d.reason.trim()) out.push(`${w}: a reason is required for role ${d.role}`);
    if (d.kind === "product" && (!d.a || !d.b)) out.push(`${w}: pick both columns`);
    if (d.kind === "shift" && !d.column) out.push(`${w}: pick the column to shift`);
    if (d.kind === "shift" && (!d.weeks || d.weeks < -4 || d.weeks > 4)) out.push(`${w}: weeks is -4 to 4, not 0`);
    if (d.kind === "event_weeks") {
      const ev = d.events ?? [];
      if (ev.length === 0 || ev.some((e) => !e.label.trim() || !e.start)) out.push(`${w}: every event needs a label and a start date`);
      if (ev.some((e) => e.start && e.end && e.end < e.start)) out.push(`${w}: an event ends before it starts`);
    }
    if (d.kind === "holiday_weeks" && (d.lead_weeks ?? 0) !== Math.round(d.lead_weeks ?? 0)) out.push(`${w}: lead weeks is a whole number`);
  });
  return out;
}

/** The edit_import_spec fields for the draft against the saved list (rename = remove + add). */
export function toDerivedEdits(draft: DV[], saved: DV[]): { derived: Raw["DerivedEdit"][]; remove_derived: string[] } {
  const savedBy = new Map(saved.map((d) => [d.name, d]));
  const names = new Set(draft.map((d) => d.name));
  const own = (d: DV): Partial<DV> => {
    switch (d.kind) {
      case "product": return { a: d.a, b: d.b, how: d.how };
      case "holiday_weeks": return { country: d.country, subdivision: d.subdivision ?? "", holidays: d.holidays ?? [], lead_weeks: d.lead_weeks ?? 0, combine: d.combine ?? true };
      case "event_weeks": return { events: (d.events ?? []).map((e) => ({ label: e.label.trim(), start: e.start, end: e.end || null })) };
      case "spike_marker": return { threshold: d.threshold };
      case "shift": return { column: d.column, weeks: d.weeks };
    }
  };
  return {
    remove_derived: saved.filter((d) => !names.has(d.name)).map((d) => d.name),
    derived: draft.filter((d) => !same(d, savedBy.get(d.name))).map((d) => ({
      name: d.name, kind: d.kind, ...(d.role ? { role: d.role } : {}), driver: d.driver ?? "", reason: d.reason, ...own(d),
    }) as Raw["DerivedEdit"]),
  };
}

/** One-line description of what a variable does, for the list. */
function summary(d: DV): string {
  switch (d.kind) {
    case "product": return `${d.a || "?"} ${d.how === "min" ? "min" : "×"} ${d.b || "?"}`;
    case "holiday_weeks": return `${d.country ?? "US"}${d.subdivision ? ` ${d.subdivision}` : ""} · ${d.holidays?.length ? `${d.holidays.length} holiday${d.holidays.length === 1 ? "" : "s"}` : "all official holidays"}`
      + `${d.lead_weeks ? ` · ${d.lead_weeks} week${d.lead_weeks === 1 ? "" : "s"} before` : ""} · ${d.combine === false ? "one column each" : "one column"}`;
    case "event_weeks": return `${d.events?.length ?? 0} event${d.events?.length === 1 ? "" : "s"}`;
    case "spike_marker": return `${d.threshold ?? 3} scaled MADs`;
    case "shift": return `${d.column || "?"} by ${(d.weeks ?? 0) > 0 ? "+" : ""}${d.weeks ?? 0} week${Math.abs(d.weeks ?? 0) === 1 ? "" : "s"}`;
  }
}

export function DerivedPanel({ pid, spec, draft, onChange, transforms, extraProblems }: {
  pid: string; spec: Spec; draft: DV[]; onChange: (next: DV[]) => void;
  /** variable id -> transform text from the preview of the saved spec */
  transforms: Record<string, string>;
  /** spec problems and form problems to show under the list */
  extraProblems: string[];
}) {
  const saved = useMemo(() => fromSpec(spec.derived), [spec.derived]);
  const [open, setOpen] = useState<number | null>(null);
  const rowOf = (p: string) => draft.some((d) => p.includes(`'${d.name}'`) || p.startsWith(`${d.name}:`));
  const loose = extraProblems.filter((p) => !rowOf(p));
  const set = (i: number, d: DV) => onChange(draft.map((x, j) => (j === i ? d : x)));
  const add = () => {
    let n = draft.length + 1;
    while (draft.some((d) => d.name === `derived_${n}`)) n += 1;
    onChange([...draft, blank("product", { name: `derived_${n}` })]);
    setOpen(draft.length);
  };
  return (
    <Panel title={<>Derived variables <span className="muted small">{draft.length}</span></>} data-testid="derived-panel" actions={
      <button className="small" onClick={add} data-testid="derived-add">+ Derived variable</button>
    }>
      {draft.length === 0 && (
        <div className="muted small">
          None. Derived variables are new columns computed from the table: a synergy term (A × B), holiday or event weeks, a spike marker,
          or a shifted column. They are saved in the spec, so every build repeats them.
        </div>
      )}
      <div className="stack tight">
        {draft.map((d, i) => {
          const was = saved.find((x) => x.name === d.name);
          const state = !was ? "new" : same(was, d) ? "" : "edited";
          const tr = !state ? transforms[d.name] : undefined;
          const own = extraProblems.filter((p) => p.includes(`'${d.name}'`) || p.startsWith(`${d.name}:`));
          return (
            <div key={i} className="derived-row card stack tight" data-testid="derived-row">
              <div className="row gap wrap">
                <b className="mono">{d.name || "(unnamed)"}</b>
                <Badge status="info">{KIND_LABEL[d.kind]}</Badge>
                <span className="badge muted">{d.role ? ROLE_LABEL[d.role] : "role of the source"}</span>
                {state && <span className="badge run">{state}</span>}
                <span className="small muted grow">{summary(d)}</span>
                <button className="small" aria-expanded={open === i} onClick={() => setOpen(open === i ? null : i)} data-testid="derived-edit">
                  {open === i ? "Done" : "Edit"}
                </button>
                <button className="ghost small danger" onClick={() => { onChange(draft.filter((_, j) => j !== i)); setOpen(null); }}
                        data-testid="derived-remove" title="Remove this derived variable (saved with the other edits)">Remove</button>
              </div>
              {tr && <div className="small muted" data-testid="derived-transform">{tr}</div>}
              {own.map((p, k) => <div key={k} className="small bad-text">{p}</div>)}
              {open === i && <DerivedEditor pid={pid} spec={spec} draft={draft} index={i} value={d} onChange={(v) => set(i, v)} />}
            </div>
          );
        })}
      </div>
      {loose.length > 0 && (
        <div className="problems" data-testid="derived-problems"><ul>{loose.map((p, i) => <li key={i}>{p}</li>)}</ul></div>
      )}
    </Panel>
  );
}

/** Columns, variable ids and media drivers a derived variable can read (earlier derived ones too). */
function useSourceOptions(spec: Spec, draft: DV[], index: number) {
  return useMemo(() => {
    const vars = (spec.variables ?? []).filter((v) => !["time", "geo"].includes(v.role));
    const drivers = [...new Set(vars.filter((v) => v.role === "media" && v.driver).map((v) => v.driver as string))];
    const cols = [...new Set(vars.flatMap((v) => v.columns))].filter((c) => !vars.some((v) => v.id === c));
    return {
      variables: vars.map((v) => ({ value: v.id, label: v.name && v.name !== v.id ? `${v.name} (${v.id})` : v.id })),
      drivers, cols, earlier: draft.slice(0, index).map((d) => d.name).filter(Boolean),
    };
  }, [spec.variables, draft, index]);
}

function SourceSelect({ value, onChange, opts, testid, label }: {
  value: string; onChange: (v: string) => void; opts: ReturnType<typeof useSourceOptions>; testid?: string; label: string;
}) {
  const known = new Set([...opts.variables.map((o) => o.value), ...opts.drivers, ...opts.cols, ...opts.earlier]);
  return (
    <select value={value} onChange={(e) => onChange(e.target.value)} aria-label={label} data-testid={testid} className={value ? "" : "invalid"}>
      <option value="">— choose —</option>
      {value && !known.has(value) && <option value={value}>{value}</option>}
      {opts.earlier.length > 0 && <optgroup label="Earlier derived">{opts.earlier.map((n) => <option key={n} value={n}>{n}</option>)}</optgroup>}
      <optgroup label="Variables">{opts.variables.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</optgroup>
      {opts.drivers.length > 0 && <optgroup label="Media drivers (sum of the driver's media)">{opts.drivers.map((n) => <option key={n} value={n}>{n}</option>)}</optgroup>}
      {opts.cols.length > 0 && <optgroup label="Table columns">{opts.cols.map((n) => <option key={n} value={n}>{n}</option>)}</optgroup>}
    </select>
  );
}

function DerivedEditor({ pid, spec, draft, index, value: d, onChange }: {
  pid: string; spec: Spec; draft: DV[]; index: number; value: DV; onChange: (v: DV) => void;
}) {
  const opts = useSourceOptions(spec, draft, index);
  const patch = (p: Partial<DV>) => onChange({ ...d, ...p });
  return (
    <div className="group-edit stack tight">
      <div className="form-grid">
        <label>Name (new column and variable id)
          <input value={d.name} onChange={(e) => patch({ name: e.target.value })} data-testid="derived-name"
                 className={NAME_RE.test(d.name) ? "" : "invalid"} />
        </label>
        <label>Kind
          <select value={d.kind} data-testid="derived-kind" onChange={(e) => onChange(blank(e.target.value as Kind, d))}>
            {KINDS.map((k) => <option key={k} value={k}>{KIND_LABEL[k]}</option>)}
          </select>
        </label>
        <label>Role
          <select value={d.role ?? ""} data-testid="derived-role" onChange={(e) => patch({ role: (e.target.value || null) as Role | null })}>
            {d.kind === "shift" && <option value="">same as the source</option>}
            {(Object.keys(ROLE_LABEL) as Role[]).map((r) => <option key={r} value={r}>{ROLE_LABEL[r]}</option>)}
          </select>
        </label>
        <label>Driver (optional)
          <input value={d.driver ?? ""} onChange={(e) => patch({ driver: e.target.value || null })} />
        </label>
        <label className="span-2">Reason {d.role === "other" || d.role === "excluded" ? "(required)" : "(shown with the transform)"}
          <input value={d.reason} onChange={(e) => patch({ reason: e.target.value })} />
        </label>
      </div>

      {d.kind === "product" && (
        <div className="form-grid">
          <label>A<SourceSelect value={d.a ?? ""} onChange={(a) => patch({ a })} opts={opts} testid="derived-a" label="Column A" /></label>
          <label>B<SourceSelect value={d.b ?? ""} onChange={(b) => patch({ b })} opts={opts} testid="derived-b" label="Column B" /></label>
          <label>How
            <select value={d.how ?? "product"} onChange={(e) => patch({ how: e.target.value as "product" | "min" })} data-testid="derived-how">
              <option value="product">product (A × B)</option>
              <option value="min">min (overlap)</option>
            </select>
          </label>
          <div className="small muted span-3">
            Each side is divided by its mean over its non-zero weeks first, so 1 means both at their usual level; min measures overlap instead.
            A synergy term is usually organic media. A column can be a variable id, a table column, or a media driver (the sum of its media).
          </div>
        </div>
      )}

      {d.kind === "holiday_weeks" && <HolidayFields pid={pid} d={d} patch={patch} />}

      {d.kind === "event_weeks" && (
        <div className="stack tight">
          {(d.events ?? []).map((e, k) => {
            const setE = (p: Partial<EventRange>) => patch({ events: (d.events ?? []).map((x, j) => (j === k ? { ...x, ...p } : x)) });
            return (
              <div key={k} className="row gap wrap small" data-testid="derived-event">
                <label className="inline">label <input value={e.label} placeholder="e.g. recall" onChange={(ev) => setE({ label: ev.target.value })} /></label>
                <label className="inline">start <input type="date" value={e.start} onChange={(ev) => setE({ start: ev.target.value })} /></label>
                <label className="inline">end <input type="date" value={e.end ?? ""} onChange={(ev) => setE({ end: ev.target.value })} /></label>
                <button className="ghost small" aria-label="Remove event" disabled={(d.events ?? []).length <= 1}
                        onClick={() => patch({ events: (d.events ?? []).filter((_, j) => j !== k) })}>✕</button>
              </div>
            );
          })}
          <div className="row gap">
            <button className="small" onClick={() => patch({ events: [...(d.events ?? []), { label: "", start: "", end: "" }] })} data-testid="derived-event-add">+ Event</button>
            <span className="small muted">1 for every week that overlaps an event (end date empty = one day). For one-off events: recalls, strikes, launches, stock-outs.</span>
          </div>
        </div>
      )}

      {d.kind === "spike_marker" && (
        <div className="stack tight">
          <div className="form-grid">
            <label>Threshold (scaled MADs from the 9-week rolling median)
              <input type="number" step="0.5" min={0.5} value={d.threshold ?? 3} data-testid="derived-threshold"
                     onChange={(e) => patch({ threshold: e.target.value === "" ? undefined : Number(e.target.value) })} />
            </label>
          </div>
          <div className="warn-text small" data-testid="derived-spike-warning">⚠ {SPIKE_WARNING}</div>
        </div>
      )}

      {d.kind === "shift" && (
        <div className="form-grid">
          <label>Column<SourceSelect value={d.column ?? ""} onChange={(column) => patch({ column })} opts={opts} testid="derived-column" label="Column to shift" /></label>
          <label>Weeks (-4 to 4, not 0)
            <input type="number" min={-4} max={4} step={1} value={d.weeks ?? ""} data-testid="derived-weeks"
                   onChange={(e) => patch({ weeks: e.target.value === "" ? undefined : Number(e.target.value) })} />
          </label>
          <div className="small muted span-2">+k: the value from k weeks before (a delayed effect); -k: from k weeks after (pre-buying).</div>
        </div>
      )}
    </div>
  );
}

function useDebounced<T>(v: T, ms = 250): T {
  const [x, setX] = useState(v);
  useEffect(() => { const t = setTimeout(() => setX(v), ms); return () => clearTimeout(t); }, [v, ms]);
  return x;
}

const HOLIDAY_KIND_LABEL: Record<string, string> = { official: "Official holidays", observance: "Observances", retail: "Retail and seasonal events" };

function HolidayFields({ pid, d, patch }: { pid: string; d: DV; patch: (p: Partial<DV>) => void }) {
  const country = d.country ?? "US";
  const [query, setQuery] = useState("");
  const q = useDebounced(query.trim());
  const found = useHolidayCountries(q);
  // a query that matches a country also lists its subdivisions
  const detail = useHolidayCountries(country);
  const subs = Object.entries(detail.data?.find((c) => c.code === country)?.subdivisions ?? {});
  const countries = found.data ?? [];
  const current = detail.data?.find((c) => c.code === country);
  const list = useHolidays(pid, country, d.subdivision ?? null);
  const hol = list.data;
  const chosen = new Set(d.holidays ?? []);
  const toggle = (name: string) => patch({ holidays: chosen.has(name) ? (d.holidays ?? []).filter((x) => x !== name) : [...(d.holidays ?? []), name] });
  const byKind = (k: string) => (hol?.holidays ?? []).filter((h) => h.kind === k);
  const officials = byKind("official").map((h) => h.name);
  return (
    <div className="stack tight">
      <div className="form-grid">
        <label>Find a country
          <input value={query} placeholder="name or code, e.g. Canada" onChange={(e) => setQuery(e.target.value)} data-testid="derived-country-search" />
        </label>
        <label>Country
          <select value={country} data-testid="derived-country" onChange={(e) => patch({ country: e.target.value, subdivision: null, holidays: [] })}>
            {!countries.some((c) => c.code === country) && <option value={country}>{current ? `${current.name} (${country})` : country}</option>}
            {countries.map((c) => <option key={c.code} value={c.code}>{c.name} ({c.code})</option>)}
          </select>
        </label>
        <label>State / region
          <select value={d.subdivision ?? ""} disabled={subs.length === 0} data-testid="derived-subdivision"
                  onChange={(e) => patch({ subdivision: e.target.value || null, holidays: [] })}>
            <option value="">{subs.length ? "whole country" : "none listed"}</option>
            {d.subdivision && !subs.some(([code]) => code === d.subdivision) && <option value={d.subdivision}>{d.subdivision}</option>}
            {subs.map(([code, name]) => <option key={code} value={code}>{name} ({code})</option>)}
          </select>
        </label>
        <label title="Mark the weeks before the holiday's week instead of the week itself (0 = the holiday's own week)">Lead weeks (0 to 2)
          <input type="number" min={0} max={2} step={1} value={d.lead_weeks ?? 0} data-testid="derived-lead-weeks"
                 onChange={(e) => patch({ lead_weeks: Math.max(0, Math.min(2, Number(e.target.value) || 0)) })} />
        </label>
        <label className="check span-3"><input type="checkbox" checked={d.combine ?? true} data-testid="derived-combine" onChange={(e) => patch({ combine: e.target.checked })} />
          One combined column <span className="muted small">(off: one column per holiday, named {d.name || "name"}_&lt;holiday&gt;)</span></label>
      </div>
      <ErrorBox error={found.error || detail.error || list.error} />
      <div className="row gap wrap small">
        <b>Holidays</b>
        <span className="muted">
          {chosen.size === 0 ? "none ticked: every official holiday is used" : `${chosen.size} ticked`}
          {hol ? ` · weeks ${hol.start} to ${hol.end} (${hol.range_from})` : ""}
        </span>
        <button className="link" onClick={() => patch({ holidays: officials })} disabled={!officials.length}>official only</button>
        <button className="link" onClick={() => patch({ holidays: [] })} disabled={chosen.size === 0}>clear</button>
      </div>
      {list.isFetching && !hol && <div className="muted small">Loading holidays…</div>}
      <div className="holiday-list scroll-y" data-testid="derived-holidays">
        {(["official", "observance", "retail"] as const).map((k) => byKind(k).length > 0 && (
          <div key={k} className="check-group">
            <div className="check-group-head small muted">{HOLIDAY_KIND_LABEL[k]}</div>
            <div className="check-grid">
              {byKind(k).map((h) => (
                <label key={h.name} className="check" title={h.dates.join(", ")}>
                  <input type="checkbox" checked={chosen.has(h.name)} onChange={() => toggle(h.name)} />
                  <span>{h.name}</span> <span className="muted small">{h.dates.slice(0, 3).join(", ")}{h.dates.length > 3 ? ` +${h.dates.length - 3}` : ""}</span>
                </label>
              ))}
            </div>
          </div>
        ))}
        {hol && hol.holidays.length === 0 && <span className="muted small">No holidays in these weeks for this country.</span>}
        {/* a name saved in the spec that this list does not offer (other country, other weeks) stays visible and removable */}
        {[...chosen].filter((n) => !(hol?.holidays ?? []).some((h) => h.name === n)).map((n) => (
          <label key={n} className="check" title="Not in this list for these weeks">
            <input type="checkbox" checked onChange={() => toggle(n)} /> <span>{n}</span> <span className="muted small">(not listed)</span>
          </label>
        ))}
      </div>
    </div>
  );
}
