"""Tool infrastructure: specs, mode-scoped registry, argument validation and error mapping."""
from __future__ import annotations

import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ai_test_agent.core.errors import ATAError, GuardViolation, StaleRefError, ToolError
from ai_test_agent.llm.base import ToolSpec

ALL_MODES = ("execute", "explore", "generate", "heal")
BROWSER_MODES = ("execute", "explore", "generate", "heal")
CODE_MODES = ("generate", "heal")

REF = {"type": "string", "description": "Element ref from the latest browser_snapshot, e.g. 'e12'."}
ELEMENT = {"type": "string", "description": "Short human-readable description of the element (used in logs)."}
TARGET = {
    "type": "object",
    "description": "Alternative to 'ref': locate an element by testid, role (+name), label, placeholder, text or CSS/XPath selector.",
    "properties": {
        "testid": {"type": "string"},
        "role": {"type": "string", "description": "ARIA role, e.g. button, link, textbox, checkbox, combobox, tab"},
        "name": {"type": "string", "description": "Accessible name used with role"},
        "label": {"type": "string"},
        "placeholder": {"type": "string"},
        "text": {"type": "string"},
        "selector": {"type": "string", "description": "CSS selector or xpath=... (last resort)"},
        "exact": {"type": "boolean", "description": "Exact (case-sensitive, whole) name/text match"},
        "nth": {"type": "integer", "description": "0-based index when several elements match"},
        "has_text": {"type": "string", "description": "Keep only matches containing this text"},
        "frame": {"type": "string", "description": "Name or URL fragment of an iframe"},
    },
}


@dataclass
class ToolResult:
    text: str
    is_error: bool = False
    images: List[Tuple[str, str]] = field(default_factory=list)  # (media_type, base64)
    kind: str = ""  # "snapshot" marks large page dumps that may be elided later
    terminal: bool = False
    data: Dict[str, Any] = field(default_factory=dict)
    progress: bool = False
    observation: bool = False


@dataclass
class ToolContext:
    """Everything a tool may need. Modes populate the parts relevant to them."""

    mode: str
    cfg: Any
    test: Any
    redactor: Any
    console: Any = None
    session: Any = None
    resolver: Any = None
    actions: Any = None
    checks: Any = None
    vault: Any = None
    tpl: Any = None
    recorder: Any = None
    knowledge: Any = None
    workspace: Any = None
    commands: Any = None
    test_dir: Optional[Path] = None
    state: Dict[str, Any] = field(default_factory=dict)
    hooks: Dict[str, Callable[..., Any]] = field(default_factory=dict)

    def require_session(self) -> Any:
        if self.session is None:
            raise ToolError("No browser session is available in this mode")
        return self.session

    def require_workspace(self) -> Any:
        if self.workspace is None:
            raise ToolError("File tools are not available in this mode")
        return self.workspace


Handler = Callable[[ToolContext, Dict[str, Any]], ToolResult]


@dataclass
class Tool:
    name: str
    description: str
    schema: Dict[str, Any]
    handler: Handler
    modes: Sequence[str] = ALL_MODES
    category: str = "browser"
    enabled: Callable[[Any], bool] = lambda cfg: True

    def spec(self) -> ToolSpec:
        schema = dict(self.schema)
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        return ToolSpec(self.name, self.description, schema)


def _check_type(value: Any, spec: Dict[str, Any]) -> bool:
    t = spec.get("type")
    if t is None:
        return True
    types = t if isinstance(t, list) else [t]
    for typ in types:
        if typ == "string" and isinstance(value, str):
            return True
        if typ == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if typ == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if typ == "boolean" and isinstance(value, bool):
            return True
        if typ == "array" and isinstance(value, list):
            return True
        if typ == "object" and isinstance(value, dict):
            return True
        if typ == "null" and value is None:
            return True
    return False


def coerce_and_validate(schema: Dict[str, Any], args: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Light JSON-schema validation with forgiving coercion of common model mistakes."""
    errors: List[str] = []
    props = schema.get("properties") or {}
    out = dict(args or {})
    for key, spec in props.items():
        if key not in out or out[key] is None:
            continue
        value = out[key]
        typ = spec.get("type")
        if typ == "integer" and isinstance(value, str) and value.strip().lstrip("-").isdigit():
            out[key] = value = int(value)
        elif typ == "number" and isinstance(value, str):
            try:
                out[key] = value = float(value)
            except ValueError:
                pass
        elif typ == "boolean" and isinstance(value, str) and value.lower() in ("true", "false"):
            out[key] = value = value.lower() == "true"
        elif typ == "array" and isinstance(value, str):
            out[key] = value = [value]
        if not _check_type(value, spec):
            errors.append(f"'{key}' must be of type {typ}")
            continue
        if "enum" in spec and value not in spec["enum"]:
            errors.append(f"'{key}' must be one of {spec['enum']}")
    for key in schema.get("required") or []:
        if out.get(key) in (None, ""):
            errors.append(f"missing required argument '{key}'")
    return out, errors


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: List[Tool] = []

    def register(self, tool: Tool) -> None:
        self._tools.append(tool)

    def extend(self, tools: Sequence[Tool]) -> None:
        for tool in tools:
            self.register(tool)

    def for_mode(self, mode: str, cfg: Any) -> List[Tool]:
        chosen: Dict[str, Tool] = {}
        for tool in self._tools:
            if mode not in tool.modes or not tool.enabled(cfg):
                continue
            current = chosen.get(tool.name)
            if current is None or len(tool.modes) < len(current.modes):
                chosen[tool.name] = tool
        return list(chosen.values())

    @staticmethod
    def execute(tool: Tool, ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
        args, problems = coerce_and_validate(tool.spec().input_schema, args or {})
        if problems:
            return ToolResult(f"Invalid arguments for {tool.name}: " + "; ".join(problems), is_error=True)
        try:
            result = tool.handler(ctx, args)
        except GuardViolation as exc:
            return ToolResult(f"BLOCKED BY GUARDRAIL: {exc}", is_error=True)
        except (ToolError, StaleRefError) as exc:
            return ToolResult(str(exc), is_error=True)
        except KeyError as exc:
            return ToolResult(str(exc).strip("'\""), is_error=True)
        except ATAError as exc:
            return ToolResult(f"{type(exc).__name__}: {exc}", is_error=True)
        except Exception as exc:  # Playwright timeouts, unexpected errors
            name = type(exc).__name__
            first = (str(exc).splitlines() or [""])[0]
            if ctx.console is not None:
                ctx.console.detail(f"    tool {tool.name} raised {name}: {first}\n{traceback.format_exc(limit=3)}")
            if "Timeout" in name:
                return ToolResult(f"Timed out: {first}. The element may be hidden, disabled or covered - take a browser_snapshot.", is_error=True)
            return ToolResult(f"{name}: {first}", is_error=True)
        if not isinstance(result, ToolResult):
            result = ToolResult(str(result))
        return result


def build_registry(cfg: Any) -> ToolRegistry:
    """Assemble the built-in tools plus any configured plugin tools."""
    import importlib

    from ai_test_agent.agent.tools import browser_tools, code_tools, knowledge_tools, report_tools, verify_tools

    registry = ToolRegistry()
    registry.extend(browser_tools.TOOLS)
    registry.extend(verify_tools.TOOLS)
    registry.extend(report_tools.TOOLS)
    registry.extend(knowledge_tools.TOOLS)
    registry.extend(code_tools.TOOLS)
    for ref in cfg.get("agent.tool_plugins") or []:
        module_name, _, func_name = str(ref).partition(":")
        if not func_name:
            raise ATAError(f"agent.tool_plugins entry '{ref}' must be 'package.module:function'")
        func = getattr(importlib.import_module(module_name), func_name)
        func(registry)
    return registry
