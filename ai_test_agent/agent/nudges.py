"""Nudge library and loop/stall detectors for the agent loop."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from ai_test_agent.config.loader import Config

_BUILTIN = Path(__file__).with_name("templates") / "nudges.yaml"
_PROGRESS_TOOLS = {"report_step", "report_finding", "write_file", "edit_file", "finish"}


class _SafeFormat(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class NudgeLibrary:
    def __init__(self, cfg: Optional[Config] = None):
        self.entries: Dict[str, str] = {}
        self._load(_BUILTIN)
        if cfg is not None:
            override = cfg.get("prompts.overrides_dir")
            if override:
                path = cfg.resolve_path(override) / "nudges.yaml"
                if path.is_file():
                    self._load(path)

    def _load(self, path: Path) -> None:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        for key, value in (data.get("nudges") or {}).items():
            self.entries[str(key)] = str(value)

    def text(self, key: str, mode: str, **values: Any) -> str:
        template = self.entries.get(f"{key}_{mode}") or self.entries.get(key) or key
        return template.format_map(_SafeFormat({k: v for k, v in values.items()}))


class LoopDetector:
    """Watches tool calls for repetition, error streaks, evaluate loops and lack of progress."""

    def __init__(self, repeat_limit: int = 3, max_errors: int = 6, eval_limit: int = 10, progress_window: int = 30):
        self.repeat_limit = max(2, repeat_limit)
        self.max_errors = max(2, max_errors)
        self.eval_limit = max(2, eval_limit)
        self.progress_window = max(5, progress_window)
        self._last_sig = ""
        self._repeat = 0
        self.error_streak = 0
        self._eval_streak = 0
        self._since_progress = 0
        self.abort = False

    def observe(self, name: str, args: Dict[str, Any], is_error: bool, progress: bool) -> List[Tuple[str, int]]:
        fired: List[Tuple[str, int]] = []
        sig = name + json.dumps(args or {}, sort_keys=True, default=str)
        self._repeat = self._repeat + 1 if sig == self._last_sig else 1
        self._last_sig = sig
        if self._repeat >= self.repeat_limit and name not in ("browser_wait_for",):
            fired.append(("repeat", self._repeat))
            self._repeat = 0
        self.error_streak = self.error_streak + 1 if is_error else 0
        if self.error_streak and self.error_streak % self.max_errors == 0:
            fired.append(("errors", self.error_streak))
        if self.error_streak >= self.max_errors * 2:
            self.abort = True
        self._eval_streak = self._eval_streak + 1 if name == "browser_evaluate" else 0
        if self._eval_streak >= self.eval_limit:
            fired.append(("eval_streak", self._eval_streak))
            self._eval_streak = 0
        if progress or (name in _PROGRESS_TOOLS and not is_error):
            self._since_progress = 0
        else:
            self._since_progress += 1
            if self._since_progress >= self.progress_window:
                fired.append(("no_progress", self._since_progress))
                self._since_progress = 0
        return fired
