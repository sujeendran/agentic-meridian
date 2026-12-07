/**
 * Friendly summaries above the JSON of an approval card (ChatDock ConfirmCard) for the S3
 * gated tools. Args come from the agent: parse defensively, never trust shapes.
 */
import type { ReactNode } from "react";
import type { S } from "../api/client";
import { asExpectation, describe, type Exp } from "../expectations";
import { fmt, href, useBrief, useConfig, useExpectations, usePackage, useProposal, useTaxonomy } from "../lib";
import { naturalStats } from "../priors";
import { Badge } from "../ui";
import { SourceBadge } from "./ExpectationEditor";
import { IssueCountBadges, PackageStatusBadge, ReproMark, roleCounts } from "./PackageBits";

type Args = Record<string, unknown>;

const num = (x: unknown): number | undefined => (typeof x === "number" && Number.isFinite(x) ? x : undefined);
const str = (x: unknown): string | undefined => (typeof x === "string" && x ? x : undefined);
const arr = (x: unknown): unknown[] => (Array.isArray(x) ? x : []);

export function ConfirmSummary({ pid, tool, args }: { pid: string; tool: string; args: Args }) {
  let body: ReactNode = null;
  switch (tool) {
    case "add_expectations": body = <AddExpectations pid={pid} args={args} />; break;
    case "update_expectation": body = <UpdateExpectation pid={pid} args={args} />; break;
    case "remove_expectations": body = <RemoveExpectations pid={pid} args={args} />; break;
    case "approve_prior_proposal": body = <ApproveProposal pid={pid} args={args} />; break;
    case "approve_config_priors": body = <ApproveConfigPriors pid={pid} args={args} />; break;
    case "set_priors": body = <SetPriors pid={pid} args={args} />; break;
    case "save_brief": body = args.approve === true ? <SaveBrief pid={pid} args={args} /> : null; break;
    case "approve_brief": body = <ApproveBrief pid={pid} args={args} />; break;
    case "approve_package": body = <ApprovePackage pid={pid} args={args} />; break;
    case "start_experiment": body = <StartExperiment pid={pid} args={args} />; break;
  }
  return body ? <div className="confirm-summary" data-testid="confirm-summary">{body}</div> : null;
}

/** Variable id -> display name (from the newest package's taxonomy). */
function useNames(pid: string) {
  const rows = useTaxonomy(pid).data?.rows ?? [];
  return (id: string) => rows.find((r) => r.variable === id)?.name;
}

function ExpTable({ items, nameOf }: { items: Exp[]; nameOf: (id: string) => string | undefined }) {
  return (
    <table className="grid dense small">
      <thead><tr><th>Expectation</th><th>Severity</th><th>Source</th></tr></thead>
      <tbody>
        {items.map((e, i) => (
          <tr key={i} title={e.statement || undefined}>
            <td>{describe(e, nameOf)}{e.statement && <div className="muted">“{e.statement}”</div>}</td>
            <td>{e.severity}</td>
            <td><SourceBadge source={e.source} /></td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function AddExpectations({ pid, args }: { pid: string; args: Args }) {
  const nameOf = useNames(pid);
  const raw = arr(args.items);
  const items = raw.map(asExpectation).filter((e): e is Exp => e != null);
  return (
    <>
      <div><b>Add {items.length} expectation{items.length === 1 ? "" : "s"}</b>{raw.length > items.length && <span className="warn-text"> ({raw.length - items.length} unreadable)</span>}</div>
      {items.length > 0 && <ExpTable items={items} nameOf={nameOf} />}
    </>
  );
}

/** Current expectations (including removed ones), by id. */
function useExpById(pid: string) {
  const list = useExpectations(pid, true).data ?? [];
  return (id: number) => list.find((x) => x.id === id);
}

function UpdateExpectation({ pid, args }: { pid: string; args: Args }) {
  const nameOf = useNames(pid);
  const byId = useExpById(pid);
  const id = num(args.id);
  const next = asExpectation(args.expectation);
  const old = id != null ? byId(id) : undefined;
  return (
    <>
      <div><b>Change expectation #{id ?? "?"}</b>{args.active === true && <span> and restore it</span>}</div>
      {old && <div className="muted">was: {describe(old, nameOf)}{old.statement ? ` (“${old.statement}”)` : ""}</div>}
      {next ? <div>new: <b>{describe(next, nameOf)}</b> · {next.severity} · <SourceBadge source={next.source} />{next.statement && <div className="muted">“{next.statement}”</div>}</div>
        : <div className="warn-text">unreadable expectation</div>}
    </>
  );
}

function RemoveExpectations({ pid, args }: { pid: string; args: Args }) {
  const nameOf = useNames(pid);
  const byId = useExpById(pid);
  const ids = arr(args.ids).map(num).filter((x): x is number => x != null);
  return (
    <>
      <div><b>Remove {ids.length} expectation{ids.length === 1 ? "" : "s"}</b> <span className="muted">(archived; restorable in the Brief tab)</span></div>
      <ul className="notes">
        {ids.map((id) => {
          const e = byId(id);
          return <li key={id}>#{id} {e ? describe(e, nameOf) : <span className="muted">unknown id</span>}</li>;
        })}
      </ul>
    </>
  );
}

function ApproveProposal({ pid, args }: { pid: string; args: Args }) {
  const id = num(args.proposal_id);
  const q = useProposal(pid, id);
  const p = q.data?.proposal;
  const edited = Array.isArray(args.items) ? args.items.length : null;
  const link = p ? href({ pid, tab: "model", item: p.config_id, q: { proposal: String(p.id) } }) : href({ pid, tab: "model" });
  return (
    <>
      <div className="row gap wrap">
        <b>Approve prior proposal #{id ?? "?"}</b>
        {p && <Badge status={p.status} />}
        <a href={link}>open in Model view</a>
      </div>
      {p && <div>{p.items.length} prior{p.items.length === 1 ? "" : "s"} from {p.source === "llm" ? "the LLM" : "expectations"} on config <span className="mono">{p.config_id}</span>
        {q.data?.checks && <> · preview: {q.data.checks.n_pass} pass, {q.data.checks.n_fail} fail{q.data.checks.hard_fail ? ` (${q.data.checks.hard_fail} hard)` : ""}</>}</div>}
      {edited != null && <div className="warn-text">with {edited} edited prior{edited === 1 ? "" : "s"} instead of the proposed ones</div>}
      {str(args.note) && <div className="muted">note: {str(args.note)}</div>}
      {q.error && <div className="bad-text">proposal not found</div>}
    </>
  );
}

function ApproveConfigPriors({ pid, args }: { pid: string; args: Args }) {
  const cid = str(args.config_id);
  const c = useConfig(pid, cid).data;
  return (
    <>
      <div><b>Approve the priors of config</b> {cid && <a className="mono" href={href({ pid, tab: "model", item: cid })}>{c?.name ?? cid}</a>} as they are</div>
      {c && <div className="muted">{c.body.priors.length === 0 ? "no overrides: Meridian's default priors" : `${c.body.priors.length} prior override${c.body.priors.length === 1 ? "" : "s"}`}{c.approval ? " · already approved" : ""}</div>}
      {str(args.note) && <div className="muted">note: {str(args.note)}</div>}
    </>
  );
}

function SetPriors({ pid, args }: { pid: string; args: Args }) {
  const nameOf = useNames(pid);
  const cid = str(args.config_id);
  const priors = arr(args.priors).filter((x): x is Partial<S["ParamPrior"]> & Pick<S["ParamPrior"], "family"> =>
    !!x && typeof x === "object" && typeof (x as { family?: unknown }).family === "string");
  return (
    <>
      <div><b>Set {priors.length} prior{priors.length === 1 ? "" : "s"}</b> on config {cid && <a className="mono" href={href({ pid, tab: "model", item: cid })}>{cid}</a>}
        {args.replace === true && <span className="warn-text"> (replaces all its priors)</span>}</div>
      {priors.length > 0 && (
        <table className="grid dense small">
          <thead><tr><th>Parameter</th><th>Variable</th><th>Family</th><th className="num">Mean</th><th className="num">90%</th></tr></thead>
          <tbody>
            {priors.map((p, i) => {
              const st = naturalStats(p);
              const v = p.variable ?? null;
              return (
                <tr key={i} title={p.rationale || undefined}>
                  <td className="mono">{String(p.parameter ?? "?")}</td>
                  <td>{v ? nameOf(v) ?? v : <span className="muted">all</span>}</td>
                  <td>{p.family}{p.family === "truncated_normal" && <span className="muted"> [{p.low ?? "−∞"}, {p.high ?? "∞"}]</span>}</td>
                  <td className="num">{st ? fmt(st.mean, 3) : "—"}</td>
                  <td className="num">{st && p.family !== "deterministic" ? `${fmt(st.lo, 2)}–${fmt(st.hi, 2)}` : ""}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </>
  );
}

function SaveBrief({ pid, args }: { pid: string; args: Args }) {
  const cur = useBrief(pid).data;
  const b = (args.brief && typeof args.brief === "object" ? args.brief : {}) as Partial<S["ClientBrief"]>;
  const n = (x: unknown) => arr(x).length;
  return (
    <>
      <div><b>Save the client brief as version {(cur?.brief?.version ?? 0) + 1} and approve it</b></div>
      <div className="muted">
        {[b.client, b.brand, b.category, b.market].filter(Boolean).join(" · ") || "no client/brand"} · {n(b.product_facts)} facts · {n(b.known_events)} events ·{" "}
        {n(b.channel_notes)} channel notes · {n(b.objectives)} objectives
      </div>
      <a href={href({ pid, tab: "brief" })}>open the Brief tab</a>
    </>
  );
}

function ApproveBrief({ pid, args }: { pid: string; args: Args }) {
  const cur = useBrief(pid).data;
  const version = num(args.version) ?? cur?.brief?.version;
  return (
    <>
      <div><b>Approve client brief version {version ?? "(latest)"}</b>{cur?.brief && version === cur.brief.version && <> · currently <Badge status={cur.brief.status === "approved" ? "approved" : "pending"}>{cur.brief.status}</Badge></>}</div>
      <a href={href({ pid, tab: "brief" })}>review it in the Brief tab</a>
    </>
  );
}

const SOURCE_LABEL: Record<string, string> = { recipe: "recipe run", import: "import wizard", agent: "data-prep agent", edit: "dictionary edit", legacy: "legacy" };

function ApprovePackage({ pid, args }: { pid: string; args: Args }) {
  const id = str(args.package_id);
  const q = usePackage(pid, id);
  const s = q.data?.summary;
  const issues = q.data?.validation?.issues ?? [];
  const n = (sev: string) => issues.filter((i) => i.severity === sev).length;
  return (
    <>
      <div className="row gap wrap">
        <b>Approve data package</b>
        {id && <a href={href({ pid, tab: "data", item: id })}>{s?.name ?? id}</a>}
        {s && <PackageStatusBadge status={s.status} />}
      </div>
      {s && (
        <>
          <div><span className="mono">{s.id}</span>{s.variant && <> · variant <b>{s.variant}</b></>} · {s.n_times} weeks ({s.start} → {s.end})</div>
          <div className="muted">{roleCounts(s.roles)}</div>
          <div className="row gap wrap">
            <span>validation</span><IssueCountBadges errors={q.data?.validation ? n("error") : s.n_errors} warnings={q.data?.validation ? n("warning") : s.n_warnings} />
            <span>· reproducible <ReproMark value={s.reproducible} /></span>
            <span>· source {SOURCE_LABEL[s.source] ?? s.source}</span>
          </div>
        </>
      )}
      {str(args.note) && <div className="muted">note: {str(args.note)}</div>}
      {q.error && <div className="bad-text">package not found</div>}
      <span className="muted">Approving lets configs use this package; review its dictionary in the Data tab first.</span>
    </>
  );
}

/** start_experiment: the fit budget the user is approving, plus what the first batch tests. */
function StartExperiment({ pid, args }: { pid: string; args: Args }) {
  const baseId = str(args.base_config_id);
  const base = useConfig(pid, baseId);
  const maxFits = num(args.max_fits) ?? 12;
  const reserve = num(args.confirm_reserve) ?? 2;
  const scenarios = arr(args.scenarios).map((x) => str((x as Args | null)?.name)).filter((x): x is string => !!x);
  const autopilot = args.autopilot !== false;
  return (
    <>
      <div className="row gap wrap">
        <b>Start experiment</b>
        <span>{str(args.name) ?? "(unnamed)"}</span>
      </div>
      <div>
        base config {baseId ? <a href={href({ pid, tab: "model", item: baseId })}>{base.data?.name ?? baseId}</a> : "?"}
        {baseId && <> <span className="mono muted">{baseId}</span></>}
        {base.error && <span className="bad-text"> config not found</span>}
      </div>
      <div><b>Budget:</b> {maxFits} fits ({reserve} kept for confirmation)</div>
      <div><b>Priors:</b> {args.prior_freedom === "free" ? "free (any priors)" : "near approved priors"}</div>
      {args.lock_media === true && <div><b>Media:</b> all channels kept</div>}
      <div>autopilot <b>{autopilot ? "on" : "off"}</b>{autopilot && <span className="muted"> (the modeler agent plans and reviews batches)</span>}</div>
      {str(args.goal) && <div className="muted">goal: {str(args.goal)}</div>}
      {scenarios.length > 0
        ? <div>first scenarios ({scenarios.length}): {scenarios.join(", ")}</div>
        : <div className="muted">no first scenarios: the modeler plans the first batch</div>}
    </>
  );
}
