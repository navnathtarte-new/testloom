"""Small, dependency-free helpers shared across the agent."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


def utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def iso_now() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def short_id(length: int = 6) -> str:
    return uuid.uuid4().hex[:length]


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def slugify(text: str, max_len: int = 60) -> str:
    norm = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[^A-Za-z0-9._-]+", "-", norm).strip("-._")
    return (norm[:max_len].rstrip("-._") or "item")


def truncate(text: str, limit: int, keep_tail: int = 0) -> str:
    """Truncate *text* to *limit* chars, optionally keeping the last *keep_tail* chars."""
    if text is None:
        return ""
    text = str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    removed = len(text) - limit
    if keep_tail and keep_tail < limit:
        head = limit - keep_tail
        return f"{text[:head]}\n... [{removed} chars truncated] ...\n{text[-keep_tail:]}"
    return f"{text[:limit]}\n... [{removed} chars truncated]"


def ensure_dir(path: Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding=encoding, newline="") as fh:
        fh.write(text)
    os.replace(tmp, path)


def json_default(obj: Any) -> Any:
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if isinstance(obj, (set, tuple)):
        return list(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (_dt.datetime, _dt.date)):
        return obj.isoformat()
    return str(obj)


def json_dumps(obj: Any, indent: Optional[int] = 2) -> str:
    return json.dumps(obj, indent=indent, default=json_default, ensure_ascii=False)


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json_dumps(data) + "\n")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


class FileLock:
    """Cross-process advisory lock based on an exclusively created lock file."""

    def __init__(self, path: Path, timeout: float = 15.0, stale_after: float = 120.0):
        self.path = Path(str(path) + ".lock")
        self.timeout = timeout
        self.stale_after = stale_after
        self._fd: Optional[int] = None

    def __enter__(self) -> "FileLock":
        ensure_dir(self.path.parent)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self._fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.stale_after:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Timed out waiting for lock {self.path}")
                time.sleep(0.05)

    def __exit__(self, *exc: Any) -> None:
        try:
            if self._fd is not None:
                os.close(self._fd)
        finally:
            self._fd = None
            try:
                self.path.unlink()
            except OSError:
                pass


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Return a new dict with *override* recursively merged over *base*."""
    out: Dict[str, Any] = dict(base or {})
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def get_path(data: Dict[str, Any], dotted: str, default: Any = None) -> Any:
    cur: Any = data
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def set_path(data: Dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off", ""):
        return False
    return default


def parse_scalar(text: str) -> Any:
    """Parse a CLI/env override value: JSON/YAML-ish scalars, lists and dicts."""
    stripped = text.strip()
    if stripped == "":
        return ""
    try:
        import yaml

        return yaml.safe_load(stripped)
    except Exception:
        return stripped


def as_list(value: Any) -> List[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [value]


def import_ref(ref: str, kind: str) -> Any:
    """Resolve a 'package.module:Name' plugin reference."""
    import importlib

    from ai_test_agent.core.errors import ConfigError

    module_name, _, attr = str(ref).partition(":")
    if not module_name.strip() or not attr.strip():
        raise ConfigError(f"{kind} '{ref}' must be 'package.module:Name'")
    try:
        return getattr(importlib.import_module(module_name.strip()), attr.strip())
    except (ImportError, AttributeError) as exc:
        raise ConfigError(f"Cannot load {kind} '{ref}': {exc}") from exc


def is_ci() -> bool:
    if any(parse_bool(os.environ.get(k)) for k in ("CI", "GITHUB_ACTIONS", "TF_BUILD", "GITLAB_CI", "BUILDKITE")):
        return True
    return bool(os.environ.get("JENKINS_URL") or os.environ.get("TEAMCITY_VERSION"))


def has_display() -> bool:
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def glob_to_regex(pattern: str) -> "re.Pattern[str]":
    """Translate a glob with ``**`` support into a regex matched against '/'-separated paths."""
    pattern = pattern.replace("\\", "/")
    i, out = 0, []
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pattern.find("]", i)
            if j == -1:
                out.append(re.escape(c))
            else:
                out.append("[" + pattern[i + 1:j].replace("!", "^", 1) + "]")
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE if os.name == "nt" else 0)


def glob_match(rel_path: str, patterns: Iterable[str]) -> bool:
    rel = str(rel_path).replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return any(glob_to_regex(p).match(rel) for p in patterns if p)


def human_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0))
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def ci_metadata() -> Dict[str, str]:
    env = os.environ
    meta: Dict[str, str] = {}
    if env.get("GITHUB_ACTIONS"):
        server = env.get("GITHUB_SERVER_URL", "https://github.com")
        repo = env.get("GITHUB_REPOSITORY", "")
        run_id = env.get("GITHUB_RUN_ID", "")
        meta.update({
            "provider": "github_actions",
            "repository": repo,
            "ref": env.get("GITHUB_REF_NAME", ""),
            "sha": env.get("GITHUB_SHA", ""),
            "run_id": run_id,
            "run_url": f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else "",
            "actor": env.get("GITHUB_ACTOR", ""),
        })
    elif env.get("TF_BUILD"):
        collection = env.get("SYSTEM_COLLECTIONURI", "")
        project = env.get("SYSTEM_TEAMPROJECT", "")
        build_id = env.get("BUILD_BUILDID", "")
        meta.update({
            "provider": "azure_pipelines",
            "repository": env.get("BUILD_REPOSITORY_NAME", ""),
            "ref": env.get("BUILD_SOURCEBRANCHNAME", ""),
            "sha": env.get("BUILD_SOURCEVERSION", ""),
            "run_id": build_id,
            "run_url": f"{collection}{project}/_build/results?buildId={build_id}" if collection and build_id else "",
        })
    elif env.get("GITLAB_CI"):
        meta.update({"provider": "gitlab", "run_id": env.get("CI_PIPELINE_ID", ""), "run_url": env.get("CI_PIPELINE_URL", "")})
    elif env.get("JENKINS_URL"):
        meta.update({"provider": "jenkins", "run_id": env.get("BUILD_NUMBER", ""), "run_url": env.get("BUILD_URL", "")})
    return {k: v for k, v in meta.items() if v}
