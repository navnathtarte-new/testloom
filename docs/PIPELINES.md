# Running in pipelines

The agent is built to run unattended: a preflight that fails before any tokens are spent, exit codes that map to job
status, standard report formats, run budgets, sharding, and learned or generated files proposed as pull requests for
human review.

Ready-made files (copy them; nothing in them is project-specific):

| File | Purpose |
|------|---------|
| [ci/github/ai-test-agent.yml](../ci/github/ai-test-agent.yml) | GitHub Actions workflow: manual dispatch inputs, optional schedule, shard matrix, merge job, PR proposals |
| [ci/azure/azure-pipelines.yml](../ci/azure/azure-pipelines.yml) | Azure Pipelines: runtime parameters, shards as parallel jobs, Tests tab, artifacts |
| [ci/scripts/bootstrap.sh](../ci/scripts/bootstrap.sh) | Linux/macOS runner setup: pip, virtualenv or PEP 668-safe user install, private index, browser |
| [ci/scripts/bootstrap.ps1](../ci/scripts/bootstrap.ps1) | The same for Windows runners and agents |
| [ci/scripts/open_pr.sh](../ci/scripts/open_pr.sh) | Commits only the files listed in `changed_files.txt` (with a protected-path filter) and opens a pull request |

## Pipeline flow

```
checkout -> bootstrap -> materialise secrets -> ata doctor -> ata run -> upload results -> (publish) -> (propose PR) -> fail job on non-zero exit
```

- `ata doctor` checks configuration, missing variables, base URL reachability, the LLM (one tiny call), the browser,
  optional login per persona (`--auth`) and the test source. It exits 4 on any failure.
- The run step always exits 0 so results are uploaded; a final step fails the job with the agent's real exit code.

| Exit code | Meaning |
|-----------|---------|
| 0 | passed (no status from `run.fail_on`) |
| 1 | failed tests |
| 2 | errors, blocked or not-run tests listed in `run.fail_on` |
| 3 | configuration error |
| 4 | preflight or runtime failure |
| 5 | run budget exhausted |

## GitHub Actions

1. Keep the `ai-driven-test-agent` folder in the repository (or as a submodule) and create a project folder, for
   example `qa/ata` (`python -m ai_test_agent init qa/ata`).
2. Copy `ci/github/ai-test-agent.yml` to `.github/workflows/ai-test-agent.yml`.
3. Add repository variables and secrets:

| Name | Kind | Purpose |
|------|------|---------|
| `ATA_PROJECT` | variable | project folder (default `qa/ata`) |
| `ATA_AGENT_DIR` | variable | agent folder (default `ai-driven-test-agent`) |
| `ATA_RUNNER` | variable | `runs-on` label, e.g. a self-hosted runner label (default `ubuntu-latest`) |
| `ATA_SETUP_PYTHON` | variable | `false` to use the runner's system Python instead of `actions/setup-python` |
| `ATA_BROWSER_CHANNEL` | variable | `chrome` or `msedge` to use an installed browser (no browser download) |
| `ATA_SHARDS` | variable | JSON list for parallel shards, e.g. `[1,2,3]` (default `[1]`) |
| `ATA_PR_BASE` | variable | base branch for proposed changes (default: the triggering branch) |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `AZURE_OPENAI_API_KEY` / `ATA_LLM_API_KEY` | secret | whichever your `llm` configuration uses |
| `ATA_SECRETS_DOTENV` | secret | multi-line `KEY=VALUE` file with application secrets (`APP_USER`, `APP_PASSWORD`, `ADO_PAT`, ...) |
| `ATA_PIP_INDEX_URL` | secret | private package index URL including credentials (Artifactory, Azure Artifacts), optional |

4. Run it from the Actions tab (mode, environment, tests, tags, extra selection, workers, budget, publish targets,
   open PR), or enable the commented `schedule:` block for nightly runs.

Pull requests created by the workflow need "Allow GitHub Actions to create and approve pull requests" enabled in the
repository or organisation settings, plus the `contents: write` and `pull-requests: write` permissions the template
declares.

## Azure Pipelines

1. Copy `ci/azure/azure-pipelines.yml` into the repository and create a pipeline from it.
2. Create a variable group named `ai-test-agent` with the LLM key, `ATA_SECRETS_DOTENV` and optionally
   `ATA_PIP_INDEX_URL` as secret variables, plus optional `ATA_PROJECT`, `ATA_AGENT_DIR` and `ATA_BROWSER_CHANNEL`.
3. Queue it with the runtime parameters: `mode`, `environment`, `tests`, `tags`, `selection`, `workers`, `shards`
   (a list; each entry becomes a parallel job), `maxCostUsd`, `publish`, `vmImage` or `agentPool` (self-hosted pool
   name) and `setupPython` (turn off on agents without a Python tool cache).

Results appear in the Tests tab (`junit.xml`), the run summary (`summary.md`) and one artifact per shard. To publish
to Azure DevOps Test Plans with the job token instead of a PAT, set `sources.azure_devops.pat_env: SYSTEM_ACCESSTOKEN`
(the template maps it; it is sent as a bearer token automatically) and make sure the project's build service identity
may create test runs.

Steps use the Bash task. Windows agents need Git Bash on `PATH`, or replace the bootstrap step with
`ci/scripts/bootstrap.ps1`.

## Locked-down and self-hosted runners

The templates encode the lessons from restricted enterprise runners:

| Constraint | Setting |
|------------|---------|
| No `actions/setup-python` / Python tool cache | `ATA_SETUP_PYTHON=false` (GitHub) or `setupPython: false` (Azure) |
| Public PyPI blocked, private Artifactory/JFrog index | `ATA_PIP_INDEX_URL` secret; `ATA_PIP_EXTRA_INDEX_URL` for a second index |
| No internet at all | `ATA_WHEELHOUSE=/path/to/wheels` for an offline install |
| Python without pip or with PEP 668 "externally managed" | bootstrap uses `ensurepip` or `get-pip.py`, a virtualenv when possible, otherwise `--user` (with `--break-system-packages` when pip supports it) |
| `playwright install` blocked, Chrome pre-installed | `ATA_BROWSER_CHANNEL=chrome` (or `ATA_BROWSER_EXECUTABLE`) |
| No sudo for OS packages | `ATA_INSTALL_DEPS=false` |
| Vendor SDK installs blocked | nothing to do: the agent calls LLM APIs with the Python standard library |
| TLS inspection proxy | `ATA_CA_BUNDLE` (LLM calls) and `browser.ignore_https_errors` for test environments if needed |

## Secrets

- Application secrets travel as one multi-line secret (`ATA_SECRETS_DOTENV`), written at runtime to a temp file with
  `umask 077` and passed with `--secrets-file`, which marks every value as secret for redaction.
- The LLM key is a separate secret read from the environment variable named in `llm.api_key_env`.
- SSO that cannot be automated: run `ata auth --persona X --manual` locally, store the base64 of the saved session as a
  secret, add it to the dotenv secret, and reference it with `personas.X.storage_state: env:NAME`. Refresh it before the
  session expires.
- Undefined Azure secret variables arrive as literal `$(NAME)` text; the agent and bootstrap scripts treat them as
  unset instead of using the text as a credential.
- Run artifacts are safe to upload: reports are redacted, kept traces and HAR files are scrubbed of typed secrets,
  cookies and credential headers, and run-scoped login sessions are stored outside the run folder and deleted when the
  run ends.

## Sharding and merging

Each shard runs `ata run --shard i/n`, a deterministic split by test id, so shards never overlap and need no
coordination. The GitHub template's `merge` job downloads all shard artifacts and runs:

```bash
python -m ai_test_agent report merge shards/* --out ata-results/merged
```

producing one combined `results.json`, `junit.xml`, `report.html` and `summary.md`. In Azure Pipelines each shard
publishes its own JUnit file to the same Tests tab; run the same merge command in a follow-up job if you need one HTML
report.

## Proposing learned and generated changes

Every run writes `changed_files.txt`: replay flows and facts learned in this run, and code written by `generate` or
`heal`. `ci/scripts/open_pr.sh` commits exactly those files to a new branch, skipping anything under `.github/`,
env and key files, saved browser sessions and run output, and opens a pull request with the run summary and a review
checklist. Nothing is pushed to the base branch directly.

## Recommended pipelines

| When | Command | Notes |
|------|---------|-------|
| After each deployment to QA | `ata run --env qa --tags smoke --max-cost 5` | mostly replays; the AI only steps in on drift |
| Nightly regression | `ata run --env qa --workers 4 --shard i/n --max-cost 50 --publish azure_devops` | open a PR with learned flows so the next night is cheaper |
| Zero-token gate | `ata run --env qa --tags smoke --strategy replay` | tests without a learned flow end in `error`; use once flows exist |
| Weekly exploration | `ata run --env qa --mode explore` | findings at or above `explore.fail_on_severity` fail the job |
| Automation suite failed | `ata run --mode heal --from-junit "results/**/*.xml" --diagnose-only` | classify first; drop `--diagnose-only` to let it fix test defects via PR |
| New manual tests to automate | `ata run --mode generate --tests SHOP-101` | code is gated by compile and test runs, then proposed via PR |

## Cost and duration

- Set `agent.run_budget.max_cost_usd` (or `--max-cost`) on every scheduled pipeline and fill in `llm.pricing` so cost is
  measured. When the budget is reached, remaining tests are skipped and the run exits 5 (or 1 when a test failed). The
  budget is checked between model calls and the running test may finish with a few wrap-up turns, so leave some
  headroom (a few percent) below any hard spending limit.
- Committed replay flows are the biggest saving: unchanged flows run deterministically at browser speed.
- Each worker runs one browser; plan roughly 0.5 to 1 GB of memory per worker on the runner.
- An interrupted run can continue with `--resume <previous run dir>`: tests that already passed or failed are skipped.

## Troubleshooting

Start with the `ata doctor` output in the job log, then the run artifact (`report.html`, per-test `transcript.jsonl`
and `trace.zip`).

| Symptom | Likely cause |
|---------|--------------|
| `Executable doesn't exist at ...ms-playwright...` | browsers not installed for this Playwright version: let bootstrap install them, or set `ATA_BROWSER_CHANNEL` |
| `pip install` returns 403 | public index blocked: set `ATA_PIP_INDEX_URL` |
| LLM check fails with 401 or 403 | secret missing or named differently from `llm.api_key_env` |
| `CERTIFICATE_VERIFY_FAILED` | TLS inspection: set `ATA_CA_BUNDLE` |
| Login passes locally but fails in CI | different network path or SSO: run `ata doctor --auth`, consider `storage_state` |
| Tests pass locally but are blocked in CI | environment or data differences: read the blocked summary and failure category |
