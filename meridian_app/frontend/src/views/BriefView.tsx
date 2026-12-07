/** Brief: the client brief (versioned, draft → approved), expectations and channel taxonomy, as tabs
 *  under one heading (UX slice U7). `?tab=expectations` or `?tab=channels` opens the other tabs. */
import { useCallback, useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { fmtTime, useBrief, useTaxonomy } from "../lib";
import { Badge, ErrorBox } from "../ui";
import { Banner, Card, Tabs } from "../components";
import { targetOptions, type TargetOptions } from "./ExpectationEditor";
import { ExpectationsPanel } from "./ExpectationsPanel";
import { TaxonomyPanel } from "./TaxonomyPanel";

const BRIEF_TABS = ["brief", "expectations", "channels"] as const;

export function BriefView({ pid, q = {} }: { pid: string; q?: Record<string, string | undefined> }) {
  const tax = useTaxonomy(pid);
  const options = useMemo(() => targetOptions(tax.data), [tax.data]);
  const names = useMemo(() => new Map((tax.data?.rows ?? []).map((r) => [r.variable, r.name])), [tax.data]);
  const nameOf = useCallback((id: string) => names.get(id), [names]);
  const [tab, setTab] = useState<string>(BRIEF_TABS.includes(q.tab as (typeof BRIEF_TABS)[number]) ? q.tab! : "brief");
  return (
    <div className="results-page" data-testid="brief-view">
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Brief</h1>
        <p className="ui-muted">What the client wants from the model: the brief, the business expectations runs are checked against, and the channel types.</p>
      </header>
      <Tabs label="Brief sections" testid="brief-tabs" value={tab} onChange={setTab} tabs={[
        { id: "brief", label: "Client brief", testid: "brief-tab-brief", content: <BriefPanel pid={pid} options={options} /> },
        { id: "expectations", label: "Expectations", testid: "brief-tab-expectations", content: <ExpectationsPanel pid={pid} options={options} nameOf={nameOf} /> },
        { id: "channels", label: "Channel types", testid: "brief-tab-channels", content: <TaxonomyPanel pid={pid} /> },
      ]} />
    </div>
  );
}

type Brief = S["ClientBrief"];
type BriefEvent = S["BriefEvent"];
type ChannelNote = S["ChannelNote"];

const EMPTY: Brief = {
  client: "", brand: "", category: "", market: "", fiscal_calendar: "", modeling_window: "", kpi_definition: "",
  product_facts: [], known_events: [], channel_notes: [], objectives: [], notes: "",
};
const fill = (b?: Partial<Brief> | null): Brief => ({ ...EMPTY, ...(b ?? {}) });

const TEXT_FIELDS: { k: "client" | "brand" | "category" | "market" | "fiscal_calendar" | "modeling_window" | "kpi_definition"; label: string; ph?: string; wide?: boolean }[] = [
  { k: "client", label: "Client" },
  { k: "brand", label: "Brand" },
  { k: "category", label: "Category", ph: "e.g. shelf-stable meat" },
  { k: "market", label: "Market", ph: "e.g. US MULO+" },
  { k: "fiscal_calendar", label: "Fiscal calendar", ph: "e.g. FY Nov–Oct; FY23 = Nov 2022 – Oct 2023", wide: true },
  { k: "modeling_window", label: "Modeling window", ph: "e.g. FY23–FY24, 104 weeks", wide: true },
  { k: "kpi_definition", label: "KPI definition", ph: "KPI, its unit and how revenue is derived", wide: true },
];

function BriefPanel({ pid, options }: { pid: string; options: TargetOptions }) {
  const qc = useQueryClient();
  const st = useBrief(pid);
  const server = st.data?.brief ?? null;
  const source = server?.body ?? st.data?.suggested ?? null;
  const sourceKey = server ? `v${server.version}` : st.data ? "suggested" : "";
  const base = useMemo(() => fill(source), [source]);
  // Local edits remember the version they started from: a newer server version replaces
  // an unedited form, but never silently drops the user's edits.
  const [local, setLocal] = useState<{ key: string; base: Brief; body: Brief } | null>(null);
  const dirty = !!local && JSON.stringify(local.body) !== JSON.stringify(local.base);
  const cur = local && (local.key === sourceKey || dirty) ? local : { key: sourceKey, base, body: base };
  const stale = dirty && local!.key !== sourceKey;
  const b = cur.body;
  const update = (patch: Partial<Brief>) => setLocal({ ...cur, body: { ...cur.body, ...patch } });

  const onSaved = (out: S["BriefOut"]) => {
    qc.setQueryData<S["BriefState"]>(["brief", pid], (prev) => ({
      brief: out, approved_version: out.status === "approved" ? out.version : prev?.approved_version ?? null,
      versions: (prev?.versions ?? 0) + (prev?.brief?.version === out.version ? 0 : 1), suggested: null,
    }));
    setLocal(null);
    qc.invalidateQueries({ queryKey: ["brief", pid] });
    qc.invalidateQueries({ queryKey: ["state", pid] });
  };
  const save = useMutation({ mutationFn: (approve: boolean) => api.saveBrief(pid, { brief: b, approve }), onSuccess: onSaved });
  const approve = useMutation({ mutationFn: () => api.approveBrief(pid, { version: server!.version }), onSuccess: onSaved });
  const busy = save.isPending || approve.isPending;

  const datalistId = `brief-targets-${pid}`;
  return (
    <Card title={<>Client brief{" "}
      {server && <><span className="mono muted small">v{server.version}</span> <Badge status={server.status === "approved" ? "approved" : "pending"}>{server.status}</Badge></>}
      {!server && st.data && <Badge status="info">no brief yet</Badge>}
      {st.data?.approved_version != null && server && st.data.approved_version !== server.version && (
        <span className="small muted"> · approved version {st.data.approved_version}</span>
      )}
    </>} actions={<>
      {dirty && <span className="warn-text small">unsaved changes</span>}
      <button onClick={() => setLocal(null)} disabled={!dirty || busy}>Reset</button>
      <button onClick={() => save.mutate(false)} disabled={busy || !st.data || (!dirty && !!server)}>Save draft</button>
      <button onClick={() => save.mutate(true)} disabled={busy || !st.data || (!dirty && server?.status === "approved")}
              title="Save this brief as a new version and approve it">Save &amp; approve</button>
      {server && <button className="primary" onClick={() => approve.mutate()} disabled={busy || dirty || server.status === "approved"}
                         title={dirty ? "Save your edits first" : `Approve version ${server.version}`}>Approve</button>}
    </>}>
      <div className="small muted">Ask the co-pilot to draft the brief from the data and your notes.</div>
      <ErrorBox error={st.error || save.error || approve.error} />
      {st.isPending && <div className="muted small">Loading…</div>}
      {!server && st.data?.suggested && (
        <Banner>No brief yet: the form is prefilled from the project and its newest data package. Review it, then save.</Banner>
      )}
      {stale && (
        <Banner tone="warn" actions={<button className="ui-btn" data-size="sm" onClick={() => setLocal(null)}>Discard my edits and load it</button>}>
          A newer version (v{server?.version}) was saved while you were editing.</Banner>
      )}
      {server && (
        <div className="kv-row small muted">
          <span>saved by {server.created_by} · {fmtTime(server.created_at)}</span>
          {server.approved_at && <span>approved by {server.approved_by} · {fmtTime(server.approved_at)}</span>}
          <span>{st.data?.versions ?? 0} version{st.data?.versions === 1 ? "" : "s"}</span>
        </div>
      )}
      {st.data && (
        <div className="stack tight" data-testid="brief-form">
          <div className="form-grid">
            {TEXT_FIELDS.map((f) => (
              <label key={f.k} className={f.wide ? "span-2" : ""}>{f.label}
                <input value={b[f.k]} placeholder={f.ph} onChange={(e) => update({ [f.k]: e.target.value })} />
              </label>
            ))}
          </div>
          <div className="auto-cols">
            <div>
              <h4>Product facts</h4>
              <StringRows values={b.product_facts} onChange={(v) => update({ product_facts: v })} placeholder="price point, distribution, seasonality…" addLabel="Add fact" />
            </div>
            <div>
              <h4>Objectives</h4>
              <StringRows values={b.objectives} onChange={(v) => update({ objectives: v })} placeholder="a business question to answer" addLabel="Add objective" />
            </div>
          </div>
          <h4>Known events</h4>
          <EventRows values={b.known_events} onChange={(v) => update({ known_events: v })} />
          <h4>Channel notes</h4>
          <NoteRows values={b.channel_notes} onChange={(v) => update({ channel_notes: v })} datalistId={datalistId} />
          <datalist id={datalistId}>
            {options.variables.map((v) => <option key={`v${v.id}`} value={v.id}>{v.name}</option>)}
            {options.drivers.map((d) => <option key={`d${d.id}`} value={d.id}>driver</option>)}
            {options.channelTypes.map((t) => <option key={`t${t.id}`} value={t.id}>{t.label}</option>)}
          </datalist>
          <label className="form"><span className="small muted">Notes</span>
            <textarea rows={3} value={b.notes} onChange={(e) => update({ notes: e.target.value })} placeholder="anything else; mark guesses as such" />
          </label>
        </div>
      )}
    </Card>
  );
}

function StringRows({ values, onChange, placeholder, addLabel }: { values: string[]; onChange: (v: string[]) => void; placeholder: string; addLabel: string }) {
  return (
    <div className="stack tight">
      {values.map((v, i) => (
        <div key={i} className="row gap">
          <input className="grow" value={v} placeholder={placeholder} onChange={(e) => onChange(values.map((x, j) => (j === i ? e.target.value : x)))} />
          <button className="ghost small danger" title="Remove" onClick={() => onChange(values.filter((_, j) => j !== i))}>✕</button>
        </div>
      ))}
      <div><button className="small" onClick={() => onChange([...values, ""])}>{addLabel}</button></div>
    </div>
  );
}

function EventRows({ values, onChange }: { values: BriefEvent[]; onChange: (v: BriefEvent[]) => void }) {
  const set = (i: number, patch: Partial<BriefEvent>) => onChange(values.map((x, j) => (j === i ? { ...x, ...patch } : x)));
  return (
    <div className="stack tight">
      {values.length > 0 && (
        <table className="grid dense">
          <thead><tr><th>Name</th><th>Start</th><th>End</th><th>Note</th><th /></tr></thead>
          <tbody>
            {values.map((ev, i) => (
              <tr key={i}>
                <td><input value={ev.name} placeholder="e.g. Holiday promo" onChange={(e) => set(i, { name: e.target.value })} /></td>
                <td><input value={ev.start ?? ""} placeholder="YYYY-MM-DD" size={11} onChange={(e) => set(i, { start: e.target.value || null })} /></td>
                <td><input value={ev.end ?? ""} placeholder="YYYY-MM-DD" size={11} onChange={(e) => set(i, { end: e.target.value || null })} /></td>
                <td style={{ width: "50%" }}><input style={{ width: "100%" }} value={ev.note} onChange={(e) => set(i, { note: e.target.value })} /></td>
                <td><button className="ghost small danger" title="Remove" onClick={() => onChange(values.filter((_, j) => j !== i))}>✕</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div><button className="small" onClick={() => onChange([...values, { name: "", start: null, end: null, note: "" }])}>Add event</button></div>
    </div>
  );
}

function NoteRows({ values, onChange, datalistId }: { values: ChannelNote[]; onChange: (v: ChannelNote[]) => void; datalistId: string }) {
  const set = (i: number, patch: Partial<ChannelNote>) => onChange(values.map((x, j) => (j === i ? { ...x, ...patch } : x)));
  return (
    <div className="stack tight">
      {values.length > 0 && (
        <table className="grid dense">
          <thead><tr><th>Target (variable, driver or channel type)</th><th>Note</th><th /></tr></thead>
          <tbody>
            {values.map((n, i) => (
              <tr key={i}>
                <td style={{ width: "30%" }}><input style={{ width: "100%" }} list={datalistId} value={n.target} onChange={(e) => set(i, { target: e.target.value })} /></td>
                <td><input style={{ width: "100%" }} value={n.note} onChange={(e) => set(i, { note: e.target.value })} /></td>
                <td><button className="ghost small danger" title="Remove" onClick={() => onChange(values.filter((_, j) => j !== i))}>✕</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div><button className="small" onClick={() => onChange([...values, { target: "", note: "" }])}>Add channel note</button></div>
    </div>
  );
}
