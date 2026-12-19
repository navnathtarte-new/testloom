"""Execute mode: run manual test cases live (scripted steps -> learned replay -> AI), with verdict review."""
from __future__ import annotations

import traceback
from typing import Any, Dict, List, Optional

from ai_test_agent.agent.loop import AgentLoop, LoopLimits
from ai_test_agent.agent.tools import ToolContext, ToolResult
from ai_test_agent.core.errors import ATAError, AuthenticationError, BrowserError, ConfigError, GuardViolation
from ai_test_agent.core.models import DefectDraft, Status, StepResult, TestCase, TestResult
from ai_test_agent.core.util import iso_now, truncate
from ai_test_agent.learning.replay import ActionRecorder, ReplayEngine, scripted_flow
from ai_test_agent.llm.base import text_block
from ai_test_agent.modes.base import BaseMode, TestEnv, WorkerContext, describe_test, render_steps, split_status


class ExecuteMode(BaseMode):
    name = "execute"

    def __init__(self, run: Any, strategy: Optional[str] = None):
        super().__init__(run)
        self.strategy = strategy or run.options.get("strategy") or str(self.cfg.get("run.strategy") or "auto")
        replay = self.cfg.get("learning.replay", "auto")
        self.replay_mode = "off" if replay is False else ("auto" if replay is True else str(replay))
        if not self.cfg.get("learning.enabled", True):
            self.replay_mode = "off"
        if self.strategy == "replay":
            self.replay_mode = "only"

    # ------------------------------------------------------------------ entry
    def run_test(self, test: TestCase, worker: WorkerContext, attempt: int = 1) -> TestResult:
        try:
            env = self.prepare(test, attempt, worker)
        except (ConfigError, ATAError) as exc:
            result = self.new_result(test)
            return self.error_result(result, Status.ERROR, f"Test setup failed: {exc}", "environment")
        result = env.result
        try:
            try:
                result.notes.append("Authentication: " + self.open_browser(env, worker))
            except AuthenticationError as exc:
                self._mark_all(env, Status.BLOCKED, f"Authentication failed: {exc}", "access")
                return result
            except GuardViolation as exc:
                self._mark_all(env, Status.BLOCKED, f"Start URL blocked: {exc}", "environment")
                return result
            except BrowserError as exc:
                self.error_result(env, Status.ERROR, f"Browser error: {exc}", "environment")
                return result
            self._execute(env, worker)
        except KeyboardInterrupt:
            self.error_result(env, Status.ERROR, "Interrupted", "agent_limit")
            raise
        except Exception as exc:
            (env.test_dir / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            self.error_result(env, Status.ERROR, f"Unexpected error: {type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}")
        finally:
            self.close(env, worker)
        return result

    # --------------------------------------------------------------- helpers
    def _mark_all(self, env: TestEnv, status: str, message: str, category: str) -> None:
        env.result.steps = [StepResult(s.index, s.action, s.expected, status if s.index == 1 else Status.NOT_RUN,
                                       observed=message if s.index == 1 else "Not executed", failure_category=category)
                            for s in env.test.steps]
        shot = self.screenshot(env, "setup-failure", full_page=True)
        if shot and env.result.steps:
            env.result.steps[0].screenshots.append(shot)
        self.error_result(env, status, message, category)

    def _screenshot_policy(self) -> str:
        value = (self.cfg.section("browser").get("record") or {}).get("screenshots", "each_step")
        return "off" if value is False else ("each_step" if value is True else str(value))

    # --------------------------------------------------------------- execute
    def _execute(self, env: TestEnv, worker: WorkerContext) -> None:
        test, result = env.test, env.result
        recorder = ActionRecorder(enabled=self.replay_mode != "off" and bool(test.steps))
        replays = self.run.replays if self.replay_mode != "off" else None
        flow_to_run: Optional[Dict[str, Any]] = None
        source = ""
        previous_flow = replays.load(env.raw) if replays else None
        scripted = scripted_flow(test)
        if scripted:
            flow_to_run, source = scripted, "scripted"
        elif replays is not None and self.replay_mode in ("auto", "only") and self.strategy != "ai":
            ok, why = replays.assess(previous_flow, env.raw, int(self.cfg.get("learning.replay_min_passes", 1)),
                                     bool(self.cfg.get("learning.require_checks", True)))
            if ok or (self.replay_mode == "only" and previous_flow):
                flow_to_run, source = previous_flow, "replay"
            elif self.replay_mode == "only":
                self.error_result(env, Status.ERROR, f"Replay-only run but no usable replay flow: {why}", "test_defect")
                return
            else:
                result.notes.append(f"Replay not used: {why}")

        prior: List[StepResult] = []
        takeover_from, takeover_reason = 1, ""
        if flow_to_run:
            engine = ReplayEngine(env.session, env.resolver, self.action_runner(env, recorder=None, context_texts=lambda: [s.action + " " + s.expected for s in test.steps]),
                                  env.checks, env.tpl, self._screenshot_policy())
            self.console.info(f"    {source}: replaying {len(flow_to_run.get('steps') or [])} recorded step(s) deterministically")
            outcome = engine.run(flow_to_run, test)
            prior = outcome.steps
            for sr in prior:
                sr.screenshots = [self.rel(p) for p in sr.screenshots]
                entry = next((s for s in flow_to_run.get("steps") or [] if int(s.get("index", 0)) == sr.index), None)
                if entry is not None:
                    recorder.preload(sr.index, entry.get("actions") or [], entry.get("checks") or [])
            if outcome.status == "passed" and len(prior) == len(test.steps):
                result.steps = prior
                result.status = Status.PASSED
                result.strategy = source
                result.summary = f"All {len(prior)} steps passed by deterministic {source} (no LLM calls)."
                if source == "replay" and replays:
                    replays.record_outcome(env.raw, Status.PASSED)
                return
            if outcome.status == "drift":
                takeover_from, takeover_reason = outcome.failed_step, outcome.error
                result.notes.append(f"{source.capitalize()} stopped at step {takeover_from}: {outcome.error}")
                if self.replay_mode == "only" or self.strategy == "replay":
                    self._replay_only_failure(env, prior, outcome)
                    if replays:
                        replays.record_outcome(env.raw, Status.FAILED)
                    return
            else:
                takeover_from = len(prior) + 1
            result.strategy = f"{source}+ai"
        self._run_agent(env, recorder, prior, takeover_from, takeover_reason, replays, previous_flow)

    def _replay_only_failure(self, env: TestEnv, prior: List[StepResult], outcome: Any) -> None:
        test, result = env.test, env.result
        shot = self.screenshot(env, f"step-{outcome.failed_step:02d}-replay-failure", full_page=True)
        steps = list(prior)
        for step in test.steps:
            if step.index == outcome.failed_step:
                status = Status.FAILED if outcome.kind == "check" else Status.ERROR
                steps.append(StepResult(step.index, step.action, step.expected, status, observed=outcome.error,
                                        failure_category="product_defect" if outcome.kind == "check" else "test_defect",
                                        url=env.session.current_url(), screenshots=[shot] if shot else [], replayed=True))
            elif step.index > outcome.failed_step:
                steps.append(StepResult(step.index, step.action, step.expected, Status.NOT_RUN, observed="Not executed"))
        result.steps = steps
        result.strategy = "replay"
        if outcome.kind == "check":
            self.error_result(env, Status.FAILED, f"Replay check failed at step {outcome.failed_step}: {outcome.error}", "product_defect")
        else:
            self.error_result(env, Status.ERROR, f"Replay drift at step {outcome.failed_step}: {outcome.error}", "test_defect")

    def _run_agent(self, env: TestEnv, recorder: ActionRecorder, prior: List[StepResult], takeover_from: int,
                   takeover_reason: str, replays: Any, previous_flow: Optional[Dict[str, Any]]) -> None:
        cfg, run, test, result = self.cfg, self.run, env.test, env.result
        try:
            provider = run.provider
        except (ConfigError, ATAError) as exc:
            result.steps = prior + [StepResult(s.index, s.action, s.expected, Status.NOT_RUN, observed="Not executed")
                                    for s in test.steps if s.index >= takeover_from]
            self.error_result(env, Status.ERROR, str(exc), "environment")
            return
        steps_by_index = {s.index: s for s in test.steps}
        results: Dict[int, StepResult] = {s.index: s for s in prior}
        review = cfg.section("agent").get("verdict_review") or {}
        review_on = bool(review.get("enabled", True))
        max_challenges = int(review.get("max_challenges", 3))
        state: Dict[str, Any] = {"challenged_pass": set(), "rechecked": set(), "finish_challenges": 0, "finish": None}
        policy = self._screenshot_policy()
        full_on_failure = bool((cfg.section("browser").get("record") or {}).get("full_page_on_failure", True))

        def pending() -> List[int]:
            return [i for i in sorted(steps_by_index) if i >= takeover_from and (i not in results or results[i].status == Status.NOT_RUN)]

        def context_texts() -> List[str]:
            ids = pending()[:2]
            last = max(results) if results else None
            if last is not None:
                ids.append(last)
            return [f"{steps_by_index[i].action} {steps_by_index[i].expected}" for i in ids if i in steps_by_index] + [test.title]

        ctx = ToolContext(mode="execute", cfg=cfg, test=test, redactor=run.redactor, console=self.console, session=env.session,
                          resolver=env.resolver, checks=env.checks, vault=env.vault, tpl=env.tpl, recorder=recorder,
                          knowledge=run.knowledge, test_dir=env.test_dir)
        ctx.actions = self.action_runner(env, recorder=recorder, context_texts=context_texts)

        def on_report_step(args: Dict[str, Any]) -> ToolResult:
            idx = int(args["step"])
            if idx not in steps_by_index:
                return ToolResult(f"Step {idx} does not exist. Valid steps: {min(steps_by_index)}..{max(steps_by_index)}.", is_error=True)
            if idx < takeover_from:
                return ToolResult(f"Step {idx} was already executed deterministically and passed. Continue with step {takeover_from}.", is_error=True)
            status = str(args["status"])
            observed = str(args.get("observed") or "").strip()
            if not observed:
                return ToolResult("'observed' must describe what the application actually showed.", is_error=True)
            step = steps_by_index[idx]
            checks = ctx.state.pop("checks_since_report", [])
            observations = ctx.state.pop("observations", 0)
            if review_on and status == Status.PASSED and review.get("challenge_unverified_pass", True) and step.expected.strip() \
                    and not checks and observations == 0 and idx not in state["challenged_pass"]:
                state["challenged_pass"].add(idx)
                ctx.state["checks_since_report"] = checks
                return ToolResult(f"Step {idx} was reported passed, but nothing was observed or verified since the previous report. "
                                  f"Verify the expected result ({truncate(step.expected, 200)!r}) with verify or browser_snapshot, then report step {idx} again.",
                                  is_error=True)
            shots = [self.rel(p) for p in ctx.state.pop("screenshots", [])]
            if policy == "each_step" or (policy == "failures" and status in (Status.FAILED, Status.BLOCKED)):
                shot = self.screenshot(env, f"step-{idx:02d}-{status}", full_page=status != Status.PASSED and full_on_failure)
                if shot:
                    shots.append(shot)
            previous = results.get(idx)
            sr = StepResult(idx, step.action, str(args.get("expected") or step.expected), status, observed=observed,
                            notes=str(args.get("notes") or ""), failure_category=str(args.get("failure_category") or ""),
                            confidence=args.get("confidence"), url=env.session.current_url(),
                            screenshots=(previous.screenshots if previous else []) + shots,
                            checks=(previous.checks if previous else []) + checks, rechecked=idx in state["rechecked"],
                            reported_at=iso_now())
            results[idx] = sr
            recorder.on_step_reported(idx)
            self.console.info(f"    step {idx}: {status.upper()} - {truncate(' '.join(observed.split()), 110)}")
            if review_on and status == Status.FAILED and review.get("double_check_failures", True) and idx not in state["rechecked"]:
                state["rechecked"].add(idx)
                return ToolResult(f"Step {idx} is provisionally recorded as FAILED. Before it becomes final, re-check once to rule out "
                                  "timing or a mistake: wait for the expected state, take a fresh snapshot, confirm the element, data "
                                  f"and persona. Then call report_step for step {idx} again with the final verdict.", progress=True)
            remaining = pending()
            tail = f" Next unreported step(s): {', '.join(map(str, remaining[:5]))}." if remaining else " All steps are reported - call finish now."
            return ToolResult(f"Step {idx} recorded as {status}.{tail}", progress=True)

        def on_finish(args: Dict[str, Any]) -> ToolResult:
            remaining = pending()
            if remaining and state["finish_challenges"] < max_challenges:
                state["finish_challenges"] += 1
                return ToolResult(f"Cannot finish yet: step(s) {', '.join(map(str, remaining))} have not been reported. Execute them, "
                                  "or report them blocked/skipped with the reason, then call finish again.", is_error=True)
            state["finish"] = args
            return ToolResult("Finish accepted.", terminal=True, data=args)

        ctx.hooks = {"on_report_step": on_report_step, "on_finish": on_finish}
        system = run.prompts.system("execute")
        parts = [describe_test(test)]
        persona = self.persona_block(env)
        if persona:
            parts.append(persona)
        data = self.data_block(env)
        if data:
            parts.append("Test data (already substituted into the steps):\n" + data)
        parts.append("Steps:\n" + render_steps(test, start_at=takeover_from))
        if takeover_from > 1:
            note = f"Steps 1-{takeover_from - 1} were already executed deterministically and passed (evidence recorded). Start with step {takeover_from}."
            if takeover_reason:
                note += (f" The deterministic run of step {takeover_from} failed: {takeover_reason}. The application may have changed "
                         "(UI drift) or there may be a defect - determine which while executing the step yourself.")
            parts.append(note)
        knowledge = self.knowledge_block(test, env.session.current_url())
        if knowledge:
            parts.append("Known facts about this application (learned in previous runs, reviewed by the team):\n" + knowledge)
        parts.append("Current page:\n" + self.page_block(env))
        parts.append(f"Begin with step {takeover_from}.")

        loop = AgentLoop(provider, run.registry, ctx, LoopLimits.from_config(cfg), run.nudges, env.transcript, self.console,
                         run.budget, run.stop_event, run.steering,
                         progress_summary=lambda: "\n".join(f"- step {i}: {r.status} - {truncate(r.observed, 120)}" for i, r in sorted(results.items()))
                         + f"\nCurrent URL: {env.session.current_url()}",
                         pending_steps=lambda: ", ".join(map(str, pending())) or "none")
        outcome = loop.run(system, [text_block("\n\n".join(parts))])
        result.usage = outcome.usage
        result.tool_calls = outcome.tool_calls
        self._assemble(env, results, state.get("finish") or {}, outcome)
        if result.status == Status.PASSED and recorder.enabled and replays is not None:
            flow = recorder.build_flow(env.raw, env.persona.get("name", ""), self.cfg.env_name)
            try:
                path = replays.save(flow, previous=previous_flow)
            except ATAError as exc:
                result.notes.append(f"Replay flow not saved: {exc}")
            else:
                replays.record_outcome(env.raw, Status.PASSED)
                result.artifacts["replay_flow"] = str(path)
        elif previous_flow is not None and replays is not None and result.status == Status.FAILED:
            replays.record_outcome(env.raw, Status.FAILED)

    def _assemble(self, env: TestEnv, results: Dict[int, StepResult], finish: Dict[str, Any], outcome: Any) -> None:
        test, result = env.test, env.result
        steps = [results.get(s.index) or StepResult(s.index, s.action, s.expected, Status.NOT_RUN, observed="Not executed")
                 for s in test.steps]
        result.steps = steps
        failed, blocked, missing = split_status(steps)
        if failed:
            status = Status.FAILED
        elif outcome.status != "finished" and (missing or not finish):
            status = Status.ERROR
        elif blocked or missing:
            status = Status.BLOCKED
        else:
            status = Status.PASSED
        result.status = status
        first_bad = next((s for s in steps if s.status in (Status.FAILED, Status.BLOCKED)), None)
        result.failure_category = (first_bad.failure_category if first_bad else "") or ("agent_limit" if status == Status.ERROR else "")
        passed = sum(1 for s in steps if s.status == Status.PASSED)
        summary = str(finish.get("summary") or "").strip()
        if status == Status.ERROR:
            result.error = f"Agent did not complete the test ({outcome.status}): {outcome.reason}"
            summary = result.error + (f". {summary}" if summary else "")
            if outcome.status == "llm_error":
                result.failure_category = "environment"
        if not summary:
            summary = f"{passed}/{len(steps)} steps passed" + (f"; failed: {failed}" if failed else "") + (f"; blocked: {blocked}" if blocked else "")
        result.summary = summary
        agent_status = finish.get("status")
        if agent_status and agent_status != status and status in (Status.PASSED, Status.FAILED, Status.BLOCKED):
            result.notes.append(f"Agent reported overall status '{agent_status}' but step verdicts give '{status}' - step verdicts win.")
        for d in finish.get("defects") or []:
            if isinstance(d, dict) and d.get("title"):
                step_no = d.get("step")
                result.defects.append(DefectDraft(
                    title=str(d["title"]), severity=str(d.get("severity") or "major"), test_id=test.id, step_index=step_no,
                    environment=self.cfg.env_name, persona=env.persona.get("name", ""),
                    url=results[step_no].url if step_no in results else "",
                    steps_to_reproduce=list(d.get("steps_to_reproduce") or self._repro(test, step_no)),
                    expected=str(d.get("expected") or ""), actual=str(d.get("actual") or ""),
                    evidence=results[step_no].screenshots if step_no in results else []))
        if self.cfg.get("reporting.defect_drafts", True):
            covered = {d.step_index for d in result.defects}
            for s in steps:
                if s.status == Status.FAILED and s.index not in covered and s.failure_category in ("", "product_defect"):
                    result.defects.append(DefectDraft(
                        title=f"{test.title}: step {s.index} - {truncate(' '.join(s.observed.split()), 90)}",
                        severity="major", test_id=test.id, step_index=s.index, environment=self.cfg.env_name,
                        persona=env.persona.get("name", ""), url=s.url, steps_to_reproduce=self._repro(test, s.index),
                        expected=s.expected, actual=s.observed, evidence=list(s.screenshots)))

    @staticmethod
    def _repro(test: TestCase, upto: Optional[int]) -> List[str]:
        steps = [s for s in test.steps if upto is None or s.index <= upto]
        out = [f"Start at {test.start_url}"] if test.start_url else []
        return out + [s.action for s in steps]
