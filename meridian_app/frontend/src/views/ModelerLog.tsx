/**
 * Modeler panel (S5): the agent's reviews of an experiment (reason, outcome, summary, question,
 * shortlist) and its transcript (text, tool calls and results; results stay collapsed). Same look
 * as the data-prep transcript.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import type { S } from "../api/client";
import { useExperimentLog } from "../lib";
import { Markdown } from "../markdown";
import { Badge, Collapsible, Empty, ErrorBox, Spinner } from "../ui";
import { Button, Card } from "../components";
import { toItems, ToolEntry, type Entry } from "./DataPrepPanel";

const str = (x: unknown): string => (typeof x === "string" ? x : x == null ? "" : String(x));

export function ModelerLog({ pid, id, scenarios }: { pid: string; id: number; scenarios: S["ScenarioView"][] }) {
  const [entries, setEntries] = useState(300);
  const q = useExperimentLog(pid, id, entries);
  const d = q.data;
  const name = (sid: number) => scenarios.find((s) => s.id === sid)?.name ?? `scenario ${sid}`;

  return (
    <Card testid="modeler-log" title={<>Modeler's log {d?.reviewing && <span className="computing-inline"><Spinner /> reviewing…</span>}</>} actions={
      d && d.transcript.length < d.n_entries && entries < 2000 && (
        <Button variant="ghost" size="sm" onClick={() => setEntries(Math.min(2000, Math.max(d.n_entries, entries * 2)))}>Load earlier entries</Button>
      )
    }>
      <ErrorBox error={q.error} />
      {!d && !q.error && <div className="computing"><Spinner /> Loading…</div>}
      {d && (
        <div className="stack">
          <div>
            <h4>Reviews ({d.reviews.length})</h4>
            {d.reviews.length === 0 && <Empty>The modeler has not reviewed this experiment yet. It is woken at the start (autopilot), after each finished batch and when you write to it.</Empty>}
            {d.reviews.length > 0 && (
              <table className="grid dense" data-testid="modeler-reviews">
                <thead><tr><th>Job</th><th>Reason</th><th>Status</th><th>Outcome</th></tr></thead>
                <tbody>
                  {d.reviews.map((r) => (
                    <tr key={r.job_id}>
                      <td className="mono">#{r.job_id}</td>
                      <td>{r.reason}</td>
                      <td><Badge status={r.status} />{r.stopped && r.stopped !== "finished" && <div className="small muted">{r.stopped}</div>}</td>
                      <td>
                        {r.answer != null && <div className="small"><span className="muted">your message:</span> {r.answer}</div>}
                        {r.summary ? <div className="md"><Markdown text={r.summary} /></div> : (r.status === "running" || r.status === "queued") && <span className="muted small">working…</span>}
                        {r.question && <div className="question small"><b>Question:</b> <Markdown text={r.question} /></div>}
                        {(r.shortlist ?? []).length > 0 && (
                          <div className="small"><span className="muted">shortlist:</span> {(r.shortlist ?? []).map((sid, i) => <span key={sid}>{i > 0 && ", "}{name(sid)}</span>)}</div>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
          <div>
            <h4>Transcript <span className="muted small" style={{ textTransform: "none" }}>
              {d.transcript.length < d.n_entries ? `last ${d.transcript.length} of ${d.n_entries}` : d.n_entries} entries</span></h4>
            <Transcript entries={d.transcript as Entry[]} total={d.n_entries} reviewing={d.reviewing} name={name} />
          </div>
        </div>
      )}
    </Card>
  );
}

function Transcript({ entries, total, reviewing, name }: { entries: Entry[]; total: number; reviewing: boolean; name: (id: number) => string }) {
  const items = useMemo(() => toItems(entries), [entries]);
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true); // follow new entries while the user is at the bottom
  useEffect(() => {
    const el = box.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [total, reviewing]);
  if (!entries.length) return <Empty>{reviewing ? "Waiting for the modeler's first step…" : "No transcript entries."}</Empty>;
  let lastJob: number | undefined;
  // keys from entry timestamps stay stable while the "last N entries" window slides
  const seen = new Map<string, number>();
  const keyOf = (it: (typeof items)[number]) => {
    const e = it.type === "entry" ? it.e : it.call ?? it.result;
    const base = `${e?.t ?? ""}:${it.type === "entry" ? it.e.kind : it.tool}`;
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return `${base}:${n}`;
  };
  return (
    <div className="prep-log" ref={box} data-testid="modeler-transcript"
         onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }}>
      {items.map((it) => {
        const job = it.type === "entry" ? it.e.job_id : it.job_id;
        const divider = job != null && job !== lastJob ? <div className="prep-divider">review job #{job}</div> : null;
        if (job != null) lastJob = job;
        return (
          <div key={keyOf(it)} className="stack tight">
            {divider}
            {it.type === "tool" ? <ToolEntry tool={it.tool} call={it.call} result={it.result} /> : <EntryView e={it.e} name={name} />}
          </div>
        );
      })}
      {reviewing && <div className="computing small"><Spinner /> reviewing…</div>}
    </div>
  );
}

function EntryView({ e, name }: { e: Entry; name: (id: number) => string }) {
  switch (e.kind) {
    case "user": {
      const text = str(e.text);
      if (text.startsWith("[system]")) return <div className="msg system small">{text.replace(/^\[system\]\s*/, "")}</div>;
      return <div className="msg user"><div className="bubble">{text.replace(/^\[user answer\]\s*/, "")}</div></div>;
    }
    case "text":
      return <div className="msg assistant md"><Markdown text={str(e.text)} /></div>;
    case "finish": {
      const why = str(e.why);
      const shortlist = Array.isArray(e.shortlist) ? e.shortlist.map(Number).filter(Number.isFinite) : [];
      return (
        <div className={`prep-finish ${why && why !== "finished" ? "stopped" : ""}`} data-testid="modeler-finish">
          <div className="row gap"><b>Finished review</b>{why && why !== "finished" && <span className="badge muted">{why}</span>}</div>
          {str(e.summary) && <div className="md"><Markdown text={str(e.summary)} /></div>}
          {shortlist.length > 0 && <div className="small"><span className="muted">shortlist:</span> {shortlist.map((sid, i) => <span key={sid}>{i > 0 && ", "}{name(sid)}</span>)}</div>}
          {str(e.question) && <div className="question"><b>Question:</b> <Markdown text={str(e.question)} /></div>}
        </div>
      );
    }
    default:
      return (
        <Collapsible title={<span className="small mono">{e.kind}</span>}>
          <pre className="json">{JSON.stringify(e, null, 2).slice(0, 6000)}</pre>
        </Collapsible>
      );
  }
}
