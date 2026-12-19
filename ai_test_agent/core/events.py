"""Console output, structured JSONL event log and per-test transcripts (all redacted)."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional, TextIO

from ai_test_agent.core.redaction import Redactor
from ai_test_agent.core.util import ensure_dir, iso_now, json_default, truncate


class Console:
    """Thread-safe, redacted console printer. verbosity: 0 quiet, 1 normal, 2 verbose (tool calls)."""

    def __init__(self, verbosity: int = 1, stream: Optional[TextIO] = None, redactor: Optional[Redactor] = None):
        self.verbosity = verbosity
        self.stream = stream or sys.stdout
        self.redactor = redactor or Redactor()
        self._lock = threading.Lock()
        self._local = threading.local()

    def set_prefix(self, prefix: str) -> None:
        """Prefix indented lines written by the calling thread (parallel workers tag output with their test id)."""
        self._local.prefix = prefix

    def _write(self, text: str) -> None:
        prefix = getattr(self._local, "prefix", "")
        if prefix and text.startswith("    "):
            text = "    " + prefix + text[4:]
        text = self.redactor.redact(text)
        with self._lock:
            try:
                self.stream.write(text + "\n")
            except UnicodeEncodeError:
                enc = getattr(self.stream, "encoding", None) or "ascii"
                self.stream.write(text.encode(enc, "replace").decode(enc, "replace") + "\n")
            try:
                self.stream.flush()
            except Exception:
                pass

    def info(self, message: str) -> None:
        if self.verbosity >= 1:
            self._write(message)

    def detail(self, message: str) -> None:
        if self.verbosity >= 2:
            self._write(message)

    def warn(self, message: str) -> None:
        self._write(f"WARNING: {message}")

    def error(self, message: str) -> None:
        self._write(f"ERROR: {message}")

    def always(self, message: str) -> None:
        self._write(message)


class EventLog:
    """Append-only JSONL event stream for dashboards and post-mortems."""

    def __init__(self, path: Optional[Path], redactor: Optional[Redactor] = None):
        self.path = Path(path) if path else None
        self.redactor = redactor or Redactor()
        self._lock = threading.Lock()
        self._fh = None
        if self.path:
            ensure_dir(self.path.parent)
            self._fh = open(self.path, "a", encoding="utf-8")

    def emit(self, event: str, **fields: Any) -> None:
        if not self._fh:
            return
        record = {"ts": iso_now(), "event": event}
        record.update(fields)
        line = json.dumps(self.redactor.redact_obj(record), default=json_default, ensure_ascii=False)
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            if self._fh:
                self._fh.close()
                self._fh = None


def _strip_images(obj: Any) -> Any:
    if isinstance(obj, dict):
        if obj.get("type") == "image":
            data = obj.get("data") or obj.get("source", {}).get("data", "")
            return {"type": "image", "media_type": obj.get("media_type", ""), "bytes_b64": len(data or "")}
        return {k: _strip_images(v) for k, v in obj.items() if not str(k).startswith("_")}
    if isinstance(obj, list):
        return [_strip_images(v) for v in obj]
    return obj


class Transcript:
    """Per-test JSONL transcript of the agent conversation and tool executions."""

    def __init__(self, path: Path, redactor: Redactor, max_field_chars: int = 20000):
        self.path = Path(path)
        ensure_dir(self.path.parent)
        self.redactor = redactor
        self.max_field_chars = max_field_chars
        self._fh = open(self.path, "a", encoding="utf-8")
        self._lock = threading.Lock()

    def record(self, kind: str, payload: Dict[str, Any]) -> None:
        clean = _strip_images(payload)
        text = json.dumps(self.redactor.redact_obj(clean), default=json_default, ensure_ascii=False)
        if len(text) > self.max_field_chars * 4:
            text = json.dumps({"truncated": truncate(text, self.max_field_chars * 4)}, ensure_ascii=False)
        with self._lock:
            if self._fh:
                self._fh.write(json.dumps({"ts": iso_now(), "kind": kind}, ensure_ascii=False)[:-1] + ', "payload": ' + text + "}\n")
                self._fh.flush()

    def close(self) -> None:
        with self._lock:
            if self._fh:
                self._fh.close()
                self._fh = None
