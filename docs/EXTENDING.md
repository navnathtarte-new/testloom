# Extending ai-test-agent

The agent stays generic by pushing everything application-specific into configuration and small, optional plugins
owned by the project. Plugins are referenced as `package.module:Name`. The project folder and every
`hooks.python_paths` entry are importable automatically, so a plugin can simply be a `.py` file next to
`project.yaml`. `ata doctor` imports every configured reference and fails fast on typos.

| Extension point | Configure with | Typical use |
|-----------------|----------------|-------------|
| LLM provider | `llm.provider: pkg.mod:Class` | an in-house model gateway with its own protocol |
| Tools | `agent.tool_plugins: [pkg.mod:register]` | API-based test data setup, database checks, email/SMS inbox readers |
| Test source | `sources.default` or `--source pkg.mod:Class` | qTest, Zephyr, spreadsheets, an internal test catalogue |
| Publisher | `reporting.publish` or `--publish pkg.mod:Class` | push results to any tool or chat channel |
| Login | `auth.strategy: script`, `auth.script: pkg.mod:function` | logins that declarative steps cannot express |
| Hooks | `hooks.before_run/before_test/after_test/after_run` | data seeding and cleanup, environment checks, notifications |
| Page scripts | `browser.init_scripts: [file.js]` | app helper functions, disabling animations, stubbing analytics |
| Prompts | `prompts.overrides_dir` | replace a built-in template |
| Rules | `rules.dirs`, `rules.disable` | team testing standards, domain conventions |
| Nudges | `<overrides_dir>/nudges.yaml` | custom stall recovery messages |

## LLM provider

Built-in providers already cover Anthropic, OpenAI, Azure OpenAI, OpenAI-compatible servers and configurable gateways
(see [CONFIGURATION.md](CONFIGURATION.md#llm)). Write a provider only for a protocol none of them can speak.

Messages use one canonical, Anthropic-style format: `{"role": "user" | "assistant", "content": [block, ...]}` with
blocks `{"type": "text", "text"}`, `{"type": "image", "media_type", "data"}` (base64),
`{"type": "tool_use", "id", "name", "input"}` and `{"type": "tool_result", "tool_use_id", "content": [blocks],
"is_error"}`. Keys starting with `_` are private metadata; strip them with `public_blocks()` before sending.

```python
# my_llm.py (next to project.yaml)
from ai_test_agent.core.models import Usage
from ai_test_agent.llm.base import LLMProvider, LLMResponse, ToolCall, public_blocks


class InHouseProvider(LLMProvider):
    name = "inhouse"
    default_api_key_env = "INHOUSE_LLM_TOKEN"

    def _complete(self, system, messages, tools, max_tokens):
        body = {
            "model": self.model,
            "system": system,
            "messages": [{"role": m["role"], "content": public_blocks(m["content"])} for m in messages],
            "tools": [{"name": t.name, "description": t.description, "schema": t.input_schema} for t in tools],
            "max_tokens": max_tokens,
        }
        url = str(self.settings.get("base_url")).rstrip("/") + "/v1/chat"
        data = self._post(url, body, self._auth_headers("Authorization", "Bearer"))   # retries, error mapping
        calls = [ToolCall(c["id"], c["name"], c.get("arguments") or {}) for c in data.get("tool_calls") or []]
        content = [{"type": "text", "text": data.get("text") or ""}]
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls]
        usage = Usage(llm_calls=1, input_tokens=data["usage"]["in"], output_tokens=data["usage"]["out"])
        return LLMResponse(content, calls, "tool_use" if calls else "end_turn", usage, model=self.model)
```

```yaml
llm:
  provider: my_llm:InHouseProvider
  model: house-model-2
  base_url: https://llm.internal.example.com
```

`stop_reason` must be one of `end_turn`, `tool_use`, `max_tokens`, `refusal`, `other`. The base class provides
`self.http` (retries with `Retry-After`, CA bundle, proxy), `self.api_key` (registered for redaction), cost accounting
from `llm.pricing`, `ping()` for `ata doctor`, and `validate()`.

## Tools

A tool plugin is a function that receives the registry and registers `Tool` objects. Handlers get a `ToolContext`
(configuration, test, browser session, resolver, actions, checks, secret vault, templating, per-test `state`) and the
validated arguments, and return a `ToolResult`.

```python
# qa_tools.py
import json
import urllib.request

from ai_test_agent.agent.tools import Tool, ToolResult


def _create_customer(ctx, args):
    base = ctx.cfg.env.get("vars", {}).get("api_url") or ctx.cfg.base_url
    body = json.dumps({"name": args["name"], "tier": args.get("tier", "standard")}).encode()
    req = urllib.request.Request(f"{base}/api/test-data/customers", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        customer = json.load(resp)
    ctx.state.setdefault("created", []).append(customer["id"])
    return ToolResult(f"Created customer {customer['id']} ({args['name']})")


def register(registry):
    registry.register(Tool(
        "create_test_customer",
        "Create a customer through the test-data API when a precondition needs one. Returns the customer id.",
        {"properties": {"name": {"type": "string"}, "tier": {"type": "string", "enum": ["standard", "gold"]}},
         "required": ["name"]},
        _create_customer,
        modes=("execute", "explore"),
        category="data",
    ))
```

```yaml
agent:
  tool_plugins: [qa_tools:register]
```

Guidelines: describe when to use the tool (the model reads the description), return short factual text, raise
`ai_test_agent.core.errors.ToolError` for expected failures (the model sees the message), never return secrets. A
plugin tool with the same name as a built-in and a narrower `modes` list replaces the built-in for those modes.

## Test sources and publishers

```python
# qtest.py
from ai_test_agent.core.models import TestCase, TestStep
from ai_test_agent.sources import Source


class QTestSource(Source):
    name = "qtest"                       # settings are read from sources.qtest

    def load(self, selection):           # selection.ids / tags / plan / suite / query ... as given on the CLI
        cases = []                       # call your tool's API here
        for raw in self._fetch(selection):
            cases.append(TestCase(
                id=raw["pid"], title=raw["name"], source=self.name, tags=raw.get("labels", []),
                steps=[TestStep(i, s["description"], s["expected"]) for i, s in enumerate(raw["steps"], 1)],
                external_ids={"qtest": raw["id"]}))
        return cases                     # tag/grep/priority/limit filters and sharding are applied afterwards

    def check(self):                     # used by 'ata doctor'
        return "connected"


class QTestPublisher:
    def __init__(self, cfg, redactor, console):
        self.settings = cfg.section("sources").get("qtest") or {}

    def publish(self, run, run_dir):     # run: RunResult with tests, steps, statuses, evidence paths
        linked = [t for t in run.tests if (t.external_ids or {}).get("qtest")]
        # ... send results ...
        return {"results": len(linked)}
```

```yaml
sources:
  default: qtest:QTestSource
  qtest:
    url: https://qtest.example.com
    token_env: QTEST_TOKEN
reporting:
  publish: [qtest:QTestPublisher]
```

Use `ai_test_agent.core.http.HttpClient` for retries and redaction, `ai_test_agent.config.loader.env_value` to read
credentials (it ignores unexpanded CI macros), and raise `SourceError` / `PublishError` with actionable messages.

## Login script

```python
# login.py
def sign_in(page, persona, env, config):
    page.goto(env["base_url"] + "/sso/start")
    page.get_by_label("Email").fill(persona["username"])
    page.get_by_role("button", name="Continue").click()
    page.get_by_label("Password").fill(persona["password"])
    page.get_by_role("button", name="Sign in").click()
```

```yaml
auth:
  strategy: script
  script: login:sign_in
  success: {url_contains: /home}
```

The function receives the Playwright page and the full persona (including secrets; it runs as code, never through
the model). Success detection, identity check, retries and session caching still apply.

## Hooks

```yaml
hooks:
  before_run: qa_hooks:check_environment        # (config, tests)
  before_test: qa_hooks:seed_data               # (test, config, persona) -> optional dict merged into test data
  after_test: qa_hooks:cleanup                  # (test, result, config)
  after_run: "cmd: ./scripts/notify.sh"         # shell command, run in the project folder
```

```python
# qa_hooks.py
def seed_data(test, config, persona):
    if "needs-order" in test.tags:
        order_id = create_order_via_api(persona["name"])
        return {"order_id": order_id}            # steps can use {{data.order_id}}
    return None
```

If `before_run` fails, the run stops with exit code 4; if `before_test` fails, that test ends in `error` with the
hook's message; failures in `after_test` and `after_run` are recorded as a note or warning and do not change results.
`cmd:` hooks fail when they exit non-zero, and receive `ATA_HOOK`, `ATA_ENVIRONMENT`, `ATA_APP_BASE_URL`, and when
relevant `ATA_TEST_ID`, `ATA_TEST_STATUS` and `ATA_RUN_ID` as environment variables.

## Page scripts

`browser.init_scripts` files run in every page before the application's own scripts. Use them to expose helpers the
agent may call through `browser_evaluate`, to make an application more testable, or to remove noise:

```javascript
// helpers/test-helpers.js
window.__testHelpers = {
  appVersion: () => document.querySelector('meta[name="version"]')?.content || "unknown",
};
document.addEventListener("DOMContentLoaded", () => {
  const style = document.createElement("style");
  style.textContent = "*, *::before, *::after { transition: none !important; animation: none !important; }";
  document.head.appendChild(style);
});
```

Mention such helpers in `context.md` so the agent knows they exist.

## Prompts

Copy a built-in template from `ai_test_agent/agent/templates/` into the project's `prompts/` folder and edit it; the
project copy wins by file name. `system.md` supports `{{project_name}}`, `{{environment_name}}`, `{{base_url}}`,
`{{mode}}`, `{{mode_instructions}}`, `{{rules}}`, `{{app_context}}` and `{{extra_instructions}}`; `heal.md` supports
`{{diagnose_only}}`. Prefer `context.md`, rules and `prompts.extra_instructions` over template copies: they survive
upgrades of the agent.

## Rules

Rules are short, enforceable instructions grouped by topic. Each YAML file holds one rule or a list:

```yaml
# rules/money.yaml
id: money_format
title: Currency checks
applies_to: [execute, explore]      # modes, or [any]
severity: error                     # error renders as MUST, warning as SHOULD
text: |
  - Amounts must show two decimals and the currency symbol of the user's locale.
  - A total that differs from the sum of its lines by any amount is a product defect.
```

A project rule with the same `id` as a built-in rule replaces it; `rules.disable: [rule_id]` switches one off.
Built-in rules live in `ai_test_agent/agent/rules/` (verdict discipline, evidence standards, test objective, act
don't plan, and code rules for generate/heal).

## Nudges

When the agent stalls, the loop sends a nudge from `nudges.yaml`. Override or add messages in
`<prompts.overrides_dir>/nudges.yaml` using the same keys: `end_turn`, `max_tokens`, `refusal`, `repeat`, `errors`,
`eval_streak`, `no_progress_<mode>` and `wrapup`. A key with a mode suffix (`end_turn_execute`) wins over the plain
key; placeholders are `{count}`, `{reason}` and `{steps}`.

## Contributing to the agent itself

- Keep the core free of application knowledge; anything specific belongs in a project or a plugin.
- New configuration keys go into `config/defaults.yaml`, `config/schema.py` and `scaffold/project.yaml`.
- Add unit tests for logic and, for browser behaviour, an end-to-end test against the demo app using the scripted test
  provider (`tests/fakes.py`), which keeps the suite free of tokens and deterministic.
