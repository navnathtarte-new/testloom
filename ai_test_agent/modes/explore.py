"""Explore mode: charter-based, time-boxed exploratory testing with automatic quality monitors."""
from __future__ import annotations

import difflib
import traceback
from typing import Any, Dict, List

from ai_test_agent.agent.loop import AgentLoop, LoopLimits
from ai_test_agent.agent.tools import ToolContext, ToolResult
from ai_test_agent.browser.monitors import Monitor
from ai_test_agent.core.errors import ATAError, AuthenticationError, BrowserError, ConfigError, GuardViolation
from ai_test_agent.core.models import SEVERITY_RANK, DefectDraft, Finding, Status, TestCase, TestResult
from ai_test_agent.core.util import truncate
from ai_test_agent.llm.base import text_block
from ai_test_agent.modes.base import BaseMode, TestEnv, WorkerContext


class ExploreMode(BaseMode):
    name = "explore"

    def run_test(self, test: TestCase, worker: WorkerContext, attempt: int = 1) -> TestResult:
        try:
            env = self.prepare(test, attempt, worker)
        except (ConfigError, ATAError) as exc:
            return self.error_result(self.new_result(test), Status.ERROR, f"Session setup failed: {exc}", "environment")
        result = env.result
        try:
            try:
                result.notes.append("Authentication: " + self.open_browser(env, worker))
            except AuthenticationError as exc:
                return self.error_result(env, Status.BLOCKED, f"Authentication failed: {exc}", "access")
            except (GuardViolation, BrowserError) as exc:
                return self.error_result(env, Status.ERROR, str(exc), "environment")
            self._explore(env)
        except KeyboardInterrupt:
            self.error_result(env, Status.ERROR, "Interrupted", "agent_limit")
            raise
        except Exception as exc:
            (env.test_dir / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            self.error_result(env, Status.ERROR, f"Unexpected error: {type(exc).__name__}: {exc}")
        finally:
            self.close(env, worker)
        return result

    def _explore(self, env: TestEnv) -> None:
        cfg, run, test, result = self.cfg, self.run, env.test, env.result
        provider = run.provider
        monitor = Monitor(env.session, cfg.section("explore").get("monitors") or {})
        monitor.audit_current_page()
        findings: List[Finding] = []
        state: Dict[str, Any] = {"finish": None}

        ctx = ToolContext(mode="explore", cfg=cfg, test=test, redactor=run.redactor, console=self.console, session=env.session,
                          resolver=env.resolver, checks=env.checks, vault=env.vault, tpl=env.tpl, recorder=None,
                          knowledge=run.knowledge, test_dir=env.test_dir)
        mission_text = " ".join([test.title, test.mission, " ".join(test.focus)])
        ctx.actions = self.action_runner(env, context_texts=lambda: [mission_text])

        def on_page() -> None:
            monitor.audit_current_page()

        def on_finding(args: Dict[str, Any]) -> ToolResult:
            title = " ".join(str(args["title"]).split())
            for existing in findings:
                if difflib.SequenceMatcher(None, existing.title.lower(), title.lower()).ratio() > 0.85:
                    return ToolResult(f"Already recorded as {existing.id} ({existing.title!r}); not duplicated.")
            shots = [self.rel(p) for p in ctx.state.pop("screenshots", [])]
            shot = self.screenshot(env, f"finding-{len(findings) + 1:02d}", full_page=True)
            if shot:
                shots.append(shot)
            finding = Finding(
                id=f"F{len(findings) + 1}", title=title, severity=str(args.get("severity") or "minor"),
                category=str(args.get("category") or "functional"), url=env.session.current_url(),
                description=str(args.get("description") or ""), expected=str(args.get("expected") or ""),
                actual=str(args.get("actual") or ""), steps_to_reproduce=[str(s) for s in args.get("steps_to_reproduce") or []],
                screenshots=shots, source="agent", confidence=args.get("confidence"))
            findings.append(finding)
            self.console.info(f"    finding {finding.id} [{finding.severity}] {truncate(title, 100)}")
            return ToolResult(f"Recorded {finding.id}. Continue exploring.", progress=True)

        def on_finish(args: Dict[str, Any]) -> ToolResult:
            state["finish"] = args
            return ToolResult("Session closed.", terminal=True, data=args)

        ctx.hooks = {"on_page": on_page, "on_finding": on_finding, "on_finish": on_finish}
        time_box = float(test.time_box_minutes or cfg.get("explore.time_box_minutes", 15))
        parts = [f"# Charter {test.id}: {test.title}"]
        if test.mission:
            parts.append(f"Mission: {test.mission}")
        if test.focus:
            parts.append("Focus areas / heuristics:\n" + "\n".join(f"- {f}" for f in test.focus))
        if test.description:
            parts.append(test.description)
        if test.preconditions:
            parts.append("Setup / constraints:\n" + "\n".join(f"- {p}" for p in test.preconditions))
        if test.steps:
            parts.append("Suggested tour:\n" + "\n".join(f"{s.index}. {s.action}" + (f" (expect: {s.expected})" if s.expected else "") for s in test.steps))
        parts.append(f"Time box: {time_box:g} minutes.")
        persona = self.persona_block(env)
        if persona:
            parts.append(persona)
        data = self.data_block(env)
        if data:
            parts.append("Test data you may use:\n" + data)
        knowledge = self.knowledge_block(test, env.session.current_url())
        if knowledge:
            parts.append("Known facts about this application:\n" + knowledge)
        parts.append("Current page:\n" + self.page_block(env))
        parts.append("Start exploring.")

        loop = AgentLoop(provider, run.registry, ctx, LoopLimits.from_config(cfg, max_minutes=time_box), run.nudges,
                         env.transcript, self.console, run.budget, run.stop_event, run.steering,
                         progress_summary=lambda: "Findings so far: " + "; ".join(f"{f.id} {f.title}" for f in findings)
                         + f"\nPages visited: {len(set(env.session.visited))}")
        outcome = loop.run(run.prompts.system("explore"), [text_block("\n\n".join(parts))])
        result.usage = outcome.usage
        result.tool_calls = outcome.tool_calls

        monitor.audit_current_page()
        for signal in monitor.collect():
            text = f"{signal['message']}".lower()
            if any(text[:60] in (f.actual + f.title).lower() for f in findings):
                continue
            findings.append(Finding(
                id=f"M{sum(1 for f in findings if f.source == 'monitor') + 1}",
                title=f"{signal['type'].replace('_', ' ').capitalize()}: {truncate(signal['message'], 120)}",
                severity=signal.get("severity", "minor"), category=_monitor_category(signal["type"]), url=signal.get("url", ""),
                actual=signal["message"] + (f" (seen {signal['count']}x)" if signal.get("count", 1) > 1 else ""),
                source="monitor"))
        result.findings = findings
        finish = state.get("finish") or {}
        visited = list(dict.fromkeys(env.session.visited))
        result.artifacts["pages_visited"] = len(visited)
        coverage = finish.get("coverage") or []
        result.notes.extend([f"Covered: {c}" for c in coverage] + [f"Not covered: {c}" for c in finish.get("not_covered") or []]
                            + [f"Risk: {r}" for r in finish.get("risks") or []])
        threshold = str(cfg.get("explore.fail_on_severity") or "major")
        limit = SEVERITY_RANK.get(threshold, 1)
        blocking = [f for f in findings if threshold != "never" and SEVERITY_RANK.get(f.severity, 3) <= limit]
        if outcome.status in ("llm_error", "tool_errors") and not findings:
            self.error_result(env, Status.ERROR, f"Exploration aborted: {outcome.reason}", "environment")
            return
        result.status = Status.FAILED if blocking else Status.PASSED
        result.failure_category = "product_defect" if blocking else ""
        ended = "" if outcome.status == "finished" else f" Session ended: {outcome.reason}."
        result.summary = (str(finish.get("summary") or "").strip() or
                          f"Explored {len(visited)} page(s); {len(findings)} finding(s), {len(blocking)} at or above '{threshold}'.") + ended
        for f in findings:
            if f.source == "agent" and SEVERITY_RANK.get(f.severity, 3) <= limit:
                result.defects.append(DefectDraft(title=f.title, severity=f.severity, test_id=test.id, environment=cfg.env_name,
                                                  persona=env.persona.get("name", ""), url=f.url, steps_to_reproduce=f.steps_to_reproduce,
                                                  expected=f.expected, actual=f.actual, evidence=f.screenshots))


def _monitor_category(kind: str) -> str:
    return {"console_error": "console", "page_error": "console", "http_error": "network", "request_failed": "network",
            "broken_image": "ui", "accessibility": "accessibility"}.get(kind, "other")
