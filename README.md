# Agentic Meridian

Agentic Meridian is a local, chat-first marketing mix modeling (MMM) application built on
[Google Meridian](https://github.com/google/meridian). An ADK coordinator works beside a React UI,
while background agents prepare data and screen model experiments. Meridian fits run as GPU jobs
without blocking chat or the rest of the application.

The app supports a LiteLLM-compatible model endpoint, including the configured Databricks provider.
It also has a fully local fake-mode setup for development and testing.

## Main features

- Chat with a copilot that inspects project state, proposes changes and runs typed actions.
- Import or prepare data through a guided wizard or a sandboxed data-prep agent.
- Configure a Meridian `ModelSpec`, approve priors and fit models on the GPU.
- Run experiment scenarios with quick fits, score them against expectations and confirm the best
  candidates with full fits.
- View model results, curves, contributions and reference comparisons.
- Optimize budgets and export run workbooks or complete run bundles.
- Approve consequential agent actions, including the first fit and changes outside an approved
  prior envelope.

## Architecture

| Area | Purpose |
|---|---|
| `meridian_app/agents/` | Coordinator, data-prep and modeler agents, chat queue, scripted fake LLM and tool wrappers |
| `meridian_app/api/` | FastAPI application and typed action registry |
| `meridian_app/core/` | ModelSpec compilation, data packages, priors, experiments, curves and optimization |
| `meridian_app/jobs/` | CPU, GPU and agent job dispatch |
| `meridian_app/store/` | SQLite state and project file storage |
| `meridian_app/prep/` | Sandboxed Python data preparation kernel and replayable package steps |
| `meridian_app/frontend/` | React 19, Vite 8 and TypeScript UI |
| `meridian_app/docs/` | Enhancement specs, UX plan, rehearsal plan, known issues and branding |

Every UI control and agent capability is registered as a typed action. Long-running work runs in
background lanes: one GPU lane for fits, a warm CPU lane for stage-0 and optimization work, an I/O
lane for structured LLM calls, and an agent lane for data preparation and model experiments.
Project events and job progress are delivered over SSE.

## Installation

The app runs from the repository root. Python 3.12 and Node 24 are used in the development
environment.

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -r meridian_app/requirements.txt \
  -r meridian_app/requirements-dev.txt
```

The app reads real-LLM credentials from `meridian_app/.env`. Copy the example and fill in the
LiteLLM or Databricks values before starting real mode:

```bash
cp meridian_app/.env.example meridian_app/.env
```

Never commit `meridian_app/.env`.

## Run the app

### Real mode

```bash
source .venv/bin/activate
uvicorn meridian_app.api.main:app \
  --host 127.0.0.1 \
  --port 8082 \
  --timeout-graceful-shutdown 5
```

Open http://127.0.0.1:8082. API documentation is at
http://127.0.0.1:8082/docs.

On WSL2, activate the virtual environment before running fits so that TensorFlow and Meridian can
find the NVIDIA and WSL GPU libraries. Verify GPU discovery with:

```bash
python -c "import tensorflow as tf; print(tf.config.list_physical_devices('GPU'))"
```

### Fake mode

Fake mode uses the scripted LLM and fixture scorecards, and does not require a GPU or real LLM
credentials:

```bash
MERIDIAN_APP_FAKE_LLM=1 MERIDIAN_APP_FAKE_FIT=1 \
  uvicorn meridian_app.api.main:app \
  --host 127.0.0.1 \
  --port 8082 \
  --timeout-graceful-shutdown 5
```

### Frontend development

Build the production UI:

```bash
cd meridian_app/frontend
npm ci --ignore-scripts
npm run build
npx tsc --noEmit -p .
```

For a Vite development server, keep FastAPI on 8082 and run:

```bash
cd meridian_app/frontend
npm run dev
```

Open http://127.0.0.1:5173. Vite proxies `/api` requests to port 8082.

## Project data

By default, SQLite databases and projects are stored under `meridian_app/var/`. Set
`MERIDIAN_APP_VAR` to point a server or test run at an isolated scratch store:

```bash
MERIDIAN_APP_VAR=/path/to/scratch \
  MERIDIAN_APP_FAKE_LLM=1 \
  MERIDIAN_APP_FAKE_FIT=1 \
  uvicorn meridian_app.api.main:app --port 8082
```

Never validate changes against a user's real `meridian_app/var` data.

## Tests

Tests run in fake mode and do not make real LLM calls or require a GPU:

```bash
pytest meridian_app/tests -n 4 -m "not e2e and not slow"
pytest meridian_app/tests -n 4
pytest meridian_app/tests -n 4 -m e2e
```

The first command is the quick unit check, the second is the complete unit suite, and the third runs
the Playwright browser suite against the built UI. `pytest.ini` deselects e2e tests by default, so
always provide the complete filter for the test category you want.

Before committing, run the complete unit suite and the browser suite. After changing an action,
regenerate the frontend API schema:

```bash
python -m meridian_app.api.openapi_dump \
  meridian_app/frontend/openapi.json
```

See [AGENTS.md](AGENTS.md) for repository conventions and [meridian_app/README.md](meridian_app/README.md)
for the detailed app reference, environment variables and background-job behavior.

## Documentation

- [Known issues](meridian_app/docs/KNOWN_ISSUES.md): current open issues.
- [Rehearsal plan](meridian_app/docs/rehearsal/REHEARSAL_PLAN.md): fresh-start copilot rehearsal.

## License

This project is licensed under the Apache License 2.0. See the [LICENSE file](LICENSE.txt) for details.

### Third-Party Software
This project depends on third-party open-source software. Each dependency remains licensed under its own terms. Refer to the respective projects for applicable license information.