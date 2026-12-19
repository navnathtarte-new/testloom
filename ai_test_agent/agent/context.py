"""Context-window management: elide stale page snapshots/screenshots and compact long conversations."""
from __future__ import annotations

import json
from typing import Any, Dict, List

from ai_test_agent.llm.base import text_block

_ELIDED = "[older page snapshot elided to save context - call browser_snapshot for the current page]"


def _block_chars(block: Dict[str, Any]) -> int:
    btype = block.get("type")
    if btype == "text":
        return len(block.get("text") or "")
    if btype == "image":
        return 6000  # ~1.5k tokens per typical screenshot
    if btype == "tool_use":
        return len(json.dumps(block.get("input") or {})) + 50
    if btype == "tool_result":
        return sum(_block_chars(b) for b in block.get("content") or []) + 20
    return len(json.dumps(block, default=str))


def estimate_tokens(system: str, messages: List[Dict[str, Any]], tools_chars: int = 0) -> int:
    chars = len(system or "") + tools_chars
    for msg in messages:
        for block in msg.get("content") or []:
            chars += _block_chars(block)
    return int(chars / 3.5)


class ContextManager:
    def __init__(self, keep_snapshots: int = 2, keep_images: int = 1, context_window: int = 200000, threshold: float = 0.6):
        self.keep_snapshots = max(1, keep_snapshots)
        self.keep_images = max(0, keep_images)
        self.context_window = max(8000, context_window)
        self.threshold = min(0.95, max(0.2, threshold))
        self.compactions = 0

    def elide(self, messages: List[Dict[str, Any]]) -> None:
        """Replace all but the newest snapshots/images with short placeholders (in place)."""
        snaps = 0
        images = 0
        for msg in reversed(messages):
            if msg.get("role") != "user":
                continue
            for block in msg.get("content") or []:
                if block.get("type") != "tool_result":
                    continue
                if block.get("_kind") == "snapshot":
                    snaps += 1
                    if snaps > self.keep_snapshots and not block.get("_elided"):
                        block["content"] = [text_block(block.get("_short") or _ELIDED)]
                        block["_elided"] = True
                        continue
                new_content = []
                changed = False
                for inner in block.get("content") or []:
                    if inner.get("type") == "image":
                        images += 1
                        if images > self.keep_images:
                            new_content.append(text_block("[older screenshot elided]"))
                            changed = True
                            continue
                    new_content.append(inner)
                if changed:
                    block["content"] = new_content

    def needs_compaction(self, system: str, messages: List[Dict[str, Any]], tools_chars: int) -> bool:
        return estimate_tokens(system, messages, tools_chars) > self.context_window * self.threshold

    def compact(self, system: str, messages: List[Dict[str, Any]], progress_summary: str, tools_chars: int,
                tail_fraction: float = 0.3) -> List[Dict[str, Any]]:
        """Keep the first user message (+ progress summary) and the most recent turns that fit the tail budget.

        The kept tail always starts with an assistant message, so tool_use/tool_result pairs stay intact.
        """
        if len(messages) < 4:
            return messages
        budget = int(self.context_window * tail_fraction * 3.5)
        start = None
        used = 0
        for i in range(len(messages) - 1, 0, -1):
            used += sum(_block_chars(b) for b in messages[i].get("content") or [])
            if messages[i].get("role") == "assistant":
                if start is None or used <= budget:
                    start = i
                else:
                    break
        if start is None or start <= 1:
            return messages
        first = messages[0]
        summary = text_block(
            "[Earlier conversation was compacted to fit the context window.]\nProgress so far:\n"
            + (progress_summary or "(no structured progress recorded yet)")
            + "\nContinue from here. Take a browser_snapshot if you need the current page state."
        )
        self.compactions += 1
        return [{"role": "user", "content": list(first.get("content") or []) + [summary]}] + messages[start:]
