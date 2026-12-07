/** Model (UX slice U4): the configs list, and one config per page. The old page put the list, the
 *  config, stage-0, settings, proposals and priors side by side in columns, which scrolled sideways
 *  with the copilot open. Now a config has a header with its actions (Fit is one split button),
 *  key facts, then tabs: Stage-0, Settings, Priors, Runs. */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { ACTIVE, fmt, fmtFrac, fmtTime, href, navigate, useConfig, useConfigs, useJobs, usePackage, usePackages, useRuns, type Route } from "../lib";
import { Empty, ErrorBox, Progress } from "../ui";
import { Banner, Button, Card, DataTable, Glyph, MenuButton, Skeleton, SplitButton, StatusBadge, Tabs, type Column } from "../components";
import { ApprovalBadge, ApprovalLine } from "./Approval";
import { ConfigChecksPanel } from "./ExpectationChecks";
import { JobNotice } from "./Jobs";
import { ConfigEditor } from "./ConfigEditor";
import { PriorsEditor } from "./PriorsEditor";
import { ProposalsPanel } from "./ProposalsPanel";
import { Stage0View } from "./Stage0View";
import { fmtRhat } from "./Overview";

type Config = S["ConfigOut"];
type RunBrief = S["RunBrief"];

export function ModelView({ pid, item, q = {} }: { pid: string; item?: string; q?: Route["q"] }) {
  if (!item) return <ConfigListPage pid={pid} />;
  return <ConfigPage key={item} pid={pid} id={item} q={q} />;
}

/* ================================================================ the list */

function Stage0Badge({ config }: { config: Config }) {
  const s0 = config.stage0;
  if (!s0) return <span className="ui-muted">not run</span>;
  return <StatusBadge status={s0.ok ? "ok" : "failed"}>{s0.ok ? "stage-0 ok" : "stage-0 failed"}</StatusBadge>;
}

function ConfigListPage({ pid }: { pid: string }) {
  const configs = useConfigs(pid);
  const pkgs = usePackages(pid).data ?? [];
  const runs = useRuns(pid).data ?? [];
  const pkgName = (id: string) => pkgs.find((p) => p.id === id)?.name ?? id;
  const runCount = (id: string) => runs.filter((r) => r.config_id === id).length;
  const rows = configs.data ?? [];

  const columns: Column<Config>[] = [
    { key: "name", header: "Config", sortValue: (c) => c.name, truncate: (c) => c.name,
      cell: (c) => <a href={href({ pid, tab: "model", item: c.id })}>{c.name}</a> },
    { key: "package", header: "Package", sortValue: (c) => pkgName(c.package_id), truncate: (c) => pkgName(c.package_id), cell: (c) => pkgName(c.package_id) },
    { key: "stage0", header: "Stage-0", sortValue: (c) => (c.stage0 ? (c.stage0.ok ? 2 : 1) : 0), cell: (c) => <Stage0Badge config={c} /> },
    { key: "priors", header: "Priors", sortValue: (c) => (c.approval ? 1 : 0),
      cell: (c) => <span className="run-name">{c.body.priors.length} {c.approval ? <ApprovalBadge approval={c.approval} /> : <span className="ui-muted">not approved</span>}</span> },
    { key: "runs", header: "Runs", numeric: true, sortValue: (c) => runCount(c.id), cell: (c) => runCount(c.id) || "—" },
    { key: "created", header: "Created", sortValue: (c) => c.created_at, cell: (c) => <>{fmtTime(c.created_at)} <span className="ui-muted">by {c.created_by}</span></> },
  ];

  return (
    <div className="model-page">
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Configs</h1>
        <p className="ui-muted">A config is one model setup on a data package: its variables, settings and priors. Open one to run stage-0, set priors and fit.</p>
      </header>
      <Card title={`Configs (${rows.length})`} flush testid="configs-card">
        <div className="card-pad"><NewConfigForm pid={pid} /></div>
        <ErrorBox error={configs.error} />
        {configs.isPending ? <div className="card-pad"><Skeleton lines={4} label="Loading configs" /></div> : (
          <DataTable caption="Configs" captionHidden columns={columns} rows={rows} rowKey={(c) => c.id} testid="configs-table"
                     initialSort={{ key: "created", dir: "descending" }}
                     empty="No configs yet. Create one from an approved data package." />
        )}
      </Card>
    </div>
  );
}

function NewConfigForm({ pid }: { pid: string }) {
  const qc = useQueryClient();
  // S4: rejected packages are hidden; drafts are listed but need approval first
  const pkgs = (usePackages(pid).data ?? []).filter((p) => p.status !== "rejected");
  const usable = pkgs.filter((p) => p.status !== "draft");
  const [pkg, setPkg] = useState("");
  const [name, setName] = useState("");
  const create = useMutation({
    mutationFn: () => api.createConfig(pid, { package_id: pkg || usable[0].id, name: name || "default" }),
    onSuccess: (c) => {
      qc.invalidateQueries({ queryKey: ["configs", pid] });
      setName("");
      navigate({ pid, tab: "model", item: c.id, q: { tab: "settings" } });
    },
  });
  return (
    <form className="inline-form" onSubmit={(e) => { e.preventDefault(); if (usable.length) create.mutate(); }} data-testid="new-config">
      <label className="toolbar-field">Package
        <select value={pkg || usable[0]?.id || ""} onChange={(e) => setPkg(e.target.value)} disabled={!usable.length}>
          {usable.length === 0 && <option value="">{pkgs.length ? "no approved packages" : "no packages yet"}</option>}
          {pkgs.map((p) => <option key={p.id} value={p.id} disabled={p.status === "draft"}>{p.name} ({p.variant || p.id}){p.status === "draft" ? " (draft: approve in Data)" : ""}</option>)}
        </select>
      </label>
      <input placeholder="New config name" aria-label="New config name" value={name} onChange={(e) => setName(e.target.value)} />
      <Button variant="primary" type="submit" disabled={!usable.length || create.isPending}>New config</Button>
      <ErrorBox error={create.error} />
    </form>
  );
}

/* ================================================================ one config */

const TABS = ["stage0", "settings", "priors", "runs"] as const;
type ConfigTab = (typeof TABS)[number];

function ConfigPage({ pid, id, q }: { pid: string; id: string; q: Route["q"] }) {
  const cfg = useConfig(pid, id);
  const pkg = usePackage(pid, cfg.data?.package_id);
  const jobs = useJobs(pid, false).data ?? [];
  const runs = (useRuns(pid).data ?? []).filter((r) => r.config_id === id);
  const proposal = q?.proposal ? Number(q.proposal) : undefined;
  const [tab, setTab] = useState<ConfigTab>(proposal != null ? "priors" : TABS.includes(q?.tab as ConfigTab) ? (q!.tab as ConfigTab) : "stage0");
  const [handle, setHandle] = useState<S["JobHandle"] | null>(null);
  const [validation, setValidation] = useState<S["ConfigValidation"] | null>(null);
  const [copying, setCopying] = useState(false);

  const validate = useMutation({ mutationFn: () => api.validateConfig(pid, { config_id: id }), onSuccess: setValidation });
  const stage0 = useMutation({ mutationFn: () => api.runStage0(pid, { config_id: id }), onSuccess: setHandle });
  const fit = useMutation({
    mutationFn: (preset: S["SubmitFitIn"]["preset"]) => api.submitFit(pid, { config_id: id, preset }),
    onSuccess: setHandle,
  });

  const back = <a className="back-link" href={href({ pid, tab: "model" })}><Glyph name="chevron-left" /> All configs</a>;
  if (cfg.error) return <div className="model-page">{back}<ErrorBox error={cfg.error} /></div>;
  if (!cfg.data) return <div className="model-page" aria-busy="true">{back}<Skeleton lines={6} label="Loading the config" /></div>;
  const c = cfg.data;
  const mine = jobs.filter((j) => (j.payload as { config_id?: string }).config_id === id);
  const activeMine = mine.filter((j) => ACTIVE.has(j.status));
  const lastStage0Job = mine.find((j) => j.kind === "stage0");
  const dictionary = pkg.data?.dictionary ?? [];
  const b = c.body;
  const runStage0 = () => { setTab("stage0"); stage0.mutate(); };

  return (
    <div className="model-page" data-testid="config-detail">
      {back}
      <header className="detail-head">
        <div className="detail-title-block">
          <h1 className="detail-title" id="page-title" tabIndex={-1}>{c.name} {c.stage0 && <Stage0Badge config={c} />} <ApprovalBadge approval={c.approval} /></h1>
          <span className="ui-muted mono">{c.id}</span>
        </div>
        <div className="detail-actions">
          <Button onClick={() => validate.mutate()} disabled={validate.isPending}>Validate</Button>
          <Button onClick={runStage0} disabled={stage0.isPending}>Run stage-0</Button>
          <SplitButton label="Fit quick" onClick={() => fit.mutate("quick")} disabled={fit.isPending}
                       groupLabel="Fit" moreLabel="Other fit presets" testid="fit-quick" moreTestid="fit-more" items={[
            { id: "full", label: "Fit full", onSelect: () => fit.mutate("full"), testid: "fit-full", hint: "more draws, for results you will report" },
            { id: "custom", label: "Fit custom", onSelect: () => fit.mutate("custom"), testid: "fit-custom", hint: "this config's saved sampler settings" },
          ]} />
          <MenuButton label="More" testid="config-more" items={[
            { id: "copy", label: "Copy to another package…", onSelect: () => setCopying(true), testid: "copy-to-package",
              hint: "the same settings and priors on another data package" },
          ]} />
        </div>
      </header>

      <dl className="facts">
        <div><dt>Package</dt><dd><a href={href({ pid, tab: "data", item: c.package_id })}>{pkg.data?.summary.name ?? c.package_id}</a></dd></div>
        {c.parent_id && <div><dt>Based on</dt><dd><a href={href({ pid, tab: "model", item: c.parent_id })} className="mono">{c.parent_id}</a></dd></div>}
        <div><dt>Variables</dt><dd>{b.media.length} media · {b.non_media_treatments.length} non-media · {b.controls.length} controls{!!b.organic_media?.length && <> · {b.organic_media.length} organic</>}</dd></div>
        <div><dt>Media input</dt><dd>{b.media_input} · {b.media_prior_type} priors</dd></div>
        <div><dt>Created</dt><dd>{fmtTime(c.created_at)} by {c.created_by}</dd></div>
      </dl>

      <ApprovalLine pid={pid} config={c} />
      {copying && <CopyToPackage pid={pid} config={c} onDone={() => setCopying(false)} />}
      <ErrorBox error={validate.error || stage0.error || fit.error} />
      <JobNotice pid={pid} handle={handle} onClose={() => setHandle(null)} />
      {activeMine.map((j) => {
        const pr = (j.progress ?? {}) as { phase?: string; message?: string; fraction?: number };
        return (
          <div key={j.id} className="inline-job">
            <span>#{j.id} {j.kind}</span> <StatusBadge status={j.status} />
            <span className="grow">{j.status === "running" && <Progress fraction={pr.fraction} />}</span>
            <span className="small muted">{pr.phase}{pr.message ? `: ${pr.message}` : ""}</span>
            {j.run_id != null && <a href={href({ pid, tab: "runs", item: String(j.run_id) })}>run {j.run_id}</a>}
          </div>
        );
      })}
      {validation && validation.config_id === id && (
        <Banner tone={validation.ok ? (validation.warnings.length ? "warn" : "ok") : "bad"} testid="config-validation"
                actions={<Button variant="ghost" size="sm" onClick={() => setValidation(null)}>Dismiss</Button>}>
          <b>{validation.ok ? "The config is valid." : "The config is not valid."}</b>
          {(validation.errors.length > 0 || validation.warnings.length > 0) && (
            <ul className="banner-list">
              {validation.errors.map((e, i) => <li key={`e${i}`} className="ui-text-bad">{e}</li>)}
              {validation.warnings.map((w, i) => <li key={`w${i}`}>{w}</li>)}
            </ul>
          )}
        </Banner>
      )}

      <Tabs label="Config sections" testid="config-tabs" value={tab} onChange={(t) => setTab(t as ConfigTab)} tabs={[
        { id: "stage0", label: "Stage-0", testid: "config-tab-stage0", content: (
          <div className="tab-stack">
            <Stage0Panel report={c.stage0}
                         failedJob={lastStage0Job && lastStage0Job.status === "failed" && !c.stage0 ? lastStage0Job : undefined} />
            {c.stage0 && <ConfigChecksPanel pid={pid} configId={c.id} />}
          </div>
        ) },
        { id: "settings", label: "Settings", testid: "config-tab-settings", content: (
          <ConfigEditor pid={pid} config={c} dictionary={dictionary} knots={c.stage0?.knot_locations} />
        ) },
        { id: "priors", label: `Priors (${b.priors.length})`, testid: "config-tab-priors", content: (
          <div className="tab-stack">
            <ProposalsPanel pid={pid} config={c} selected={proposal}
                            onSelect={(pr) => navigate({ pid, tab: "model", item: c.id, q: { proposal: String(pr) } })} />
            <PriorsEditor pid={pid} config={c} dictionary={dictionary} />
          </div>
        ) },
        { id: "runs", label: `Runs (${runs.length})`, testid: "config-tab-runs", content: <ConfigRuns pid={pid} runs={runs} /> },
      ]} />
    </div>
  );
}

function ConfigRuns({ pid, runs }: { pid: string; runs: RunBrief[] }) {
  const columns: Column<RunBrief>[] = [
    { key: "id", header: "Run", sortValue: (r) => r.id,
      cell: (r) => <span className="run-name"><a href={href({ pid, tab: "runs", item: String(r.id) })}>Run {r.id}</a>
        {r.promoted && <StatusBadge status="ok">reference</StatusBadge>}</span> },
    { key: "preset", header: "Preset", sortValue: (r) => r.preset, cell: (r) => r.preset },
    { key: "status", header: "Status", sortValue: (r) => r.status, cell: (r) => <StatusBadge status={r.status} /> },
    { key: "r2", header: "R²", numeric: true, sortValue: (r) => r.r2, cell: (r) => <>{fmt(r.r2, 3)}{r.eval_set && r.r2 != null && <span className="ui-muted"> {r.eval_set}</span>}</> },
    { key: "mape", header: "MAPE", numeric: true, sortValue: (r) => r.mape, cell: (r) => fmtFrac(r.mape) },
    { key: "rhat", header: "Max R-hat", numeric: true, sortValue: (r) => r.max_rhat, cell: (r) => fmtRhat(r.max_rhat) },
    { key: "created", header: "Started", sortValue: (r) => r.created_at, cell: (r) => fmtTime(r.created_at) },
  ];
  return (
    <Card title="Runs of this config" flush testid="config-runs">
      <DataTable caption="Runs of this config" captionHidden columns={columns} rows={runs} rowKey={(r) => String(r.id)}
                 initialSort={{ key: "id", dir: "descending" }} empty="No runs yet. Use Fit quick above to start one." />
    </Card>
  );
}

/** create_config with base_config_id: the same settings re-targeted to another package. */
function CopyToPackage({ pid, config, onDone }: { pid: string; config: Config; onDone: () => void }) {
  const qc = useQueryClient();
  const pkgs = usePackages(pid).data ?? [];
  const others = pkgs.filter((p) => p.id !== config.package_id && p.status !== "rejected" && p.status !== "draft");
  const [pkg, setPkg] = useState("");
  const [name, setName] = useState(`${config.name} (copy)`);
  const target = pkg || others[0]?.id || "";
  const copy = useMutation({
    mutationFn: () => api.createConfig(pid, { package_id: target, name: name || config.name, base_config_id: config.id }),
    onSuccess: (c) => {
      qc.invalidateQueries({ queryKey: ["configs", pid] });
      onDone();
      navigate({ pid, tab: "model", item: c.id });
    },
  });
  return (
    <Card title="Copy to another package" level={3} testid="copy-config">
      <form className="inline-form" onSubmit={(e) => { e.preventDefault(); if (target) copy.mutate(); }}>
        <label className="toolbar-field">Package
          <select value={target} onChange={(e) => setPkg(e.target.value)} disabled={!others.length} aria-label="Target package">
            {others.length === 0 && <option value="">no other packages</option>}
            {others.map((p) => <option key={p.id} value={p.id}>{p.name} ({p.variant || p.id})</option>)}
          </select>
        </label>
        <input value={name} onChange={(e) => setName(e.target.value)} aria-label="New config name" />
        <Button variant="primary" type="submit" disabled={!target || copy.isPending}>Copy</Button>
        <Button type="button" variant="ghost" onClick={onDone}>Cancel</Button>
      </form>
      <ErrorBox error={copy.error} />
    </Card>
  );
}

function Stage0Panel({ report, failedJob }: { report?: S["Stage0Report"] | null; failedJob?: S["JobOut"] }) {
  const err = failedJob?.error as { type?: string; message?: string } | undefined;
  return (
    <Card title="Stage-0 report">
      {err && <Banner tone="bad">Stage-0 job #{failedJob!.id} failed: {err.type}: {err.message}</Banner>}
      {report ? <Stage0View report={report} /> : !err && (
        <Empty>Not run yet. Use Run stage-0 above: it builds the model, runs the data checks and samples the prior (no MCMC), usually in under a minute.</Empty>
      )}
    </Card>
  );
}
