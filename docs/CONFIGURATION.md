# Configuration

Each application under test gets one project folder with a `project.yaml`. Only the keys you change are needed;
everything else falls back to the built-in defaults in
[ai_test_agent/config/defaults.yaml](../ai_test_agent/config/defaults.yaml). The fully commented starting point is
[ai_test_agent/scaffold/project.yaml](../ai_test_agent/scaffold/project.yaml) (`ata init` copies it), and a complete
working example is [examples/demo-app/project.yaml](../examples/demo-app/project.yaml).

Unknown keys produce "did you mean" warnings and wrong types fail fast, so typos surface in `ata doctor`, not mid-run.

## Project folder

```
qa/ata/
  project.yaml      configuration (this document)
  context.md        what the agent should know about the application (prompts.app_context_file)
  testcases/        test cases: YAML, JSON, Markdown, CSV, Gherkin (see TEST_CASE_FORMATS.md)
  charters/         exploratory testing charters
  data/             files the agent may upload (data.files_dir)
  rules/            project rules added to the built-in ones (rules.dirs)
  prompts/          optional prompt template overrides (prompts.overrides_dir)
  .ata/             learned replays and facts - commit these; .ata/auth/ holds live sessions and is gitignored
  ata-results/      run output - gitignored
```

## Layering

Later layers win:

1. built-in `defaults.yaml`
2. `project.yaml`
3. `environments.<selected>.overrides` (any section can be overridden per environment)
4. `ATA_*` environment variables
5. `--set key=value` (repeatable, dotted keys, YAML scalars: `--set agent.max_tool_calls=80`)
6. dedicated CLI flags (`--workers`, `--headed`, `--max-cost`, ...)

### Environment variable overlay

| Variable | Key |
|----------|-----|
| `ATA_PROJECT` | project file or folder (instead of `-p`) |
| `ATA_ENV` | `environment` |
| `ATA_PERSONA` | `default_persona` |
| `ATA_BASE_URL` | base URL of the selected environment |
| `ATA_MODE`, `ATA_WORKERS`, `ATA_RETRIES` | `run.mode`, `run.workers`, `run.retries` |
| `ATA_LLM_PROVIDER`, `ATA_LLM_MODEL`, `ATA_LLM_BASE_URL`, `ATA_LLM_PATH`, `ATA_LLM_API_KEY`, `ATA_LLM_MAX_TOKENS` | `llm.*` |
| `ATA_HEADLESS`, `ATA_BROWSER`, `ATA_BROWSER_CHANNEL`, `ATA_BROWSER_EXECUTABLE`, `ATA_CDP_URL` | `browser.*` |
| `ATA_OUTPUT_DIR` | `reporting.output_dir` |
| `ATA_MAX_COST_USD` | `agent.run_budget.max_cost_usd` |
| `ATA_CA_BUNDLE` | `llm.ca_bundle` |
| `ATA_SET__section__key=value` | any key, for example `ATA_SET__agent__max_tool_calls=80` |

Values of the form `$(NAME)` (an Azure Pipelines macro that was never expanded) are treated as unset.

## Variables, secrets and redaction

Any string may reference environment variables:

| Syntax | Meaning |
|--------|---------|
| `${VAR}` | value of `VAR`; reported by `ata doctor` when missing |
| `${VAR:-default}` | value of `VAR`, or `default` when unset or empty |
| `${VAR:?message}` | fail with `message` when unset |
| `$${` | a literal `${` |

Secrets must never be written into `project.yaml`. Supply them through environment variables, `--env-file .env`
(secret-looking keys are masked) or `--secrets-file secrets.env` (every value is masked). Values of keys that look
secret (`password`, `secret`, `token`, `api_key`, `pat`, `totp_secret`, ...) are registered with the redactor and
masked in every console line, transcript, report and published result. Add patterns for other sensitive data with
`guardrails.redact_patterns` (regular expressions).

Inside the agent, secrets are never shown to the model. Templates such as `{{persona.password}}` render as
`<<secret:persona.password>>` markers and are resolved only when the browser types the value.

## Environments

```yaml
environment: qa                       # default; --env or ATA_ENV select another
environments:
  qa:
    base_url: "${APP_BASE_URL:-https://qa.example.com}"
    allowed_domains: [login.example-idp.com]   # extra hosts the agent may visit (the base_url host is always allowed)
    vars: {customer: ACME-QA}                  # environment-specific data: {{env.vars.customer}} or {{data.customer}}
    overrides:                                 # any section, merged over the project values
      agent: {max_minutes: 30}
  prod:
    base_url: https://www.example.com
    read_only: true                            # destructive actions are always blocked
```

## Personas

```yaml
default_persona: standard            # ATA_PERSONA or a test's 'persona:' selects another
personas:
  standard:
    description: Regular signed-in user          # shown to the agent
    username: "${APP_USER}"
    password: "${APP_PASSWORD}"
    totp_secret: "${APP_TOTP_SECRET}"            # base32 or otpauth:// URI, for MFA-enabled test accounts
    region: EMEA                                 # any extra field is available as {{persona.region}}
  sso_user:
    storage_state: "env:APP_SSO_STATE"           # saved session: file path, or env:VAR with JSON or base64 JSON
    auth_strategy: storage_state                 # per-persona strategy override
  anonymous:
    auth_strategy: none
```

Persona fields that look secret are kept out of prompts; other fields describe the persona to the agent.

## Authentication

Login is deterministic code, never an LLM task. Choose a strategy:

| `auth.strategy` | Use for | Needs |
|-----------------|---------|-------|
| `none` | public pages | - |
| `form` | classic username/password forms, optionally two-step and TOTP | `auth.form.*` selectors |
| `steps` | any flow (Okta, Entra ID, custom SSO, consent pages) described declaratively | `auth.steps` |
| `storage_state` | SSO/MFA that cannot be automated: log in once with `ata auth --manual`, reuse the session | `personas.<p>.storage_state` |
| `basic` | HTTP basic authentication | persona `username`/`password` |
| `headers` | token or header-based access (API gateways, preview environments) | `personas.<p>.headers` |
| `script` | anything else: your Python function `fn(page, persona, env, config)` | `auth.script: package.module:function` |

Common settings:

```yaml
auth:
  strategy: form
  login_url: /login
  verify_url: /dashboard             # page used to check that a cached session is still signed in
  form:
    username_selector: "#username"
    password_selector: "#password"
    submit_selector: "button[type=submit]"
    next_selector: ""                # two-step logins (username -> Next -> password)
    totp_selector: ""                # fills the persona's current TOTP code
    totp_submit_selector: ""
  success:                           # how to recognise a successful login (any combination)
    url_contains: ""
    url_not_contains: /login
    selector: ""
    text: ""
    timeout_s: 45
  logged_out:                        # how to recognise an expired session during a test
    url_contains: [/login]
    selector: ""
  session_cache: run                 # off | run (once per persona per run; private temp folder, deleted after the run) | persistent (reused across runs, .ata/auth/)
  identity_check:                    # confirm the signed-in user is the expected persona
    expression: "document.querySelector('[data-test=user-menu]')?.textContent"
    expect_contains: "{{persona.username}}"
  retries: 1
```

Declarative steps (`strategy: steps`). Each entry has one verb; `timeout_s` and `optional: true` may be given next to
the verb or inside its arguments. Targets are a CSS selector string or a descriptor (`selector`, `testid`, `role` +
`name`, `label`, `placeholder`, `text`).

```yaml
auth:
  strategy: steps
  steps:
    - goto: /login
    - fill: {label: Email, value: "{{persona.username}}"}
    - click: {role: button, name: Next}
    - fill: {selector: "input[type=password]", value: "{{persona.password}}"}
    - click: {role: button, name: Sign in}
    - totp: {label: Code}                          # current TOTP code from personas.<p>.totp_secret
    - click_if_visible: {selector: "#stay-signed-in-no", timeout_s: 5}
    - press: {key: Enter}
    - wait_for: {url_contains: /home}
    - wait: 1                                      # seconds; prefer wait_for
```

For SSO that blocks automated browsers entirely, either save a session once (`ata auth --persona X --manual`, then
`auth.session_cache: persistent` locally or a base64 `storage_state` secret in CI), or attach to a browser you started
yourself with `browser.connect_cdp` (and `browser.reuse_cdp_context: true` to use its signed-in context).

## Browser

| Key | Default | Notes |
|-----|---------|-------|
| `engine` | `chromium` | `chromium`, `firefox`, `webkit` |
| `channel` | `""` | `chrome`, `msedge`: use the installed browser, no download |
| `executable_path` | `""` | explicit browser binary |
| `headless` | `auto` | headless in CI or without a display; `--headed` / `--headless` override |
| `connect_cdp`, `reuse_cdp_context` | `""`, `false` | attach to a running Chrome (`http://127.0.0.1:9222`) |
| `args` | `[]` | extra browser arguments |
| `viewport`, `device`, `locale`, `timezone` | 1440x900 | `device: "iPhone 13"` for mobile emulation |
| `ignore_https_errors`, `proxy` | `false`, `""` | test environments with self-signed certificates or proxies |
| `slow_mo_ms`, `action_timeout_s`, `navigation_timeout_s` | `0`, `15`, `45` | |
| `test_id_attributes` | `[data-testid, data-test, data-qa, data-cy, data-test-id]` | preferred stable locators |
| `init_scripts` | `[]` | JavaScript files injected into every page (app-specific helpers) |
| `dialogs` | `accept` | default policy for alerts/confirms; the agent can change it per test |
| `downloads` | `true` | |
| `record.trace` | `retain-on-failure` | `off`, `on`, `retain-on-failure`; kept traces are scrubbed of typed secrets, cookies and credential headers |
| `record.video` | `"off"` | quote it - unquoted `off` is a YAML boolean |
| `record.har` | `false` | scrubbed like traces |
| `record.screenshots` | `each_step` | `each_step`, `failures`, `off` |
| `record.full_page_on_failure` | `true` | |

## LLM

| `llm.provider` | Endpoint |
|----------------|----------|
| `anthropic` | Anthropic Messages API, or any Anthropic-compatible gateway (`base_url` + `path`) |
| `openai` | OpenAI Chat Completions, or any OpenAI-compatible server (vLLM, Ollama, LiteLLM, ...) |
| `azure_openai` | Azure OpenAI (`base_url` = resource URL, `deployment`, `api_version`) |
| `package.module:Class` | your own provider (see [EXTENDING.md](EXTENDING.md)) |

| Key | Default | Notes |
|-----|---------|-------|
| `model` | `""` | required |
| `api_key_env` | provider default | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `AZURE_OPENAI_API_KEY`; or `api_key` / `ATA_LLM_API_KEY` |
| `base_url`, `path` | provider default | `path` may contain `{model}` and `{deployment}` |
| `auth_header`, `auth_scheme` | provider default | e.g. `x-api-key`, or `Authorization` + `Bearer`; `none` for unauthenticated local servers |
| `anthropic_version`, `model_in_body`, `body_extras`, `extra_headers` | | gateway compatibility knobs |
| `api_version`, `deployment` | | Azure OpenAI |
| `max_tokens_param` | `max_tokens` | `max_completion_tokens` for newer OpenAI models |
| `max_tokens`, `temperature` | `4096`, `0` | |
| `timeout_s`, `max_retries`, `retry_backoff_s` | `180`, `4`, `2` | retries honour `Retry-After` |
| `prompt_caching` | `true` | Anthropic cache breakpoints; disable if a gateway rejects them |
| `vision` | `true` | attach screenshots to the model when useful |
| `context_window` | `200000` | drives compaction |
| `ca_bundle`, `verify_ssl`, `proxy` | | corporate networks |
| `pricing.*_per_mtok` | `0` | USD per million tokens; enables cost reports and budgets. Unset cache prices are derived from the input price (Anthropic/Bedrock: reads x0.1, writes x1.25; OpenAI cached input x0.5); set them explicitly, including `0`, to override |

Examples:

```yaml
# Anthropic
llm: {provider: anthropic, model: claude-sonnet-4-5, api_key_env: ANTHROPIC_API_KEY}

# OpenAI
llm: {provider: openai, model: gpt-4o, api_key_env: OPENAI_API_KEY, max_tokens_param: max_completion_tokens}

# Azure OpenAI
llm: {provider: azure_openai, base_url: "https://my-resource.openai.azure.com", deployment: gpt-4o,
      api_version: "2024-10-21", model: gpt-4o, api_key_env: AZURE_OPENAI_API_KEY}

# Local OpenAI-compatible server (no key)
llm: {provider: openai, base_url: "http://localhost:11434/v1", model: qwen2.5:32b, auth_header: none}

# Company gateway in front of Anthropic models
llm:
  provider: anthropic
  model: claude-sonnet-4-5
  base_url: https://llm-gateway.example.com
  path: /llm/anthropic/v1/model/{model}/messages
  auth_header: Authorization
  auth_scheme: Bearer
  api_key_env: GATEWAY_TOKEN
  model_in_body: false

# Gateway that proxies AWS Bedrock InvokeModel (Anthropic Messages format, model id in the URL)
llm:
  provider: anthropic
  model: anthropic.claude-sonnet-4-6              # the gateway's model id
  base_url: https://llm-gateway.example.com
  path: /llm/anthropic/v1/model/{model}/messages
  api_key_env: GATEWAY_API_KEY                    # sent as x-api-key (the default header)
  model_in_body: false                            # Bedrock rejects a 'model' field in the body
  anthropic_version: null                         # no anthropic-version header ...
  body_extras: {anthropic_version: bedrock-2023-05-31}   # ... Bedrock wants it in the body
```

The same settings work as environment variables, which keeps CI pipelines free of project files edits:
`ATA_LLM_BASE_URL`, `ATA_LLM_PATH`, `ATA_LLM_MODEL`, `ATA_LLM_API_KEY`, `ATA_SET__llm__model_in_body=false`,
`ATA_SET__llm__anthropic_version=null` and `ATA_SET__llm__body_extras__anthropic_version=bedrock-2023-05-31`. Use
`null` rather than an empty value to remove a setting: Windows cannot hold empty environment variables. Prompt caching
(`llm.prompt_caching`) works through such gateways as long as they forward `cache_control`; check
`cache_read_tokens` in `results.json` - in practice most input tokens of a test are cache reads.

Use a model with reliable tool calling; browser testing involves many sequential tool calls.

## Agent limits and budgets

| Key | Default | Notes |
|-----|---------|-------|
| `agent.max_tool_calls` | `150` | per test |
| `agent.max_minutes` | `20` | per test (`--max-minutes`) |
| `agent.max_input_tokens`, `agent.max_output_tokens` | `3000000`, `150000` | per test |
| `agent.max_nudges`, `agent.max_consecutive_errors` | `6`, `6` | stall protection |
| `agent.repeat_limit`, `agent.eval_streak_limit`, `agent.progress_window` | `3`, `10`, `30` | loop detection |
| `agent.tool_output_max_chars`, `agent.snapshot_max_chars` | `12000`, `24000` | |
| `agent.keep_snapshots`, `agent.keep_images` | `2`, `1` | older ones are elided from context |
| `agent.compaction_threshold` | `0.6` | fraction of `llm.context_window` |
| `agent.verdict_review.*` | enabled | challenge unverified passes, double-check failures, `max_challenges: 3` |
| `agent.allow_evaluate` | `true` | allow the `browser_evaluate` JavaScript tool |
| `agent.auto_snapshot` | `auto` | `auto`: attach a fresh snapshot after actions that navigate; `always`; `off` |
| `agent.interactive` | `auto` | console steering; `auto` enables it outside CI when running a single worker |
| `agent.tool_plugins` | `[]` | `package.module:function` registering extra tools |
| `agent.run_budget.max_cost_usd`, `max_total_tokens`, `max_minutes` | `0` (unlimited) | whole run; checked between model calls. When reached, the running test gets up to three short wrap-up turns to report its verdict (so the final cost can exceed the cap slightly), remaining tests are skipped and the run exits 5 |

## Run

| Key | Default | Notes |
|-----|---------|-------|
| `run.mode` | `execute` | `execute`, `explore`, `replay`, `generate`, `heal` |
| `run.strategy` | `auto` | execute mode: `auto` (replay learned flows, AI on drift), `ai`, `replay` |
| `run.workers` | `1` | parallel browsers (`generate` and `heal` always use one) |
| `run.retries`, `run.retry_on` | `0`, `[error]` | add `failed` (or use `--retry-failed`) for flaky detection |
| `run.fail_on` | `[failed, error]` | statuses that make the exit code non-zero |
| `run.shuffle` | `false` | randomise order to expose test interdependence |

## Guardrails and HTTP tool

| Key | Default | Notes |
|-----|---------|-------|
| `guardrails.allowed_domains` | `[]` | plus the base URL host and `environments.<env>.allowed_domains` |
| `guardrails.block_external_navigation` | `true` | |
| `guardrails.destructive_keywords` | delete, remove, purge, pay, transfer, ... | replaces the built-in list when set |
| `guardrails.destructive_policy` | `confirm` | `confirm`: allowed only when the test step asks for it; `block`; `allow` |
| `guardrails.read_only` | `false` | also per environment |
| `guardrails.redact_patterns` | `[]` | extra regular expressions to mask |
| `http_tool.enabled` | `false` | lets the agent call APIs (test data setup, backend verification) |
| `http_tool.allowed_hosts`, `allow_app_host`, `timeout_s` | `[]`, `true`, `30` | |

## Test data

`data.vars` holds global test data, usable as `{{data.name}}` (or `{{name}}`) in test steps. Values from the selected
environment's `vars` are merged in. Generators: `{{unique}}` / `{{unique:PREFIX}}`, `{{random:8}}`,
`{{random_digits:6}}`, `{{randint:1:100}}`, `{{uuid}}`, `{{timestamp}}`, `{{now}}` / `{{now:%Y-%m-%d}}`,
`{{date:+3d}}` / `{{date:-1w:%d/%m/%Y}}` (units `h d w m y`), `{{run_id}}`, `{{test_id}}`, `{{envvar:NAME}}`,
`{{secret:NAME}}`. Generated values are memoised per test, so the same expression yields the same value across steps.
`data.unique_prefix` (default `ATA`) prefixes `{{unique}}`; `data.files_dir` is where uploadable files live.

## Sources

`sources.default` selects where tests come from (`files`, `azure_devops`, `testrail`, `jira_xray`, `junit`, or a plugin
`package.module:Class`); `--source` overrides it per run. Connector settings and field mappings are described in
[TEST_CASE_FORMATS.md](TEST_CASE_FORMATS.md).

## Code modes (generate and heal)

```yaml
code:
  root: ..                                   # repository root, relative to the project folder
  language: TypeScript
  framework: Playwright Test
  test_path_template: "tests/generated/{slug}.spec.ts"
  examples: ["tests/**/*.spec.ts"]           # existing tests the agent imitates
  conventions_file: conventions.md           # or conventions: "inline text"
  write_globs: ["tests/**", "pages/**"]      # the only places the agent may write
  deny_globs: [".git/**", ".github/**", "**/.env"]   # never readable or writable (defaults shown in part)
  newline: auto                              # auto | lf | crlf
  commands:
    compile: "npx tsc --noEmit"
    test: "npx playwright test {file} --reporter=junit"
    test_single: "npx playwright test -g {test_name} --reporter=junit"
    allow: ["npx playwright test", "npx tsc"]   # command prefixes the agent may run itself (plain arguments only)
    timeout_s: 900
    env: {CI: "true"}
  results:
    junit_globs: ["test-results/**/*.xml"]
  max_iterations: 4
  revert_on_failure: true
  quality_gates:
    forbid_hardcoded_base_url: true
    forbid_secret_values: true
    anti_weakening: true
    forbid_patterns: ["waitForTimeout\\("]
  heal:
    verify_runs: 1
    flaky_reruns: 2
```

Placeholders in commands: `{file}`, `{files}`, `{test_id}`, `{test_name}`, `{classname}`. Values are shell-quoted
automatically, so do not wrap placeholders in quotes. `test_path_template` accepts `{id}`, `{slug}`, `{id_slug}` and
`{title_slug}`.

Commands the agent runs itself must be an exact `commands.allow` entry, or an entry followed by plain arguments: shell
operators, redirections, variable expansion, backticks and line breaks are rejected (`;` `&` `|` `<` `>` `$` `%` `^`).
When `results.junit_globs` is set, the test gate also requires fresh JUnit results containing a passing case (and, in
heal mode, that the repaired test was not skipped); without it, the gate relies on the command's exit code.

## Explore

| Key | Default | Notes |
|-----|---------|-------|
| `explore.time_box_minutes` | `15` | per charter, unless the charter sets its own |
| `explore.fail_on_severity` | `major` | findings at or above this severity fail the charter; `never` to only report |
| `explore.monitors.*` | all on | console errors, page errors, HTTP errors (`http_error_min_status: 500`), broken images, accessibility |

## Learning

| Key | Default | Notes |
|-----|---------|-------|
| `learning.enabled` | `true` | |
| `learning.dir` | `.ata` | relative to the project folder |
| `learning.replay` | `auto` | `off`, `record` (record but never replay), `auto`, `only` (replay without AI fallback) |
| `learning.replay_min_passes` | `1` | AI passes required before a flow is replayed |
| `learning.require_checks` | `true` | only replay flows that contain verification checks |
| `learning.facts_max`, `learning.facts_inject_max` | `300`, `25` | store size and facts injected per prompt |

## Reporting

| Key | Default | Notes |
|-----|---------|-------|
| `reporting.output_dir` | `ata-results` | relative to the project folder; `--output` / `--run-dir` override |
| `reporting.formats` | `[json, junit, html, markdown]` | |
| `reporting.embed_screenshots` | `false` | single-file HTML report |
| `reporting.defect_drafts` | `true` | |
| `reporting.publish` | `[]` | `azure_devops`, `testrail`, `jira_xray`, or a plugin `package.module:Class` |
| `reporting.junit_suite_name` | `<project>.<mode>` | |
| `reporting.junit_blocked_as` | `skipped` | how blocked tests appear in JUnit: `skipped`, `failure`, `error` |
| `reporting.github_step_summary` | `auto` | write `summary.md` to the GitHub job summary |

## Prompts, rules and hooks

| Key | Notes |
|-----|-------|
| `prompts.app_context` / `prompts.app_context_file` | application description injected into every prompt |
| `prompts.extra_instructions` | short project-wide instructions |
| `prompts.overrides_dir` | folder with templates that replace built-ins by file name (`system.md`, `execute.md`, `explore.md`, `generate.md`, `heal.md`, `nudges.yaml`) |
| `rules.dirs` | folders with project rule files (same `id` overrides a built-in rule) |
| `rules.disable` | rule ids to switch off |
| `hooks.before_run`, `before_test`, `after_test`, `after_run` | `package.module:function` or `cmd: <shell command>` |
| `hooks.python_paths` | extra import paths for hooks and plugins (the project folder is always importable) |

See [EXTENDING.md](EXTENDING.md) for the formats.
