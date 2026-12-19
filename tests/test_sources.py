from __future__ import annotations

import json
from html import escape
from typing import Any, Dict, List

import pytest

from ai_test_agent.config.loader import load_config
from ai_test_agent.core.errors import SourceError
from ai_test_agent.core.http import HttpResponse
from ai_test_agent.core.models import TestCase
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.sources import Selection, apply_filters, load_tests
from ai_test_agent.sources.files import parse_csv, parse_gherkin, parse_markdown, parse_yaml_cases
from ai_test_agent.sources.html_text import html_to_text

YAML_SUITE = """
suite: Cart
defaults: {tags: [cart], persona: shopper}
tests:
  - id: C-1
    title: Add item
    tags: [smoke]
    steps:
      - "Open products => Products listed"
      - action: Add item
        expected: [Badge shows 1, Button says Remove]
      - action: Scripted
        do: [{click: {testid: add}}]
        checks: [{text_visible: Products}]
"""


def test_yaml_suite_with_defaults_and_scripted_steps():
    cases = parse_yaml_cases(YAML_SUITE, {"file": "x.yaml"})
    case = cases[0]
    assert case.tags == ["cart", "smoke"] and case.persona == "shopper"
    assert [s.expected for s in case.steps[:2]] == ["Products listed", "Badge shows 1\nButton says Remove"]
    assert case.steps[2].do == [{"click": {"testid": "add"}}] and case.steps[2].expect == [{"text_visible": "Products"}]


def test_markdown_table_and_numbered_formats():
    text = """# Suite
## LOGIN-1: Valid login
Tags: login, smoke
Persona: admin
Preconditions:
- User exists

| # | Action | Expected Result |
|---|---|---|
| 1 | Open login | Form shown |
| 2 | Submit | Dashboard shown |

## LOGIN-2: Numbered
1. Open page => Page shown
2. Click help
   Expected: Help opens
"""
    cases = parse_markdown(text, {"file": "t.md"})
    assert [c.id for c in cases] == ["LOGIN-1", "LOGIN-2"]
    assert cases[0].persona == "admin" and cases[0].tags == ["login", "smoke"] and cases[0].preconditions == ["User exists"]
    assert [(s.action, s.expected) for s in cases[0].steps] == [("Open login", "Form shown"), ("Submit", "Dashboard shown")]
    assert cases[1].steps[1].expected == "Help opens"


def test_csv_groups_rows_by_id_and_orders_steps():
    text = "Test ID,Title,Step,Action,Expected Result\nA-1,First,2,Second step,Two\nA-1,,1,First step,One\nB-1,Other,1,Only,X\n"
    cases = parse_csv(text, {"file": "t.csv"})
    assert [c.id for c in cases] == ["A-1", "B-1"]
    assert [s.action for s in cases[0].steps] == ["First step", "Second step"]


def test_gherkin_background_outline_and_id_tags():
    text = """Feature: Checkout
  Background:
    Given an item is in the cart
  @ID-7 @smoke
  Scenario Outline: Validation for <field>
    When I leave <field> empty
    And I submit
    Then I see "<field> is required"
    And nothing is saved
    Examples:
      | field |
      | Name  |
      | Zip   |
"""
    cases = parse_gherkin(text, {"file": "f.feature"}, r"^@?(?:id[:=])?([A-Za-z][A-Za-z0-9]*[-_]\d+)$")
    assert [c.id for c in cases] == ["ID-7#1", "ID-7#2"] and cases[1].title == "Validation for Zip"
    steps = [(s.action, s.expected) for s in cases[0].steps]
    assert steps == [("an item is in the cart", ""), ("I leave Name empty", ""),
                     ("I submit", 'I see "Name is required"\nnothing is saved')]
    assert cases[0].tags == ["smoke"] and cases[0].data == {"field": "Name"}


def test_filters_and_duplicates():
    tests = [TestCase(id="A-1", title="Alpha", tags=["smoke"], priority=1), TestCase(id="B-2", title="Beta", tags=["slow"], priority=3)]
    assert [t.id for t in apply_filters(tests, Selection(tags=["@smoke"]))] == ["A-1"]
    assert [t.id for t in apply_filters(tests, Selection(grep="bet"))] == ["B-2"]
    assert [t.id for t in apply_filters(tests, Selection(priority=2))] == ["A-1"]
    with pytest.raises(SourceError, match="Duplicate"):
        apply_filters(tests + [TestCase(id="A-1", title="dup")], Selection())


def test_html_to_text():
    assert html_to_text("<div><p>Open <b>app</b></p><ul><li>one</li><li>two</li></ul>&amp; done</div>") == "Open app\n- one\n- two\n& done"


# ------------------------------------------------------------------ connectors
class FakeHttp:
    def __init__(self, routes: Dict[str, Any]):
        self.routes = routes
        self.requests: List[Dict[str, Any]] = []

    def __call__(self, client: Any, method: str, url: str, **kwargs: Any) -> HttpResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        for fragment, payload in self.routes.items():
            if fragment in url:
                data = payload(kwargs) if callable(payload) else payload
                return HttpResponse(200, url, {}, json.dumps(data).encode())
        return HttpResponse(404, url, {}, b"{}")


def _steps_xml(*items: str) -> str:
    return f'<steps id="0" last="9">{"".join(items)}</steps>'


def _step(action: str, expected: str = "") -> str:
    return (f'<step id="1" type="ValidateStep"><parameterizedString isformatted="true">{escape("<DIV><P>" + action + "</P></DIV>")}'
            f'</parameterizedString><parameterizedString isformatted="true">{escape(expected)}</parameterizedString><description/></step>')


def test_azure_devops_source_expands_shared_steps_and_parameters(plain_project, monkeypatch):
    from ai_test_agent.core import http as http_mod

    monkeypatch.setenv("ADO_PAT", "pat-value-1234")
    case_fields = {
        "System.Title": "Login works", "System.WorkItemType": "Test Case", "System.Tags": "smoke; persona:admin",
        "Microsoft.VSTS.Common.Priority": 1,
        "Microsoft.VSTS.TCM.Steps": _steps_xml(_step("Open @url"), '<compref id="2" ref="900">' + _step("After shared", "Done") + "</compref>"),
        "Microsoft.VSTS.TCM.Parameters": '<parameters><param name="url" bind="default"/></parameters>',
        "Microsoft.VSTS.TCM.LocalDataSource": "<NewDataSet><Table1><url>/a</url></Table1><Table1><url>/b</url></Table1></NewDataSet>",
    }
    shared_fields = {"System.Title": "Shared login", "System.WorkItemType": "Shared Steps",
                     "Microsoft.VSTS.TCM.Steps": _steps_xml(_step("Type user", "User typed"))}

    def work_items(kwargs: Dict[str, Any]) -> Dict[str, Any]:
        ids = kwargs["params"]["ids"]
        return {"value": [{"id": 900, "fields": shared_fields}] if ids == "900" else [{"id": 100, "fields": case_fields}]}

    fake = FakeHttp({"/_apis/wit/workitems": work_items})
    monkeypatch.setattr(http_mod.HttpClient, "request", lambda self, method, url, **kw: fake(self, method, url, **kw))
    proj = plain_project({"sources": {"azure_devops": {"org_url": "https://dev.azure.com/org", "project": "Proj"}}})
    cfg = load_config(str(proj))
    tests = load_tests(cfg, Selection(source="azure_devops", ids=["100"]), Redactor())
    assert [t.id for t in tests] == ["100#1", "100#2"]
    first = tests[0]
    assert [(s.action, s.expected) for s in first.steps] == [("Open /a", ""), ("Type user", "User typed"), ("After shared", "Done")]
    assert first.persona == "admin" and first.tags == ["smoke"] and first.external_ids == {"azure_devops": 100}
    assert all("Basic " in r["headers"]["Authorization"] for r in fake.requests)


def test_testrail_and_xray_mapping(plain_project, monkeypatch):
    from ai_test_agent.connectors.jira_xray import build_jql, _cucumber_tests
    from ai_test_agent.connectors.testrail import case_to_test

    case = case_to_test({"id": 42, "title": "Checkout", "priority_id": 2, "custom_preconds": "<p>Logged in</p>",
                         "custom_steps_separated": [{"content": "Open cart", "expected": "Cart shown"}]}, {"run_id": 7})
    assert case.id == "C42" and case.steps[0].expected == "Cart shown" and case.preconditions == ["Logged in"]
    assert build_jql(Selection(ids=["proj-1", "PROJ-2"])) == "key in (PROJ-1, PROJ-2)"
    assert build_jql(Selection(test_plan="PROJ-9")) == 'issue in testPlanTests("PROJ-9")'
    cucumber = _cucumber_tests("PROJ-5", "Login", "Given I open login\nWhen I submit\nThen I see home",
                               {"source": "jira_xray", "external_ids": {"jira_xray": "PROJ-5"}})
    assert cucumber[0].id == "PROJ-5" and cucumber[0].steps[-1].expected == "I see home"


def test_junit_source_selects_failures(plain_project):
    report = """<testsuites><testsuite name="s">
      <testcase classname="tests/login.spec.ts" name="logs in" time="1"><failure message="expected Dashboard">trace</failure></testcase>
      <testcase classname="tests/login.spec.ts" name="logs out" time="1"/>
      <testcase classname="x" name="skipped"><skipped/></testcase></testsuite></testsuites>"""
    proj = plain_project({"code": {"root": "."}}, {"reports/junit.xml": report, "tests/login.spec.ts": "// test"})
    cfg = load_config(str(proj))
    tests = load_tests(cfg, Selection(junit=[str(proj / "reports" / "junit.xml")]), Redactor())
    assert len(tests) == 1 and tests[0].kind == "automated"
    assert tests[0].metadata["failure_message"] == "expected Dashboard" and tests[0].metadata["file"] == "tests/login.spec.ts"


PLUGIN_MODULE = '''
from ai_test_agent.core.models import TestCase, TestStep
from ai_test_agent.sources import Source


class SheetSource(Source):
    name = "sheet"

    def load(self, selection):
        return [TestCase(id="SH-1", title=self.settings["title"], steps=[TestStep(1, "Open", "Shown")], source=self.name)]


class MemoryPublisher:
    published = []

    def __init__(self, cfg, redactor, console):
        self.cfg = cfg

    def publish(self, run, run_dir):
        MemoryPublisher.published.append(run.run_id)
        return {"published": len(run.tests)}
'''


def test_custom_source_and_publisher_plugins(plain_project, monkeypatch):
    import sys

    from ai_test_agent.core.events import Console
    from ai_test_agent.core.models import RunResult
    from ai_test_agent.reporting import publish

    monkeypatch.setattr(sys, "path", list(sys.path))
    proj = plain_project({"sources": {"default": "ata_sheet_plugin:SheetSource", "sheet": {"title": "From sheet"},
                                      "azure_devop": {"org_url": "x"}}},
                         files={"ata_sheet_plugin.py": PLUGIN_MODULE})
    cfg = load_config(str(proj))
    assert any("sources.azure_devop" in w and "azure_devops" in w for w in cfg.warnings)
    assert not any("sources.sheet" in w for w in cfg.warnings)
    cfg.add_import_paths()
    tests = load_tests(cfg, Selection(), Redactor())
    assert [(t.id, t.title, t.source) for t in tests] == [("SH-1", "From sheet", "sheet")]
    outcome = publish(["ata_sheet_plugin:MemoryPublisher"], RunResult("r-1", "p", "qa", "execute"), proj, cfg, Redactor(),
                      Console(verbosity=0))
    assert outcome == {"ata_sheet_plugin:MemoryPublisher": {"published": 0}}

def test_azure_devops_auth_scheme_follows_token_type(monkeypatch):
    from ai_test_agent.connectors.azure_devops import AzureDevOpsClient

    monkeypatch.setenv("ADO_PAT", "pat-value-123")
    monkeypatch.setenv("SYSTEM_ACCESSTOKEN", "job-token-456")
    base = {"org_url": "https://dev.azure.com/org", "project": "Proj"}
    assert AzureDevOpsClient(dict(base), Redactor()).headers["Authorization"].startswith("Basic ")
    assert AzureDevOpsClient(dict(base, pat_env="SYSTEM_ACCESSTOKEN"), Redactor()).headers["Authorization"] == "Bearer job-token-456"
    assert AzureDevOpsClient(dict(base, auth_scheme="bearer"), Redactor()).headers["Authorization"] == "Bearer pat-value-123"

def test_publishers_merge_iterations_with_worst_status(plain_project, tmp_path):
    from ai_test_agent.connectors.jira_xray import XrayPublisher
    from ai_test_agent.core.events import Console
    from ai_test_agent.core.models import RunResult, Status, TestResult, combine_results

    def result(test_id, status, key):
        return TestResult(test_id=test_id, title="Login", mode="execute", status=status, summary=f"{status} run",
                          external_ids={"jira_xray": key}, duration_s=1.0)

    run = RunResult("r-1", "p", "qa", "execute", tests=[result("PROJ-1#1", Status.PASSED, "PROJ-1#1"),
                                                        result("PROJ-1#2", Status.FAILED, "PROJ-1#2"),
                                                        result("PROJ-2", Status.PASSED, "PROJ-2")])
    cfg = load_config(str(plain_project({"sources": {"jira_xray": {"project_key": "PROJ"}}})))
    body = XrayPublisher(cfg, Redactor(), Console(verbosity=0)).payload(run, tmp_path, cloud=True)
    assert [(t["testKey"], t["status"]) for t in body["tests"]] == [("PROJ-1", "FAILED"), ("PROJ-2", "PASSED")]
    merged = combine_results(run.tests[:2], lambda t: "same")
    assert len(merged) == 1 and merged[0].status == Status.FAILED and merged[0].duration_s == 2.0
    assert "PROJ-1#1 passed" in merged[0].summary and run.tests[1].summary == "failed run"
