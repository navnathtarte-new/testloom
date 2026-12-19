from __future__ import annotations

import sys

import pytest

from ai_test_agent.config.loader import load_config
from ai_test_agent.core.errors import ToolError
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.modes.workspace import CodeWorkspace, static_problems, weakening_problems
from ai_test_agent.runners.command import CommandRunner
from ai_test_agent.runners.junit import parse_junit


@pytest.fixture
def workspace(plain_project):
    proj = plain_project({"code": {"root": "repo", "write_globs": ["tests/**"]}},
                         {"repo/tests/login.spec.ts": "test('x', () => {\r\n  expect(a).toBe(1);\r\n});\r\n",
                          "repo/src/app.ts": "export {}\n", "repo/.env": "SECRET=1\n"})
    return CodeWorkspace(load_config(str(proj))), proj


def test_workspace_sandbox(workspace):
    ws, _ = workspace
    with pytest.raises(ToolError, match="outside"):
        ws.read_file("../project.yaml")
    with pytest.raises(ToolError, match="denied"):
        ws.read_file(".env")
    with pytest.raises(ToolError, match="not writable"):
        ws.write_file("src/app.ts", "x", overwrite=True)
    assert "1\ttest('x', () => {" in ws.read_file("tests/login.spec.ts")
    assert ws.search(r"toBe\(") == ["tests/login.spec.ts:2: expect(a).toBe(1);"]


def test_edit_preserves_crlf_and_revert_restores(workspace):
    ws, proj = workspace
    ws.edit_file("tests/login.spec.ts", "expect(a).toBe(1);\n", "expect(a).toBe(2);\n")
    raw = (proj / "repo" / "tests" / "login.spec.ts").read_bytes()
    assert b"toBe(2);\r\n" in raw and b"\n\n" not in raw.replace(b"\r\n", b"")
    ws.write_file("tests/new.spec.ts", "a\nb\n")
    assert ws.changed_files() == ["tests/login.spec.ts", "tests/new.spec.ts"]
    assert "-  expect(a).toBe(1);" in ws.diff()
    ws.revert()
    assert b"toBe(1);" in (proj / "repo" / "tests" / "login.spec.ts").read_bytes()
    assert not (proj / "repo" / "tests" / "new.spec.ts").exists()
    with pytest.raises(ToolError, match="Closest line"):
        ws.edit_file("tests/login.spec.ts", "expect(a).toBe(3)", "x")


def test_weakening_detection():
    changed = "--- a/t\n+++ b/t\n-  expect(page.getByText('Save')).toBeVisible();\n+  expect(page.getByText('Save changes')).toBeVisible();\n"
    assert weakening_problems(changed) == []
    removed = "--- a/t\n+++ b/t\n-  expect(total).toBe(10);\n"
    assert "assertion(s) removed" in weakening_problems(removed)[0]
    sneaky = "--- a/t\n+++ b/t\n+  await page.waitForTimeout(5000);\n+test.skip('flaky', async () => {});\n+try { x() } catch (e) {}\n"
    problems = " ".join(weakening_problems(sneaky))
    assert "sleep" in problems and "skip" in problems and "swallowed" in problems
    for marker in ("@pytest.mark.xfail(reason='x')", "pytest.xfail('x')", "xtest('a', () => {})", "Assumptions.assumeTrue(false);",
                   "self.skipTest('x')", "[Fact(Skip = \"flaky\")]", "@DisabledOnOs(OS.LINUX)", "t.Skip(\"later\")"):
        assert any("skip" in p for p in weakening_problems(f"--- a/t\n+++ b/t\n+{marker}\n")), marker
    assert static_problems([("t.ts", "goto('https://qa.example.com/x'); pw='hunter2-pass'")], "https://qa.example.com",
                           ["hunter2-pass"], [r"\.only\("]) == [
        "t.ts: hard-coded environment host 'qa.example.com' - use the project's configuration",
        "t.ts: contains a secret value - read it from configuration instead"]


def test_command_runner_allowlist(plain_project):
    proj = plain_project({"code": {"root": ".", "commands": {"allow": [f"{sys.executable} -c"], "timeout_s": 30}}})
    runner = CommandRunner(load_config(str(proj)), Redactor())
    assert runner.is_allowed(f"{sys.executable} -c print(1)")
    assert not runner.is_allowed(f"{sys.executable} -c print(1) && del x")
    assert not runner.is_allowed("rm -rf /")
    with pytest.raises(ToolError, match="not allowed"):
        runner.run_agent_command("curl http://evil")
    result = runner.run(f'"{sys.executable}" -c "print(41 + 1)"')
    assert result.ok and "42" in result.output
    assert runner.render("pytest {file} -k {test_name}", file="a b.py", test_name="t1").startswith("pytest ")


def test_agent_commands_reject_shell_metacharacters(plain_project):
    proj = plain_project({"code": {"root": ".", "commands": {"allow": ["npx playwright test", "cd e2e && npm test"]}}})
    runner = CommandRunner(load_config(str(proj)), Redactor())
    assert runner.is_allowed("npx playwright test tests/cart.spec.ts --grep 'add item'")
    assert runner.is_allowed("cd e2e && npm test") and runner.is_allowed("cd e2e && npm test -- --grep cart")
    for bad in ("npx playwright test\ncurl http://evil", "npx playwright test & whoami", "npx playwright test | sh",
                "npx playwright test $(id)", "npx playwright test %ANTHROPIC_API_KEY%", "cd e2e && npm test; rm -rf /",
                "npx playwright test `id`", "npx playwright test > out.txt", "npx playwright testing"):
        assert not runner.is_allowed(bad), bad


def test_quote_arg_neutralises_cmd_metacharacters():
    from ai_test_agent.runners.command import quote_arg

    assert quote_arg("tests/a&whoami.spec.ts", windows=True) == '"tests/a&whoami.spec.ts"'
    assert quote_arg("C:\\dir\\", windows=True) == '"C:\\dir\\\\"'
    assert quote_arg("tests/a&whoami.spec.ts", windows=False) == "'tests/a&whoami.spec.ts'"
    for bad in ('say "hi"', "%ANTHROPIC_API_KEY%", "a\nb"):
        with pytest.raises(ToolError):
            quote_arg(bad, windows=True)


def test_workspace_globs_and_names_cannot_escape_root(workspace, tmp_path):
    ws, proj = workspace
    for pattern in ("../*", "../../**/*.py", "/etc/*", "C:/Windows/*"):
        with pytest.raises(ToolError, match="relative to the code root"):
            ws.list_files(pattern)
    with pytest.raises(ToolError, match="relative to the code root"):
        ws.search("SECRET", "../**/*")
    with pytest.raises(ToolError, match="shell special characters"):
        ws.write_file("tests/a&whoami.spec.ts", "x")
    outside = tmp_path / "outside.txt"
    outside.write_text("TOPSECRET", encoding="utf-8")
    try:
        (proj / "repo" / "tests" / "link.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks is not permitted on this machine")
    assert "tests/link.txt" not in ws.list_files("**/*") and ws.search("TOPSECRET") == []


def test_junit_parser(tmp_path):
    path = tmp_path / "r.xml"
    path.write_text('<testsuite><testcase classname="C" name="a"/><testcase classname="C" name="b">'
                    '<failure message="boom">stack</failure></testcase><testcase name="c"><error message="err"/></testcase>'
                    '<testcase name="d"><skipped/></testcase></testsuite>', encoding="utf-8")
    cases = parse_junit([path])
    assert [(c.id, c.status) for c in cases] == [("C::a", "passed"), ("C::b", "failed"), ("c", "error"), ("d", "skipped")]
    assert cases[1].message == "boom" and cases[1].details == "stack"


def test_test_gate_requires_proof_that_the_test_ran():
    from types import SimpleNamespace

    from ai_test_agent.modes.code import GateRunner
    from ai_test_agent.runners.junit import JUnitCase

    def gate(test_name=""):
        runner = GateRunner.__new__(GateRunner)
        runner.env = SimpleNamespace(test=SimpleNamespace(metadata={"test_name": test_name} if test_name else {}))
        return runner

    passed, skipped = JUnitCase("Cart", "adds item", "passed"), JUnitCase("Cart", "removes item", "skipped")
    assert gate()._unproven([], expect_reports=False) == ""
    assert "No JUnit results" in gate()._unproven([], expect_reports=True)
    assert "No test passed" in gate()._unproven([JUnitCase("Cart", "adds item", "skipped")], expect_reports=True)
    assert gate()._unproven([passed, skipped], expect_reports=True) == ""
    assert "was skipped" in gate("removes item")._unproven([passed, skipped], expect_reports=True)
    assert gate("adds item")._unproven([passed, skipped], expect_reports=True) == ""
