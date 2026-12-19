"""End-to-end tests: real browser + bundled demo app + scripted LLM. Skipped when no Chromium can be launched."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
import yaml

from ai_test_agent.cli import main
from tests import fakes
from tests.fakes import ScriptedProvider

pytestmark = pytest.mark.browser

ADD_BACKPACK = {
    "id": "T-1", "title": "Add backpack", "start_url": "/inventory.html",
    "steps": [
        {"action": "Add the Trail Backpack to the cart", "expected": "The cart badge shows 1"},
        {"action": "Open the cart", "expected": "The cart lists Trail Backpack"},
    ],
}


def _results(run_dir: Path) -> dict:
    return json.loads((run_dir / "results.json").read_text(encoding="utf-8"))


def test_execute_ai_pass_records_replay_then_replays_without_llm(make_project):
    proj = make_project(tests=[ADD_BACKPACK])
    fakes.reset([
        [("browser_click", {"target": {"testid": "add-trail-backpack"}})],
        [("verify", {"check": "text_equals", "target": {"testid": "cart-badge"}, "value": "1"})],
        [("report_step", {"step": 1, "status": "passed", "observed": "Cart badge shows 1"})],
        [("browser_click", {"target": {"role": "link", "name": "Cart"}})],
        [("verify", {"check": "text_visible", "text": "Trail Backpack"}),
         ("report_step", {"step": 2, "status": "passed", "observed": "Cart lists Trail Backpack $49.99"})],
        [("finish", {"status": "passed", "summary": "Backpack added and shown in cart"})],
    ])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r1")]) == 0
    test = _results(proj / "r1")["tests"][0]
    assert test["status"] == "passed" and test["strategy"] == "ai"
    assert all(s["screenshots"] for s in test["steps"])
    assert (proj / "r1" / "report.html").is_file() and (proj / "r1" / "junit.xml").is_file()
    flow_path = proj / ".ata" / "replays" / "T-1.yaml"
    flow = yaml.safe_load(flow_path.read_text(encoding="utf-8"))
    assert flow["stats"]["passes"] == 1 and flow["steps"][0]["actions"][0]["action"] == "click"
    assert str(flow_path.resolve()) in (proj / "r1" / "changed_files.txt").read_text(encoding="utf-8")

    fakes.reset([])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r2")]) == 0
    replayed = _results(proj / "r2")["tests"][0]
    assert replayed["status"] == "passed" and replayed["strategy"] == "replay"
    assert ScriptedProvider.calls == [], "replay must not call the LLM"
    assert all(s["replayed"] for s in replayed["steps"])


def test_product_bug_is_reported_failed_with_evidence(make_project):
    bug_test = dict(ADD_BACKPACK, id="T-BUG", start_url="/inventory.html?bug=badge", steps=ADD_BACKPACK["steps"][:1])
    proj = make_project(tests=[bug_test])
    fakes.reset([
        [("browser_click", {"target": {"testid": "add-trail-backpack"}})],
        [("verify", {"check": "text_equals", "target": {"testid": "cart-badge"}, "value": "1", "timeout_s": 1})],
        [("report_step", {"step": 1, "status": "failed", "observed": "Cart badge shows 2", "failure_category": "product_defect"})],
        [("verify", {"check": "text_equals", "target": {"testid": "cart-badge"}, "value": "1", "timeout_s": 1})],
        [("report_step", {"step": 1, "status": "failed", "observed": "Cart badge still shows 2 after re-check", "failure_category": "product_defect"})],
        [("finish", {"status": "failed", "summary": "Badge count wrong"})],
    ])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r")]) == 1
    result = _results(proj / "r")
    test = result["tests"][0]
    assert test["status"] == "failed" and test["failure_category"] == "product_defect"
    step = test["steps"][0]
    assert step["rechecked"] and "re-check" in step["observed"]
    assert any(c["passed"] is False and c["actual"] == "2" for c in step["checks"])
    assert test["defects"] and (proj / "r" / "defects").is_dir()
    assert test["artifacts"].get("trace", "").endswith("trace.zip") and (proj / "r" / test["artifacts"]["trace"]).is_file()
    with zipfile.ZipFile(proj / "r" / test["artifacts"]["trace"]) as trace:
        assert trace.namelist() and not any(b"demo-pass-123" in trace.read(name) for name in trace.namelist()), \
            "the login password typed during the traced session must be scrubbed from trace.zip"
    assert not list((proj / "r").rglob("*.auth*")) and not (proj / "r" / ".auth").exists(), "live sessions must not be in the run dir"
    provisional = [t for call in ScriptedProvider.calls for t in fakes.tool_results(call["messages"]) if "provisionally recorded" in t]
    assert provisional, "first failure report must trigger the double-check challenge"


def test_scripted_steps_run_deterministically(make_project):
    scripted = {
        "id": "T-SCRIPT", "title": "Scripted", "start_url": "/inventory.html",
        "steps": [
            {"action": "Open products", "expected": "Products heading", "do": [{"navigate": "/inventory.html"}],
             "checks": [{"text_visible": "Products"}]},
            {"action": "Add bike light", "expected": "Badge 1", "do": [{"click": {"testid": "add-bike-light"}}],
             "checks": [{"text_equals": {"testid": "cart-badge", "value": "1"}}]},
        ],
    }
    proj = make_project(tests=[scripted])
    fakes.reset([])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r")]) == 0
    test = _results(proj / "r")["tests"][0]
    assert test["status"] == "passed" and test["strategy"] == "scripted"
    assert ScriptedProvider.calls == []


def test_declarative_login_steps_with_inline_options(make_project):
    signed_in = {
        "id": "T-STEPS", "title": "Signed in via login steps", "start_url": "/inventory.html",
        "steps": [{"action": "Open products", "expected": "The signed-in user is shown", "do": [{"navigate": "/inventory.html"}],
                   "checks": [{"text_contains": {"testid": "current-user", "value": "demo.user"}}]}],
    }
    proj = make_project(tests=[signed_in], overrides={"auth": {
        "strategy": "steps",
        "steps": [
            {"goto": "/login.html"},
            {"fill": {"label": "Username", "value": "{{persona.username}}"}},
            {"fill": {"selector": "#password", "value": "{{persona.password}}"}},
            {"click": {"selector": "#no-such-consent-banner", "timeout_s": 1, "optional": True}},
            {"click": {"role": "button", "name": "Log in"}},
            {"wait_for": {"url_contains": "/inventory.html"}},
        ],
        "identity_check": {"expression": "document.querySelector('[data-test=current-user]')?.textContent || ''",
                           "expect_contains": "{{persona.username}}"},
    }})
    fakes.reset([])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r")]) == 0
    test = _results(proj / "r")["tests"][0]
    assert test["status"] == "passed" and ScriptedProvider.calls == []


def test_secrets_are_referenced_by_name_and_never_exposed(make_project):
    login_test = {
        "id": "T-LOCKED", "title": "Locked user", "persona": "anonymous", "start_url": "/login.html",
        "steps": [{"action": "Log in as {{data.locked_user}} with password {{data.locked_password}}",
                   "expected": "The error 'This account is locked. Contact support.' is shown"}],
    }
    proj = make_project(tests=[login_test])
    fakes.reset([
        [("browser_type", {"target": {"label": "Username"}, "text": "locked.user"}),
         ("browser_type", {"target": {"label": "Password"}, "secret": "data.locked_password"})],
        [("browser_click", {"target": {"role": "button", "name": "Log in"}})],
        [("verify", {"check": "text_visible", "text": "This account is locked"})],
        [("report_step", {"step": 1, "status": "passed", "observed": "Error 'This account is locked. Contact support.' shown"})],
        [("finish", {"status": "passed", "summary": "Locked account rejected"})],
    ])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r")]) == 0
    first_prompt = fakes.all_text(ScriptedProvider.calls[0]["messages"])
    assert "<<secret:data.locked_password>>" in first_prompt and "demo-pass-123" not in first_prompt
    transcript = (proj / "r" / "tests" / "T-LOCKED" / "transcript.jsonl").read_text(encoding="utf-8")
    assert "demo-pass-123" not in transcript


def test_guardrail_blocks_remove_when_step_does_not_ask(make_project):
    test = {"id": "T-GUARD", "title": "Add only", "start_url": "/inventory.html",
            "steps": [{"action": "Add the Bike Light to the cart", "expected": "The badge shows 1"}]}
    proj = make_project(tests=[test])
    fakes.reset([
        [("browser_click", {"target": {"testid": "add-bike-light"}})],
        [("browser_click", {"target": {"testid": "remove-bike-light"}})],
        [("verify", {"check": "text_equals", "target": {"testid": "cart-badge"}, "value": "1"})],
        [("report_step", {"step": 1, "status": "passed", "observed": "Badge shows 1"})],
        [("finish", {"status": "passed", "summary": "ok"})],
    ])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r")]) == 0
    results = [t for call in ScriptedProvider.calls for t in fakes.tool_results(call["messages"])]
    assert any("BLOCKED BY GUARDRAIL" in t and "remove" in t.lower() for t in results)


def test_unverified_pass_is_challenged(make_project):
    test = {"id": "T-CHAL", "title": "Products visible", "start_url": "/inventory.html",
            "steps": [{"action": "Look at the products page", "expected": "The heading Products is visible"}]}
    proj = make_project(tests=[test])
    fakes.reset([
        [("report_step", {"step": 1, "status": "passed", "observed": "Looks fine"})],
        [("verify", {"check": "text_visible", "text": "Products"})],
        [("report_step", {"step": 1, "status": "passed", "observed": "Heading 'Products' is visible"})],
        [("finish", {"status": "passed", "summary": "ok"})],
    ])
    assert main(["run", "-p", str(proj), "--run-dir", str(proj / "r")]) == 0
    results = [t for call in ScriptedProvider.calls for t in fakes.tool_results(call["messages"])]
    assert any("nothing was observed or verified" in t for t in results)


def test_unfinished_agent_ends_in_error_and_retry_marks_flaky(make_project):
    test = {"id": "T-RETRY", "title": "Products visible", "start_url": "/inventory.html",
            "steps": [{"action": "Look at the products page", "expected": "The heading Products is visible"}]}
    proj = make_project(tests=[test], overrides={"agent": {"max_nudges": 1}, "learning": {"replay": "off"}})
    fakes.reset([
        "thinking...", "still thinking...",
        [("verify", {"check": "text_visible", "text": "Products"})],
        [("report_step", {"step": 1, "status": "passed", "observed": "Heading 'Products' is visible"})],
        [("finish", {"status": "passed", "summary": "ok"})],
    ])
    code = main(["run", "-p", str(proj), "--run-dir", str(proj / "r"), "--retries", "1"])
    test_result = _results(proj / "r")["tests"][0]
    assert code == 0 and test_result["status"] == "passed" and test_result["flaky"] is True
    assert test_result["previous_attempts"][0]["status"] == "error"


def test_explore_mode_collects_agent_and_monitor_findings(make_project):
    proj = make_project(tests=[], charters=[{"id": "EXP-1", "title": "Explore products", "mission": "Look for problems",
                                             "start_url": "/inventory.html", "time_box_minutes": 2}])
    fakes.reset([
        [("browser_snapshot", {})],
        [("report_finding", {"title": "Travel Mug image is missing", "severity": "minor", "category": "ui",
                             "actual": "Broken image for Travel Mug", "steps_to_reproduce": ["Open products"]})],
        [("finish", {"summary": "Explored products page", "coverage": ["products list"]})],
    ])
    assert main(["run", "-p", str(proj), "--mode", "explore", "--run-dir", str(proj / "r")]) == 0
    test = _results(proj / "r")["tests"][0]
    sources = {f["source"] for f in test["findings"]}
    assert test["status"] == "passed" and sources == {"agent", "monitor"}
    assert any("alt" in f["actual"].lower() for f in test["findings"] if f["source"] == "monitor")


def _heal_project(tmp_path: Path, plain_project, demo_url: str, browser_overrides, extra=None):
    from tests.conftest import base_config
    from ai_test_agent.core.util import deep_merge

    cfg = deep_merge(base_config(demo_url, browser_overrides), {
        "auth": {"strategy": "none"},
        "code": {"root": "code", "write_globs": ["checks/**"],
                 "commands": {"compile": "python -m py_compile checks/check_title.py",
                              "test_single": "python checks/check_title.py"},
                 "max_iterations": 3},
    })
    cfg = deep_merge(cfg, extra or {})
    source = 'EXPECTED = "Product"\nactual = "Products"\nassert actual == EXPECTED, f"expected {EXPECTED!r} got {actual!r}"\nprint("ok")\n'
    return plain_project(cfg, {"code/checks/check_title.py": source})


def test_heal_mode_fixes_test_and_rejects_weakening(tmp_path, plain_project, demo_url, browser_overrides):
    proj = _heal_project(tmp_path, plain_project, demo_url, browser_overrides)
    fakes.reset([
        [("read_file", {"path": "checks/check_title.py"})],
        [("edit_file", {"path": "checks/check_title.py", "old_text": "assert actual == EXPECTED",
                        "new_text": "# assert actual == EXPECTED"})],
        [("finish", {"status": "ready", "summary": "silence the check"})],
        [("edit_file", {"path": "checks/check_title.py", "old_text": "# assert actual == EXPECTED", "new_text": "assert actual == EXPECTED"})],
        [("edit_file", {"path": "checks/check_title.py", "old_text": 'EXPECTED = "Product"', "new_text": 'EXPECTED = "Products"'})],
        [("finish", {"status": "ready", "summary": "heading renamed to Products", "root_cause": "expected text outdated"})],
    ])
    code = main(["run", "-p", str(proj), "--mode", "heal", "--tests", "check_title", "--run-dir", str(proj / "r")])
    result = _results(proj / "r")["tests"][0]
    assert code == 0 and result["status"] == "passed", result["summary"]
    gate_feedback = [t for call in ScriptedProvider.calls for t in fakes.tool_results(call["messages"]) if "Quality gate rejected" in t]
    assert gate_feedback and "assertion" in gate_feedback[0].lower()
    assert 'EXPECTED = "Products"' in (proj / "code" / "checks" / "check_title.py").read_text(encoding="utf-8")
    assert "check_title.py" in (proj / "r" / "changed_files.txt").read_text(encoding="utf-8")


def test_generate_mode_reverts_when_gates_keep_failing(tmp_path, plain_project, demo_url, browser_overrides):
    proj = _heal_project(tmp_path, plain_project, demo_url, browser_overrides, {
        "code": {"max_iterations": 1, "commands": {"compile": "python -m py_compile {file}", "test": "python {file}"}},
        "learning": {"replay": "off"},
    })
    (proj / "testcases").mkdir(exist_ok=True)
    (proj / "testcases" / "t.yaml").write_text(yaml.safe_dump({"tests": [{"id": "G-1", "title": "Gen", "steps": ["Open products => Products shown"]}]}),
                                               encoding="utf-8")
    fakes.reset([
        [("write_file", {"path": "checks/generated_check.py", "content": "assert 1 == 2, 'always fails'\n"})],
        [("finish", {"status": "ready", "summary": "wrote it", "files": ["checks/generated_check.py"]})],
    ])
    code = main(["run", "-p", str(proj), "--mode", "generate", "--skip-walkthrough", "--run-dir", str(proj / "r")])
    result = _results(proj / "r")["tests"][0]
    assert code == 2 and result["status"] == "error"
    assert not (proj / "code" / "checks" / "generated_check.py").exists(), "failed generation must be reverted"
    assert result["code_changes"]["reverted"] == ["checks/generated_check.py"]
