/** Small shared helpers: hash routing, number formatting, query hooks. */
import { useEffect, useState } from "react";
import { flushSync } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { api, type Raw, type S } from "./api/client";

// ---------------------------------------------------------------- routing
/** Routes: #/ (projects), #/settings (company defaults), #/gallery (components), #/p/{pid}/{tab}/{item?}?{query} */
export interface Route { pid?: string; tab: string; item?: string; q?: Record<string, string | undefined> }

export function parseHash(hash: string): Route {
  const raw = hash.replace(/^#\/?/, "");
  const qi = raw.indexOf("?");
  const path = qi >= 0 ? raw.slice(0, qi) : raw;
  const q = Object.fromEntries(new URLSearchParams(qi >= 0 ? raw.slice(qi + 1) : ""));
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
  if (parts[0] === "p" && parts[1]) return { pid: parts[1], tab: parts[2] || "overview", item: parts[3], q };
  if (parts[0] === "settings") return { tab: "settings", q };
  if (parts[0] === "gallery") return { tab: "gallery", q }; // component gallery (unlinked)
  return { tab: "projects", q };
}

export function href(r: Route): string {
  if (!r.pid) return r.tab === "settings" || r.tab === "gallery" ? `#/${r.tab}` : "#/";
  const path = "#/" + ["p", r.pid, r.tab, r.item].filter((x) => x != null && x !== "").map((x) => encodeURIComponent(String(x))).join("/");
  const qs = new URLSearchParams(Object.entries(r.q ?? {}).filter((e): e is [string, string] => e[1] != null && e[1] !== "")).toString();
  return qs ? `${path}?${qs}` : path;
}

export function navigate(r: Route) {
  window.location.hash = href(r);
}

/** Sets the tab title, most specific part first: "Configs · Demo brand · Meridian". */
export function useDocumentTitle(...parts: (string | null | undefined)[]) {
  const title = [...parts.filter(Boolean), "Meridian"].join(" · ");
  useEffect(() => { document.title = title; }, [title]);
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseHash(window.location.hash));
  useEffect(() => {
    let last = window.location.hash;
    const on = () => {
      const next = parseHash(window.location.hash);
      const pageChange = pathOf(window.location.hash) !== pathOf(last);
      last = window.location.hash;
      // a query change (a tab, a selected proposal, a filter) stays on the same page: no transition, no focus move
      if (!pageChange) { setRoute(next); return; }
      const update = () => flushSync(() => setRoute(next));
      if (!document.startViewTransition || document.visibilityState !== "visible") { update(); arrive(); return; }
      document.startViewTransition(update).finished.finally(arrive);
    };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

const pathOf = (hash: string) => hash.split("?")[0];

/** After a page change (per the view-transition guide's focus rule): start the new page at the top
 *  and put focus on its heading (or the main region while it loads), so keyboard and screen-reader
 *  users land on the new page instead of a link that no longer exists. */
function arrive() {
  const main = document.getElementById("main");
  if (main) main.scrollTop = 0;
  const target = document.getElementById("page-title") ?? main;
  target?.focus({ preventScroll: true });
}

// ---------------------------------------------------------------- formatting
type N = number | null | undefined;
const isNum = (x: N): x is number => typeof x === "number" && Number.isFinite(x);

export function fmt(x: N, digits = 2): string {
  if (!isNum(x)) return "—";
  return x.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits });
}
/** Compact money/volume: 40.5M, 3.2K. */
export function fmtBig(x: N): string {
  if (!isNum(x)) return "—";
  const a = Math.abs(x);
  if (a >= 1e9) return (x / 1e9).toFixed(2) + "B";
  if (a >= 1e6) return (x / 1e6).toFixed(2) + "M";
  if (a >= 1e3) return (x / 1e3).toFixed(1) + "K";
  return x.toFixed(a < 10 ? 2 : 0);
}
/** Value already in percent units (scorecard pct_* fields). */
export const fmtPct = (x: N, digits = 1) => (isNum(x) ? `${x.toFixed(digits)}%` : "—");
/** Fraction 0..1 shown as percent (MAPE, probabilities). */
export const fmtFrac = (x: N, digits = 1) => (isNum(x) ? `${(x * 100).toFixed(digits)}%` : "—");
export const fmtCI = (lo: N, hi: N, digits = 2) => (isNum(lo) && isNum(hi) ? `[${fmt(lo, digits)}, ${fmt(hi, digits)}]` : "");

/** Backend timestamps are UTC ISO strings, with or without an offset. */
export function parseTime(iso: string): Date {
  return new Date(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : iso + "Z");
}

export function fmtTime(iso?: string | null): string {
  if (!iso) return "—";
  const d = parseTime(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function fmtDuration(start?: string | null, end?: string | null): string {
  if (!start) return "";
  const t0 = parseTime(start).getTime();
  const t1 = end ? parseTime(end).getTime() : Date.now();
  if (Number.isNaN(t0) || Number.isNaN(t1)) return "";
  const s = Math.max(0, Math.round((t1 - t0) / 1000));
  return s < 90 ? `${s}s` : `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`;
}

export const errMsg = (e: unknown) => (e instanceof Error ? e.message : String(e));

// ---------------------------------------------------------------- queries
export const useProjectState = (pid: string) =>
  useQuery({ queryKey: ["state", pid], queryFn: () => api.getProjectState(pid) });
export const useFiles = (pid: string) => useQuery({ queryKey: ["files", pid], queryFn: () => api.listFiles(pid) });
export const usePackages = (pid: string) => useQuery({ queryKey: ["packages", pid], queryFn: () => api.listPackages(pid) });
export const usePackage = (pid: string, id?: string) =>
  useQuery({ queryKey: ["package", pid, id], enabled: !!id, queryFn: () => api.getPackage(pid, { package_id: id!, include_dictionary: true, include_validation: true }) });
export const useConfigs = (pid: string) => useQuery({ queryKey: ["configs", pid], queryFn: () => api.listConfigs(pid) });
export const useConfig = (pid: string, id?: string) =>
  useQuery({ queryKey: ["config", pid, id], enabled: !!id, queryFn: () => api.getConfig(pid, { config_id: id! }) });
/** App constants (sampler presets, prior parameter roles/families); they never change at runtime. */
export const useMeta = () => useQuery({ queryKey: ["meta"], queryFn: () => api.getMeta(), staleTime: Infinity });
export const useRuns = (pid: string) => useQuery({ queryKey: ["runs", pid], queryFn: () => api.listRuns(pid) });
/** The run Curves/Optimize open when none is chosen: the promoted (reference) run if it succeeded, else the newest succeeded run. */
export const defaultRunId = (runs: { id: number; status: string; promoted?: boolean }[]): number | undefined =>
  (runs.find((r) => r.promoted && r.status === "succeeded") ?? runs.find((r) => r.status === "succeeded"))?.id;
export const useRun = (pid: string, id?: number) =>
  useQuery({ queryKey: ["run", pid, id], enabled: id != null, queryFn: () => api.getRun(pid, { run_id: id! }) });
/** Weekly fit/decomposition series; "computing" until the backfill job finishes (job_finished refetches). */
export const useRunTimeseries = (pid: string, id: number, enabled: boolean) =>
  useQuery({ queryKey: ["run-timeseries", pid, id], enabled, queryFn: () => api.getRunTimeseries(pid, { run_id: id }) });
export const useJobs = (pid: string, activeOnly: boolean) =>
  useQuery({ queryKey: ["jobs", pid, activeOnly], queryFn: () => api.listJobs(pid, { active_only: activeOnly, limit: 50 }) });

// ---------------------------------------------------------------- business knowledge (S3)
/** Global (not per project): refreshed by the Settings page itself. */
export const useCompanyDefaults = () => useQuery({ queryKey: ["company-defaults"], queryFn: () => api.getCompanyDefaults() });
export const useBrief = (pid: string) => useQuery({ queryKey: ["brief", pid], queryFn: () => api.getBrief(pid) });
export const useExpectations = (pid: string, includeInactive = false) =>
  useQuery({ queryKey: ["expectations", pid, includeInactive], queryFn: () => api.listExpectations(pid, { include_inactive: includeInactive }) });
/** Channel type per variable of a package (default: the newest) plus the type vocabulary. */
export const useTaxonomy = (pid: string, packageId?: string | null) =>
  useQuery({ queryKey: ["taxonomy", pid, packageId ?? null], queryFn: () => api.getTaxonomy(pid, packageId ? { package_id: packageId } : {}) });
/** A config's prior (stage-0) checked against the active expectations. */
export const useConfigCheck = (pid: string, configId: string | undefined, enabled = true) =>
  useQuery({ queryKey: ["expectation-check", pid, "config", configId], enabled: !!configId && enabled,
    queryFn: () => api.checkExpectations(pid, { config_id: configId! }) });
/** A run's posterior checked against the active expectations. */
export const useRunCheck = (pid: string, runId: number | undefined, enabled = true) =>
  useQuery({ queryKey: ["expectation-check", pid, "run", runId], enabled: runId != null && enabled,
    queryFn: () => api.checkExpectations(pid, { run_id: runId! }) });
export const useProposals = (pid: string, configId?: string) =>
  useQuery({ queryKey: ["proposals", pid, configId ?? null],
    queryFn: () => api.listPriorProposals(pid, configId ? { config_id: configId } : {}) });
export const useProposal = (pid: string, id?: number) =>
  useQuery({ queryKey: ["proposal", pid, id], enabled: id != null, queryFn: () => api.getPriorProposal(pid, { proposal_id: id! }) });

// ---------------------------------------------------------------- data import + data-prep agent (S4)
/** A file's profile (sheets, columns, first rows). Uploads never change, so it is cached for good. */
export const useInspect = (pid: string, fileId: number | undefined, sheet?: string | null, rows = 10) =>
  useQuery({ queryKey: ["inspect", pid, fileId, sheet ?? null, rows], enabled: fileId != null, staleTime: Infinity,
    queryFn: () => api.inspectFile(pid, { file_id: fileId!, sheet: sheet ?? null, rows }) });
export const useImportSpecs = (pid: string) =>
  useQuery({ queryKey: ["import-specs", pid], queryFn: () => api.listImportSpecs(pid, { limit: 100 }) });
/** A spec version is immutable; its problems depend only on the source table. */
export const useImportSpec = (pid: string, id?: number) =>
  useQuery({ queryKey: ["import-spec", pid, id], enabled: id != null, queryFn: () => api.getImportSpec(pid, { spec_id: id!, full: false }) });
/** The packages a spec would build (ids, weeks, validation); `existing` follows package events. */
export const useImportPreview = (pid: string, id: number | undefined, enabled: boolean) =>
  useQuery({ queryKey: ["import-preview", pid, id], enabled: id != null && enabled,
    queryFn: () => api.previewImport(pid, { spec_id: id!, include_dictionary: true }) });
/** Keyed under "package" so package changes refresh it. */
export const useComparePackages = (pid: string, a: string | undefined, b: string | undefined) =>
  useQuery({ queryKey: ["package", pid, "compare", a, b], enabled: !!a && !!b,
    queryFn: () => api.comparePackages(pid, { a: a!, b: b!, max_lines: 500 }) });
/** Holiday names and dates for a country (and subdivision) over the newest package's weeks (S7). */
export const useHolidays = (pid: string, country: string, subdivision: string | null, enabled = true) =>
  useQuery({ queryKey: ["holidays", pid, country, subdivision ?? null], enabled: enabled && !!country, staleTime: 5 * 60_000,
    queryFn: () => api.listHolidays(pid, { country, subdivision: subdivision || null }) });
/** Countries matching a search; a query that matches one also lists its subdivisions. Not per project. */
export const useHolidayCountries = (query: string, enabled = true) =>
  useQuery({ queryKey: ["holiday-countries", query], enabled, staleTime: Infinity,
    queryFn: () => api.listHolidayCountries({ query }) });
/** The allowlisted public data sources and whether this project approved them (S7). */
export const usePublicSources = (pid: string) =>
  useQuery({ queryKey: ["public-sources", pid], queryFn: () => api.listPublicSources(pid) });
/** The same sources without a project (company Settings): `approved` is always false there. */
export const usePublicSourceCatalog = () =>
  useQuery({ queryKey: ["public-source-catalog"], queryFn: () => api.listPublicSourceCatalog() });

/** A data-prep session (any of its job ids): jobs, steps.py, the last `entries` transcript entries. */
export const useDataPrep = (pid: string, jobId: number | undefined, entries: number) =>
  useQuery({ queryKey: ["data-prep", pid, jobId, entries], enabled: jobId != null,
    queryFn: () => api.getDataPrep(pid, { job_id: jobId!, entries }),
    // SSE job events refetch it; the poll is a safety net for agent text between tool calls
    refetchInterval: (q) => (q.state.data?.running ? 4000 : false) });

/** Data-prep sessions from the jobs list: data_prep jobs grouped by their root job. */
export interface PrepSession { root: number; jobs: Job[]; task: string; latest: Job; active: boolean }
export function prepSessions(jobs: Job[]): PrepSession[] {
  const by = new Map<number, Job[]>();
  for (const j of jobs) {
    if (j.kind !== "data_prep") continue;
    const root = Number((j.payload as { root_job_id?: number }).root_job_id ?? j.id);
    by.set(root, [...(by.get(root) ?? []), j]);
  }
  return [...by].map(([root, js]) => {
    const sorted = [...js].sort((a, b) => a.id - b.id);
    const first = sorted.find((j) => j.id === root) ?? sorted[0];
    return { root, jobs: sorted, task: String((first.payload as { task?: string }).task ?? ""), latest: sorted[sorted.length - 1],
      active: sorted.some((j) => ACTIVE.has(j.status)) };
  }).sort((a, b) => b.root - a.root);
}

// ---------------------------------------------------------------- experiment engine (S5)
export const useExperiments = (pid: string) =>
  useQuery({ queryKey: ["experiments", pid], queryFn: () => api.listExperiments(pid) });
/** One experiment with its scenarios (ranked first) and full changes; entity events refetch it. */
export const useExperiment = (pid: string, id?: number) =>
  useQuery({ queryKey: ["experiment", pid, id], enabled: id != null, queryFn: () => api.getExperiment(pid, { experiment_id: id!, detail: true }),
    // safety net next to the SSE events while work is in flight
    refetchInterval: (q) => (q.state.data && ["running", "reviewing"].includes(q.state.data.experiment.status) ? 10000 : false) });
/** The modeler agent's reviews and transcript (last `entries` entries). */
export const useExperimentLog = (pid: string, id: number | undefined, entries: number) =>
  useQuery({ queryKey: ["experiment-log", pid, id, entries], enabled: id != null,
    queryFn: () => api.getExperimentLog(pid, { experiment_id: id!, entries }),
    refetchInterval: (q) => (q.state.data?.reviewing ? 4000 : false) });

// ---------------------------------------------------------------- planning (S2)
export type WindowIn = Raw["Window"];
export const windowKey = (w: WindowIn) => (w.mode === "custom" ? `custom_${w.start}_${w.end}` : w.mode);
/** Curves window from the route query (?win=latest_52|all|custom&start=&end=). */
export function windowFromQ(q: Route["q"]): WindowIn {
  if (q?.win === "all") return { mode: "all" };
  if (q?.win === "custom" && q.start && q.end) return { mode: "custom", start: q.start, end: q.end };
  return { mode: "latest_52" };
}
export function windowToQ(w: { mode: WindowIn["mode"]; start?: string | null; end?: string | null }): Record<string, string | undefined> {
  return w.mode === "custom" ? { win: "custom", start: w.start ?? undefined, end: w.end ?? undefined } : { win: w.mode, start: undefined, end: undefined };
}
export const WINDOW_LABEL: Record<WindowIn["mode"], string> = { latest_52: "latest 52 weeks", all: "all weeks", custom: "custom" };
export const OBJECTIVE_LABEL: Record<string, string> = { fixed_budget: "fixed budget", target_roi: "target ROI", target_mroi: "target mROI" };

/** The run's modeled weeks (instant; no job), for custom-window pickers. */
export const useRunWeeks = (pid: string, runId: number | undefined, enabled = true) =>
  useQuery({ queryKey: ["run-weeks", pid, runId], enabled: runId != null && enabled, staleTime: Infinity,
    queryFn: () => api.getRunWeeks(pid, { run_id: runId! }) });
/** Historical spend per paid channel in a window (instant; no job). */
export const useWindowSpend = (pid: string, runId: number | undefined, w: WindowIn, enabled = true) =>
  useQuery({ queryKey: ["window-spend", pid, runId, windowKey(w)], enabled: runId != null && enabled,
    queryFn: () => api.getWindowSpend(pid, { run_id: runId!, window: w }) });
/** Response curves for a run over a window; "computing" until the run_curves job finishes (job_finished refetches). */
export const useRunCurves = (pid: string, runId: number | undefined, w: WindowIn, enabled = true) =>
  useQuery({ queryKey: ["run-curves", pid, runId, windowKey(w)], enabled: runId != null && enabled,
    queryFn: () => api.getRunCurves(pid, { run_id: runId!, window: w, retry: false }) });
export const useCurveSummary = (pid: string, runId: number | undefined, w: WindowIn, enabled = true) =>
  useQuery({ queryKey: ["curve-summary", pid, runId, windowKey(w)], enabled: runId != null && enabled,
    queryFn: () => api.getCurveSummary(pid, { run_id: runId!, window: w, retry: false }) });
export const useOptimizations = (pid: string, runId?: number) =>
  useQuery({ queryKey: ["optimizations", pid, runId ?? null],
    queryFn: () => api.listOptimizations(pid, runId != null ? { run_id: runId } : {}) });
export const useOptimization = (pid: string, id?: number) =>
  useQuery({ queryKey: ["optimization", pid, id], enabled: id != null, queryFn: () => api.getOptimization(pid, { optimization_id: id! }) });
/** Keyed under "optimizations" so scenario changes refresh it. */
export const useCompareOptimizations = (pid: string, ids: number[] | null) =>
  useQuery({ queryKey: ["optimizations", pid, "compare", ids], enabled: !!ids && ids.length > 0,
    queryFn: () => api.compareOptimizations(pid, { optimization_ids: ids! }) });

// ---------------------------------------------------------------- reference models (S6)
export const useReferences = (pid: string) => useQuery({ queryKey: ["references", pid], queryFn: () => api.listReferences(pid) });
export const useReference = (pid: string, id?: number) =>
  useQuery({ queryKey: ["references", pid, "get", id], enabled: id != null, queryFn: () => api.getReference(pid, { reference_id: id! }) });
/** Keyed under "references" so reference, scenario and (via refetch on mount) run changes refresh it. */
export const useReferenceCompare = (pid: string, runId: number, refId?: number) =>
  useQuery({ queryKey: ["references", pid, "compare", runId, refId], enabled: refId != null,
    queryFn: () => api.compareReference(pid, { run_id: runId, reference_id: refId! }) });

export type Job = S["JobOut"];
export const ACTIVE = new Set(["queued", "running"]);
