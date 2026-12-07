/** One EventSource per open project: invalidates react-query caches and fans events out. */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { eventsUrl, type S } from "./api/client";
import type { BusEvent } from "./api/models";

type Listener = (e: BusEvent) => void;
/** Live-update connection: `downSince` is set once a working connection drops (or never comes up). */
export interface Connection { connected: boolean; downSince: number | null; retryAt: number | null; retryNow: () => void }
interface Hub { subscribe: (fn: Listener) => () => void; connection: Connection }

const HubContext = createContext<Hub | null>(null);

/** Query keys are [name, projectId, ...]; invalidating [name, pid] hits every detail too. */
const ENTITY_KEYS: Record<string, string[]> = {
  project: ["state", "public-sources"],
  // S7: a fetched public series adds files; a new package changes the default weeks of public fetches and holiday lists
  file: ["files", "state", "public-sources"],
  // S4: a package's status also shows in import previews (`existing`)
  package: ["packages", "package", "state", "taxonomy", "import-preview", "public-sources", "holidays"],
  import_spec: ["import-specs", "import-spec"],
  // configs carry approvals and stage-0 reports: proposal previews and checks read them
  config: ["configs", "config", "state", "proposals", "proposal", "expectation-check"],
  run: ["runs", "run", "state", "expectation-check"],
  // a proposal's preview state follows its candidate's stage-0 job
  job: ["jobs", "state", "proposal", "data-prep"],
  // a reference comparison shows the run's matching scenario, so it follows scenario changes
  optimization: ["optimizations", "optimization", "references"],
  // S6: reference models
  reference: ["references", "reference"],
  // S3: business knowledge
  brief: ["brief", "state"],
  expectations: ["expectations", "expectation-check", "proposal", "state"],
  taxonomy: ["taxonomy", "expectation-check", "proposal"],
  proposal: ["proposals", "proposal", "state"],
  // S5: experiments change scenario runs and configs as they go
  experiment: ["experiments", "experiment", "experiment-log", "state", "runs"],
};
const KIND_KEYS: Record<string, string[]> = {
  recipe: ["packages", "package", "taxonomy"],
  // S7: a public data fetch saves two project files and approves its source for the project
  fetch_public_series: ["files", "public-sources", "state"],
  // a candidate config's prior preview may just have landed
  stage0: ["configs", "config", "proposals", "proposal", "expectation-check", "experiment"],
  fit: ["runs", "run", "run-timeseries", "run-curves", "curve-summary", "expectation-check", "experiment"],
  run_timeseries: ["run-timeseries"],
  run_curves: ["run-curves", "curve-summary"],
  optimize: ["optimizations", "optimization", "references"],
  propose_priors: ["proposals", "proposal", "configs", "config"],
  // S4: import builds and the data-prep agent
  build_package: ["packages", "package", "taxonomy", "import-preview", "public-sources", "holidays"],
  // S5: the modeler agent's review jobs
  experiment_review: ["experiments", "experiment", "experiment-log"],
  data_prep: ["data-prep", "packages", "package", "taxonomy", "import-specs", "import-spec", "import-preview", "public-sources", "holidays"],
};

function invalidate(qc: QueryClient, pid: string, names: string[]) {
  for (const n of new Set(names)) qc.invalidateQueries({ queryKey: [n, pid] });
}

function applyEvent(qc: QueryClient, pid: string, e: BusEvent) {
  switch (e.type) {
    case "hello": // (re)connected: anything may have changed while we were away
      qc.invalidateQueries({ predicate: (q) => q.queryKey[1] === pid });
      break;
    case "entity_changed":
      if (e.entity === "project") qc.invalidateQueries({ queryKey: ["projects"] });
      invalidate(qc, pid, ENTITY_KEYS[String(e.entity)] ?? ["state"]);
      break;
    case "job_progress": {
      // Patch progress in place; refetch only if the job is not in the cache yet.
      let found = false;
      let kind: string | undefined;
      qc.setQueriesData<S["JobOut"][]>({ queryKey: ["jobs", pid] }, (jobs) =>
        jobs?.map((j) => {
          if (j.id !== e.job_id) return j;
          found = true;
          kind = j.kind;
          return { ...j, status: "running", progress: { phase: e.phase, message: e.message, fraction: e.fraction } };
        }));
      if (!found) invalidate(qc, pid, ["jobs"]);
      // one progress line per data-prep agent step: refresh an open session transcript
      if (!found || kind === "data_prep") invalidate(qc, pid, ["data-prep"]);
      // same for the modeler's review steps
      if (!found || kind === "experiment_review") invalidate(qc, pid, ["experiment-log"]);
      break;
    }
    case "job_finished":
      invalidate(qc, pid, ["jobs", "state", ...(KIND_KEYS[String(e.kind)] ?? [])]);
      break;
  }
}

const MAX_BACKOFF_MS = 30_000;

export function ProjectEvents({ pid, children }: { pid: string; children: ReactNode }) {
  const qc = useQueryClient();
  const listeners = useRef(new Set<Listener>());
  const [state, setState] = useState<Omit<Connection, "retryNow">>({ connected: false, downSince: null, retryAt: null });
  const retry = useRef<() => void>(() => {});

  useEffect(() => {
    let es: EventSource | null = null;
    let timer: number | undefined;
    let attempt = 0;
    let stopped = false;
    const connect = () => {
      clearTimeout(timer);
      es?.close();
      es = new EventSource(eventsUrl(pid));
      es.onopen = () => {
        attempt = 0;
        setState({ connected: true, downSince: null, retryAt: null });
      };
      es.onerror = () => {
        // Take retrying over from EventSource (fixed ~3 s) with back-off: 1 s, 2 s, 4 s … 30 s.
        es?.close();
        if (stopped) return;
        const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** attempt++);
        setState((c) => ({ connected: false, downSince: c.downSince ?? Date.now(), retryAt: Date.now() + delay }));
        timer = window.setTimeout(connect, delay);
      };
      es.onmessage = (m) => {
        let e: BusEvent;
        try { e = JSON.parse(m.data); } catch { return; }
        applyEvent(qc, pid, e); // a "hello" after reconnecting refreshes everything
        for (const fn of listeners.current) fn(e);
      };
    };
    retry.current = () => {
      if (stopped) return;
      attempt = 0;
      setState((c) => ({ ...c, retryAt: null }));
      connect();
    };
    const onOnline = () => retry.current();
    window.addEventListener("online", onOnline);
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      es?.close();
      window.removeEventListener("online", onOnline);
    };
  }, [pid, qc]);

  const subscribe = useCallback((fn: Listener) => {
    listeners.current.add(fn);
    return () => { listeners.current.delete(fn); };
  }, []);
  const retryNow = useCallback(() => retry.current(), []);
  const hub = useMemo(() => ({ subscribe, connection: { ...state, retryNow } }), [subscribe, state, retryNow]);
  return <HubContext.Provider value={hub}>{children}</HubContext.Provider>;
}

/** Call `fn` for every event of the current project (latest closure is used). */
export function useProjectEvent(fn: Listener) {
  const subscribe = useContext(HubContext)?.subscribe;
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => subscribe?.((e) => ref.current(e)), [subscribe]);
}

export function useConnected() {
  return useContext(HubContext)?.connection.connected ?? false;
}

const NO_CONNECTION: Connection = { connected: false, downSince: null, retryAt: null, retryNow: () => {} };

export function useConnection(): Connection {
  return useContext(HubContext)?.connection ?? NO_CONNECTION;
}
