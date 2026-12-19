"""Safe ``{{ expression }}`` templating for test data, with secret references.

Secrets are never rendered into prompts. ``{{persona.password}}`` renders as the
marker ``<<secret:persona.password>>``; tools resolve the marker from the
:class:`SecretVault` at the moment of typing, so the LLM never sees the value.
"""
from __future__ import annotations

import datetime as _dt
import random
import re
import string
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Union

from ai_test_agent.core.redaction import Redactor, looks_secret_key

SECRET_MARKER_RE = re.compile(r"<<secret:([A-Za-z0-9_.\-]+)>>")
_EXPR_RE = re.compile(r"\{\{\s*(.+?)\s*\}\}")
_DATE_RE = re.compile(r"^([+-]\d+)([dwmhy])$")


def secret_marker(name: str) -> str:
    return f"<<secret:{name}>>"


class SecretVault:
    """Named secrets available to tools (typing passwords, TOTP codes) without exposing values."""

    def __init__(self, redactor: Optional[Redactor] = None):
        self._redactor = redactor
        self._values: Dict[str, Union[str, Callable[[], str]]] = {}
        self._lock = threading.Lock()

    def put(self, name: str, value: Union[str, Callable[[], str], None]) -> None:
        if value is None or value == "":
            return
        with self._lock:
            self._values[name] = value
        if self._redactor is not None and isinstance(value, str):
            self._redactor.add(value)

    def has(self, name: str) -> bool:
        return name in self._values

    def names(self) -> List[str]:
        return sorted(self._values)

    def get(self, name: str) -> str:
        if name not in self._values:
            available = ", ".join(self.names()) or "none"
            raise KeyError(f"Unknown secret '{name}'. Available secret names: {available}")
        value = self._values[name]
        resolved = value() if callable(value) else value
        if self._redactor is not None:
            self._redactor.add(resolved)
        return resolved

    def resolve_markers(self, text: str) -> str:
        return SECRET_MARKER_RE.sub(lambda m: self.get(m.group(1)), text or "")

    def child(self) -> "SecretVault":
        vault = SecretVault(self._redactor)
        vault._values = dict(self._values)
        return vault


def _lookup(data: Any, dotted: str) -> Any:
    cur = data
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


class TemplateContext:
    """Per-test rendering context. Generated values are memoised so a test sees consistent data."""

    def __init__(
        self,
        data: Optional[Dict[str, Any]] = None,
        env: Optional[Dict[str, Any]] = None,
        persona: Optional[Dict[str, Any]] = None,
        vault: Optional[SecretVault] = None,
        run_id: str = "",
        test_id: str = "",
        unique_prefix: str = "ATA",
        os_env: Optional[Dict[str, str]] = None,
        redactor: Optional[Redactor] = None,
    ):
        self.data = data or {}
        self.env = env or {}
        self.persona = persona or {}
        self.vault = vault or SecretVault(redactor)
        self.run_id = run_id
        self.test_id = test_id
        self.unique_prefix = unique_prefix or "ATA"
        self.os_env = os_env or {}
        self.redactor = redactor
        self.cache: Dict[str, str] = {}
        self.unresolved: List[str] = []
        self._depth = 0

    # ------------------------------------------------------------------ public
    def render(self, text: Any) -> Any:
        if not isinstance(text, str) or "{{" not in text:
            return text
        return _EXPR_RE.sub(self._sub, text)

    def render_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.render(obj)
        if isinstance(obj, dict):
            return {k: self.render_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.render_obj(v) for v in obj]
        return obj

    def templatize(self, value: str) -> str:
        """Replace generated/data values inside *value* with their template expressions (used by the recorder)."""
        if not isinstance(value, str) or not value:
            return value
        out = value
        for expr, rendered in sorted(self.cache.items(), key=lambda kv: len(kv[1]), reverse=True):
            if len(rendered) >= 4 and rendered in out and not rendered.startswith("<<secret:"):
                out = out.replace(rendered, "{{" + expr + "}}")
        return out

    # ----------------------------------------------------------------- private
    def _sub(self, match: "re.Match[str]") -> str:
        expr = match.group(1).strip()
        if expr in self.cache:
            return self.cache[expr]
        if self._depth > 8:
            return match.group(0)
        self._depth += 1
        try:
            value = self._evaluate(expr)
        except (ValueError, TypeError):
            value = None
        finally:
            self._depth -= 1
        if value is None:
            if expr not in self.unresolved:
                self.unresolved.append(expr)
            return match.group(0)
        value = str(value)
        self.cache[expr] = value
        return value

    def _secret_or_value(self, name: str, value: Any) -> Optional[str]:
        if self.vault.has(name):
            return secret_marker(name)
        if value is None:
            return None
        if isinstance(value, (dict, list)):
            import json

            return json.dumps(value)
        text = str(value)
        if looks_secret_key(name.split(".")[-1]) or (self.redactor is not None and self.redactor.is_secret(text)):
            self.vault.put(name, text)
            return secret_marker(name)
        return self.render(text)

    def _evaluate(self, expr: str) -> Optional[str]:
        head, _, rest = expr.partition(":")
        head = head.strip()
        now = _dt.datetime.now()
        if head == "unique":
            prefix = rest.strip() or self.unique_prefix
            return f"{prefix}-{now:%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
        if head == "random":
            n = int(rest or 8)
            return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(n))
        if head == "random_digits":
            n = int(rest or 6)
            return "".join(random.choice(string.digits) for _ in range(n))
        if head == "randint":
            lo, _, hi = rest.partition(":")
            return str(random.randint(int(lo or 0), int(hi or 100)))
        if head == "uuid":
            return str(uuid.uuid4())
        if head == "timestamp":
            return str(int(time.time()))
        if head == "now":
            return now.strftime(rest) if rest else now.isoformat(timespec="seconds")
        if head == "date":
            offset, _, fmt = rest.partition(":")
            return self._date(offset.strip(), fmt or "%Y-%m-%d")
        if head == "run_id":
            return self.run_id
        if head == "test_id":
            return self.test_id
        if head == "secret":
            name = rest.strip()
            return secret_marker(name) if self.vault.has(name) else None
        if head == "envvar":
            name = rest.strip()
            value = self.os_env.get(name)
            if value is None:
                return None
            if looks_secret_key(name) or (self.redactor is not None and self.redactor.is_secret(value)):
                self.vault.put(f"envvar.{name}", value)
                return secret_marker(f"envvar.{name}")
            return value
        if expr.startswith("persona."):
            field_name = expr[len("persona."):]
            if field_name == "totp":
                return secret_marker("persona.totp") if self.vault.has("persona.totp") else None
            if looks_secret_key(field_name.split(".")[-1]):
                name = f"persona.{field_name}"
                return secret_marker(name) if self.vault.has(name) else None
            return self._secret_or_value(f"persona.{field_name}", _lookup(self.persona, field_name))
        if expr.startswith("env."):
            return self._secret_or_value(expr, _lookup(self.env, expr[len("env."):]))
        if expr.startswith("data."):
            return self._secret_or_value(expr, _lookup(self.data, expr[len("data."):]))
        value = _lookup(self.data, expr)
        if value is not None:
            return self._secret_or_value(f"data.{expr}", value)
        return None

    @staticmethod
    def _date(offset: str, fmt: str) -> str:
        base = _dt.datetime.now()
        if offset:
            m = _DATE_RE.match(offset)
            if not m:
                raise ValueError(f"Invalid date offset '{offset}' (use e.g. +3d, -1w, +2m, +1y, +4h)")
            amount, unit = int(m.group(1)), m.group(2)
            days = {"d": 1, "w": 7, "m": 30, "y": 365}.get(unit)
            base = base + (_dt.timedelta(hours=amount) if unit == "h" else _dt.timedelta(days=amount * days))
        return base.strftime(fmt)
