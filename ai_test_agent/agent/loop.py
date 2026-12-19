"""The agent loop: one LLM <-> tools conversation per test, with budgets, loop detection,
nudges, context management, steering and a structured terminal contract (the finish tool)."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ai_test_agent.agent.context import ContextManager
from ai_test_agent.agent.nudges import LoopDetector, NudgeLibrary
from ai_test_agent.agent.steering import Steering
from ai_test_agent.agent.tools import Tool, ToolContext, ToolRegistry, ToolResult
from ai_test_agent.core.budget import RunBudget
from ai_test_agent.core.errors import ContextOverflowError, LLMAuthError, LLMError
from ai_test_agent.core.events import Console, Transcript
from ai_test_agent.core.models import Usage
from ai_test_agent.core.util import truncate
from ai_test_agent.llm.base import LLMProvider, image_block, text_block

_REPORT_TOOLS = {"report_step", "report_finding", "finish"}


@dataclass
class LoopLimits:
    max_tool_calls: int = 150
    max_minutes: float = 20
    max_input_tokens: int = 3_000_000
    max_output_tokens: int = 150_000
    max_nudges: int = 6
    max_consecutive_errors: int = 6
    repeat_limit: int = 3
    eval_streak_limit: int = 10
    progress_window: int = 30
    tool_output_max_chars: int = 12000
    snapshot_max_chars: int = 24000
    keep_snapshots: int = 2
    keep_images: int = 1
    compaction_threshold: float = 0.6
    context_window: int = 200000

    @classmethod
    def from_config(cls, cfg: Any, max_minutes: Optional[float] = None) -> "LoopLimits":
        a = cfg.section("agent")
        return cls(
            max_tool_calls=int(a.get("max_tool_calls", 150)),
            max_minutes=float(max_minutes if max_minutes is not None else a.get("max_minutes", 20)),
            max_input_tokens=int(a.get("max_input_tokens", 3_000_000)),
            max_output_tokens=int(a.get("max_output_tokens", 150_000)),
            max_nudges=int(a.get("max_nudges", 6)),
            max_consecutive_errors=int(a.get("max_consecutive_errors", 6)),
            repeat_limit=int(a.get("repeat_limit", 3)),
            eval_streak_limit=int(a.get("eval_streak_limit", 10)),
            progress_window=int(a.get("progress_window", 30)),
            tool_output_max_chars=int(a.get("tool_output_max_chars", 12000)),
            snapshot_max_chars=int(a.get("snapshot_max_chars", 24000)),
            keep_snapshots=int(a.get("keep_snapshots", 2)),
            keep_images=int(a.get("keep_images", 1)),
            compaction_threshold=float(a.get("compaction_threshold", 0.6)),
            context_window=int(cfg.get("llm.context_window", 200000)),
        )


@dataclass
class LoopOutcome:
    status: str  # finished | budget | stalled | llm_error | tool_errors | interrupted
    reason: str = ""
    finish: Dict[str, Any] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    tool_calls: int = 0
    llm_calls: int = 0
    last_text: str = ""


class AgentLoop:
    def __init__(
        self,
        provider: LLMProvider,
        registry: ToolRegistry,
        ctx: ToolContext,
        limits: LoopLimits,
        nudges: NudgeLibrary,
        transcript: Optional[Transcript],
        console: Console,
        run_budget: Optional[RunBudget] = None,
        stop_event: Optional[threading.Event] = None,
        steering: Optional[Steering] = None,
        progress_summary: Optional[Callable[[], str]] = None,
        pending_steps: Optional[Callable[[], str]] = None,
    ):
        self.provider = provider
        self.registry = registry
        self.ctx = ctx
        self.limits = limits
        self.nudges = nudges
        self.transcript = transcript
        self.console = console
        self.run_budget = run_budget
        self.stop_event = stop_event
        self.steering = steering
        self.progress_summary = progress_summary or (lambda: "")
        self.pending_steps = pending_steps or (lambda: "")
        self.context = ContextManager(limits.keep_snapshots, limits.keep_images, limits.context_window, limits.compaction_threshold)
        self.detector = LoopDetector(limits.repeat_limit, limits.max_consecutive_errors, limits.eval_streak_limit, limits.progress_window)
        self.usage = Usage()
        self.tool_calls = 0
        self.llm_calls = 0

    # ---------------------------------------------------------------- helpers
    def _record(self, kind: str, payload: Dict[str, Any]) -> None:
        if self.transcript is not None:
            self.transcript.record(kind, payload)

    def _budget_reason(self, started: float) -> str:
        lim = self.limits
        if self.tool_calls >= lim.max_tool_calls:
            return f"tool-call budget of {lim.max_tool_calls} reached"
        if (time.monotonic() - started) / 60 >= lim.max_minutes:
            return f"time budget of {lim.max_minutes:g} minutes reached"
        if self.usage.input_tokens + self.usage.cache_write_tokens >= lim.max_input_tokens:
            return "input-token budget reached"
        if self.usage.output_tokens >= lim.max_output_tokens:
            return "output-token budget reached"
        if self.run_budget is not None:
            exhausted = self.run_budget.exhausted()
            if exhausted:
                return exhausted
        if self.stop_event is not None and self.stop_event.is_set():
            return "run interrupted by the operator"
        if self.steering is not None and self.steering.consume_stop():
            return "operator requested stop"
        return ""

    def _result_block(self, call_id: str, result: ToolResult) -> Dict[str, Any]:
        redact = self.ctx.redactor.redact
        limit = self.limits.snapshot_max_chars + 3000 if result.kind == "snapshot" else self.limits.tool_output_max_chars
        text = truncate(redact(result.text or ("(error)" if result.is_error else "(done)")), limit, keep_tail=min(2000, limit // 4))
        content: List[Dict[str, Any]] = [text_block(text)]
        for media_type, data in result.images:
            content.append(image_block(media_type, data))
        block: Dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id, "content": content, "is_error": bool(result.is_error)}
        if result.kind == "snapshot":
            first = text.split("\n", 1)[0]
            head = text.split("Updated snapshot:")[0].strip() if "Updated snapshot:" in text else first
            block["_kind"] = "snapshot"
            block["_short"] = truncate(head, 600) + "\n[page snapshot elided - call browser_snapshot for the current page]"
        return block

    @staticmethod
    def _append_user_text(messages: List[Dict[str, Any]], text: str) -> None:
        if messages and messages[-1]["role"] == "user":
            messages[-1]["content"] = list(messages[-1]["content"]) + [text_block(text)]
        else:
            messages.append({"role": "user", "content": [text_block(text)]})

    def _log_tool(self, name: str, args: Dict[str, Any], result: ToolResult) -> None:
        shown = {k: v for k, v in (args or {}).items() if k not in ("content", "new_text", "old_text", "expression")}
        arg_text = truncate(json.dumps(shown, ensure_ascii=False, default=str), 160)
        first = (result.text or "").strip().splitlines()[0] if (result.text or "").strip() else ""
        marker = "!" if result.is_error else "-"
        self.console.detail(f"      {marker} {name} {arg_text} -> {truncate(first, 180)}")

    # -------------------------------------------------------------------- run
    def run(self, system: str, first_user: List[Dict[str, Any]]) -> LoopOutcome:
        ctx = self.ctx
        redact = ctx.redactor.redact
        # Prompts embed test text, page snapshots, JUnit output and source files: mask registered secrets before
        # anything reaches the provider (tool results are masked in _result_block).
        system = redact(system)
        first_user = [dict(b, text=redact(b.get("text") or "")) if b.get("type") == "text" else b for b in first_user]
        tools: List[Tool] = self.registry.for_mode(ctx.mode, ctx.cfg)
        by_name = {t.name: t for t in tools}
        specs = [t.spec() for t in tools]
        tools_chars = len(json.dumps([s.input_schema for s in specs])) + sum(len(s.description) for s in specs)
        messages: List[Dict[str, Any]] = [{"role": "user", "content": list(first_user)}]
        self._record("system", {"text": system, "tools": [t.name for t in tools]})
        self._record("user", {"content": first_user})
        started = time.monotonic()
        nudges_used = 0
        wrapup_reason = ""
        wrapup_turns = 0
        overflow_retries = 0
        last_text = ""

        while True:
            reason = self._budget_reason(started)
            if reason and not wrapup_reason:
                wrapup_reason = reason
                self.console.detail(f"      wrap-up: {reason}")
                self._append_user_text(messages, self.nudges.text("wrapup", ctx.mode, reason=reason))
                specs = [t.spec() for t in tools if t.name in _REPORT_TOOLS]
            elif wrapup_reason and wrapup_turns >= 3:
                status = "interrupted" if "operator" in wrapup_reason or "interrupt" in wrapup_reason else "budget"
                return self._outcome(status, wrapup_reason, last_text=last_text)

            self.context.elide(messages)
            if self.context.needs_compaction(system, messages, tools_chars):
                messages = self.context.compact(system, messages, self.progress_summary(), tools_chars)
                self._record("compaction", {"messages": len(messages)})
            try:
                response = self.provider.complete(system, messages, specs)
            except ContextOverflowError as exc:
                overflow_retries += 1
                if overflow_retries > 2:
                    return self._outcome("llm_error", f"context overflow: {exc}", last_text=last_text)
                self.context.keep_snapshots = 1
                self.context.keep_images = 0
                self.context.elide(messages)
                messages = self.context.compact(system, messages, self.progress_summary(), tools_chars, tail_fraction=0.15)
                continue
            except LLMAuthError as exc:
                return self._outcome("llm_error", str(exc), last_text=last_text)
            except LLMError as exc:
                return self._outcome("llm_error", str(exc), last_text=last_text)

            self.llm_calls += 1
            self.usage.add(response.usage)
            if self.run_budget is not None:
                self.run_budget.add(response.usage)
            if wrapup_reason:
                wrapup_turns += 1
            last_text = response.text or last_text
            self._record("assistant", {"content": response.content, "stop_reason": response.stop_reason,
                                       "usage": response.usage.to_dict(), "latency_s": response.latency_s})
            if response.text:
                self.console.detail("      agent: " + truncate(" ".join(response.text.split()), 220))
            messages.append({"role": "assistant", "content": response.content or [text_block("(no content)")]})

            if not response.tool_calls:
                nudges_used += 1
                if nudges_used > self.limits.max_nudges:
                    return self._outcome("stalled", "the agent repeatedly stopped without calling tools", last_text=last_text)
                key = {"max_tokens": "max_tokens", "refusal": "refusal"}.get(response.stop_reason, "end_turn")
                self._append_user_text(messages, self.nudges.text(key, ctx.mode, steps=self.pending_steps()))
                continue

            results: List[Dict[str, Any]] = []
            notes: List[str] = []
            terminal: Optional[ToolResult] = None
            allowed = {s.name for s in specs}
            for call in response.tool_calls:
                self.tool_calls += 1
                if call.parse_error:
                    result = ToolResult(call.parse_error, is_error=True)
                elif terminal is not None:
                    result = ToolResult("Ignored: finish was already accepted.", is_error=True)
                elif call.name not in by_name or call.name not in allowed:
                    result = ToolResult(f"Tool '{call.name}' is not available now. Available tools: {', '.join(sorted(allowed))}",
                                        is_error=True)
                else:
                    result = self.registry.execute(by_name[call.name], ctx, call.input)
                self._log_tool(call.name, call.input, result)
                if result.observation and not result.is_error:
                    ctx.state["observations"] = ctx.state.get("observations", 0) + 1
                self._record("tool", {"name": call.name, "input": call.input, "is_error": result.is_error,
                                      "output": truncate(result.text or "", 4000), "images": len(result.images)})
                results.append(self._result_block(call.id, result))
                if result.terminal:
                    terminal = result
                for key, count in self.detector.observe(call.name, call.input, result.is_error, result.progress):
                    notes.append(self.nudges.text(key, ctx.mode, count=count, steps=self.pending_steps()))
            if self.steering is not None:
                for guidance in self.steering.poll():
                    guidance = redact(guidance)
                    notes.append("OPERATOR GUIDANCE (highest priority, from the human supervising this run): " + guidance)
                    self._record("steering", {"text": guidance})
            content = results + ([text_block("\n\n".join(dict.fromkeys(notes)))] if notes else [])
            messages.append({"role": "user", "content": content})
            if terminal is not None:
                return self._outcome("finished", "", finish=terminal.data, last_text=last_text)
            if self.detector.abort:
                return self._outcome("tool_errors", f"{self.detector.error_streak} consecutive tool errors", last_text=last_text)

    def _outcome(self, status: str, reason: str, finish: Optional[Dict[str, Any]] = None, last_text: str = "") -> LoopOutcome:
        self._record("outcome", {"status": status, "reason": reason})
        return LoopOutcome(status, reason, finish or {}, self.usage, self.tool_calls, self.llm_calls, last_text)
