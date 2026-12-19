# Architecture

This document explains how ai-test-agent is built and why. For day-to-day usage start with the
[README](../README.md); for every configuration key see [CONFIGURATION.md](CONFIGURATION.md).

## Design goals

1. **Generic**: no application, company or tool knowledge in code. Everything project-specific is configuration,
   context text, test cases, rules or plugins owned by the project.
2. **LLM-only and provider-agnostic**: the agent talks to model APIs directly and owns the tool loop. Any model with
   tool calling works: Anthropic, OpenAI, Azure OpenAI, OpenAI-compatible servers, gateways, or a custom class.
3. **Trustworthy verdicts**: a verdict is only as good as its evidence. The model must report through structured
   tool calls, deterministic checks back up claims, and a review stage challenges weak verdicts.
4. **Cheaper over time**: passing flows become deterministic replays; the model is only paid for when something new
   or changed happens.
5. **Safe by default**: secrets never reach the model, page content is untrusted, destructive actions are policed,
   code changes are sandboxed and gated.
6. **Pipeline-first**: preflight, exit codes, standard report formats, sharding, budgets and reviewable output.

## Lessons carried over from ai-browser-engine-v2

The previous, project-specific engine proved the concept. This design keeps what worked and removes what hurt.

| Kept | Changed |
|------|---------|
| Swappable AI backend behind one interface | No vendor product coupling: the agent owns the loop for every provider |
| Prompts as files; YAML rules filtered by mode; YAML nudges for stalls | Free-text markers parsed by regex replaced by schema-validated tool calls (`report_step`, `verify`, `finish`) |
| Deterministic preflight before spending tokens | Primitive browser helpers replaced by a full Playwright toolset with accessibility refs, auto-wait, tabs, dialogs, uploads, console/network capture, tracing |
| Live reproduction before editing code; compile/run gates verify every AI claim | Retries with `Retry-After`, context elision and compaction, token and cost budgets |
| Evidence per step, verdict challenges, persona identity check | Zero application code: environments, login, locators and conventions all moved into `project.yaml` |
| Knowledge reuse to cut tokens; worker isolation | Unbounded knowledge files replaced by bounded, per-test replay files and per-run fact deltas proposed via pull request |
| CI lessons: stdlib HTTP (SDK installs blocked), installed browsers on restricted runners, runtime secrets, results as reviewable PRs | One shared agent loop instead of a loop per mode; mode-scoped tools; command allow-list and sandboxed writes instead of an unrestricted shell |

## Layers

```mermaid
flowchart TD
    CLI["cli.py / doctor.py"] --> ORCH["orchestrator.py<br/>selection, shards, workers, retries, budgets, exit code"]
    CFG["config/<br/>defaults + project.yaml + env overrides + ATA_* + --set"] --> ORCH
    SRC["sources/ + connectors/<br/>files, Azure DevOps, TestRail, Xray, JUnit, plugins"] --> ORCH
    ORCH --> MODES["modes/<br/>execute, explore, replay, generate, heal"]
    MODES --> LOOP["agent/loop.py<br/>AgentLoop"]
    LOOP --> LLM["llm/<br/>anthropic, openai, azure_openai, custom"]
    LOOP --> TOOLS["agent/tools/<br/>mode-scoped tool registry"]
    TOOLS --> BROWSER["browser/<br/>session, snapshot, targets, actions, checks, guards, auth, monitors"]
    TOOLS --> CODE["modes/workspace.py + runners/<br/>sandboxed files, allow-listed commands, JUnit"]
    MODES --> LEARN["learning/<br/>replay flows, facts"]
    ORCH --> REPORT["reporting/<br/>json, junit, html, markdown, defects, publishers"]
```

| Package | Responsibility |
|---------|----------------|
| `config/` | Built-in defaults, schema validation with "did you mean" hints, layering, `${VAR}` interpolation, env files, secret registration |
| `core/` | Models (test case, step, result, run), redaction, templating and the secret vault, HTTP client with retries, events/console/transcripts, budgets |
| `llm/` | Canonical message/tool format, provider adapters, error mapping (rate limit, overload, context length), cost accounting, prompt caching |
| `browser/` | Browser lifecycle per worker and context per test, accessibility snapshot and refs, target resolution, actions, checks, guardrails, authentication, monitors |
| `agent/` | AgentLoop, tools, prompt templates, rule engine, nudges and loop detection, context compaction, interactive steering |
| `modes/` | The five modes on a shared base (run/worker context, hooks, evidence, browser setup) plus the code workspace sandbox |
| `learning/` | Replay recording, storage, eligibility assessment and deterministic replay; fact store |
| `sources/`, `connectors/` | Test case parsing (YAML, JSON, Markdown, CSV, Gherkin, charters) and external tools (Azure DevOps, TestRail, Xray) |
| `runners/` | Project command execution (compile/test gates, allow-listed agent commands) and JUnit parsing |
| `reporting/` | Report writers, shard merging, CI summaries, defect drafts, publisher registry |

## Run lifecycle

1. **Configuration**: defaults, `project.yaml`, `environments.<env>.overrides`, `ATA_*` variables, `--set` and CLI flags
   are merged; `${VAR}` references are resolved; secret-looking values are registered with the redactor.
2. **Selection**: a source loads test cases; tag, id, grep, priority and limit filters apply; `--shard i/n` takes a
   deterministic slice so CI matrices split work without coordination.
3. **Workers**: each worker thread owns one browser. Each test gets a fresh browser context (isolated cookies and
   storage), an authenticated persona (cached per run or across runs), and its own evidence folder.
4. **Mode execution**: the mode decides between scripted steps, replay and the agent loop, and writes a
   `result.json` per test as soon as the test ends (crash-safe).
5. **Retries and budgets**: statuses in `run.retry_on` are retried; the run budget (cost, tokens, minutes) stops
   scheduling new tests when exhausted, marks the rest `skipped`, and the run exits with code 5.
6. **Reporting**: JSON, JUnit, HTML, Markdown, defect drafts, CI summaries, optional publishing, and
   `changed_files.txt` listing learned or generated files to propose for review.
7. **Exit code**: computed from final statuses and `run.fail_on` (see the README).

## The agent loop

One loop (`agent/loop.py`) serves every mode:

- **Prompt assembly**: `system.md` plus the mode template (`execute.md`, `explore.md`, `generate.md`, `heal.md`), the
  rules that apply to the mode, the project's application context, relevant learned facts, persona (without secrets)
  and the test itself. Templates use `{{placeholder}}` values and can be overridden per project.
- **Tools**: only tools registered for the current mode are offered. Arguments are validated against JSON schemas
  with forgiving coercion of common model mistakes; invalid calls return an actionable error instead of crashing.
- **Termination**: a test ends only through the `finish` tool (a schema-validated verdict) or a budget/limit.
  Free text never decides an outcome.
- **Limits**: per-test tool calls, minutes, input/output tokens, consecutive errors, plus the run-wide budget.
- **Stall handling**: a loop detector watches repeated identical calls, long evaluation streaks and lack of progress;
  YAML nudges steer the model back (re-snapshot, report the step, stop planning and act).
- **Context management**: old snapshots and screenshots are elided, long tool output is truncated, and when the
  context passes `agent.compaction_threshold` the history is compacted while keeping tool call/result pairs intact.
- **Steering**: in interactive runs a tester can type guidance that is injected at the next turn, or stop the test.

## Browser model

- **Accessibility snapshot**: `browser/snapshot.js` produces a compact outline of the page (roles, names, states,
  values) with stable references (`e12`) kept in a page-side WeakMap. References survive re-renders of the same node;
  stale references are detected and reported instead of clicking the wrong element. Frames are included.
- **Targets**: tools accept a ref or a descriptor (`testid`, `role` + `name`, `label`, `placeholder`, `text`,
  `selector`, with `nth`, `has_text`, `frame`). Resolution is uniqueness-checked, and every action records ranked
  locator candidates for replay.
- **Actions**: click, type, fill forms, select, check, hover, keys, drag, scroll, upload, tabs, dialogs. Each action
  waits for the page to settle and returns a short summary (URL change, new alerts, dialogs, errors) so the model
  rarely needs a full snapshot.
- **Checks**: 17 deterministic checks (`text_visible`, `text_equals`, `value_equals`, `element_enabled`,
  `url_matches`, `count_equals`, `attribute_equals`, ...) with polling. Failed checks return the closest matching
  text on the page to help the model distinguish a defect from a wrong expectation.
- **Capture**: console errors, page errors, failed requests, dialogs and downloads are recorded for every test;
  Playwright tracing, video and HAR are configurable; screenshots per step or on failure.
- **Authentication**: strategies `none`, `form`, `steps` (declarative login flows), `storage_state`, `basic`,
  `headers` and `script`; per-persona overrides; TOTP; identity check after login; session cache per run or
  across runs; per-persona locks so parallel workers do not log in simultaneously.

## Evidence and verdicts

- Every step ends with `report_step`: status, what was observed (quoting actual text or values), and a failure
  category when it did not pass. Screenshots are attached automatically.
- `verify` runs deterministic checks; their results are stored with the step as hard evidence.
- **Verdict review** (`agent.verdict_review`): a passed verdict without any observation or check is challenged;
  a failure is double-checked before it is accepted as a product defect; a bounded number of challenges prevents
  endless loops.
- **Statuses**: `passed`, `failed` (the application does not meet the expected result), `blocked` (the agent could
  not reach the point of judging: data, access, environment), `error` (infrastructure or agent failure, retryable),
  `skipped`, `not_run`.
- **Failure categories**: `product_defect`, `test_defect`, `environment`, `test_data`, `access`, `unclear_spec`,
  `agent_limit`, `flaky`, `other`. Failed steps categorised as product defects, and blocking explore findings,
  produce defect drafts (`reporting.defect_drafts`).

## Learning

**Replay flows** (`.ata/replays/<test-id>.yaml`):

- Recorded from passing AI runs: per step, the actions with ranked locator candidates and the checks that proved the
  expected result. Values that came from test data, personas or generators are stored as templates, never literals.
- Each flow carries a fingerprint of the test steps and pass statistics. A flow is eligible when the test is
  unchanged, it has passed at least `learning.replay_min_passes` times and (by default) contains checks.
- On replay, each step runs deterministically. When an action or check drifts, the AI takes over at that step with
  the context of what already happened (strategy `auto`); afterwards the flow is re-recorded. With `only` there is no
  AI fallback.
- Hand-written scripted steps (`do` / `checks` in YAML) run through the same engine.

**Facts** (`.ata/facts.yaml` plus `.ata/facts.d/<run>.yaml`):

- The agent proposes short, reusable facts about the application through the `remember` tool (navigation quirks,
  where data lives, timing). Facts are written as per-run delta files so parallel shards never conflict.
- The most relevant facts (bounded by `learning.facts_inject_max`) are injected into prompts; `ata knowledge compact`
  merges deltas, `ata knowledge forget` removes wrong ones. The store is capped by `learning.facts_max`.

Learned files are listed in `changed_files.txt` so CI can propose them as a pull request for human review.

## Code modes

- **generate**: optionally walks the test live first (so the code is based on the real UI), reads the examples and
  conventions configured under `code`, writes the test, then runs the compile and test gates; failures feed back into
  the loop for up to `code.max_iterations` rounds.
- **heal**: runs the failing test, parses JUnit output, reproduces the failure live in the browser, classifies it
  (`product_defect`, `test_defect`, `environment`, `flaky`, ...) and only edits code for test defects. The fix must pass
  `code.heal.verify_runs` consecutive runs; flaky behaviour is detected with reruns. `--diagnose-only` classifies
  without editing.
- **Sandbox**: paths and glob patterns must stay inside `code.root` (symlinks are resolved; `..` and absolute patterns
  are rejected); writes are limited to `code.write_globs` and never touch `code.deny_globs` (`.git`, `.github`, env and
  key files, saved sessions); file names with shell metacharacters are refused. Agent commands must be an exact
  `code.commands.allow` entry, or an entry followed by plain arguments without shell operators, redirections, variable
  expansion or line breaks. Code modes always run with a single worker because they edit one shared working tree.
- **Quality gates**: no hard-coded base URLs, no secret values, no forbidden patterns, and an anti-weakening gate that
  rejects fixes which remove assertions or add skips, `xfail`s, assumptions or `only` markers. With
  `code.results.junit_globs` configured, the test gate also requires fresh JUnit results with a passing case, and in
  heal mode the test under repair must not be skipped. Changes are reverted when gates fail (`code.revert_on_failure`).

## Security model

| Threat | Control |
|--------|---------|
| Credentials leaking to the model or logs | Secrets come only from environment variables or secrets files; templating turns them into `<<secret:NAME>>` markers resolved by the browser layer; values under secret-looking keys and in HTTP header maps are registered; a redactor masks registered values (plus URL-encoded and base64 forms) and credential patterns in prompts, tool output, transcripts, reports and published results |
| Credentials in browser evidence | Kept traces and HAR files are rewritten before they are attached: typed secrets and DOM values are masked, cookies and credential headers blanked; a file that cannot be scrubbed is deleted |
| Prompt injection from page content | Page text is framed as untrusted data; rules forbid following instructions found on pages; tools cannot reveal secrets |
| Unintended destructive actions | Destructive keyword policy (`confirm`, `block`, `allow`), read-only environments, domain allow-list, external navigation blocking |
| Unsafe code changes | Write sandbox, strict command allow-list, static and anti-weakening gates, proof-of-run test gate, automatic revert, pull-request review |
| Supply chain on CI | No SDK dependencies; only `playwright` and `PyYAML`; private index and offline wheel support |
| Leaking learned data | Run-scoped login sessions live in a private temp folder deleted at the end of the run; persistent sessions live under `.ata/auth/` (gitignored); replay flows containing a literal secret are never saved; none of these are proposed for commit |

## Concurrency

Workers are threads, each with its own Playwright instance and browser (Playwright's sync API is thread-affine).
Shared state is limited to the run context (results, budget, events), which is lock-protected. Authentication uses
per-persona locks and a per-environment storage-state cache. CI shards are independent processes whose reports are
merged with `ata report merge`.

## Key trade-offs

- **Stdlib HTTP instead of vendor SDKs**: a little more adapter code, in exchange for zero extra dependencies and
  predictable behaviour behind proxies, gateways and private package indexes.
- **Accessibility snapshot first, vision second**: text snapshots are cheaper and precise for targeting; screenshots
  are attached when useful (`llm.vision`) and always kept as human evidence.
- **Replay first, AI on drift**: most regression runs cost nothing; the agent still handles UI changes and records the
  new path.
- **Deltas and pull requests for learning**: slower to propagate than writing directly, but reviewable and conflict-free.

## Possible next steps

- MCP bridge: expose the browser tools as an MCP server, and consume external MCP tools as plugins
- Allure result output and visual baseline comparison
- Planner/critic agent pair for long explorations
- API-only test mode built on the `http_request` tool
- Container image with pinned browser builds
