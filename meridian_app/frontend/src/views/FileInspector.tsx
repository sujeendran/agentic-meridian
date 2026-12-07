/** File inspector: sheet picker, column profile (dtype, pattern hint, nulls, range…) and first rows. */
import { useState, type ReactNode } from "react";
import type { S } from "../api/client";
import { fmtBig, useInspect } from "../lib";
import { Empty, ErrorBox, Panel, Spinner } from "../ui";
import { cellText } from "./PackageBits";

/** First-rows cell: the raw value, no locale grouping. */
const rawCell = (v: unknown): string => (typeof v === "number" ? String(v) : cellText(v));

type Profile = S["TableProfile"];
type Hint = S["ColumnProfile"]["hint"];

const HINT_TONE: Record<Hint, string> = {
  date: "run", week_code: "run", numeric: "ok", fraction: "ok", "0/1": "wait", id: "muted", text: "muted", constant: "warn", empty: "bad",
};
const HINT_TIP: Partial<Record<Hint, string>> = {
  date: "dates: a time column", week_code: "integer week codes: a time column with a week zero",
  "0/1": "only 0 and 1: a dummy / event flag", fraction: "values in 0..1: a share or rate", constant: "the same value in every row",
  id: "distinct per row: an identifier", empty: "no values",
};

export function HintBadge({ hint }: { hint: Hint }) {
  return <span className={`badge ${HINT_TONE[hint] ?? "muted"}`} title={HINT_TIP[hint]}>{hint}</span>;
}

/** Panel around the profile, with a sheet picker and Import / Close actions. */
export function FileInspector({ pid, fileId, sheet, onSheet, onClose, actions }: {
  pid: string; fileId: number; sheet?: string; onSheet: (s: string) => void; onClose?: () => void; actions?: ReactNode;
}) {
  const q = useInspect(pid, fileId, sheet);
  const p = q.data;
  return (
    <Panel title={<>Inspect {p ? <b>{p.filename}</b> : <span className="mono">file {fileId}</span>}</>} actions={
      <>
        {!!p?.sheets?.length && (
          <label className="inline small">Sheet
            <select value={p.sheet ?? ""} onChange={(e) => onSheet(e.target.value)} data-testid="inspect-sheet">
              {p.sheets.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          </label>
        )}
        {actions}
        {onClose && <button className="ghost" onClick={onClose}>Close</button>}
      </>
    }>
      <ErrorBox error={q.error} />
      {q.isFetching && !p && <div className="computing"><Spinner /> Reading the file…</div>}
      {p && <ProfileView profile={p} />}
    </Panel>
  );
}

/** The column profile and first rows of an inspected table. */
export function ProfileView({ profile: p, showHead = true }: { profile: Profile; showHead?: boolean }) {
  const [q, setQ] = useState("");
  const needle = q.trim().toLowerCase();
  const cols = p.columns.filter((c) => !needle || c.name.toLowerCase().includes(needle) || c.hint.includes(needle));
  const headCols = p.columns.map((c) => c.name);
  return (
    <div className="stack tight" data-testid="file-profile">
      <div className="kv-row small">
        <span><b>{fmtBig(p.n_rows)}</b> rows × <b>{p.n_cols}</b> columns</span>
        {p.sheet && <span>sheet <b>{p.sheet}</b></span>}
        {p.columns_truncated && <span className="warn-text">profile shows the first {p.columns.length} columns</span>}
        <input placeholder="Filter columns or hints…" value={q} onChange={(e) => setQ(e.target.value)}
               onKeyDown={(e) => { if (e.key === "Enter") e.preventDefault(); /* may sit inside a form */ }} />
      </div>
      <div className="scroll-box">
        <table className="grid dense">
          <thead>
            <tr>
              <th>Column</th><th>dtype</th><th>Hint</th><th className="num">Non-null</th><th className="num">Zeros</th>
              <th className="num">Min</th><th className="num">Max</th><th className="num">Mean</th><th className="num">Distinct</th><th>Samples</th>
            </tr>
          </thead>
          <tbody>
            {cols.map((c) => (
              <tr key={c.name}>
                <td className="mono">{c.name}</td>
                <td className="mono small muted">{c.dtype}</td>
                <td><HintBadge hint={c.hint} /></td>
                <td className={`num ${c.non_null < p.n_rows ? "warn-text" : ""}`}>{c.non_null.toLocaleString()}</td>
                <td className="num">{c.zeros == null ? "—" : c.zeros.toLocaleString()}</td>
                <td className="num small">{cellText(c.min) || "—"}</td>
                <td className="num small">{cellText(c.max) || "—"}</td>
                <td className="num small">{c.mean == null ? "—" : cellText(c.mean)}</td>
                <td className="num">{c.distinct.toLocaleString()}</td>
                <td className="small muted ellipsis" style={{ maxWidth: 260 }} title={c.samples.join(" | ")}>{c.samples.join(" | ")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {showHead && (
        <>
          <h4>First {p.head.length} rows</h4>
          {p.head.length === 0 ? <Empty>No rows.</Empty> : (
            <div className="scroll-box" data-testid="file-head">
              <table className="grid dense nowrap-cells">
                <thead><tr>{headCols.map((c) => <th key={c} className="mono">{c}</th>)}</tr></thead>
                <tbody>
                  {p.head.map((r, i) => (
                    <tr key={i}>{headCols.map((c) => <td key={c} className={typeof r[c] === "number" ? "num" : ""}>{rawCell(r[c])}</td>)}</tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </div>
  );
}
