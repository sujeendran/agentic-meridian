# Known issues

Minor issues to fix along the way. Add new ones at the bottom of their section; when one is fixed, delete it and mention it in the commit message.

Severity:
- **S**: a cosmetic issue or rough edge.
- **M**: a wrong result or broken flow in an edge case.
- **L**: a limitation or missing capability, by design for now.

## Chat

| # | Sev | Issue | Suggested fix |
|---|---|---|---|
| C1 | S | After a reload, chat history shows a turn's tool cards before its text. Live streaming shows the real order. | Have `ChatManager.history()` return ordered segments (text / tool) per turn, and render them in order in `ChatDock` `fromHistory`. |
| C2 | S | After an SSE reconnect, the "queued messages" strip is empty, because `/chat/status` returns a count, not the texts. Events published between `hello` and the history snapshot can appear twice. | Return queued texts from `/chat/status`, and de-dupe events by turn id + sequence. |
| C3 | M | `test_interactivity::test_stop_cancels_turn_and_queued_message_runs` is flaky under full-suite load. It failed twice on 2026-11-04 (once with `database is locked` on `sessions.db`, before the 30 s busy timeout was added); it passes alone and with its own file. | Give the test's waits more headroom under load, or serialize ADK session writes per project. |
| C4 | L | There is one chat session per project; there is no "new chat" and no threads. | See the answer in the 2026-11-04 discussion: a session per (project, thread). |

## Config editing

| # | Sev | Issue | Suggested fix |
|---|---|---|---|
| E1 | S | `ConfigChanges` types `sampler`, `time_effect` and `holdout` as full models. A partial nested change that fails the sub-model's own validator is rejected, even when the old config already has the missing field. Example: `{"time_effect": {"mode": "n_knots"}}` without `n_knots`. | Accept partial dicts for nested fields, merge them, then validate the merged config. |
| E2 | S | The Model view's "stage-0 has not run" validation warning stays on screen after stage-0 runs, until the next Validate. | Re-run `validate_config` when `entity_changed(config)` arrives for the open config. |

## Data and modeling

| # | Sev | Issue | Suggested fix |
|---|---|---|---|
| D1 | M | Default configs can include every candidate variable, including correlated variables and controls that may not be needed. Large configurations relative to the time series can be weakly identified. | Decide per config, or in the S3 brief. Test excluding overlapping variables as a scenario. |
| D2 | L | Geo packages are implemented in the compiler but have limited test coverage. | Add synthetic geo test packages. |
| D3 | S | `compiler.stage0` uses `warnings.catch_warnings`, which is not thread-safe. That's fine in the single-job CPU worker. | Never run stage-0 concurrently in threads of one process. |
| D6 | L | Planning limits from S2: optimization grids are cached only in the warm CPU worker's memory, so a server restart or a cancel costs about 2 s to rebuild. Reach & frequency channels are not supported by curves or the optimizer. `hill_curves` output is not exposed. | Persist grids next to the run if rebuild time grows; add reach and frequency support when needed. |
| D7 | S | Curve caches from before the breakeven change (`runs/<id>/curves/latest_52.json`, unversioned) stay on disk unused; current caches are `v2_<window>.json`. | Delete them when convenient; harmless. |
| D8 | L | The run_python sandbox's guardrails (audit hook: no writes outside the session dir, no subprocesses, network or secret reads) catch an LLM's mistakes but are not a security boundary: C extensions such as pyarrow bypass Python audit hooks. Credentials are stripped from the kernel's environment. | Fine for a local single-analyst tool. If the app is ever hosted, implement the `Sandbox` interface with a container executor. |
| D9 | S | The agent lane runs one data-prep job at a time; a second session waits in the queue. | Add lane slots if analysts run several sessions at once. |
| D10 | S | `run_python` steps run with `record=false` report the next recorded step number, so several exploration steps share one number in the transcript. | Add a per-session run counter to `StepResult`. |
| D11 | S | `suggest_import` names a promo split group's driver after the column (e.g. `ANYTPR_DISCOUNT`) when the dictionary has no entry; the recipe used business names (`TPR`). It is a label difference only. | Let the dictionary or the brief name non-media drivers. |
| D12 | L | An import spec reads one table. Joining several files, wide→long reshapes and daily→weekly aggregation go through `run_python`, which writes a clean table for a spec's `prep_output`. Geo specs are untested (see D2). | Add spec-level joins if they become common. |
| D13 | M | `apply_spec_to_file` works only for specs that read an upload directly. A spec built on a data-prep output (reshaped or joined files) can't be re-pointed; the data-prep agent has to redo its recorded steps on the new file. | Let replay map old file ids to new uploads, then re-point the spec at the new prep output. |
| D15 | S | Renaming a derived variable in the wizard saves as remove plus add, so the spec history shows two steps. | Fine as is. |

## Business knowledge and priors

| # | Sev | Issue | Suggested fix |
|---|---|---|---|
| P1 | L | The `curve_shape` expectation type from the plan is not implemented; the other seven types are. S5 ranks on the seven. | Add it when a brief needs it, checked against the run's response curves. |
| P2 | L | Proposals cover `roi_m` for media and `contribution_n` for non-media only. Other media prior types (mROI, contribution, coefficient) return an error, and there are no proposals for adstock, Hill or knot priors. | Extend `PriorSource` when a client needs another prior type. |
| P3 | S | Prior-basis checks pass when the prior mean is inside the band; the 90%-interval overlap is shown but doesn't decide the status. | Revisit if analysts read a wide prior that only overlaps as a pass. |
| P4 | S | Group shares (media, promo+price, baseline) sum per-variable means and percentiles. The summed interval is not a joint interval, so it is too wide or too narrow depending on correlation. | Compute group intervals from the joint prior draws in stage-0. |
| P5 | S | Taxonomy overrides apply to the project's newest package only; an older package's configs show the dictionary types. | Key overrides by driver across packages when a project has several live packages. |
| P6 | S | Editing items in the proposal panel and approving them skips the stage-0 preview. The checks shown are for the unedited candidate. | Add "Preview edits": save a new candidate and chain its stage-0. |
| P7 | S | Prior contribution budgets are heuristics and have not been calibrated across diverse projects. | Watch the budget note on new proposals; tighten the prompt if baselines miss the expected band. |

## Experiments

| # | Sev | Issue | Suggested fix |
|---|---|---|---|
| X1 | M | The pre-fit discard rules are heuristics: a scenario is dropped before fitting only when a hard expectation's prior clearly contradicts it (P(expected sign) < 25%, or a 90% prior interval that misses the band). They are not calibrated. | Revisit after a few real experiments. |
| X2 | S | The budget counts fits, not GPU time; fit duration depends on data size and hardware. | Count GPU minutes if fit durations vary materially across projects. |
| X3 | S | The modeler's summary can over-read ties. On fake fits (identical results) its first summary credited one change with a difference no result showed; the instruction now requires comparisons with the base's own fit and saying when results tie. | Check its summaries on the first real experiments. |
| X4 | S | UI gaps: the experiment list shows no fits used or leader; the leaderboard can't open a two-run compare (the Runs compare is local state); scenarios can't be edited or duplicated after adding; `suggest_knots` uses the base config's weeks even when a scenario switches package. | Add when they get in the way. |
| X5 | S | A scenario identical to an existing config reuses that config and its stage-0 (the scenario's notes say so), so two experiments can share a config. Its runs are new. | Fine as is. |
| X6 | M | Scenarios change the base config only, and can't take another config's priors. The modeler sees the project's best other runs when it plans, but switching base still means a new experiment. | Add a `priors_from_config` scenario change, or let the modeler propose a new base (with the user's approval). |
| X7 | M | A holdout on an AKS base can't be tested fairly. The validator refuses AKS with a holdout, so the engine swaps in evenly spaced training-week knots; this can lead to a misleading generalization result. | Offer `holdout_knots: keep` (the base's AKS knots from stage-0 that fall in training weeks), or run AKS on the training weeks only. |
| X9 | M | The modeler can't look at the data. In search 4 it tuned knots and priors for 8 fits and offered options that missed the cause; a plain regression found it in seconds (the volume spikes were pack-size mix, which no variable measures). | A read-only diagnostic tool: KPI regressed on candidate variables (with a spaced-knot trend), spike weeks against each driver, alternative KPIs. Or hand data questions to the data-prep agent. |

## API, jobs and UI

| # | Sev | Issue | Suggested fix |
|---|---|---|---|
| A1 | S | Uploads are read fully into memory, capped by `MERIDIAN_APP_MAX_UPLOAD_MB` (default 200), because `Store.add_file` takes bytes. | Stream to disk: `add_file` takes a file object. |
| A2 | S | A `persist=True` publish made on the event loop returns before its timeline row is written, so a read right after it could, in theory, miss the row. | Acceptable; read timeline data via the API, not straight after a publish. |
| A3 | S | There's no timeline view in the UI; the API (`/timeline`) exists. | Add one when the experiment engine (S5) needs it. |
| A4 | S | Vite dev mode (`npm run dev`, port 5173) has only been lightly tested; the production build is what's verified. | Check when doing frontend work. |
| A5 | S | Fake fits (`MERIDIAN_APP_FAKE_FIT=1`) write no `model.binpb`, so anything that reloads the model (curves, charts) needs its own fake path. | Keep fake fixtures next to `fake_scorecard.json`. |
| A6 | S | The Optimize allocation table lists every zero-spend channel, which can push active rows apart. | Collapse "no spend" rows behind a toggle. |
| A7 | S | The stage-0 view is a narrow column: the correlation heatmap's colour legend gets clipped, and the EDA findings' message column wraps heavily. | Give the EDA section full width, or open it in a wider panel. |
| A8 | S | Cancelling an `io`-lane job (LLM proposal) marks it cancelled at once and drops its result, but the thread keeps running until the LLM call returns or times out (120 s). | Acceptable; Python threads can't be killed. Move to a subprocess if io jobs get long. |
| A9 | S | S3 UI rough edges: proposal-table rows are tall (stacked 5th/95th inputs); priors-editor number inputs clip long values; the run checks repeat identical criteria for each channel; the Copilot header says "idle" while an approval card is pending. | Inline the interval inputs; widen the number inputs; collapse passing per-channel rows of one expectation; show "awaiting approval" in the header. |
| A10 | S | The reference panel's tables scroll sideways while the chat dock is open (1400–1500 px windows). | Stack the run and reference values on narrow widths, or hide the dock while comparing. |
| A11 | S | The chat approval card for `fetch_public_series` shows a generic hint; the URL and what is sent appear only in the Data view's confirm box. | Pass the action's input to `confirmation_hint` and show the fetch plan on the card. |
| A12 | S | The expectations editor doesn't offer organic variables as targets (the checks handle them). | Read them from the API. |
| A11 | L | ROAS by driver has no intervals: year splits are summed per driver, and a sum's interval needs the posterior draws, which the scorecard doesn't keep. The per-channel view shows intervals. | Compute driver-level ROAS intervals from the draws in the fit job. |
| A12 | S | The other team's workbook doesn't state its optimization's per-channel limits, so its lift is compared with a caveat. | Let the user set `spend_constraint` when editing a reference (only name, source, outcome and notes are editable now). |
