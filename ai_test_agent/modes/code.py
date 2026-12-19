"""Code modes: generate (author a new automated test) and heal (fix a failing automated test)."""
from __future__ import annotations

import time
import traceback
from typing import Any, Dict, List, Optional, Tuple

from ai_test_agent.agent.loop import AgentLoop, LoopLimits
from ai_test_agent.agent.tools import ToolContext, ToolResult
from ai_test_agent.core.errors import ATAError, AuthenticationError, BrowserError, ConfigError, GuardViolation
from ai_test_agent.core.models import Status, TestCase, TestResult
from ai_test_agent.core.util import atomic_write_text, slugify, truncate
from ai_test_agent.llm.base import text_block
from ai_test_agent.modes.base import BaseMode, TestEnv, WorkerContext, describe_test, render_steps
from ai_test_agent.modes.workspace import CodeWorkspace, static_problems, weakening_problems
from ai_test_agent.runners.command import CommandRunner
from ai_test_agent.runners.junit import find_reports, parse_junit, summarize

_STATUS_MAP = {
    "product_defect": (Status.FAILED, "product_defect"),
    "test_defect": (Status.FAILED, "test_defect"),
    "environment_issue": (Status.BLOCKED, "environment"),
    "test_data_issue": (Status.BLOCKED, "test_data"),
    "needs_human": (Status.BLOCKED, "other"),
    "not_feasible": (Status.BLOCKED, "other"),
}


class GateRunner:
    def __init__(self, mode: "CodeModeBase", env: TestEnv, workspace: CodeWorkspace, commands: CommandRunner, kind: str):
        self.mode = mode
        self.env = env
        self.ws = workspace
        self.commands = commands
        self.kind = kind
        self.cfg = mode.cfg
        self.iterations = 0
        self.last_report = ""

    def placeholders(self) -> Dict[str, Any]:
        test = self.env.test
        changed = self.ws.changed_files()
        meta = test.metadata or {}
        primary = meta.get("file") or meta.get("target_file") or (changed[0] if changed else "")
        return {"file": primary, "files": changed or ([primary] if primary else []), "test_id": test.id,
                "test_name": meta.get("test_name") or test.title, "classname": meta.get("classname") or ""}

    def run_tests(self, template: str, runs: int = 1) -> Tuple[bool, str]:
        cfg = self.cfg
        globs = cfg.get("code.results.junit_globs") or []
        lines = []
        for i in range(max(1, runs)):
            started = time.time()
            cmd = self.commands.render(template, **self.placeholders())
            res = self.commands.run(cmd)
            reports = find_reports(globs, self.commands.cwd, newer_than=started) if globs else []
            cases = parse_junit(reports) if reports else []
            failing = [c for c in cases if c.status in ("failed", "error")]
            ok = res.ok and not failing and not res.timed_out
            if cases and not failing and res.exit_code != 0:
                ok = False
            why = self._unproven(cases, bool(globs)) if ok else ""
            ok = ok and not why
            label = f"run {i + 1}/{runs}" if runs > 1 else "test run"
            lines.append(f"{label}: {'PASSED' if ok else 'FAILED'} (exit {res.exit_code}{', ' + summarize(cases) if cases else ''})")
            if not ok:
                if why:
                    lines.append(why)
                for case in failing[:5]:
                    lines.append(f"- {case.id}: {case.message}\n{truncate(case.details, 2500, keep_tail=800)}")
                lines.append(truncate(res.summary(), 6000, keep_tail=3000))
                return False, "\n".join(lines)
        return True, "\n".join(lines)

    def _unproven(self, cases: List[Any], expect_reports: bool) -> str:
        """A test gate must prove the test ran and passed: missing results or skipped tests do not count."""
        if not expect_reports:
            return ""
        if not cases:
            return "No JUnit results were produced, so nothing proves the test ran (check code.results.junit_globs)."
        target = str((self.env.test.metadata or {}).get("test_name") or "").strip().lower()
        relevant = [c for c in cases if target and target in f"{c.classname}.{c.name}".lower()] or cases
        skipped = [c for c in relevant if c.status == "skipped"]
        if target and skipped:
            return f"The test under repair was skipped ({skipped[0].name}); skipping a test does not fix it."
        if not any(c.status == "passed" for c in relevant):
            return "No test passed - skipped tests do not count as passing."
        return ""

    def run(self) -> Tuple[bool, str]:
        cfg, env, mode = self.cfg, self.env, self.mode
        self.iterations += 1
        changed = self.ws.changed_files()
        if self.kind == "generate" and not changed:
            return False, "No file was created or changed. Write the test with write_file before calling finish(status='ready')."
        diff = self.ws.diff()
        patch = env.test_dir / "changes.patch"
        atomic_write_text(patch, diff)
        problems: List[str] = []
        gates = cfg.section("code").get("quality_gates") or {}
        if gates.get("anti_weakening", True):
            problems += weakening_problems(diff)
        contents = []
        for rel in changed:
            path = self.ws.root / rel
            if path.is_file():
                contents.append((rel, path.read_text(encoding="utf-8", errors="replace")))
        problems += static_problems(contents, cfg.base_url, mode.run.redactor.values(), gates.get("forbid_patterns") or [],
                                    bool(gates.get("forbid_hardcoded_base_url", True)), bool(gates.get("forbid_secret_values", True)))
        if problems:
            self.last_report = "Quality gate rejected the change:\n- " + "\n- ".join(problems)
            return False, self.last_report
        report = [f"Quality gate: OK ({len(changed)} file(s) changed)"]
        compile_cmd = str(cfg.get("code.commands.compile") or "")
        if compile_cmd:
            res = self.commands.run(self.commands.render(compile_cmd, **self.placeholders()))
            if not res.ok:
                self.last_report = "Compile gate FAILED:\n" + res.summary()
                return False, self.last_report
            report.append(f"Compile gate: OK ({res.duration_s:.0f}s)")
        test_cmd = str(cfg.get("code.commands.test_single" if self.kind == "heal" else "code.commands.test") or
                       cfg.get("code.commands.test") or "")
        if test_cmd:
            runs = int(cfg.get("code.heal.verify_runs", 1)) if self.kind == "heal" else 1
            ok, text = self.run_tests(test_cmd, runs)
            if not ok:
                self.last_report = "\n".join(report) + "\nTest gate FAILED:\n" + text
                return False, self.last_report
            report.append("Test gate: " + text)
        else:
            report.append("Test gate: skipped (code.commands.test not configured)")
        self.last_report = "\n".join(report)
        return True, self.last_report


class CodeModeBase(BaseMode):
    kind = "generate"

    def run_test(self, test: TestCase, worker: WorkerContext, attempt: int = 1) -> TestResult:
        try:
            self._check_config()
            env = self.prepare(test, attempt, worker)
        except (ConfigError, ATAError) as exc:
            return self.error_result(self.new_result(test), Status.ERROR, f"Setup failed: {exc}", "environment")
        result = env.result
        workspace = CodeWorkspace(self.cfg)
        if self.kind == "heal" and self.run.options.get("diagnose_only"):
            workspace.write_globs = []
        commands = CommandRunner(self.cfg, self.run.redactor)
        try:
            self._run(env, worker, workspace, commands)
        except KeyboardInterrupt:
            self.error_result(env, Status.ERROR, "Interrupted", "agent_limit")
            raise
        except Exception as exc:
            (env.test_dir / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            self.error_result(env, Status.ERROR, f"Unexpected error: {type(exc).__name__}: {exc}")
        finally:
            changed = workspace.changed_files()
            if changed:
                result.code_changes.setdefault("files", changed)
                if result.status != Status.PASSED and self.cfg.get("code.revert_on_failure", True):
                    reverted = workspace.revert()
                    result.code_changes["reverted"] = reverted
                    result.notes.append(f"Reverted {len(reverted)} file(s) because the result is {result.status}.")
            self.close(env, worker)
        return result

    def _check_config(self) -> None:
        if not self.cfg.get("code.write_globs") and not (self.kind == "heal" and self.run.options.get("diagnose_only")):
            raise ConfigError("code.write_globs must list the paths the agent may modify (e.g. ['tests/**'])")

    def _open_browser_soft(self, env: TestEnv, worker: WorkerContext) -> str:
        try:
            return "Browser ready: " + self.open_browser(env, worker)
        except (AuthenticationError, BrowserError, GuardViolation) as exc:
            if env.session is not None:
                try:
                    env.session.close(keep_trace=False, keep_video=False)
                except Exception:
                    pass
                env.session = None
            return f"Browser unavailable ({exc}); browser tools will not work in this run."

    def _project_block(self) -> str:
        cfg = self.cfg
        lines = []
        if cfg.get("code.framework") or cfg.get("code.language"):
            lines.append(f"Framework: {cfg.get('code.framework') or '-'} | Language: {cfg.get('code.language') or '-'}")
        lines.append(f"Code root: {cfg.code_root}")
        lines.append("Writable paths: " + (", ".join(cfg.get("code.write_globs") or []) or "none (read-only run)"))
        for key in ("compile", "test", "test_single"):
            if cfg.get(f"code.commands.{key}"):
                lines.append(f"{key} command: {cfg.get(f'code.commands.{key}')}")
        if cfg.get("code.commands.allow"):
            lines.append("Commands you may run: " + "; ".join(cfg.get("code.commands.allow")))
        conventions = str(cfg.get("code.conventions") or "").strip()
        if cfg.get("code.conventions_file"):
            path = cfg.resolve_path(cfg.get("code.conventions_file"))
            if path.is_file():
                conventions = (conventions + "\n" + path.read_text(encoding="utf-8-sig")).strip()
        if conventions:
            lines.append("Project conventions:\n" + conventions)
        return "\n".join(lines)

    def _examples_block(self, workspace: CodeWorkspace, max_files: int = 3, max_lines: int = 160) -> str:
        files: List[str] = []
        for pattern in self.cfg.get("code.examples") or []:
            for rel in workspace.list_files(pattern, limit=20):
                if not rel.startswith("...") and rel not in files:
                    files.append(rel)
        blocks = []
        for rel in files[:max_files]:
            try:
                blocks.append("Example: " + workspace.read_file(rel, 1, max_lines))
            except Exception:
                continue
        if len(files) > max_files:
            blocks.append("More examples: " + ", ".join(files[max_files:max_files + 10]))
        return "\n\n".join(blocks)

    def _loop(self, env: TestEnv, workspace: CodeWorkspace, commands: CommandRunner, first_message: str,
              template_extra: Optional[Dict[str, Any]] = None) -> Tuple[Any, Dict[str, Any], GateRunner]:
        run, cfg = self.run, self.cfg
        gates = GateRunner(self, env, workspace, commands, self.kind)
        max_iter = int(cfg.get("code.max_iterations", 4))
        state: Dict[str, Any] = {"finish": None}
        ctx = ToolContext(mode=self.kind, cfg=cfg, test=env.test, redactor=run.redactor, console=self.console,
                          session=env.session, resolver=env.resolver, checks=env.checks, vault=env.vault, tpl=env.tpl,
                          recorder=None, knowledge=run.knowledge, workspace=workspace, commands=commands, test_dir=env.test_dir)
        if env.session is not None:
            ctx.actions = self.action_runner(env, context_texts=lambda: [env.test.title])

        def on_finish(args: Dict[str, Any]) -> ToolResult:
            status = str(args.get("status") or "")
            if status != "ready":
                state["finish"] = dict(args)
                return ToolResult("Finish accepted.", terminal=True, data=dict(args))
            ok, report = gates.run()
            self.console.info(f"    gates (iteration {gates.iterations}/{max_iter}): {'PASSED' if ok else 'FAILED'}")
            if ok:
                data = dict(args, gates=report, gates_passed=True)
                state["finish"] = data
                return ToolResult("All gates passed. " + report, terminal=True, data=data)
            if gates.iterations >= max_iter:
                data = dict(args, status="gates_failed", gates=report, gates_passed=False)
                state["finish"] = data
                return ToolResult("Gates failed and the iteration limit is reached.", terminal=True, data=data)
            return ToolResult(f"Gates FAILED (iteration {gates.iterations}/{max_iter}). Fix the root cause and call finish(status='ready') again.\n{report}",
                              is_error=True, progress=True)

        ctx.hooks = {"on_finish": on_finish}
        loop = AgentLoop(run.provider, run.registry, ctx, LoopLimits.from_config(cfg), run.nudges, env.transcript, self.console,
                         run.budget, run.stop_event, run.steering,
                         progress_summary=lambda: f"Changed files: {', '.join(workspace.changed_files()) or 'none'}\n"
                                                  f"Last gate report: {truncate(gates.last_report, 1500)}")
        outcome = loop.run(run.prompts.system(self.kind, template_extra), [text_block(first_message)])
        env.result.usage.add(outcome.usage)
        env.result.tool_calls += outcome.tool_calls
        return outcome, state.get("finish") or {}, gates

    def _apply_outcome(self, env: TestEnv, outcome: Any, finish: Dict[str, Any], gates: GateRunner, workspace: CodeWorkspace,
                       success_summary: str) -> None:
        result = env.result
        status = str(finish.get("status") or "")
        result.code_changes.update({"files": workspace.changed_files(), "gates": gates.last_report, "iterations": gates.iterations})
        if (env.test_dir / "changes.patch").exists():
            result.code_changes["patch"] = self.rel(env.test_dir / "changes.patch")
        if finish.get("root_cause"):
            result.notes.append(f"Root cause: {finish['root_cause']}")
        if status == "ready" and finish.get("gates_passed"):
            result.status = Status.PASSED
            result.summary = success_summary + (f" {finish.get('summary')}" if finish.get("summary") else "")
        elif status == "gates_failed":
            self.error_result(env, Status.ERROR, f"The change did not pass the gates after {gates.iterations} iteration(s).", "agent_limit")
        elif status in _STATUS_MAP:
            st, cat = _STATUS_MAP[status]
            self.error_result(env, st, f"{status.replace('_', ' ')}: {finish.get('summary', '')} {finish.get('evidence', '')}".strip(), cat)
        else:
            self.error_result(env, Status.ERROR, f"Agent did not complete ({outcome.status}): {outcome.reason}", "agent_limit")


class GenerateMode(CodeModeBase):
    name = "generate"
    kind = "generate"

    def _target_path(self, test: TestCase) -> str:
        template = str(self.cfg.get("code.test_path_template") or "")
        if not template:
            return ""
        return template.format(id=test.id, slug=slugify(test.id).lower(), title_slug=slugify(test.title, 50).lower(),
                               id_slug=slugify(test.id).replace("-", "_").lower())

    def _run(self, env: TestEnv, worker: WorkerContext, workspace: CodeWorkspace, commands: CommandRunner) -> None:
        test, result, run = env.test, env.result, self.run
        flow = run.replays.load(env.raw) if run.replays else None
        if flow is None and not run.options.get("skip_walkthrough") and test.steps:
            from ai_test_agent.modes.execute import ExecuteMode

            self.console.info("    walkthrough: executing the test live to learn verified locators")
            walker = ExecuteMode(run, strategy="ai")
            walker.dir_suffix = "-walkthrough"
            walk = walker.run_test(env.raw, worker, env.result.attempt)
            result.usage.add(walk.usage)
            result.tool_calls += walk.tool_calls
            result.artifacts["walkthrough"] = f"tests/{slugify(test.id, 80)}-walkthrough"
            if walk.status != Status.PASSED:
                result.steps = walk.steps
                self.error_result(env, walk.status, f"Live walkthrough did not pass ({walk.status}): {walk.summary}. "
                                                    "A test was not generated for behaviour that does not match the expected results.",
                                  walk.failure_category)
                result.defects = walk.defects
                return
            flow = run.replays.load(env.raw) if run.replays else None
        result.notes.append(self._open_browser_soft(env, worker))
        target = self._target_path(test)
        if target:
            test.metadata["target_file"] = target
        parts = [describe_test(test), "Steps:\n" + render_steps(test)]
        if flow:
            parts.append("VERIFIED FLOW (actions and checks proven on the live application; locators are ranked, the first is preferred):\n"
                         + _flow_text(flow))
        parts.append("Target file: " + (target or "choose a path that follows the project conventions (inside the writable paths)"))
        parts.append(self._project_block())
        examples = self._examples_block(workspace)
        if examples:
            parts.append(examples)
        data = self.data_block(env)
        if data:
            parts.append("Test data (use the project's data mechanism, not literals, for anything environment-specific):\n" + data)
        knowledge = self.knowledge_block(test)
        if knowledge:
            parts.append("Known facts about this application:\n" + knowledge)
        parts.append("Write the test, then call finish(status='ready', files=[...]).")
        outcome, finish, gates = self._loop(env, workspace, commands, "\n\n".join(parts))
        self._apply_outcome(env, outcome, finish, gates, workspace, f"Generated {', '.join(workspace.changed_files())}; all gates passed.")


class HealMode(CodeModeBase):
    name = "heal"
    kind = "heal"

    def _run(self, env: TestEnv, worker: WorkerContext, workspace: CodeWorkspace, commands: CommandRunner) -> None:
        cfg, test, result, run = self.cfg, env.test, env.result, self.run
        meta = test.metadata or {}
        template = str(cfg.get("code.commands.test_single") or "")
        gates = GateRunner(self, env, workspace, commands, "heal")
        failure_text = "\n".join(x for x in [meta.get("failure_message", ""), truncate(meta.get("failure_details", ""), 4000, keep_tail=1500),
                                            truncate(meta.get("system_out", ""), 2000, keep_tail=1500)] if x)
        if template and not run.options.get("no_rerun"):
            self.console.info("    reproducing the failure with code.commands.test_single")
            ok, text = gates.run_tests(template, 1)
            if ok:
                reruns = int(cfg.get("code.heal.flaky_reruns", 2))
                ok_all, more = gates.run_tests(template, reruns) if reruns else (True, "")
                if ok_all:
                    result.status = Status.PASSED
                    result.flaky = bool(meta.get("failure_message") or meta.get("failure_details"))
                    result.failure_category = "flaky" if result.flaky else ""
                    result.summary = f"Failure not reproduced: the test passed {1 + reruns} time(s)." + (" Likely flaky." if result.flaky else "")
                    return
                text = more
            failure_text = text + ("\n\nOriginal report:\n" + failure_text if failure_text else "")
        result.notes.append(self._open_browser_soft(env, worker))
        parts = [f"# Failing automated test: {test.id}"]
        if meta.get("file"):
            parts.append(f"Test file: {meta['file']}")
        if meta.get("classname"):
            parts.append(f"Class/suite: {meta['classname']}")
        parts.append("Failure:\n" + (failure_text or "(no failure details available - run the test to see it)"))
        if meta.get("file"):
            try:
                parts.append("Test source:\n" + workspace.read_file(meta["file"], 1, 300))
            except Exception:
                pass
        if test.steps:
            parts.append("Linked manual test steps (intended behaviour):\n" + render_steps(test))
        parts.append(self._project_block())
        knowledge = self.knowledge_block(test)
        if knowledge:
            parts.append("Known facts about this application:\n" + knowledge)
        diagnose = bool(run.options.get("diagnose_only"))
        extra = {"diagnose_only": "\nDIAGNOSE-ONLY RUN: do not modify any file. Reproduce, classify and call finish with test_defect, "
                                  "product_defect, environment_issue or test_data_issue plus evidence and root_cause."} if diagnose else {}
        parts.append("Diagnose the failure (reproduce it live first)." + ("" if diagnose else " Then fix it and call finish(status='ready')."))
        outcome, finish, gates = self._loop(env, workspace, commands, "\n\n".join(parts), extra)
        self._apply_outcome(env, outcome, finish, gates, workspace, "Healed: the test passes again and the quality gate accepted the change.")
        if result.status == Status.PASSED:
            result.failure_category = "test_defect"


def _flow_text(flow: Dict[str, Any]) -> str:
    import json

    lines = []
    for step in flow.get("steps") or []:
        lines.append(f"Step {step.get('index')}: {step.get('action')}")
        for a in step.get("actions") or []:
            target = (a.get("target") or {})
            primary = json.dumps(target.get("primary") or {}, ensure_ascii=False)
            alts = target.get("alternatives") or []
            extra = {k: v for k, v in a.items() if k not in ("target", "action")}
            lines.append(f"  - {a.get('action')} {primary}" + (f" alternatives={json.dumps(alts, ensure_ascii=False)}" if alts else "")
                         + (f" {json.dumps(extra, ensure_ascii=False)}" if extra else ""))
        for c in step.get("checks") or []:
            target = (c.get("target") or {}).get("primary")
            extra = {k: v for k, v in c.items() if k not in ("target", "check", "timeout_s")}
            lines.append(f"  * assert {c.get('check')}" + (f" on {json.dumps(target, ensure_ascii=False)}" if target else "")
                         + (f" {json.dumps(extra, ensure_ascii=False)}" if extra else ""))
    return "\n".join(lines)
