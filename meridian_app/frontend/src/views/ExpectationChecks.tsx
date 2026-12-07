/** An ExpectationReport (prior or posterior checked against the project's expectations). */
import type { ReactNode } from "react";
import type { S } from "../api/client";
import { fmt, href, useConfigCheck, useRunCheck } from "../lib";
import { Badge, Empty, ErrorBox, Panel } from "../ui";
import { SourceBadge } from "./ExpectationEditor";

type Report = S["ExpectationReport"];
type Check = S["ExpectationCheck"];

const RANK = (c: Check) => (c.status === "fail" ? (c.severity === "hard" ? 0 : 1) : c.status === "pass" ? 2 : 3);

/** Value in the check's unit: % when the expectation is in percent, else plain. */
function val(c: Check, x?: number | null): string {
  if (x == null) return "—";
  return c.expected.includes("%") ? `${fmt(x, 1)}%` : fmt(x, Math.abs(x) < 10 ? 2 : 1);
}

export function CheckCounts({ report: r }: { report: Report }) {
  return (
    <span className="row gap wrap small" data-testid="check-counts">
      <Badge status="pass">{r.n_pass} pass</Badge>
      <Badge status={r.n_fail ? "fail" : "info"}>{r.n_fail} fail</Badge>
      {r.hard_fail > 0 && <b className="bad-text">{r.hard_fail} hard fail{r.hard_fail > 1 ? "s" : ""}</b>}
      <span className="muted">{r.n_na} n/a</span>
      <span className="muted">· {r.basis === "prior" ? "against the prior (stage-0)" : "against the posterior"}</span>
    </span>
  );
}

export function ExpectationChecks({ report: r }: { report: Report }) {
  const checks = [...(r.checks ?? [])].sort((a, b) => RANK(a) - RANK(b));
  const prior = r.basis === "prior";
  return (
    <div className="stack tight" data-testid="expectation-checks">
      <CheckCounts report={r} />
      {r.note && <div className="small muted">{r.note}</div>}
      {checks.length === 0 ? (!r.note && <Empty>No active expectations to check.</Empty>) : (
        <div className="scroll-x">
          <table className="grid dense">
            <thead>
              <tr>
                <th>Expectation</th><th>Subject</th><th>Status</th><th className="num">Value</th><th className="num">Interval</th>
                <th>Expected</th>{prior && <th title="Does the prior's 90% interval overlap the expected band?">Prior overlap</th>}<th>Source</th><th>Message</th>
              </tr>
            </thead>
            <tbody>
              {checks.map((c, i) => {
                const hard = c.status === "fail" && c.severity === "hard";
                return (
                  <tr key={i} className={hard ? "hl-bad" : ""}>
                    <td className="small">{hard ? <b>{c.label}</b> : c.label}</td>
                    <td className="small">{c.subject}</td>
                    <td className="nowrap"><Badge status={c.status}>{c.status === "na" ? "n/a" : c.status}</Badge>{hard && <b className="bad-text small"> hard</b>}</td>
                    <td className="num">{val(c, c.value)}</td>
                    <td className="num muted">{c.lo != null && c.hi != null ? `${val(c, c.lo)}–${val(c, c.hi)}` : ""}</td>
                    <td className="small nowrap">{c.expected}</td>
                    {prior && <td className="small">{c.overlap == null ? "" : c.overlap ? <span className="ok-text">✓ overlaps</span> : <span className="warn-text">✗ no overlap</span>}</td>}
                    <td>{c.source && <SourceBadge source={c.source} />}</td>
                    <td className="small muted">{c.message}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function ChecksPanel({ pid, title, q, testid }: {
  pid: string; title: ReactNode; testid: string;
  q: { data?: Report; error: unknown; isPending: boolean; isFetching: boolean };
}) {
  return (
    <Panel title={title} actions={<>
      {q.isFetching && !q.isPending && <span className="small muted">refreshing…</span>}
      <a href={href({ pid, tab: "brief", q: { tab: "expectations" } })} className="small">edit expectations</a>
    </>}>
      <div data-testid={testid}>
        <ErrorBox error={q.error} />
        {q.isPending && !q.error && <div className="muted small">Checking…</div>}
        {q.data && <ExpectationChecks report={q.data} />}
      </div>
    </Panel>
  );
}

/** Stage-0 prior of a config vs expectations (refreshed when stage-0 lands). */
export function ConfigChecksPanel({ pid, configId, title = "Prior vs expectations" }: { pid: string; configId: string; title?: ReactNode }) {
  return <ChecksPanel pid={pid} title={title} q={useConfigCheck(pid, configId)} testid="prior-checks" />;
}

/** A run's posterior vs expectations. */
export function RunChecksPanel({ pid, runId }: { pid: string; runId: number }) {
  return <ChecksPanel pid={pid} title="Business expectations" q={useRunCheck(pid, runId)} testid="run-checks" />;
}
