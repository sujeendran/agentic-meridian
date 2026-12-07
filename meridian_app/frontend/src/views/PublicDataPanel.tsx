/**
 * Public data panel of the Data view (S7): fetch a series from an allowlisted source (FRED economic
 * series, NOAA and Open-Meteo weather) into the project as files. "Fetch" first asks get_public_fetch_plan
 * (it sends nothing) and shows exactly what would leave the machine; confirming runs
 * fetch_public_series (a job that finishes within seconds). Files with an `origin` get a source line.
 */
import { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api, type Raw, type S } from "../api/client";
import { ACTIVE, fmtTime, href, useJobs, usePublicSources } from "../lib";
import { Badge, ErrorBox, Panel, Progress } from "../ui";

type Source = S["PublicSourceOut"];
type FetchIn = Raw["FetchPublicSeriesIn"];
type Origin = Record<string, unknown>;

const SOURCE_LABEL: Record<string, string> = { fred: "FRED", noaa: "NOAA NCEI", open_meteo: "Open-Meteo" };
const str = (v: unknown): string => (typeof v === "string" ? v : v == null ? "" : String(v));

/** "FRED · CPIAUCSL · fetched 2026-12-03" for a file the app fetched; "" for an uploaded file. */
export function originLine(o: Origin | null | undefined): string {
  if (!o || !o.source) return "";
  const src = SOURCE_LABEL[str(o.source)] ?? (str(o.source_title) || str(o.source));
  const what = str(o.series_id) || [str(o.location), str(o.variable)].filter(Boolean).join(" ");
  const fetched = str(o.fetched_at).slice(0, 10);
  return [src, what, fetched && `fetched ${fetched}`, str(o.file)].filter(Boolean).join(" · ");
}

/** Short source line under a file name, with the full origin record one click away. */
export function OriginNote({ origin }: { origin: Origin | null | undefined }) {
  const line = originLine(origin);
  if (!origin || !line) return null;
  const rows = Object.entries(origin).filter(([, v]) => v != null && v !== "");
  return (
    <details className="origin-note small muted" data-testid="file-origin">
      <summary title={line}>{line}</summary>
      <table className="grid dense">
        <tbody>
          {rows.map(([k, v]) => (
            <tr key={k}><td className="mono">{k}</td><td className="small wrap-text">{typeof v === "object" ? JSON.stringify(v) : String(v)}</td></tr>
          ))}
        </tbody>
      </table>
    </details>
  );
}

const done = (s?: string) => s === "succeeded" || s === "failed" || s === "cancelled" || s === "interrupted";

export function PublicDataPanel({ pid }: { pid: string }) {
  const q = usePublicSources(pid);
  const data = q.data;
  const sources = data?.sources ?? [];
  const [sourceId, setSourceId] = useState("");
  const src: Source | undefined = sources.find((s) => s.id === sourceId) ?? sources.find((s) => !s.disabled) ?? sources[0];
  const [seriesId, setSeriesId] = useState("");
  const [location, setLocation] = useState("us_national");
  const [variable, setVariable] = useState<"temperature_2m_mean" | "precipitation_sum">("temperature_2m_mean");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [name, setName] = useState("");
  const [interpolate, setInterpolate] = useState(false);
  const [plan, setPlan] = useState<{ input: FetchIn; plan: S["PublicFetchPlanOut"] } | null>(null);
  const [sent, setSent] = useState<S["JobHandle"] | null>(null);

  const isWeather = src?.kind === "weather"; // any weather source (noaa, open_meteo): location and variable
  const isFred = !isWeather;
  const input = (): FetchIn => ({
    source: src!.id as FetchIn["source"],
    ...(isWeather ? { location, variable } : { series_id: seriesId.trim() }),
    ...((start || data?.default_start) ? { start: start || data?.default_start } : {}),
    ...((end || data?.default_end) ? { end: end || data?.default_end } : {}),
    ...(name.trim() ? { name: name.trim() } : {}),
    interpolate: isFred && interpolate,
  });
  const ready = !!src && !src.disabled && (isWeather ? !!location : seriesId.trim() !== "");
  const noWeeks = !(start || data?.default_start) || !(end || data?.default_end);

  const ask = useMutation({
    mutationFn: () => { const i = input(); return api.getPublicFetchPlan(pid, i).then((p) => ({ input: i, plan: p })); },
    onSuccess: (p) => { setPlan(p); setSent(null); },
  });
  const fetchIt = useMutation({
    mutationFn: () => api.fetchPublicSeries(pid, plan!.input),
    onSuccess: (h) => { setSent(h); setPlan(null); },
  });
  // a changed form makes an open confirm stale
  useEffect(() => { setPlan(null); }, [src?.id, seriesId, location, variable, start, end, name, interpolate]);

  return (
    <Panel title="Public data" data-testid="public-data">
      <ErrorBox error={q.error} />
      {q.isPending && <div className="muted small">Loading…</div>}
      {src && (
        <form className="stack tight" onSubmit={(e) => { e.preventDefault(); if (ready) ask.mutate(); }}>
          <div className="form-grid">
            <label>Source
              <select value={src.id} onChange={(e) => setSourceId(e.target.value)} data-testid="public-source">
                {sources.map((s) => <option key={s.id} value={s.id}>{s.title}{s.disabled ? " (disabled)" : s.approved ? "" : " (not used yet)"}</option>)}
              </select>
            </label>
            {isFred ? (
              <>
                <label>Series
                  <select value={(src.catalog ?? []).some((c) => c.id === seriesId) ? seriesId : ""} data-testid="public-series"
                          onChange={(e) => { setSeriesId(e.target.value); const c = src.catalog?.find((x) => x.id === e.target.value); if (c && c.frequency !== "monthly") setInterpolate(false); }}>
                    <option value="">— pick from the catalog —</option>
                    {(src.catalog ?? []).map((c) => <option key={c.id} value={c.id}>{c.title} ({c.id}, {c.frequency})</option>)}
                  </select>
                </label>
                <label>or any FRED series id
                  <input className="mono" value={seriesId} placeholder="e.g. CPIAUCSL" onChange={(e) => setSeriesId(e.target.value.trim().toUpperCase())} data-testid="public-series-id" />
                </label>
              </>
            ) : (
              <>
                <label>Location
                  <select value={location} onChange={(e) => setLocation(e.target.value)} data-testid="public-location">
                    {(src.locations ?? []).map((l) => <option key={l.id} value={l.id}>{l.name}{l.id === "us_national" ? " (mean of the 10 largest metros)" : ""}</option>)}
                  </select>
                </label>
                <label>Variable
                  <select value={variable} onChange={(e) => setVariable(e.target.value as typeof variable)} data-testid="public-variable">
                    {(src.variables ?? []).map((v) => <option key={v.id} value={v.id}>{v.title} ({v.weekly_units})</option>)}
                  </select>
                </label>
              </>
            )}
            <label>From (first week)
              <input type="date" value={start || data?.default_start?.slice(0, 10) || ""} onChange={(e) => setStart(e.target.value)} data-testid="public-start" />
            </label>
            <label>To (last week)
              <input type="date" value={end || data?.default_end?.slice(0, 10) || ""} onChange={(e) => setEnd(e.target.value)} data-testid="public-end" />
            </label>
            <label>Column name (optional)
              <input className="mono" value={name} placeholder={isFred ? "default: the series id in lower case" : "default: e.g. temperature_us_national"}
                     onChange={(e) => setName(e.target.value)} data-testid="public-name" />
            </label>
            {isFred && (
              <label className="check" title="Monthly, quarterly or annual series: interpolate between period midpoints instead of repeating each period's value over its weeks">
                <input type="checkbox" checked={interpolate} onChange={(e) => setInterpolate(e.target.checked)} data-testid="public-interpolate" />
                Interpolate monthly series
              </label>
            )}
          </div>
          <div className="small muted">{src.description}</div>
          {src.disabled && <div className="warn-text small" data-testid="public-disabled">{src.title} is switched off in the company settings, so fetches from it are refused. Download the data by hand and upload it instead.</div>}
          {noWeeks && <div className="warn-text small">Enter the first and last week: the project has no approved package to take the default weeks from.</div>}
          <div className="row gap">
            <button className="primary" type="submit" disabled={!ready || ask.isPending || noWeeks} data-testid="public-fetch">
              {ask.isPending ? "Checking…" : "Fetch"}
            </button>
            <span className="muted small">Shows exactly what would be sent before anything leaves your machine.</span>
          </div>
        </form>
      )}
      <ErrorBox error={ask.error || fetchIt.error} />
      {plan && <ConfirmBox src={sources.find((s) => s.id === plan.plan.source)} plan={plan.plan} busy={fetchIt.isPending}
                           onConfirm={() => fetchIt.mutate()} onCancel={() => setPlan(null)} />}
      <FetchResult pid={pid} handle={sent} onClose={() => setSent(null)} />
    </Panel>
  );
}

function ConfirmBox({ src, plan, busy, onConfirm, onCancel }: {
  src?: Source; plan: S["PublicFetchPlanOut"]; busy: boolean; onConfirm: () => void; onCancel: () => void;
}) {
  const sends = Object.entries(plan.sends ?? {});
  return (
    <div className="flash stack tight" data-testid="public-confirm">
      <div><b>Fetch from {plan.domain}?</b></div>
      {!plan.approved && (
        <div className="warn-text small" data-testid="public-first-use">
          This is the first use of {src?.title ?? plan.source} in this project. Confirming approves this source for the project, so later fetches run at once.
        </div>
      )}
      <div className="small">
        Request: <span className="mono wrap-text" data-testid="public-url">{plan.url}</span>
      </div>
      <div className="small">
        Sent (all of it):{" "}
        {sends.length === 0 ? "nothing but the request itself" : sends.map(([k, v], i) => (
          <span key={k}>{i > 0 && ", "}<span className="mono wrap-text">{k}={typeof v === "object" ? JSON.stringify(v) : String(v)}</span></span>
        ))}
      </div>
      <div className="small"><b>Nothing from this project is sent</b>: no names, no data, no file contents.</div>
      <div className="small muted">Terms: {plan.terms}</div>
      <div className="small">
        Fills {plan.n_weeks} weeks ({plan.first_week} to {plan.last_week}, weeks ending {plan.week_ending}) in column <span className="mono">{plan.name}</span>.
        Saves {plan.files.map((f, i) => <span key={f}>{i > 0 && " and "}<span className="mono">{f}</span></span>)} as project files.
      </div>
      {plan.disabled && <div className="bad-text small">This source is switched off in the company settings.</div>}
      <div className="row gap">
        <button className="primary" onClick={onConfirm} disabled={busy || plan.disabled} data-testid="public-confirm-go">
          {busy ? "Fetching…" : plan.approved ? "Fetch" : "Approve source and fetch"}
        </button>
        <button onClick={onCancel} disabled={busy} data-testid="public-confirm-cancel">Cancel</button>
      </div>
    </div>
  );
}

/** The fetch job (the call waits up to 20 s), then its summary and the two files it saved. */
function FetchResult({ pid, handle, onClose }: { pid: string; handle: S["JobHandle"] | null; onClose: () => void }) {
  const jobs = useJobs(pid, false).data ?? [];
  if (!handle) return null;
  const job = jobs.find((j) => j.id === handle.job_id);
  // the handle's own status wins once final: the cached jobs list may still show the job as queued
  const status = done(handle.status) ? handle.status : job?.status ?? handle.status;
  const res = ((done(handle.status) ? handle.result : job?.result ?? handle.result) ?? null) as {
    summary?: string; raw_file_id?: number; weekly_file_id?: number; raw_filename?: string; weekly_filename?: string;
    name?: string; n_weeks?: number; n_missing?: number; title?: string; fetched_at?: string;
  } | null;
  const err = (done(handle.status) ? handle.error : job?.error ?? handle.error) as { type?: string; message?: string } | null;
  const pr = (job?.progress ?? {}) as { message?: string; fraction?: number };
  const file = (id?: number, filename?: string, what?: string) => id != null && (
    <li>{what}: <a href={href({ pid, tab: "data", q: { inspect: String(id) } })} data-testid={`public-file-${what}`}>{filename ?? `file ${id}`}</a> <span className="mono muted small">#{id}</span></li>
  );
  return (
    <div className={`flash ${status === "failed" ? "failed" : ""}`} data-testid="public-result">
      <div className="row gap">
        <span>Fetch job #{handle.job_id}</span><Badge status={status} />
        {ACTIVE.has(status) && <span className="grow"><Progress fraction={pr.fraction} /></span>}
        {ACTIVE.has(status) && pr.message && <span className="small muted">{pr.message}</span>}
        <span className="grow" />
        <button className="link" onClick={onClose}>dismiss</button>
      </div>
      {status === "succeeded" && res && (
        <div className="stack tight">
          <div className="small" data-testid="public-summary">{res.summary}</div>
          {res.n_missing != null && res.n_missing > 0 && (
            <div className="warn-text small">{res.n_missing} of {res.n_weeks} weeks have no value (the source has nothing for them); check before using it as a control.</div>
          )}
          <ul className="notes">
            {file(res.raw_file_id, res.raw_filename, "raw")}
            {file(res.weekly_file_id, res.weekly_filename, "weekly")}
          </ul>
          <div className="small muted">Merge the weekly file onto a package with the data-prep agent.</div>
        </div>
      )}
      {(status === "failed" || err) && (
        <div className="small bad-text">
          {err?.message ?? err?.type ?? "The fetch failed."}
          <div className="muted">If the network is offline or blocked, download the CSV by hand from the source and upload it under Files (the importer reads FRED's CSV format).</div>
        </div>
      )}
      {handle.message && ACTIVE.has(status) && <div className="small muted">{handle.message}</div>}
      {status === "succeeded" && job?.finished_at && <div className="small muted">finished {fmtTime(job.finished_at)}</div>}
    </div>
  );
}
