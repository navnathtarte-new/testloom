"""The 'verify' tool: deterministic, replayable assertions."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ai_test_agent.agent.tools import BROWSER_MODES, REF, TARGET, Tool, ToolContext, ToolResult
from ai_test_agent.browser.checks import CHECKS, ELEMENT_CHECKS, check_summary


def _recording(ctx: ToolContext) -> bool:
    return ctx.recorder is not None and getattr(ctx.recorder, "enabled", False)


def verify(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ctx.require_session()
    check = args["check"]
    descriptor: Optional[Dict[str, Any]] = None
    if _recording(ctx) and check in ELEMENT_CHECKS:
        if check == "count_equals" or (check == "element_hidden" and args.get("target")):
            descriptor = {"primary": dict(args.get("target") or {})}
        else:
            try:
                resolved = ctx.resolver.resolve(ref=args.get("ref"), target=args.get("target"), wait_s=1)
                descriptor = ctx.resolver.descriptor(resolved)
            except Exception:
                descriptor = None
    res = ctx.checks.run(
        check, ref=args.get("ref"), target=args.get("target"), text=str(args.get("text") or ""),
        value=args.get("value"), count=args.get("count"), attribute=str(args.get("attribute") or ""),
        exact=bool(args.get("exact")), timeout_s=float(args.get("timeout_s") or 5),
    )
    res["description"] = str(args.get("description") or "")
    ctx.state.setdefault("checks_since_report", []).append(res)
    if res["passed"] and _recording(ctx):
        record: Dict[str, Any] = {"check": check, "exact": bool(args.get("exact")), "timeout_s": float(args.get("timeout_s") or 5)}
        tpl = ctx.tpl
        for key in ("text", "value", "attribute"):
            if args.get(key) not in (None, ""):
                record[key] = tpl.templatize(str(args[key])) if tpl else str(args[key])
        if args.get("count") is not None:
            record["count"] = int(args["count"])
        if check in ELEMENT_CHECKS:
            if descriptor and descriptor.get("primary"):
                record["target"] = descriptor
                ctx.recorder.add_check(record)
        else:
            if check in ("text_visible", "text_not_visible") and args.get("target"):
                record["target"] = {"primary": dict(args["target"])}
            ctx.recorder.add_check(record)
    label = args.get("description") or ""
    return ToolResult(check_summary(res, label), observation=True)


TOOLS = [
    Tool(
        "verify",
        "Assert an expected result deterministically (auto-retries for up to timeout_s). Use it to confirm every expected "
        "result before reporting a step: the result is objective evidence and makes the test replayable without AI. "
        "Checks: " + "; ".join(f"{k}: {v}" for k, v in CHECKS.items()),
        {
            "properties": {
                "check": {"type": "string", "enum": list(CHECKS)},
                "ref": REF,
                "target": TARGET,
                "text": {"type": "string", "description": "For text_visible / text_not_visible"},
                "value": {"type": "string", "description": "Expected value for *_equals / *_contains / url / title checks"},
                "count": {"type": "integer"},
                "attribute": {"type": "string"},
                "exact": {"type": "boolean", "description": "Case-sensitive exact comparison (default: case-insensitive)"},
                "timeout_s": {"type": "number", "description": "How long to keep retrying (default 5)"},
                "description": {"type": "string", "description": "What this check proves, in test terms"},
            },
            "required": ["check"],
        },
        verify,
        BROWSER_MODES,
        category="verify",
    )
]
