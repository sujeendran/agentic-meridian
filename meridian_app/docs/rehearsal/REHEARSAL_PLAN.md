# Fresh-start rehearsal plan

Use synthetic demo data to verify that an analyst can take a project from uploaded files
through data preparation, configuration and model review with the copilot.

## Setup

1. Use a scratch `MERIDIAN_APP_VAR` directory; never point the rehearsal at a user's store.
2. Enable fake LLM and fake-fit modes. Do not run real GPU fits during this rehearsal.
3. Create a new synthetic demo project and upload the generated model-ready table and
   optional dictionary.

## Flow

1. Ask the copilot to inspect the uploaded files and summarize their columns and time range.
2. Build a package through the import wizard or data-prep agent; verify the mapping,
   validation messages, exclusions and reproducibility.
3. Create a brief and expectations from the synthetic project context, then review and
   approve any consequential proposal.
4. Create a model configuration, run stage-0 and resolve any reported issues.
5. Submit a fake fit and verify that the run summary, scorecard and project state update.
6. Import a synthetic reference workbook and compare it with the run.
7. Record confusing interactions, incorrect assumptions, missing confirmations and UI
   issues. Include enough context to reproduce each finding.

## Success criteria

- Every step is available through the UI or an approved copilot action.
- The package can be rebuilt from its recorded preparation steps.
- The copilot distinguishes observed data, user expectations and model results.
- Approvals and errors are visible, and background work does not block the chat.
- The project and its files remain inside the scratch store.
