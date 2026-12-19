"""Run project commands (compile/test gates and allow-listed agent commands)."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from ai_test_agent.config.loader import Config
from ai_test_agent.core.errors import ToolError
from ai_test_agent.core.redaction import Redactor

# Characters that let POSIX sh or Windows cmd.exe run something other than the allow-listed program,
# or expand environment variables (and with them secrets) into arguments.
_UNSAFE_IN_AGENT_COMMAND = re.compile(r"[;&|<>`$%^\r\n\x00]")
_CMD_ENV_EXPANSION = re.compile(r"%[^%\s]+%")


def quote_arg(value: str, windows: Optional[bool] = None) -> str:
    text = str(value)
    if os.name == "nt" if windows is None else windows:
        # list2cmdline only quotes values with spaces, which leaves cmd.exe metacharacters such as '&' live.
        if '"' in text or "\r" in text or "\n" in text or _CMD_ENV_EXPANSION.search(text):
            raise ToolError(f"Unsafe characters in command argument {text!r}")
        return '"' + re.sub(r"(\\+)$", r"\1\1", text) + '"'
    return shlex.quote(text)


@dataclass
class CommandResult:
    command: str
    exit_code: int
    output: str
    duration_s: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def summary(self) -> str:
        status = "TIMED OUT" if self.timed_out else f"exit code {self.exit_code}"
        return f"$ {self.command}\n[{status}, {self.duration_s:.1f}s]\n{self.output}".rstrip()


class CommandRunner:
    def __init__(self, cfg: Config, redactor: Redactor, cwd: Optional[Path] = None):
        self.cfg = cfg
        self.redactor = redactor
        self.cwd = Path(cwd or cfg.code_root)
        ccfg = cfg.section("code").get("commands") or {}
        self.timeout_s = float(ccfg.get("timeout_s") or 900)
        self.allow = [" ".join(str(a).split()) for a in ccfg.get("allow") or []]
        self.extra_env = {str(k): str(v) for k, v in (ccfg.get("env") or {}).items()}
        self.tail_lines = int(ccfg.get("output_tail_lines") or 150)

    def render(self, template: str, **values: Any) -> str:
        def sub(match: "re.Match[str]") -> str:
            key = match.group(1)
            if key not in values:
                return match.group(0)
            value = values[key]
            if isinstance(value, (list, tuple)):
                return " ".join(quote_arg(v) for v in value)
            return quote_arg(str(value))
        return re.sub(r"\{([a-z_]+)\}", sub, template)

    def run(self, command: str, timeout_s: Optional[float] = None, env: Optional[Dict[str, str]] = None) -> CommandResult:
        timeout = float(timeout_s or self.timeout_s)
        full_env = dict(os.environ)
        full_env.update(self.extra_env)
        full_env.update(env or {})
        start = time.monotonic()
        try:
            proc = subprocess.run(command, shell=True, cwd=str(self.cwd), env=full_env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=timeout)
            output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
            code, timed_out = proc.returncode, False
        except subprocess.TimeoutExpired as exc:
            output = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + "\n[command timed out]"
            code, timed_out = -1, True
        lines = output.strip().splitlines()
        if len(lines) > self.tail_lines:
            lines = [f"... [{len(lines) - self.tail_lines} earlier lines omitted]"] + lines[-self.tail_lines:]
        return CommandResult(self.redactor.redact(command), code, self.redactor.redact("\n".join(lines)),
                             round(time.monotonic() - start, 2), timed_out)

    def is_allowed(self, command: str) -> bool:
        """Allow an exact allow-list entry, or an entry followed by plain arguments (no shell metacharacters)."""
        raw = str(command or "").strip()
        if not raw or any(c in raw for c in "\r\n\x00"):
            return False
        normalized = re.sub(r"[ \t]+", " ", raw)
        for prefix in self.allow:
            if normalized == prefix:
                return True
            if normalized.startswith(prefix + " ") and not _UNSAFE_IN_AGENT_COMMAND.search(normalized[len(prefix):]):
                return True
        return False

    def run_agent_command(self, command: str, timeout_s: Any = None) -> CommandResult:
        if not self.allow:
            raise ToolError("No commands are allow-listed (code.commands.allow)")
        if not self.is_allowed(command):
            raise ToolError("Command not allowed. Allowed command prefixes: " + "; ".join(self.allow)
                            + ". Arguments must not contain shell operators, redirections or variable expansion "
                              "(; & | < > ` $ % ^ or line breaks).")
        timeout = min(float(timeout_s or self.timeout_s), self.timeout_s)
        return self.run(command, timeout_s=timeout)
