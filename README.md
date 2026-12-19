# ai-test-agent

A generic, LLM-driven QA agent for web applications. It reads test cases written for humans, drives a real
browser through Playwright, judges every expected result with evidence, and reports like a disciplined tester:
per-step verdicts, screenshots, traces, failure categories and defect drafts. Passing runs are learned as
deterministic replay flows, so repeated runs cost zero LLM tokens until the application changes.

Nothing in the agent knows about any particular application. Environments, URLs, personas, login flow, browser,
LLM, test sources and CI behaviour all live in one `project.yaml` per application.

| Mode | What it does |
|------|--------------|
| `execute` | Runs manual test cases (steps + expected results) live, step by step, with evidence and verdict review |
| `explore` | Time-boxed, charter-based exploratory testing with automatic monitors (console, HTTP, broken images, accessibility) |
| `replay`  | Re-runs flows learned from passing AI runs with zero LLM calls; the AI takes over only on drift (self-healing) |
| `generate`| Walks a test live, then writes automation code in your framework, gated by compile and test runs |
| `heal`    | Reproduces a failing automated test, classifies the failure and applies a minimal, non-weakening fix |

## Highlights

- **Direct LLM APIs only**: Anthropic, OpenAI, Azure OpenAI, any OpenAI-compatible server (vLLM, Ollama, LiteLLM),
  Anthropic-compatible gateways, or your own provider class. The agent owns the tool loop; no vendor SDKs are needed
  (stdlib HTTP), which matters on locked-down runners with private package indexes.
- **Structured verdict contract**: the model reports through validated tool calls (`report_step`, `verify`, `finish`)
  instead of free text. Passing verdicts without evidence are challenged; failures are double-checked before they
  are reported as product defects.
- **Secrets never reach the model**: credentials are injected by the browser layer from a vault; the LLM only sees
  `<<secret:NAME>>` markers. Prompts, logs, transcripts, reports and published results are redacted, and kept
  Playwright traces and HAR files are scrubbed of typed secrets, cookies and credential headers.
- **Guardrails**: domain allow-list, destructive-action policy (`confirm`/`block`/`allow`), read-only environments,
  page content treated as untrusted input (prompt-injection resistant).
- **Learning**: replay flows with ranked locator candidates, plus a small, bounded store of application facts the agent
  proposes during runs. Learned files are written as per-run deltas and proposed via pull request.
- **Pipeline-first**: `ata doctor` preflight, meaningful exit codes, JUnit/HTML/Markdown/JSON output, sharding and report
  merge, run budgets, publishing to Azure DevOps Test Plans, TestRail and Jira Xray, ready-made GitHub Actions and
  Azure Pipelines templates.

## Requirements

- Python 3.9 or later
- `playwright` and `PyYAML` (see [requirements.txt](requirements.txt))
- A Chromium build (`python -m playwright install chromium`) or an installed Chrome/Edge (`browser.channel`)
- An API key for an LLM provider

## Quick start with the bundled demo

The demo is a small shop application with seeded defects, so you can see real passes and real bugs in minutes.

```bash
cd ai-driven-test-agent
python -m pip install -r requirements.txt          # or: pip install -e .  (adds the 'ata' command)
python -m playwright install chromium               # skip if you use browser.channel: chrome

python -m ai_test_agent demo                        # terminal 1: serves http://127.0.0.1:8765

export ANTHROPIC_API_KEY=...                        # terminal 2 (PowerShell: $env:ANTHROPIC_API_KEY="...")
python -m ai_test_agent doctor -p examples/demo-app --auth
python -m ai_test_agent run -p examples/demo-app --tags smoke
python -m ai_test_agent run -p examples/demo-app --tags smoke    # second run replays learned flows: no LLM calls
```

Open `examples/demo-app/ata-results/<run-id>/report.html` for the report. To watch the agent find a bug, point a test
at a seeded defect (`?bug=badge`, `?bug=total` or `?bug=console` in its `start_url`), or explore the shop:

```bash
python -m ai_test_agent run -p examples/demo-app --mode explore
```

To use OpenAI instead: `--set llm.provider=openai --set llm.model=gpt-4o` with `OPENAI_API_KEY` set.

## Set up your own application

```bash
ata init qa/ata --name my-app          # scaffolds project.yaml, sample tests, a charter and context.md
# edit qa/ata/project.yaml: environments, personas, auth, llm
export APP_USER=... APP_PASSWORD=... ANTHROPIC_API_KEY=...
ata doctor -p qa/ata --auth            # config, secrets, LLM, browser, login and sources in one preflight
ata list -p qa/ata                     # what a selection resolves to
ata run -p qa/ata --env qa --tags smoke
```

`project.yaml` is fully commented. Start from [scaffold/project.yaml](ai_test_agent/scaffold/project.yaml) and the
[configuration guide](docs/CONFIGURATION.md). Describe your application in `context.md`; the agent reads it before
every test.

## CLI

All commands accept `-p/--project`, `--env`, `--set key=value`, `--env-file`, `--secrets-file`, `-v` and `-q`.
Run `ata <command> -h` for every option.

| Command | Purpose |
|---------|---------|
| `ata init [dir]` | Scaffold a new project folder |
| `ata doctor [--auth] [--skip-llm] [--skip-browser] [--json]` | Fail-fast preflight; exit code 4 when a check fails |
| `ata list [selection]` | Show the tests a selection resolves to |
| `ata run [selection] [run options]` | Run tests in any mode |
| `ata auth [--persona X] [--manual]` | Log in once (headed, SSO/MFA) and save the session for reuse |
| `ata report regenerate\|merge\|publish <dirs>` | Rebuild reports, merge CI shards, publish results |
| `ata knowledge list\|compact\|forget [id]` | Manage learned application facts |
| `ata replays list\|show\|delete [id]` | Manage learned replay flows |
| `ata demo [--port 8765]` | Serve the bundled demo application |

Selection: `--source files|azure_devops|testrail|jira_xray|junit|package.module:Class`, `--tests`, `--tags`,
`--exclude-tags`, `--grep`, `--priority`, `--file`, `--charter`, `--limit`, `--plan/--suite` (Azure DevOps),
`--testrail-run/--section`, `--jql/--test-plan/--test-execution` (Xray), `--from-junit` (heal).

Run options: `--mode`, `--strategy auto|ai|replay`, `--workers`, `--shard 2/4`, `--retries`, `--retry-failed`,
`--fail-on`, `--run-dir`, `--run-id`, `--resume <previous run dir>`, `--publish`, `--headed/--headless`, `--browser`,
`--channel`, `--cdp`, `--max-cost`, `--max-minutes`, `--interactive/--no-interactive`, `--dry-run`, and the code-mode
flags `--diagnose-only`, `--skip-walkthrough`, `--no-rerun`.

Interactive steering (local runs with a single worker): type guidance and press Enter to redirect the agent mid-test;
`!stop` ends the current test gracefully; `!help` lists the commands.

## Run output

```
ata-results/<run-id>/
  report.html          HTML report (steps, verdicts, screenshots, trace links); reporting.embed_screenshots makes it one file
  summary.md           Markdown summary (also written to the GitHub job summary / Azure build summary)
  junit.xml            for any CI test tab
  results.json         machine-readable results (input for 'ata report' and publishers)
  run.json, events.jsonl
  changed_files.txt    learned replays/facts and generated/healed code to propose for review
  defects/             defect drafts (title, steps to reproduce, expected/actual, evidence)
  tests/<test-id>/     screenshots/, trace.zip, transcript.jsonl, browser-log.json, result.json, video/, network.har
```

Open a trace with `python -m playwright show-trace tests/<test-id>/trace.zip`.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | All selected tests ended in statuses not listed in `run.fail_on` |
| 1 | At least one test failed (product or test defect) |
| 2 | Errors, blocked or not-run tests, when those statuses are in `run.fail_on` |
| 3 | Configuration or selection error |
| 4 | Preflight or runtime failure (for example `ata doctor` found a failing check) |
| 5 | Run budget exhausted |
| 130 | Interrupted |

When several apply, the first match in this order wins: 130, 1, then 2 (reported as 5 when the budget caused the
skipped tests), then 5.

## Documentation

- [Architecture](docs/ARCHITECTURE.md): design, agent loop, evidence model, learning, security
- [Configuration](docs/CONFIGURATION.md): layering, environments, personas, auth strategies, LLM providers, every section
- [Test case formats](docs/TEST_CASE_FORMATS.md): YAML, Markdown, CSV, Gherkin, charters, scripted steps, external tools
- [Pipelines](docs/PIPELINES.md): GitHub Actions, Azure Pipelines, restricted runners, sharding, PR proposals
- [Extending](docs/EXTENDING.md): custom LLM providers, tools, sources, publishers, auth scripts, hooks, prompts, rules

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `Executable doesn't exist at ...ms-playwright/chromium...` | The installed browser build does not match the Playwright version: run `python -m playwright install chromium`, or use `browser.channel: chrome` / `browser.executable_path` |
| Corporate SSO hijacks the automated browser | `ata auth --persona X --manual` once and reuse the session (`auth.session_cache: persistent` or `storage_state`), or attach to a manually started Chrome with `browser.connect_cdp` |
| `CERTIFICATE_VERIFY_FAILED` calling the LLM | TLS inspection: set `llm.ca_bundle` (or `ATA_CA_BUNDLE`) to your corporate CA bundle |
| `pip install` blocked on CI | Use `ATA_PIP_INDEX_URL` (private index) or `ATA_WHEELHOUSE` (offline wheels); see [Pipelines](docs/PIPELINES.md) |
| Login works locally but not in CI | `ata doctor --auth` in the pipeline; check `auth.success`, `auth.verify_url` and that persona secrets are present |
| A test is judged `blocked` | Read `summary` and the transcript: blocked means the agent could not reach the point of judging (data, access, environment) |

## Development

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests -q                       # unit + browser end-to-end tests (scripted LLM, no tokens)
python -m pytest tests -q -m "not browser"      # unit tests only
ATA_LIVE_LLM=1 ATA_LLM_MODEL=... python -m pytest tests/test_live_llm.py   # opt-in real-LLM smoke (costs tokens)
```

Browser tests are skipped when no Chromium can be launched. If the Playwright-bundled build is missing, point
`ATA_TEST_BROWSER_EXECUTABLE` at any Chromium/Chrome executable.
