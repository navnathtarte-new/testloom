"""Test doubles. ScriptedProvider replays a queue of tool calls so the full agent stack can be tested offline."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Union

from ai_test_agent.core.models import Usage
from ai_test_agent.llm.base import LLMProvider, LLMResponse, ToolCall, ToolSpec, text_block

Turn = Union[str, List[tuple], Callable[[List[Dict[str, Any]]], Any]]


class ScriptedProvider(LLMProvider):
    """Plugged in via llm.provider: 'tests.fakes:ScriptedProvider'. Configure ScriptedProvider.queue before a run."""

    name = "scripted"
    queue: List[Turn] = []
    calls: List[Dict[str, Any]] = []
    _counter = 0

    def validate(self) -> List[str]:
        return []

    def _complete(self, system: str, messages: List[Dict[str, Any]], tools: List[ToolSpec], max_tokens: int) -> LLMResponse:
        ScriptedProvider.calls.append({"system": system, "messages": messages, "tools": [t.name for t in tools]})
        usage = Usage(input_tokens=100, output_tokens=20)
        if not ScriptedProvider.queue:
            return LLMResponse([text_block("I am done.")], [], "end_turn", usage)
        turn = ScriptedProvider.queue.pop(0)
        if callable(turn):
            turn = turn(messages)
        if isinstance(turn, str):
            return LLMResponse([text_block(turn)], [], "end_turn", usage)
        content, calls = [], []
        for name, args in turn:
            ScriptedProvider._counter += 1
            call_id = f"call_{ScriptedProvider._counter}"
            content.append({"type": "tool_use", "id": call_id, "name": name, "input": args})
            calls.append(ToolCall(call_id, name, args))
        return LLMResponse(content, calls, "tool_use", usage)


def reset(queue: List[Turn]) -> None:
    ScriptedProvider.queue = list(queue)
    ScriptedProvider.calls = []


def tool_results(messages: List[Dict[str, Any]]) -> List[str]:
    """Texts of every tool_result block in a conversation, oldest first."""
    out = []
    for msg in messages:
        for block in msg.get("content") or []:
            if block.get("type") == "tool_result":
                out.append(" ".join(b.get("text", "") for b in block.get("content") or [] if b.get("type") == "text"))
    return out


def all_text(messages: List[Dict[str, Any]]) -> str:
    parts = []
    for msg in messages:
        for block in msg.get("content") or []:
            if block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif block.get("type") == "tool_result":
                parts.extend(b.get("text", "") for b in block.get("content") or [] if b.get("type") == "text")
    return "\n".join(parts)
