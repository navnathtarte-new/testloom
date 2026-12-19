"""The 'remember' tool: durable, reviewable learnings about the application."""
from __future__ import annotations

from typing import Any, Dict

from ai_test_agent.agent.tools import ALL_MODES, Tool, ToolContext, ToolResult
from ai_test_agent.core.errors import ToolError


def remember(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    if ctx.knowledge is None:
        return ToolResult("Learning is disabled for this run; nothing was stored.")
    fact = " ".join(str(args.get("fact") or "").split())
    if len(fact) < 12:
        raise ToolError("A fact must be a complete, specific sentence")
    if ctx.redactor.redact(fact) != fact:
        raise ToolError("Facts must not contain secrets or credentials")
    scope = args.get("scope") or "app"
    created = ctx.knowledge.propose(
        text=fact,
        scope=scope,
        url_contains=str(args.get("url_contains") or ""),
        keywords=[str(k) for k in args.get("keywords") or []],
        test_id=ctx.test.id if scope == "test" else "",
        source=f"agent:{ctx.mode}",
    )
    return ToolResult("Remembered for future runs." if created else "Already known - reinforced the existing fact.")


TOOLS = [
    Tool(
        "remember",
        "Store a durable, reusable fact about the application that would have saved you time (navigation paths, widget "
        "quirks, required preconditions, timing). Facts are reviewed by humans and injected into future runs. Never store "
        "secrets, personal data or one-off observations.",
        {
            "properties": {
                "fact": {"type": "string"},
                "scope": {"type": "string", "enum": ["app", "page", "test"]},
                "url_contains": {"type": "string", "description": "For page facts: URL fragment where it applies"},
                "keywords": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["fact"],
        },
        remember,
        ALL_MODES,
        category="knowledge",
        enabled=lambda cfg: bool(cfg.get("learning.enabled", True)),
    )
]
