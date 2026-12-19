"""Structured reporting tools - the output contract between the agent and the orchestrator."""
from __future__ import annotations

from typing import Any, Dict

from ai_test_agent.agent.tools import CODE_MODES, Tool, ToolContext, ToolResult
from ai_test_agent.core.errors import ToolError
from ai_test_agent.core.models import FAILURE_CATEGORIES, SEVERITIES


def _hook(ctx: ToolContext, name: str, args: Dict[str, Any]) -> ToolResult:
    hook = ctx.hooks.get(name)
    if hook is None:
        raise ToolError(f"This tool is not available in {ctx.mode} mode")
    return hook(args)


def report_step(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    return _hook(ctx, "on_report_step", args)


def finish(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    return _hook(ctx, "on_finish", args)


def report_finding(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    return _hook(ctx, "on_finding", args)


DEFECT = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "severity": {"type": "string", "enum": list(SEVERITIES)},
        "step": {"type": "integer"},
        "expected": {"type": "string"},
        "actual": {"type": "string"},
        "steps_to_reproduce": {"type": "array", "items": {"type": "string"}},
    },
}

TOOLS = [
    Tool(
        "report_step",
        "Record the verdict for ONE test step, right after you have executed and verified it. observed must quote what the "
        "application actually showed (exact text/values), not a paraphrase. A screenshot and the URL are attached automatically. "
        "Use blocked when the step cannot be executed for reasons outside the feature under test (environment, data, access); "
        "skipped only when the test case itself says to skip.",
        {
            "properties": {
                "step": {"type": "integer", "description": "1-based step number"},
                "status": {"type": "string", "enum": ["passed", "failed", "blocked", "skipped"]},
                "observed": {"type": "string", "description": "What actually happened, quoting the UI"},
                "expected": {"type": "string", "description": "The expected result being judged (optional; defaults to the test case)"},
                "failure_category": {"type": "string", "enum": list(FAILURE_CATEGORIES)},
                "confidence": {"type": "number", "description": "0.0-1.0 confidence in this verdict"},
                "notes": {"type": "string"},
            },
            "required": ["step", "status", "observed"],
        },
        report_step,
        ("execute",),
        category="report",
    ),
    Tool(
        "finish",
        "End the test once EVERY step has been reported. status must be consistent with the step verdicts "
        "(failed if any step failed, blocked if any step was blocked and none failed, passed only if all passed). "
        "Add one defect entry per distinct product defect found.",
        {
            "properties": {
                "status": {"type": "string", "enum": ["passed", "failed", "blocked"]},
                "summary": {"type": "string", "description": "2-4 sentence summary of what was tested and the outcome"},
                "defects": {"type": "array", "items": DEFECT},
            },
            "required": ["status", "summary"],
        },
        finish,
        ("execute",),
        category="report",
    ),
    Tool(
        "report_finding",
        "Record one issue found while exploring: a functional bug, UI/UX problem, accessibility issue, console/network error, "
        "data or performance problem. Include exact steps to reproduce and what you observed. A screenshot is attached automatically.",
        {
            "properties": {
                "title": {"type": "string"},
                "severity": {"type": "string", "enum": list(SEVERITIES)},
                "category": {"type": "string", "enum": ["functional", "ui", "usability", "accessibility", "performance",
                                                         "security", "content", "console", "network", "data", "other"]},
                "description": {"type": "string"},
                "expected": {"type": "string"},
                "actual": {"type": "string"},
                "steps_to_reproduce": {"type": "array", "items": {"type": "string"}},
                "confidence": {"type": "number"},
            },
            "required": ["title", "severity", "category", "actual"],
        },
        report_finding,
        ("explore",),
        category="report",
    ),
    Tool(
        "finish",
        "End the exploratory session: summarise what was covered, what was not, and the main risks.",
        {
            "properties": {
                "summary": {"type": "string"},
                "coverage": {"type": "array", "items": {"type": "string"}, "description": "Areas/flows explored"},
                "not_covered": {"type": "array", "items": {"type": "string"}},
                "risks": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["summary"],
        },
        finish,
        ("explore",),
        category="report",
    ),
    Tool(
        "finish",
        "Hand the result back to the orchestrator. status=ready when the code change is complete: the orchestrator then runs "
        "the compile/test gates and returns their output to you if they fail. Use product_defect when the application (not "
        "the test) is wrong, environment_issue / test_data_issue / needs_human / not_feasible with evidence otherwise.",
        {
            "properties": {
                "status": {"type": "string", "enum": ["ready", "product_defect", "test_defect", "environment_issue",
                                                       "test_data_issue", "needs_human", "not_feasible"]},
                "summary": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Files created or changed"},
                "root_cause": {"type": "string", "description": "Heal mode: why the test failed"},
                "evidence": {"type": "string"},
            },
            "required": ["status", "summary"],
        },
        finish,
        CODE_MODES,
        category="report",
    ),
]
