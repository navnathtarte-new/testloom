"""Prompt assembly: layered templates (built-in, overridable per project) plus a YAML rule engine."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from ai_test_agent.config.loader import Config
from ai_test_agent.core.errors import ConfigError

TEMPLATES_DIR = Path(__file__).with_name("templates")
BUILTIN_RULES_DIR = Path(__file__).with_name("rules")
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}")
_SEVERITY = {"error": 0, "warning": 1, "info": 2}


class RuleEngine:
    """Discovers YAML rules from the built-in folder and project rule folders (later folders override by id)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.disabled = {str(r) for r in cfg.get("rules.disable") or []}
        self.rules = self._load()

    def _dirs(self) -> List[Path]:
        dirs = [BUILTIN_RULES_DIR]
        for d in self.cfg.get("rules.dirs") or []:
            path = self.cfg.resolve_path(d)
            if path.is_dir():
                dirs.append(path)
        return dirs

    def _load(self) -> List[Dict[str, Any]]:
        by_id: Dict[str, Dict[str, Any]] = {}
        for directory in self._dirs():
            for path in sorted(directory.rglob("*.y*ml")):
                if path.name.startswith("_"):
                    continue
                try:
                    data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
                except yaml.YAMLError as exc:
                    raise ConfigError(f"Invalid rule file {path}: {exc}") from exc
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if not isinstance(item, dict) or not item.get("id") or not item.get("text"):
                        continue
                    item = dict(item)
                    item["_source"] = str(path)
                    by_id[str(item["id"])] = item
        return [r for r in by_id.values() if r.get("enabled", True) and str(r["id"]) not in self.disabled]

    def for_mode(self, mode: str) -> List[Dict[str, Any]]:
        out = []
        for rule in self.rules:
            applies = rule.get("applies_to") or ["any"]
            applies = [applies] if isinstance(applies, str) else applies
            if "any" in applies or mode in applies:
                out.append(rule)
        out.sort(key=lambda r: (_SEVERITY.get(str(r.get("severity", "warning")), 1), str(r["id"])))
        return out

    def render(self, mode: str) -> str:
        rules = self.for_mode(mode)
        if not rules:
            return ""
        parts = ["# Rules"]
        for rule in rules:
            level = "MUST" if rule.get("severity", "warning") == "error" else "SHOULD"
            parts.append(f"## {rule.get('title') or rule['id']} ({level})\n{str(rule['text']).strip()}")
        return "\n\n".join(parts)


class PromptBuilder:
    def __init__(self, cfg: Config, rules: Optional[RuleEngine] = None):
        self.cfg = cfg
        self.rules = rules or RuleEngine(cfg)
        override = cfg.get("prompts.overrides_dir") or ""
        self.override_dir = cfg.resolve_path(override) if override else None

    def template(self, name: str) -> str:
        if self.override_dir is not None:
            candidate = self.override_dir / name
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8-sig")
        path = TEMPLATES_DIR / name
        if not path.is_file():
            raise ConfigError(f"Prompt template not found: {name}")
        return path.read_text(encoding="utf-8-sig")

    @staticmethod
    def render(text: str, values: Dict[str, Any]) -> str:
        rendered = _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), "") or ""), text)
        return re.sub(r"\n{3,}", "\n\n", rendered).strip() + "\n"

    def app_context(self) -> str:
        parts = []
        inline = str(self.cfg.get("prompts.app_context") or "").strip()
        if inline:
            parts.append(inline)
        ref = self.cfg.get("prompts.app_context_file")
        if ref:
            path = self.cfg.resolve_path(ref)
            if not path.is_file():
                raise ConfigError(f"prompts.app_context_file not found: {path}")
            parts.append(path.read_text(encoding="utf-8-sig").strip())
        return ("# Application context (from the project team)\n" + "\n\n".join(parts)) if parts else ""

    def system(self, mode: str, extra: Optional[Dict[str, Any]] = None) -> str:
        template_mode = "execute" if mode == "replay" else mode
        mode_text = self.render(self.template(f"{template_mode}.md"), dict(extra or {}))
        extra_instr = str(self.cfg.get("prompts.extra_instructions") or "").strip()
        values = {
            "project_name": self.cfg.project_name,
            "environment_name": self.cfg.env_name or "default",
            "base_url": self.cfg.base_url or "(not configured)",
            "mode": template_mode,
            "mode_instructions": mode_text,
            "rules": self.rules.render(template_mode),
            "app_context": self.app_context(),
            "extra_instructions": ("# Additional project instructions\n" + extra_instr) if extra_instr else "",
        }
        values.update(extra or {})
        return self.render(self.template("system.md"), values)
