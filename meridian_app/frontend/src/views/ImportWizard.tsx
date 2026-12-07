/**
 * Import wizard (S4): build packages by hand from the same ImportSpec the agents use.
 *   start   data file + sheet, optional dictionary sheet, title -> suggest_import
 *   editor  problems, time, variants, split groups, variables (edits saved as a new version
 *           with edit_import_spec), preview_import, build_package (job), version history
 * Routes: #/p/{pid}/data/import[?file=<id>] and #/p/{pid}/data/import?spec=<id>.
 */
import { useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import {
  fmtTime, href, navigate, useFiles, useImportPreview, useImportSpec, useImportSpecs, useInspect, useJobs, usePackages, useTaxonomy,
  type Route,
} from "../lib";
import { Banner, Stepper, Tabs, useConfirm } from "../components";
import { Badge, Collapsible, Empty, ErrorBox, Panel, Progress, Spinner } from "../ui";
import { DerivedPanel, derivedProblems, fromSpec, toDerivedEdits, type DV } from "./DerivedPanel";
import { ProfileView } from "./FileInspector";
import { IssueCountBadges, PackageStatusBadge, roleCounts } from "./PackageBits";
import { isUnassigned, missingReasons, RolesTable, toEdits, type Edits, type FilterRequest, type RoleRow } from "./RolesTable";
import { IssueGroups } from "./ValidationPanel";

type Spec = S["ImportSpecView"];
type TimeSpec = S["TimeSpec"];
type VariantSpec = S["VariantSpec"];
type SplitGroup = S["SplitGroup"];

export const importRoute = (pid: string, q: Route["q"] = {}): Route => ({ pid, tab: "data", item: "import", q });
const specRoute = (pid: string, id: number) => importRoute(pid, { spec: String(id) });
const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

/** The wizard's three stages; the editor shows where a spec stands. */
const STEPS = [
  { id: "source", label: "Choose the data" },
  { id: "map", label: "Check the mapping" },
  { id: "build", label: "Preview and build" },
];

export function ImportWizard({ pid, specId, fileId }: { pid: string; specId?: number; fileId?: number }) {
  if (specId != null && Number.isFinite(specId)) return <SpecEditor key={specId} pid={pid} specId={specId} />;
  return <ImportStart key={fileId ?? "none"} pid={pid} fileId={fileId} />;
}

function sourceLabel(src: { file_id?: number | null; prep_output?: string | null; sheet?: string | null }, files: S["FileOut"][]): string {
  const base = src.file_id != null ? files.find((f) => f.id === src.file_id)?.filename ?? `file ${src.file_id}` : src.prep_output ?? "?";
  return src.sheet ? `${base} · ${src.sheet}` : base;
}

// ------------------------------------------------------------------ start

type DictKey = "code" | "name" | "driver" | "type";
const DICT_KEYS: DictKey[] = ["code", "name", "driver", "type"];
const DICT_GUESS: Record<DictKey, RegExp> = { code: /code|variable|column|field|^id$/i, name: /name|label|desc/i, driver: /driver|channel|tactic/i, type: /type|category|class/i };
const DICT_HELP: Record<DictKey, string> = {
  code: "column holding the data column / variable code (required)", name: "display name", driver: "driver (media channel group)", type: "channel type",
};

function guessDict(cols: string[]): Record<DictKey, string> {
  const out: Record<DictKey, string> = { code: "", name: "", driver: "", type: "" };
  const taken = new Set<string>();
  for (const k of DICT_KEYS) {
    const c = cols.find((x) => !taken.has(x) && DICT_GUESS[k].test(x));
    if (c) { out[k] = c; taken.add(c); }
  }
  return out;
}

function ImportStart({ pid, fileId }: { pid: string; fileId?: number }) {
  const qc = useQueryClient();
  const files = useFiles(pid).data ?? [];
  const [chosen, setChosen] = useState<number | undefined>(fileId);
  const file = chosen ?? (files.find((f) => /model.?data/i.test(f.filename)) ?? files[0])?.id;
  const [sheet, setSheet] = useState<string | undefined>();
  const prof = useInspect(pid, file, sheet);
  const [useDict, setUseDict] = useState(false);
  const [dChosen, setDChosen] = useState<number | undefined>();
  const dFile = dChosen ?? (files.find((f) => f.id !== file && /dictionary|report|meridian|lookup/i.test(f.filename)) ?? files.find((f) => f.id !== file))?.id;
  const [dSheet, setDSheet] = useState<string | undefined>();
  const dprof = useInspect(pid, useDict ? dFile : undefined, dSheet);
  const [pick, setPick] = useState<Partial<Record<DictKey, string>>>({});
  const [title, setTitle] = useState("");
  const dcols = useMemo(() => dprof.data?.columns.map((c) => c.name) ?? [], [dprof.data]);
  const guess = useMemo(() => guessDict(dcols), [dcols]);
  const dval = (k: DictKey) => (pick[k] !== undefined ? pick[k]! : guess[k]);
  const dictionary: S["DictionaryRef"] | null = useDict && dFile != null && dval("code")
    ? { file_id: dFile, sheet: dSheet ?? dprof.data?.sheet ?? null, code: dval("code"), name: dval("name") || null, driver: dval("driver") || null, type: dval("type") || null }
    : null;
  const suggest = useMutation({
    mutationFn: () => api.suggestImport(pid, { file_id: file!, sheet: sheet ?? prof.data?.sheet ?? null, dictionary, title: title.trim() }),
    onSuccess: (v) => {
      qc.setQueryData(["import-spec", pid, v.spec_id], v);
      qc.invalidateQueries({ queryKey: ["import-specs", pid] });
      navigate(specRoute(pid, v.spec_id));
    },
  });
  const ready = file != null && !prof.error && (!useDict || !!dictionary);

  return (
    <div className="data-page">
      <Stepper steps={STEPS} current="source" label="Import progress" testid="import-steps" />
      <Panel title="New import: source">
        {files.length === 0 && <Empty>Upload the data (and dictionary) files first, in Files &amp; packages.</Empty>}
        {files.length > 0 && (
          <form className="stack tight" onSubmit={(e) => { e.preventDefault(); if (ready) suggest.mutate(); }}>
            <div className="form-grid">
              <label>Data file
                <select value={file ?? ""} onChange={(e) => { setChosen(Number(e.target.value)); setSheet(undefined); }} data-testid="import-file">
                  {files.map((f) => <option key={f.id} value={f.id}>{f.filename}</option>)}
                </select>
              </label>
              <label>Sheet
                <select value={sheet ?? prof.data?.sheet ?? ""} onChange={(e) => setSheet(e.target.value)} disabled={!prof.data?.sheets?.length}>
                  {!prof.data?.sheets?.length && <option value="">{prof.isFetching ? "reading…" : "(not a workbook)"}</option>}
                  {prof.data?.sheets?.map((s) => <option key={s} value={s}>{s}</option>)}
                </select>
              </label>
              <label className="span-2">Title (package name stem)
                <input placeholder="default: the project name" value={title} onChange={(e) => setTitle(e.target.value)} />
              </label>
            </div>
            <label className="check"><input type="checkbox" checked={useDict} onChange={(e) => setUseDict(e.target.checked)} /> Apply names and drivers from a dictionary sheet</label>
            {useDict && (
              <div className="group-edit">
                <div className="form-grid">
                  <label>Dictionary file
                    <select value={dFile ?? ""} onChange={(e) => { setDChosen(Number(e.target.value)); setDSheet(undefined); setPick({}); }}>
                      {files.map((f) => <option key={f.id} value={f.id}>{f.filename}</option>)}
                    </select>
                  </label>
                  <label>Sheet
                    <select value={dSheet ?? dprof.data?.sheet ?? ""} onChange={(e) => { setDSheet(e.target.value); setPick({}); }} disabled={!dprof.data?.sheets?.length}>
                      {!dprof.data?.sheets?.length && <option value="">{dprof.isFetching ? "reading…" : "(not a workbook)"}</option>}
                      {dprof.data?.sheets?.map((s) => <option key={s} value={s}>{s}</option>)}
                    </select>
                  </label>
                  {DICT_KEYS.map((k) => (
                    <label key={k} title={DICT_HELP[k]}>{k} column{k === "code" ? " *" : ""}
                      <select value={dval(k)} onChange={(e) => setPick({ ...pick, [k]: e.target.value })} className={k === "code" && !dval(k) ? "invalid" : ""}>
                        <option value="">{k === "code" ? "— choose —" : "(none)"}</option>
                        {dcols.map((c) => <option key={c} value={c}>{c}</option>)}
                      </select>
                    </label>
                  ))}
                </div>
                <ErrorBox error={dprof.error} />
                {dprof.data && (
                  <Collapsible title={<span className="small">Dictionary sheet: {dprof.data.n_rows} rows × {dprof.data.n_cols} columns</span>}>
                    <ProfileView profile={dprof.data} />
                  </Collapsible>
                )}
              </div>
            )}
            <div className="row gap">
              <button className="primary" type="submit" disabled={!ready || suggest.isPending} data-testid="suggest-import">
                {suggest.isPending ? "Drafting…" : "Draft import spec"}
              </button>
              <span className="muted small">Detects the time column, pairs media, guesses KPI / price, split groups and exclusions. Nothing is built yet.</span>
            </div>
            <ErrorBox error={suggest.error || prof.error} />
            {prof.data && (
              <Collapsible title={<span className="small">Data sheet: {prof.data.n_rows} rows × {prof.data.n_cols} columns (column profile, first rows)</span>}>
                <ProfileView profile={prof.data} />
              </Collapsible>
            )}
          </form>
        )}
      </Panel>
      <SpecHistory pid={pid} />
    </div>
  );
}

// ------------------------------------------------------------------ editor

const TABLE_FILE = /\.(xlsx|xlsm|xls|csv|tsv|parquet)$/i;

/** Re-point a spec at another upload in the same layout: a new version keeps every decision. */
function ApplyToFile({ pid, spec, onClose }: { pid: string; spec: Spec; onClose: () => void }) {
  const qc = useQueryClient();
  const files = (useFiles(pid).data ?? []).filter((f) => TABLE_FILE.test(f.filename));
  const newest = [...files].sort((a, b) => b.id - a.id).find((f) => f.id !== spec.source.file_id);
  const [chosen, setChosen] = useState<number | undefined>();
  const file = chosen ?? newest?.id ?? files[0]?.id;
  const [sheet, setSheet] = useState<string | undefined>();
  const prof = useInspect(pid, file, undefined);
  const sheets = prof.data?.sheets ?? [];
  const sh = sheet ?? (spec.source.sheet && sheets.includes(spec.source.sheet) ? spec.source.sheet : sheets[0]);
  const same = file === spec.source.file_id && (sh ?? null) === (spec.source.sheet ?? null);
  const apply = useMutation({
    mutationFn: () => api.applySpecToFile(pid, { spec_id: spec.spec_id, file_id: file!, sheet: sheets.length ? sh ?? null : null }),
    onSuccess: (v) => {
      qc.setQueryData(["import-spec", pid, v.spec_id], v);
      qc.invalidateQueries({ queryKey: ["import-specs", pid] });
      onClose();
      navigate(specRoute(pid, v.spec_id));
    },
  });
  return (
    <div className="card stack tight" data-testid="apply-to-file">
      <div className="small muted">
        For newer data in the same layout (e.g. next quarter's delivery). The new version keeps every decision for columns that
        are still there; new columns come in unassigned, and its note lists what changed. Upload the file first, in Files &amp; packages.
      </div>
      <div className="row gap wrap">
        <label className="inline small">File
          <select value={file ?? ""} onChange={(e) => { setChosen(Number(e.target.value)); setSheet(undefined); }} data-testid="apply-file">
            {files.map((f) => <option key={f.id} value={f.id}>{f.filename}{f.id === spec.source.file_id ? " (current)" : ""}</option>)}
          </select>
        </label>
        <label className="inline small">Sheet
          <select value={sh ?? ""} onChange={(e) => setSheet(e.target.value)} disabled={!sheets.length}>
            {!sheets.length && <option value="">{prof.isFetching ? "reading…" : "(not a workbook)"}</option>}
            {sheets.map((x) => <option key={x} value={x}>{x}</option>)}
          </select>
        </label>
        <button className="primary small" disabled={file == null || same || apply.isPending} data-testid="apply-go"
                title={same ? "This spec already reads that file and sheet" : undefined} onClick={() => apply.mutate()}>
          {apply.isPending ? "Applying…" : "Create new version"}
        </button>
        <button className="ghost small" onClick={onClose}>Cancel</button>
      </div>
      {apply.error && <ErrorBox error={apply.error} />}
    </div>
  );
}

const specRow = (v: S["VariableRow"]): RoleRow => ({
  id: v.id, name: v.name, role: v.role, driver: v.driver, channel_type: v.channel_type, period: v.period, unit: v.unit,
  reason: v.reason, columns: v.columns.join(" / "),
});

function SpecEditor({ pid, specId }: { pid: string; specId: number }) {
  const qc = useQueryClient();
  const q = useImportSpec(pid, specId);
  const spec = q.data;
  const files = useFiles(pid).data ?? [];
  const channelTypes = (useTaxonomy(pid).data?.channel_types ?? []).map((t) => t.id);
  const src = useInspect(pid, spec?.source.file_id ?? undefined, spec?.source.sheet ?? undefined);
  const [edits, setEdits] = useState<Edits>({});
  const [time, setTime] = useState<TimeSpec | null>(null);
  const [variants, setVariants] = useState<VariantSpec[] | null>(null);
  const [groups, setGroups] = useState<SplitGroup[] | null>(null);
  const [note, setNote] = useState("");
  const [previewOn, setPreviewOn] = useState(false);
  const [build, setBuild] = useState<S["JobHandle"] | null>(null);
  const [filterReq, setFilterReq] = useState<FilterRequest | null>(null);
  const [applyOpen, setApplyOpen] = useState(false);
  const [derived, setDerived] = useState<DV[] | null>(null);
  const [tab, setTab] = useState("variables");
  const rows = useMemo(() => (spec?.variables ?? []).map(specRow), [spec]);
  const preview = useImportPreview(pid, specId, previewOn);
  const nEdits = Object.keys(edits).length;
  const dirty = nEdits > 0 || time != null || variants != null || groups != null || derived != null;
  const missing = missingReasons(rows, edits);
  const nUnassigned = rows.filter(isUnassigned).length;

  const save = useMutation({
    mutationFn: () => api.editImportSpec(pid, {
      spec_id: specId, edits: toEdits(edits), time: time ?? undefined, split_groups: groups ?? undefined, variants: variants ?? undefined,
      ...(derived ? toDerivedEdits(derived, fromSpec(spec?.derived)) : {}),
      note: note.trim(),
    }),
    onSuccess: (v) => {
      qc.setQueryData(["import-spec", pid, v.spec_id], v);
      qc.invalidateQueries({ queryKey: ["import-specs", pid] });
      navigate(specRoute(pid, v.spec_id));
    },
  });
  const buildJob = useMutation({ mutationFn: () => api.buildPackage(pid, { spec_id: specId }), onSuccess: setBuild });
  const discard = () => { setEdits({}); setTime(null); setVariants(null); setGroups(null); setDerived(null); setNote(""); };

  if (q.error) return <><ErrorBox error={q.error} /><SpecHistory pid={pid} /></>;
  if (!spec) return <div className="computing"><Spinner /> Loading import spec v{specId}…</div>;

  const t = time ?? spec.time;
  const vs = variants ?? spec.variants;
  const gs = groups ?? spec.split_groups;
  const setT = (next: TimeSpec) => setTime(same(next, spec.time) ? null : next);
  const setVs = (next: VariantSpec[]) => setVariants(same(next, spec.variants) ? null : next);
  const setGs = (next: SplitGroup[]) => setGroups(same(next, spec.split_groups) ? null : next);
  const savedDerived = fromSpec(spec.derived);
  const dv = derived ?? savedDerived;
  const setDv = (next: DV[]) => setDerived(same(next, savedDerived) ? null : next);
  // the form's own checks (names, required fields) plus what the server reports for the saved version
  const formIssues = derivedProblems(dv, new Set(spec.variables.map((v) => v.id)));
  const serverIssues = spec.problems.filter((p) => /^derived\b/i.test(p));
  const transforms: Record<string, string> = {};
  for (const v of preview.data?.variants ?? []) for (const x of v.dictionary ?? []) if (x.transform && !(x.id in transforms)) transforms[x.id] = x.transform;
  const nameOf = (id: string) => rows.find((r) => r.id === id)?.name;
  const timeCols = [...new Set([spec.time.column, ...(src.data?.columns.map((c) => c.name) ?? []), ...spec.variables.flatMap((v) => v.columns)])];
  const tcol = src.data?.columns.find((c) => c.name === t.column);
  const kinds = (["as_delivered", "pooled"] as const).filter((k) => !vs.some((v) => v.kind === k));
  const previewErrors = preview.data?.variants.some((v) => v.validation.issues.some((i) => i.severity === "error")) ?? false;
  const buildWhy = dirty ? "Save your edits first: the build uses the saved version"
    : spec.problems.length ? "Fix the problems first"
      : previewErrors ? "The preview has validation errors" : undefined;
  const changes = [nEdits && `${nEdits} variable${nEdits === 1 ? "" : "s"}`, time && "time", variants && "variants", groups && "split groups", derived && "derived variables"].filter(Boolean);

  const step = !dirty && spec.problems.length === 0 ? "build" : "map";
  const edited = (on: unknown) => (on ? " (edited)" : "");

  return (
    <div className="data-page" data-testid="spec-editor">
      <Stepper steps={STEPS} current={step} label="Import progress" testid="import-steps" />
      <Panel title={<>Import spec <span className="mono">v{spec.spec_id}</span>{spec.parent_id != null && (
        <span className="muted"> ← <a className="mono" href={href(specRoute(pid, spec.parent_id))}>v{spec.parent_id}</a></span>)}</>} actions={
        <div className="row gap">
          <button className={applyOpen ? "on" : ""} disabled={spec.source.file_id == null} data-testid="apply-to-file-open"
                  title={spec.source.file_id == null ? "This spec reads a data-prep output: ask the data-prep agent to redo that preparation on the new file"
                    : "Use this spec's decisions on another file in the same layout (e.g. next quarter's delivery)"}
                  onClick={() => setApplyOpen(!applyOpen)}>Apply to another file</button>
          <a className="button" href={href(importRoute(pid))}>New import</a>
        </div>
      }>
        {applyOpen && <ApplyToFile pid={pid} spec={spec} onClose={() => setApplyOpen(false)} />}
        <div className="kv-row small">
          <span>source <b>{sourceLabel(spec.source, files)}</b></span>
          {spec.dictionary && <span>dictionary <b>{sourceLabel({ file_id: spec.dictionary.file_id, sheet: spec.dictionary.sheet }, files)}</b> (code: <span className="mono">{spec.dictionary.code}</span>)</span>}
          <span>{spec.n_variables} variables: {roleCounts(spec.roles)}</span>
        </div>
        {spec.note && <div className="small muted" data-testid="spec-note">{spec.note}</div>}
        {spec.problems.length > 0 ? (
          <Banner tone="bad" testid="spec-problems" actions={nUnassigned > 0 && (
            <button className="ui-btn" data-size="sm" data-testid="show-unassigned"
                    onClick={() => { setTab("variables"); setFilterReq({ role: "unassigned", n: (filterReq?.n ?? 0) + 1 }); }}>
              Show the {nUnassigned} unassigned variable{nUnassigned === 1 ? "" : "s"}
            </button>
          )}>
            <b>{spec.problems.length} problem{spec.problems.length === 1 ? " blocks" : "s block"} the build</b>
            <ul className="problem-list">{spec.problems.map((pr, i) => <li key={i}>{pr}</li>)}</ul>
            {dirty && <div className="small">These are for the saved version; save your edits to re-check.</div>}
          </Banner>
        ) : <Banner tone="ok" testid="spec-ok">No problems: preview it, then build.</Banner>}
      </Panel>

      <Tabs label="Import mapping" value={tab} onChange={setTab} testid="spec-tabs" tabs={[
        { id: "variables", testid: "spec-tab-variables",
          label: `Variables (${rows.length})${nUnassigned ? `, ${nUnassigned} unassigned` : ""}${edited(nEdits)}`,
          content: (
            <Panel title={<>Variables <span className="muted small">{rows.length}</span></>}>
              <RolesTable rows={rows} edits={edits} onChange={setEdits} editable highlight={null} filterRequest={filterReq} channelTypes={channelTypes} testid="spec-variables" />
            </Panel>
          ) },
        { id: "time", testid: "spec-tab-time", label: `Time${edited(time)}`, content: (
        <Panel title="Time">
          <div className="form-grid">
            <label>Column
              <select value={t.column} onChange={(e) => setT({ ...t, column: e.target.value })} className={time && time.column !== spec.time.column ? "changed" : ""}>
                {timeCols.map((c) => <option key={c} value={c}>{c}</option>)}
              </select>
            </label>
            <label>Kind
              <select value={t.kind} onChange={(e) => setT({ ...t, kind: e.target.value as TimeSpec["kind"] })} className={time && time.kind !== spec.time.kind ? "changed" : ""}>
                <option value="date">date</option>
                <option value="week_code">week code (week zero + 7 × code)</option>
                <option value="excel_serial">Excel serial</option>
              </select>
            </label>
            {t.kind === "week_code" && (
              <label>Week zero
                <input type="date" value={t.week_zero} onChange={(e) => setT({ ...t, week_zero: e.target.value })} />
              </label>
            )}
          </div>
          {tcol && <div className="small muted">{tcol.name}: {tcol.hint}, {tcol.dtype}, {String(tcol.min ?? "")} … {String(tcol.max ?? "")}, {tcol.distinct} distinct</div>}
        </Panel>
        ) },
        { id: "variants", testid: "spec-tab-variants", label: `Variants (${vs.length})${edited(variants)}`, content: (
        <Panel title="Variants (one package each)">
          <div className="stack tight">
            {vs.map((v, i) => (
              <div key={i} className="row gap wrap">
                <span className="badge muted" title={v.kind === "pooled" ? "kept media summed per driver; split totals in, parts out" : "variables as listed; split parts in, totals out"}>{v.kind}</span>
                <label className="inline small">variant
                  <input value={v.variant} style={{ width: 110 }} onChange={(e) => setVs(vs.map((x, j) => (j === i ? { ...x, variant: e.target.value } : x)))} />
                </label>
                <label className="inline small grow" style={{ minWidth: 200 }}>name
                  <input className="grow" value={v.name} onChange={(e) => setVs(vs.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))} />
                </label>
                <button className="ghost small danger" disabled={vs.length <= 1} title={vs.length <= 1 ? "A spec needs at least one variant" : "Don't build this variant"}
                        onClick={() => setVs(vs.filter((_, j) => j !== i))}>Remove</button>
              </div>
            ))}
            {kinds.length > 0 && (
              <div className="row gap">
                {kinds.map((k) => (
                  <button key={k} className="small" onClick={() => setVs([...vs, {
                    kind: k, variant: k, description: "",
                    name: `${(vs[0]?.name ?? "package").replace(/\s*\((as delivered|pooled)\)$/, "")} (${k === "pooled" ? "pooled" : "as delivered"})`,
                  }])}>+ {k} variant</button>
                ))}
              </div>
            )}
            <div className="small muted">as_delivered keeps year splits (parts in, totals out). Add pooled only if you want media summed per driver across years (totals in, parts out).</div>
          </div>
        </Panel>
        ) },
        { id: "splits", testid: "spec-tab-splits", label: `Split groups (${gs.length})${edited(groups)}`, content: (
      <Panel title={`Split groups (${gs.length}${spec.split_groups.length !== gs.length ? ` of ${spec.split_groups.length}` : ""})`}>
        {spec.split_groups.length === 0 ? <Empty>No split groups: no total column equals the sum of its year parts.</Empty> : (
          <>
            <table className="grid dense">
              <thead><tr><th>Total</th><th /><th>Year parts</th><th /></tr></thead>
              <tbody>
                {spec.split_groups.map((g) => {
                  const kept = gs.some((x) => x.total === g.total);
                  return (
                    <tr key={g.total} className={kept ? "" : "removed"}>
                      <td><span className="mono">{g.total}</span> {nameOf(g.total) && nameOf(g.total) !== g.total && <span className="muted small">{nameOf(g.total)}</span>}</td>
                      <td>=</td>
                      <td className="mono small">{g.parts.join(" + ")}</td>
                      <td>
                        <button className="ghost small" onClick={() => setGs(kept ? gs.filter((x) => x.total !== g.total)
                          : spec.split_groups.filter((x) => x.total === g.total || gs.some((y) => y.total === x.total)))}>
                          {kept ? "Remove" : "Restore"}
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            <div className="small muted">A removed group's total and parts are used as their roles say: make sure they don't double count.</div>
          </>
        )}
      </Panel>
        ) },
        { id: "derived", testid: "spec-tab-derived", label: `Derived (${dv.length})${edited(derived)}`, content: (
      <DerivedPanel pid={pid} spec={spec} draft={dv} onChange={setDv} transforms={transforms}
                    extraProblems={derived ? formIssues : [...formIssues, ...serverIssues]} />
        ) },
      ]} />

      {dirty && (
        <div className="savebar" data-testid="spec-savebar">
          <div className="row gap wrap">
            <b>Unsaved: {changes.join(" · ")}</b>
            <input className="grow" placeholder="Note (why; shown in the history)" value={note} onChange={(e) => setNote(e.target.value)} />
            <button className="primary" disabled={missing.length > 0 || formIssues.length > 0 || save.isPending} onClick={() => save.mutate()} data-testid="save-spec">
              {save.isPending ? "Saving…" : `Save as new version (← v${spec.spec_id})`}
            </button>
            <button onClick={discard}>Discard edits</button>
          </div>
          {missing.length > 0 && <div className="small bad-text">A reason is required for excluded / other variables: {missing.join(", ")}</div>}
          {formIssues.length > 0 && <div className="small bad-text">Derived variables: {formIssues.join("; ")}</div>}
          <ErrorBox error={save.error} />
        </div>
      )}

      <Panel title="Preview and build" actions={
        <>
          <button disabled={dirty || preview.isFetching} onClick={() => (previewOn ? preview.refetch() : setPreviewOn(true))} data-testid="preview-import"
                  title={dirty ? "Save your edits first: the preview uses the saved version" : "Build the packages without saving"}>
            {preview.isFetching ? "Previewing…" : "Preview"}
          </button>
          <span title={buildWhy}>
            <button className="primary" disabled={!!buildWhy || buildJob.isPending} onClick={() => buildJob.mutate()} data-testid="build-package">Build packages</button>
          </span>
        </>
      }>
        {!previewOn && !build && <div className="muted small">Preview shows each variant's package id, weeks, roles and validation, without saving anything.</div>}
        {preview.isFetching && !preview.data && <div className="computing"><Spinner /> Building a preview…</div>}
        <ErrorBox error={preview.error || buildJob.error} />
        {preview.data && <PreviewView pid={pid} p={preview.data} />}
        <BuildStatus pid={pid} handle={build} onClose={() => setBuild(null)} />
      </Panel>

      <SpecHistory pid={pid} current={spec} dirty={dirty} />
    </div>
  );
}

function PreviewView({ pid, p }: { pid: string; p: S["ImportPreview"] }) {
  return (
    <div className="stack tight" data-testid="import-preview">
      {p.problems.length > 0 && <div className="problems"><b>Problems</b><ul>{p.problems.map((x, i) => <li key={i}>{x}</li>)}</ul></div>}
      {p.variants.map((v) => {
        const issues = v.validation.issues;
        const n = (sev: string) => issues.filter((i) => i.severity === sev).length;
        const ex = p.existing[v.package_id];
        return (
          <div key={v.package_id} className="variant-card">
            <div className="row gap wrap">
              <b>{v.name}</b> <span className="muted">{v.variant || v.kind}</span>
              <span className="mono small">{v.package_id}</span>
              {ex ? <span className="small">already exists <PackageStatusBadge status={ex} /> <a href={href({ pid, tab: "data", item: v.package_id })}>open</a></span>
                : <span className="badge run">new</span>}
            </div>
            <div className="kv-row small">
              <span>weeks <b>{v.start}</b> → <b>{v.end}</b> ({v.n_times})</span>
              <span>{roleCounts(v.roles)}</span>
            </div>
            <div className="row gap">
              <IssueCountBadges errors={n("error")} warnings={n("warning")} />
              {n("info") > 0 && <span className="badge muted">{n("info")} info</span>}
            </div>
            {issues.length > 0 && (
              <Collapsible open={n("error") > 0} title={<span className="small">validation issues ({issues.length})</span>}>
                <IssueGroups issues={issues} />
              </Collapsible>
            )}
          </div>
        );
      })}
    </div>
  );
}

/** Live status of a build_package job, then links to the packages it saved. */
function BuildStatus({ pid, handle, onClose }: { pid: string; handle: S["JobHandle"] | null; onClose: () => void }) {
  const jobs = useJobs(pid, false).data ?? [];
  const pkgs = usePackages(pid).data ?? [];
  if (!handle) return null;
  const j = jobs.find((x) => x.id === handle.job_id);
  const status = j?.status ?? handle.status ?? "queued";
  const pr = (j?.progress ?? {}) as { phase?: string; message?: string; fraction?: number | null };
  const err = (j?.error ?? null) as { type?: string; message?: string } | null;
  const res = (j?.result ?? null) as {
    package_ids?: string[]; status?: Record<string, string>;
    validation?: Record<string, { variant?: string; n_errors?: number; n_warnings?: number }>;
  } | null;
  return (
    <div className={`flash ${status === "failed" ? "failed" : ""}`} data-testid="build-status">
      <div className="row gap">
        <span>Build job #{handle.job_id}</span><Badge status={status} />
        {status === "running" && <span className="grow"><Progress fraction={pr.fraction} /></span>}
        {status === "running" && pr.message && <span className="small muted">{pr.message}</span>}
        <span className="grow" />
        <button className="link" onClick={onClose}>dismiss</button>
      </div>
      {err && <div className="small bad-text">{err.type}: {err.message}</div>}
      {status === "succeeded" && !!res?.package_ids?.length && (
        <ul className="notes">
          {res.package_ids.map((id) => {
            const p = pkgs.find((x) => x.id === id);
            const v = res.validation?.[id];
            return (
              <li key={id}>
                <a href={href({ pid, tab: "data", item: id })}>{p?.name ?? id}</a> <span className="mono small muted">{id}</span>{" "}
                {(v?.variant || p?.variant) && <span className="small">{v?.variant || p?.variant}</span>}{" "}
                <PackageStatusBadge status={p?.status ?? res.status?.[id]} />{" "}
                {v && <IssueCountBadges errors={v.n_errors ?? 0} warnings={v.n_warnings ?? 0} />}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

/** Saved spec versions, newest first; the open one and its ancestors are marked. Collapsed by
 *  default: it's reference material, not part of the main flow. */
function SpecHistory({ pid, current, dirty = false }: { pid: string; current?: Spec; dirty?: boolean }) {
  const specs = useImportSpecs(pid);
  const files = useFiles(pid).data ?? [];
  const confirm = useConfirm();
  const list = specs.data ?? [];
  const lineage = new Set<number>();
  if (current) {
    const parent = new Map(list.map((s) => [s.spec_id, s.parent_id]));
    parent.set(current.spec_id, current.parent_id);
    for (let id: number | null | undefined = current.spec_id; id != null && !lineage.has(id); id = parent.get(id)) lineage.add(id);
  }
  const open = async (e: React.MouseEvent, id: number) => {
    if (!dirty) return;
    e.preventDefault();
    const ok = await confirm({ title: "Discard your unsaved edits?", tone: "danger", confirmLabel: "Discard and open",
                               body: `Opening v${id} drops the changes you haven't saved in v${current?.spec_id}.` });
    if (ok) navigate(specRoute(pid, id));
  };
  return (
    <details className="ui-details" data-testid="spec-history-section">
      <summary>Import spec history <span className="ui-muted">({list.length} version{list.length === 1 ? "" : "s"})</span></summary>
      <ErrorBox error={specs.error} />
      {list.length === 0 && !specs.isLoading && <Empty>No import specs yet.</Empty>}
      {list.length > 0 && (
        <div className="scroll-y">
          <table className="grid dense" data-testid="spec-history">
            <thead><tr><th>Version</th><th>Note</th><th>Source</th><th className="num">Variables</th><th>By</th><th>Created</th><th /></tr></thead>
            <tbody>
              {list.map((s) => {
                const isCur = s.spec_id === current?.spec_id;
                return (
                  <tr key={s.spec_id} className={isCur ? "selected" : ""}>
                    <td className="nowrap">
                      <span className="mono">v{s.spec_id}</span>{s.parent_id != null && <span className="muted mono"> ← v{s.parent_id}</span>}
                      {!isCur && lineage.has(s.spec_id) && <> <span className="badge muted">ancestor</span></>}
                    </td>
                    <td className="small">{s.note}</td>
                    <td className="small">{sourceLabel(s.source, files)}</td>
                    <td className="num">{s.n_variables}</td>
                    <td className="small">{s.created_by}</td>
                    <td className="small nowrap">{fmtTime(s.created_at)}</td>
                    <td>
                      {isCur ? <span className="muted small">open</span> : (
                        <a className="button small" href={href(specRoute(pid, s.spec_id))} onClick={(e) => open(e, s.spec_id)}>Open</a>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </details>
  );
}
