# Agent Instructions

## Project

This repository contains `meridian_app/`, an agentic Google Meridian app. It is a local
single-analyst WSL application with a FastAPI backend, React frontend and background CPU/GPU
workers.

Main areas:

| Path | Purpose |
|---|---|
| `meridian_app/agents/` | Coordinator, data-prep and modeler agents, FakeLlm and tool wrappers |
| `meridian_app/api/` | FastAPI app and typed action registry |
| `meridian_app/core/` | ModelSpec, data packages, scorecards, priors and experiments |
| `meridian_app/jobs/` | CPU, GPU and agent lane dispatch |
| `meridian_app/store/` | SQLite state and project files |
| `meridian_app/frontend/` | React 19, Vite 8 and TypeScript UI |
| `meridian_app/prep/` | Sandboxed replayable data preparation |
| `meridian_app/docs/` | Specs, plans, known issues and rehearsal materials |

## Read these docs

- `meridian_app/docs/ENHANCEMENT_PLAN.md`: goals and implementation slices.
- `meridian_app/docs/UX_PLAN.md`: UI modernization; remaining work is the responsive sidebar and
  favicon.
- `meridian_app/docs/KNOWN_ISSUES.md`: known open issues.
- `meridian_app/docs/rehearsal/REHEARSAL_PLAN.md`: rehearsal flows and replay drivers.

## Working rules

- Never run checks, servers or fits against a user's real `meridian_app/var`. Use a scratch store
  via `MERIDIAN_APP_VAR` and delete the scratch copy afterward.
- Read-only inspection of existing data is allowed.
- Never read or print `meridian_app/.env` or commit it.
- Keep client-identifying data out of product defaults and shared-publishing materials.
- Do not put client figures or client-specific package choices into product defaults.
- Screenshots and demos use synthetic demo projects.
- Run from the repository root.
- Activate `.venv` before Python or server commands.
- Use fake mode for development checks; ask before multi-fit GPU runs.
- Fits take minutes and must not block the chat or other work.
- Keep changes surgical and follow existing patterns.
- Commits require explicit user approval.

## Testing

Tests force fake mode and make no real LLM calls or GPU fits.

```bash
pytest meridian_app/tests -n 4 -m "not e2e and not slow"
pytest meridian_app/tests -n 4
pytest meridian_app/tests -n 4 -m e2e
```

- Use the quick filter for short iteration.
- Run all unit tests and browser tests before committing.
- Four workers are the recommended default on the development machine.
- Leave out `-n` for a single test or file.
- Browser failures and screenshots follow `meridian_app/tests/e2e/` conventions.
- `pytest.ini` adds `-m "not e2e"`; a command-line `-m` replaces it, so always specify the full
  desired filter.

## Frontend

- Run `modern-web-guidance` before HTML, CSS or client-side JavaScript work.
- Use brand colors only through `meridian_app/frontend/src/styles/tokens.css`.
- Do not add shadows.
- Charts belong on white surfaces.
- Never recolor or box the logo.
- Preserve every `data-testid`.
- Regenerate the API schema after changing actions:

```bash
python -m meridian_app.api.openapi_dump meridian_app/frontend/openapi.json
```

## Coordinator instructions

- Keep `coordinator.INSTRUCTION` under the 8 KB test budget.
- Put detailed copilot guidance in tool docstrings, warnings or notice texts instead of expanding
  the coordinator instruction.
- Every UI control and agent capability belongs in the typed action registry.
- Consequential agent actions should use the existing approval mechanism.

## Pinned dependencies

- `litellm==1.103.1`: supply-chain incident pin. Check a release at least seven days old and
  `osv.dev` before changing it.
- `holidays==0.109`: newer releases require `python-dateutil` 4, while this environment uses
  `2.9.0.post0`.
- `pytest-xdist==3.8.0`.

## Communication

- Keep progress updates short and plain.
- End with a concrete result or next action.
