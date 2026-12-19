"""File and command tools for the code modes (generate / heal). All access is sandboxed by CodeWorkspace."""
from __future__ import annotations

from typing import Any, Dict

from ai_test_agent.agent.tools import CODE_MODES, Tool, ToolContext, ToolResult
from ai_test_agent.core.errors import ToolError


def list_files(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ws = ctx.require_workspace()
    files = ws.list_files(str(args.get("pattern") or "**/*"), int(args.get("limit") or 200))
    return ToolResult("\n".join(files) if files else "No matching files.")


def read_file(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ws = ctx.require_workspace()
    return ToolResult(ws.read_file(str(args["path"]), int(args.get("offset") or 1), int(args.get("limit") or 400)))


def search_files(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ws = ctx.require_workspace()
    hits = ws.search(str(args["regex"]), str(args.get("glob") or "**/*"), int(args.get("max_results") or 60))
    return ToolResult("\n".join(hits) if hits else "No matches.")


def write_file(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ws = ctx.require_workspace()
    msg = ws.write_file(str(args["path"]), str(args.get("content") or ""), overwrite=bool(args.get("overwrite")))
    return ToolResult(msg, progress=True)


def edit_file(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ws = ctx.require_workspace()
    msg = ws.edit_file(str(args["path"]), str(args["old_text"]), str(args.get("new_text") or ""), bool(args.get("replace_all")))
    return ToolResult(msg, progress=True)


def run_command(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    if ctx.commands is None:
        raise ToolError("Command execution is not available in this mode")
    result = ctx.commands.run_agent_command(str(args["command"]), timeout_s=args.get("timeout_s"))
    return ToolResult(result.summary(), is_error=not result.ok)


TOOLS = [
    Tool("list_files", "List repository files matching a glob (relative to the code root), e.g. 'tests/**/*.spec.ts'.",
         {"properties": {"pattern": {"type": "string"}, "limit": {"type": "integer"}}}, list_files, CODE_MODES, category="file"),
    Tool("read_file",
         "Read a text file with line numbers (format 'N<TAB>text'; the numbers are not part of the file). "
         "Use offset (1-based line) and limit for large files.",
         {"properties": {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["path"]},
         read_file, CODE_MODES, category="file"),
    Tool("search_files", "Search file contents with a regular expression; returns path:line: text matches.",
         {"properties": {"regex": {"type": "string"}, "glob": {"type": "string"}, "max_results": {"type": "integer"}},
          "required": ["regex"]},
         search_files, CODE_MODES, category="file"),
    Tool("write_file",
         "Create a file (only inside the configured writable paths). Set overwrite=true to replace an existing file entirely.",
         {"properties": {"path": {"type": "string"}, "content": {"type": "string"}, "overwrite": {"type": "boolean"}},
          "required": ["path", "content"]},
         write_file, CODE_MODES, category="file"),
    Tool("edit_file",
         "Replace an exact text fragment in a file (must match exactly once unless replace_all=true). Line endings and BOM "
         "are preserved automatically. Include enough surrounding lines to make old_text unique.",
         {"properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"},
                         "replace_all": {"type": "boolean"}}, "required": ["path", "old_text"]},
         edit_file, CODE_MODES, category="file"),
    Tool("run_command",
         "Run an allow-listed command in the code root (e.g. a compile or a single test). Output is truncated. "
         "You do not need to run the final gates - the orchestrator does that after finish(status=ready).",
         {"properties": {"command": {"type": "string"}, "timeout_s": {"type": "integer"}}, "required": ["command"]},
         run_command, CODE_MODES, category="command",
         enabled=lambda cfg: bool(cfg.get("code.commands.allow"))),
]
