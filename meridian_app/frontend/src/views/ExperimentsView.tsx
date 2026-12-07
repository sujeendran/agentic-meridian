/**
 * Experiments (S5; UX slice U6): the list, the new-experiment form and one experiment, each on its
 * own page (they used to stack under the list).
 * Routes: #/p/{pid}/experiments, .../experiments/new, .../experiments/{experiment id}.
 */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { fmtTime, href, navigate, useConfigs, useExperiments } from "../lib";
import { ErrorBox } from "../ui";
import { Button, Card, DataTable, Glyph, Skeleton, type Column } from "../components";
import { ExperimentDetail, experimentRoute, ExperimentStatus } from "./ExperimentDetail";
import { ScenarioBuilder, toScenarios, type ScenarioDraft } from "./ScenarioBuilder";

type Experiment = S["ExperimentOut"];

export function ExperimentsView({ pid, item }: { pid: string; item?: string }) {
  if (item === "new") return <NewExperimentPage pid={pid} />;
  const id = item && /^\d+$/.test(item) ? Number(item) : undefined;
  if (id != null) return <ExperimentDetail key={id} pid={pid} id={id} />;
  return <ExperimentListPage pid={pid} />;
}

function ExperimentListPage({ pid }: { pid: string }) {
  const q = useExperiments(pid);
  const rows = q.data ?? [];
  const columns: Column<Experiment>[] = [
    { key: "name", header: "Experiment", sortValue: (e) => e.name, truncate: (e) => e.name,
      cell: (e) => <><a href={href(experimentRoute(pid, e.id))}>{e.name}</a> <span className="ui-muted">#{e.id}{e.created_by === "agent" ? " · by the copilot" : ""}</span></> },
    { key: "status", header: "Status", sortValue: (e) => e.status, cell: (e) => <ExperimentStatus status={e.status} /> },
    { key: "fits", header: "Max fits", numeric: true, sortValue: (e) => e.max_fits, cell: (e) => e.max_fits },
    { key: "autopilot", header: "Autopilot", sortValue: (e) => (e.autopilot ? 1 : 0), cell: (e) => (e.autopilot ? "on" : "off") },
    { key: "created", header: "Created", sortValue: (e) => e.created_at, cell: (e) => fmtTime(e.created_at) },
  ];
  return (
    <div className="results-page" data-testid="experiments-view">
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>Experiments</h1>
        <p className="ui-muted">An experiment tests ideas about the model, each as a scenario (a few changes to a base config), within a fit budget, and ranks the results.</p>
      </header>
      <Card title={`Experiments (${rows.length})`} flush testid="experiments-card"
            actions={<a className="ui-btn" data-variant="primary" href={href(experimentRoute(pid, "new"))} data-testid="new-experiment">New experiment</a>}>
        <ErrorBox error={q.error} />
        {q.isPending ? <div className="card-pad"><Skeleton lines={3} label="Loading experiments" /></div> : (
          <DataTable caption="Experiments" captionHidden columns={columns} rows={rows} rowKey={(e) => String(e.id)} testid="experiments-list"
                     initialSort={{ key: "created", dir: "descending" }}
                     empty="No experiments yet. Start one here, or ask the copilot to plan one." />
        )}
      </Card>
    </div>
  );
}

function NewExperimentPage({ pid }: { pid: string }) {
  const qc = useQueryClient();
  const configs = useConfigs(pid).data ?? [];
  const [name, setName] = useState("");
  const [goal, setGoal] = useState("");
  const [baseId, setBaseId] = useState("");
  const [maxFits, setMaxFits] = useState("12");
  const [reserve, setReserve] = useState("2");
  const [autopilot, setAutopilot] = useState(true);
  const [freePriors, setFreePriors] = useState(false);
  const [lockMedia, setLockMedia] = useState(false);
  const [screen, setScreen] = useState<S["StartExperimentIn"]["screen_preset"]>("quick");
  const [confirm, setConfirm] = useState<S["StartExperimentIn"]["confirm_preset"]>("full");
  const [drafts, setDrafts] = useState<ScenarioDraft[]>([]);
  const base = baseId || configs[0]?.id || ""; // the newest config by default

  const mf = Number(maxFits);
  const cr = Number(reserve);
  const { scenarios, errors } = toScenarios(drafts);
  const problems = [...errors];
  if (!name.trim()) problems.push("give the experiment a name");
  if (!base) problems.push("choose a base config");
  if (!Number.isInteger(mf) || mf < 1 || mf > 60) problems.push("max fits must be a whole number from 1 to 60");
  if (!Number.isInteger(cr) || cr < 0 || cr > 10) problems.push("confirm reserve must be a whole number from 0 to 10");
  else if (Number.isInteger(mf) && cr >= mf) problems.push("confirm reserve must be smaller than max fits");
  if (!autopilot && drafts.length === 0) problems.push("with autopilot off, add at least one scenario");
  if (drafts.length > 12) problems.push("at most 12 scenarios in a batch");
  else if (Number.isInteger(mf) && Number.isInteger(cr) && drafts.length > mf - cr) problems.push(`${drafts.length} scenarios need ${drafts.length} screening fits, but only ${mf - cr} fits are left after the reserve`);

  const start = useMutation({
    mutationFn: () => api.startExperiment(pid, {
      name: name.trim(), goal: goal.trim(), base_config_id: base, max_fits: mf, confirm_reserve: cr,
      screen_preset: screen, confirm_preset: confirm, autopilot, scenarios,
      prior_freedom: freePriors ? "free" : "envelope", lock_media: lockMedia,
    }),
    onSuccess: (v) => {
      for (const k of ["experiments", "experiment", "runs", "jobs", "configs", "state"]) qc.invalidateQueries({ queryKey: [k, pid] });
      navigate(experimentRoute(pid, v.experiment.id));
    },
  });

  return (
    <div className="results-page">
      <a className="back-link" href={href({ pid, tab: "experiments" })}><Glyph name="chevron-left" /> All experiments</a>
      <header className="page-head">
        <h1 className="page-title" id="page-title" tabIndex={-1}>New experiment</h1>
        <p className="ui-muted">Name it, pick the base config and the fit budget, then add scenarios or let the modeler plan them.</p>
      </header>
      <form className="tab-stack" data-testid="experiment-new" onSubmit={(e) => { e.preventDefault(); if (!problems.length) start.mutate(); }}>
        <Card title="Setup">
          <div className="form-grid">
            <label className="span-2">Name
              <input value={name} maxLength={60} onChange={(e) => setName(e.target.value)} placeholder="e.g. Knots and holdout" data-testid="experiment-name" />
            </label>
            <label>Base config
              <select value={base} onChange={(e) => setBaseId(e.target.value)} disabled={!configs.length} data-testid="experiment-base">
                {configs.length === 0 && <option value="">no configs yet</option>}
                {configs.map((c) => <option key={c.id} value={c.id}>{c.name} ({c.id})</option>)}
              </select>
            </label>
            <label className="span-3">Goal
              <textarea rows={2} value={goal} onChange={(e) => setGoal(e.target.value)} data-testid="experiment-goal"
                        placeholder="What does a good result look like, in your words? e.g. ROI of TV between 1 and 3, R² above 0.9 on the holdout" />
            </label>
            <label>Max fits<input type="number" min={1} max={60} value={maxFits} onChange={(e) => setMaxFits(e.target.value)} /></label>
            <label title="Fits kept back for confirmation (full) fits: screening stops at max fits minus this">Confirm reserve
              <input type="number" min={0} max={10} value={reserve} onChange={(e) => setReserve(e.target.value)} /></label>
            <label>Screening preset
              <select value={screen} onChange={(e) => setScreen(e.target.value as typeof screen)}><option value="quick">quick</option><option value="full">full</option></select>
            </label>
            <label>Confirmation preset
              <select value={confirm} onChange={(e) => setConfirm(e.target.value as typeof confirm)}><option value="quick">quick</option><option value="full">full</option></select>
            </label>
          </div>
        </Card>
        <Card title="The modeler">
          <div className="choice-list">
            <label className="ui-check">
              <input type="checkbox" checked={autopilot} onChange={(e) => setAutopilot(e.target.checked)} data-testid="experiment-autopilot" />
              <span>Autopilot <span className="ui-muted">(the modeler agent plans and reviews batches)</span></span>
            </label>
            <label className="ui-check">
              <input type="checkbox" checked={freePriors} onChange={(e) => setFreePriors(e.target.checked)} data-testid="experiment-free-priors" />
              <span>The modeler may set priors freely, approved with the budget <span className="ui-muted">(off: its prior changes stay near the approved priors)</span></span>
            </label>
            <label className="ui-check">
              <input type="checkbox" checked={lockMedia} onChange={(e) => setLockMedia(e.target.checked)} data-testid="experiment-lock-media" />
              <span>Keep every media channel <span className="ui-muted">(scenarios cannot drop or move a media channel of the base config, or change the package)</span></span>
            </label>
          </div>
        </Card>
        <Card title="First scenarios">
          <p className="ui-muted page-note">
            {autopilot ? "Optional: with none, the modeler plans the first batch." : "Autopilot is off: you run the experiment yourself, so add at least one scenario."}
            {" "}Each scenario is screened with one quick fit.
          </p>
          {base && <ScenarioBuilder pid={pid} baseConfigId={base} drafts={drafts} onChange={setDrafts} lockMedia={lockMedia} />}
        </Card>
        <div className="form-foot">
          {problems.length > 0 && (name || drafts.length > 0) && (
            <ul className="ui-text-warn problem-list">{problems.map((p, i) => <li key={i}>{p}</li>)}</ul>
          )}
          <div className="row gap">
            <Button variant="primary" type="submit" disabled={problems.length > 0 || start.isPending} data-testid="start-experiment">
              {start.isPending ? "Starting…" : "Start experiment"}
            </Button>
            <span className="ui-muted">Budget: {Number.isInteger(mf) ? mf : "?"} fits ({Number.isInteger(cr) ? cr : "?"} kept for confirmation).</span>
          </div>
          <ErrorBox error={start.error} />
        </div>
      </form>
    </div>
  );
}
