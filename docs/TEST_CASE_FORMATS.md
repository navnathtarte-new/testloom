# Test case formats

The agent executes test cases written for people: steps with an action and an expected result. Tests can live in
files next to the project (`sources.files`) or come from a test management tool (Azure DevOps Test Plans, TestRail,
Jira Xray). All formats are normalised into the same model, so modes, reports and publishing work identically.

## Writing test cases an AI tester can judge

- One user-level action per step, with an **observable** expected result. "The order is saved" is weak;
  "The message 'Order ACME-... created' is shown and the order appears in My Orders" is strong.
- Quote exact texts, values and states you expect. The agent compares what it observes against them.
- Put test data in `data:` or the project's `data.vars`, never secrets. Reference values with `{{data.name}}`,
  `{{persona.username}}` or generators such as `{{unique}}` (see [CONFIGURATION.md](CONFIGURATION.md#test-data)).
- Use `preconditions` for state that must exist, `persona` for the user, and `start_url` for the starting page.
- Tag tests (`smoke`, `regression`, feature names) so pipelines can select them.

## YAML and JSON (recommended)

```yaml
suite: Checkout                      # optional, recorded as metadata
defaults:                            # merged into every test in this file (tags are combined)
  tags: [checkout]
  persona: standard
tests:
  - id: SHOP-101                     # stable id used for selection, replay files and reports
    title: Guest cannot check out without an address
    description: Optional context for the tester.
    priority: 1                      # 1 = highest; --priority 2 selects priorities 1 and 2
    tags: [smoke, negative]
    persona: anonymous               # overrides defaults.persona
    start_url: /cart                 # relative to the environment base_url (or absolute)
    preconditions:
      - The cart contains one product
    data:
      postcode: "SW1A 1AA"
    external_ids:                    # link to test management for publishing (or ado_id / testrail_id / xray_key)
      azure_devops: 4711
    steps:
      - action: Open the checkout page
        expected: The address form is shown with First name, Last name and Postcode fields
      - action: Leave First name empty, enter postcode {{data.postcode}} and continue
        expected: The error "First name is required" is shown and the page does not change
      - "Open the cart => The product is still in the cart"     # shorthand: action => expected
```

Accepted variants: a top-level `tests:` (or `cases:` / `testcases:`) list, a plain list of tests, or a single test
mapping per file. `name` is accepted for `title`, `key` for `id`, `result` for `expected`, `setup` for `preconditions`.
JSON files use the same structure.

### Scripted steps (deterministic, no LLM)

Any step can carry `do` (actions) and `checks`. Steps with scripted parts run deterministically through the replay
engine; when something drifts, the AI takes over at that step (unless `learning.replay: only`).

```yaml
  - id: SHOP-001
    title: Product list loads
    start_url: /products
    steps:
      - action: Open the product list
        expected: The heading "Products" is visible
        do:
          - navigate: /products
        checks:
          - text_visible: Products
          - url_contains: /products
      - action: Add the first product to the cart
        expected: The cart badge shows 1
        do:
          - click: {testid: add-to-cart, nth: 0}
        checks:
          - text_equals: {testid: cart-badge, value: "1"}
```

Actions: `navigate`/`goto: <url>`, `back`, `forward`, `reload`, `click`, `dblclick`, `hover`, `check`, `uncheck`
(`<target>`), `fill`/`type` (`<target> + value`), `select` (`<target> + value` or `values`), `press` (`key`, optional
target), `upload` (`<target> + files`).

Checks: `text_visible`, `text_not_visible` (text), `url_contains`, `url_matches`, `title_contains` (value),
`element_visible`, `element_hidden`, `element_enabled`, `element_disabled`, `element_checked`, `element_unchecked`
(target), `text_equals`, `text_contains`, `value_equals`, `value_contains` (target + `value`), `count_equals`
(target + `count`), `attribute_equals` (target + `attribute` + `value`). Checks accept `exact` and `timeout_s`.

Targets: a CSS selector string, or a descriptor with `testid` (optionally `testid_attr`), `role` + `name`, `label`,
`placeholder`, `text`, `selector`, plus `exact`, `nth`, `has_text` and `frame`. Prefer test ids and roles; they survive
redesigns.

## Markdown

Good for teams that keep tests in wikis or pull requests. Each `##` (or `###`) heading of the form `ID: Title` is a
test; fields and steps follow.

```markdown
## SHOP-020: Locked account cannot sign in
Tags: login, negative
Persona: anonymous
Priority: 2
Start URL: /login
Data: {"user": "locked.user"}

Preconditions:
- The visitor is not signed in

| # | Action | Expected |
|---|--------|----------|
| 1 | Sign in as {{data.user}} | The error "This account is locked" is shown |
| 2 | Check the current page | The visitor stays on the sign-in page |
```

Instead of a table, steps may be a numbered list: `1. Action => Expected`, or an action line followed by
`Expected: ...`. Recognised fields: `ID`, `Tags`, `Persona`, `Priority`, `Start URL`, `Description`, `Data` (JSON or
YAML), `Mission` and `Time box` (charters). Text between the heading and the steps becomes the description.

## CSV

One row per step; rows with the same id form one test, ordered by the step column. Title, tags, persona, priority,
start URL and preconditions are taken from the first row that has them. Spreadsheet exports from most test tools work
because headers are matched case-insensitively against common aliases:

| Field | Accepted headers |
|-------|------------------|
| id | `id`, `test_id`, `test id`, `case id`, `testcase`, `key` |
| title | `title`, `name`, `test name`, `summary` |
| step | `step`, `step_no`, `step no`, `step #`, `#`, `seq` |
| action | `action`, `step action`, `steps`, `step description`, `description of step` |
| expected | `expected`, `expected result`, `expected results`, `result` |
| persona | `persona`, `user`, `role` |
| tags | `tags`, `labels` |
| priority | `priority` |
| start_url | `start_url`, `start url`, `url` |
| preconditions | `preconditions`, `precondition`, `prerequisites` |
| description | `description` |

```csv
id,title,step,action,expected,tags,priority
SHOP-030,Sort by price,1,Open the product list,The product list is shown,sorting,3
SHOP-030,,2,"Choose ""Price (low to high)""","The cheapest product is first",,
```

## Gherkin

`.feature` files are parsed without extra dependencies. Each scenario (and each Examples row of an outline) is one
test case.

- `Given` and `When` steps become actions; `Then` (with the `And`/`But` that follow it) becomes the expected result of
  the preceding action. Background steps are prepended; `Rule` blocks with their own backgrounds are supported.
- The test id comes from a tag matching `sources.files.id_tag_pattern` (default: `@ABC-123`, `@id:ABC-123`);
  otherwise it is derived from the feature and scenario names. Outline rows get `#1`, `#2`, ... suffixes, and the row
  values are available as test data.
- `@persona:name` selects the persona; other tags become test tags.
- Doc strings and data tables are passed to the agent as part of the step text.

```gherkin
@checkout
Feature: Checkout
  Background:
    Given the "Cotton T-Shirt" is in the cart

  @SHOP-010 @smoke @persona:standard
  Scenario: Successful order
    When I enter first name "Ada", last name "Lovelace" and postcode "SW1A 1AA"
    And I place the order
    Then the page shows "Thank you for your order!"
    And an order number starting with "ACME-" is displayed
```

## Exploratory charters

Charters drive `--mode explore`. They live in `sources.files.charters` (default `charters/**/*.yaml`) or are passed
with `--charter`.

```yaml
charters:
  - id: EXP-001
    title: Explore checkout error handling
    mission: Find validation gaps, confusing messages and broken recovery paths in checkout.
    persona: standard
    start_url: /cart
    focus:                       # heuristics and areas to cover (alias: heuristics)
      - Empty, very long and special-character input in every field
      - Back/forward/reload in the middle of checkout
      - Keyboard-only use and visible focus
    time_box_minutes: 10         # default explore.time_box_minutes
    tags: [checkout]
```

The agent reports findings with severity, steps to reproduce and evidence; monitors add console, network,
broken-image and accessibility findings automatically. Findings at or above `explore.fail_on_severity` fail the
charter and produce defect drafts.

## Test management tools

### Azure DevOps Test Plans

```yaml
sources:
  azure_devops:
    org_url: https://dev.azure.com/my-org
    project: My Project
    pat_env: ADO_PAT                 # Test Management read/write; SYSTEM_ACCESSTOKEN works in Azure Pipelines
    auth_scheme: ""                  # auto: bearer for SYSTEM_ACCESSTOKEN, basic for PATs; or basic | bearer
    configuration: ""                # pick test points of this configuration (default: first point)
    persona_tag_prefix: "persona:"   # work item tag 'persona:admin' selects the persona
    outcome_map: {}                  # override status -> outcome mapping
    attach: [final_screenshot, failed_step_screenshots, html_report]
```

Selection: `--source azure_devops --plan 12 --suite 34` (child suites included unless `--no-recursive`),
`--tests 4711,4712` (work item ids) or `--query "<WIQL>"`.

Mapping: title, description, priority, tags, and steps from the work item; shared steps are expanded; parameters
(local data sources and shared parameter sets) expand into one test per row with values available as test data.

Publishing (`--publish azure_devops`): tests selected from a plan/suite are recorded against their test points in a new
run of that plan; other linked tests (for example file-based tests with `external_ids.azure_devops`) are recorded as
results in an automated run. Screenshots and the HTML report are attached according to `attach`.

### TestRail

```yaml
sources:
  testrail:
    url: https://mycompany.testrail.io
    user_env: TESTRAIL_USER
    api_key_env: TESTRAIL_API_KEY
    project_id: 1
    suite_id: 0                      # for multi-suite projects
    status_map: {}                   # e.g. {blocked: 2}
    attach_screenshots: true
```

Selection: `--tests C101,C102`, `--testrail-run 55` (the tests of an existing run), `--section 7`, or `--suite 3`.
Mapping: `custom_steps_separated` (or `custom_steps` / `custom_expected`), `custom_preconds`, priority and refs.
Publishing adds results to the run the tests came from, or creates a run for the selected cases.

### Jira Xray

```yaml
sources:
  jira_xray:
    deployment: cloud                # cloud (GraphQL + client credentials) | server (REST + personal access token)
    jira_url: https://mycompany.atlassian.net
    client_id_env: XRAY_CLIENT_ID
    client_secret_env: XRAY_CLIENT_SECRET
    token_env: JIRA_TOKEN            # server / Data Center
    project_key: PROJ
    status_map: {}
    attach_screenshots: true
```

Selection: `--tests PROJ-12,PROJ-13`, `--jql "project = PROJ AND labels = smoke"`, `--test-plan PROJ-100`.
Mapping: manual test steps (action, data, expected result), preconditions, labels as tags, priority.
Publishing imports an execution with per-step results and evidence into `--test-execution PROJ-200`, or creates a new
test execution.

### JUnit reports (heal mode)

`--from-junit "test-results/**/*.xml"` turns failing tests of an automated suite into heal tasks; `--tests` with test
names works as well. See [CONFIGURATION.md](CONFIGURATION.md#code-modes-generate-and-heal).

### Your own source

Any other tool (qTest, Zephyr, spreadsheets, an internal API) can be connected with a small source class; see
[EXTENDING.md](EXTENDING.md#test-sources-and-publishers).

## Selecting tests

| Option | Effect |
|--------|--------|
| `--tests A,B` | ids or external ids (repeatable) |
| `--tags smoke,cart` / `--exclude-tags slow` | any of the tags / none of them |
| `--grep "checkout\|payment"` | regular expression on id, title and description |
| `--priority 2` | priority 1 and 2 only |
| `--file testcases/cart.yaml` | specific files or globs |
| `--limit 10` | first N after filtering |
| `--shard 2/4` | deterministic slice for CI matrices |

`ata list` prints what a selection resolves to without running anything.
