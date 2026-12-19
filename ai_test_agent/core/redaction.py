"""Secret registry and masking applied to every log, transcript, report and tool output."""
from __future__ import annotations

import base64
import re
import threading
import urllib.parse
from typing import Any, Iterable, List, Optional

MASK = "***"

# Generic credential shapes masked even when their exact value is unknown.
_DEFAULT_PATTERNS = [
    r"(?i)(authorization\s*[:=]\s*)(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}",
    r"(?i)(x-api-key\s*[:=]\s*)[A-Za-z0-9._~+/=-]{8,}",
    r"(?i)(api[_-]?key\s*[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9._~+/=-]{12,}",
    r"\bsk-[A-Za-z0-9_-]{20,}\b",
    r"\bsk-ant-[A-Za-z0-9_-]{20,}\b",
    r"(?i)([\"']?pass(?:word|wd)?[\"']?\s*[:=]\s*[\"'])[^\"']{4,}(?=[\"'])",
    r"(?i)([?&]pass(?:word|wd)?=)[^&\s#]{4,}",
    r"(https?://)[^/\s:@]+:[^/\s@]+@",
]


class Redactor:
    """Thread-safe registry of secret values and patterns to mask."""

    def __init__(self, extra_patterns: Optional[Iterable[str]] = None):
        self._lock = threading.Lock()
        self._values: set = set()
        self._ordered: List[str] = []
        self._patterns = [re.compile(p) for p in list(_DEFAULT_PATTERNS) + list(extra_patterns or [])]

    def add(self, value: Any, min_length: int = 4) -> None:
        if value is None:
            return
        text = str(value)
        if len(text) < min_length:
            return
        variants = {text, urllib.parse.quote(text, safe=""), urllib.parse.quote_plus(text)}
        try:
            variants.add(base64.b64encode(text.encode()).decode())
        except Exception:
            pass
        with self._lock:
            changed = False
            for v in variants:
                if v and len(v) >= min_length and v not in self._values:
                    self._values.add(v)
                    changed = True
            if changed:
                self._ordered = sorted(self._values, key=len, reverse=True)

    def add_pattern(self, pattern: str) -> None:
        with self._lock:
            self._patterns.append(re.compile(pattern))

    def is_secret(self, value: Any) -> bool:
        return value is not None and str(value) in self._values

    def values(self, min_length: int = 6) -> List[str]:
        """Registered secret values (used by code quality gates to detect leaked secrets)."""
        with self._lock:
            return [v for v in self._values if len(v) >= min_length]

    def redact(self, text: Any) -> Any:
        if not isinstance(text, str) or not text:
            return text
        out = text
        for secret in self._ordered:
            if secret in out:
                out = out.replace(secret, MASK)
        for pat in self._patterns:
            out = pat.sub(lambda m: (m.group(1) if m.groups() and m.group(1) else "") + MASK, out)
        return out

    def redact_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.redact(obj)
        if isinstance(obj, dict):
            return {k: self.redact_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact_obj(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self.redact_obj(v) for v in obj)
        return obj


SECRET_KEY_RE = re.compile(
    r"(?i)(^|_)(pass(word|wd)?|secret|token|api_?key|pat|credentials?|totp(_secret)?|private_?key|cookie|client_secret|session_?id"
    r"|authorization|subscription_?key|access_?key|bearer)($|_)"
)
_NON_SECRET_SUFFIX = re.compile(
    r"(?i)_(selector|env|header|scheme|param|policy|url|file|path|prefix|attributes?|names?|map|label|field|keywords|patterns)$"
)
# Mappings of HTTP headers: their values are credentials unless the header is a well-known harmless one.
HEADER_CONTAINER_KEYS = {"headers", "extra_headers", "extra_http_headers", "http_headers"}
_BENIGN_HEADERS = {"accept", "accept-language", "accept-encoding", "content-type", "user-agent", "cache-control",
                   "x-requested-with", "origin", "referer", "pragma"}


def looks_secret_key(key: str) -> bool:
    """True when a config/data key or header name suggests it holds a secret value (e.g. password, api_key, X-Api-Key)."""
    k = str(key or "").replace("-", "_")
    return bool(SECRET_KEY_RE.search(k)) and not _NON_SECRET_SUFFIX.search(k)


def secret_header(name: str) -> bool:
    return str(name or "").strip().lower() not in _BENIGN_HEADERS


def register_secret_fields(obj: Any, redactor: Redactor, key: str = "") -> None:
    """Register every non-empty string stored under a secret-looking key or inside an HTTP headers mapping."""
    if isinstance(obj, dict):
        in_headers = key.lower() in HEADER_CONTAINER_KEYS
        for k, v in obj.items():
            if in_headers and isinstance(v, str) and v and secret_header(str(k)):
                redactor.add(v)
                scheme, _, credential = v.partition(" ")
                if credential.strip() and scheme.isalpha():
                    redactor.add(credential.strip())
                continue
            register_secret_fields(v, redactor, str(k))
    elif isinstance(obj, list):
        for v in obj:
            register_secret_fields(v, redactor, key)
    elif isinstance(obj, str) and obj and looks_secret_key(key):
        redactor.add(obj)


# ------------------------------------------------------------- evidence files
_CREDENTIAL_HEADERS = {"cookie", "set-cookie", "authorization", "proxy-authorization"}
_BINARY_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".mp4", ".webm",
                    ".zip", ".pdf", ".wasm")


def _scrub_json(obj: Any, redactor: Redactor) -> Any:
    if isinstance(obj, dict):
        name = obj.get("name")
        if isinstance(name, str) and isinstance(obj.get("value"), str) and (
                name.lower() in _CREDENTIAL_HEADERS or looks_secret_key(name)):
            return dict(obj, value=MASK)
        out = {}
        for k, v in obj.items():
            if k == "cookies" and isinstance(v, list):
                out[k] = [dict(c, value=MASK) if isinstance(c, dict) and "value" in c else c for c in v]
            else:
                out[k] = _scrub_json(v, redactor)
        return out
    if isinstance(obj, list):
        return [_scrub_json(v, redactor) for v in obj]
    if isinstance(obj, str):
        return redactor.redact(obj)
    return obj


def scrub_json_text(text: str, redactor: Redactor) -> str:
    """Mask secrets in a JSON document or JSON-lines text, blanking cookies and credential headers (HAR/trace layout)."""
    import json

    try:
        return json.dumps(_scrub_json(json.loads(text), redactor), ensure_ascii=False)
    except ValueError:
        pass
    lines = []
    for line in text.splitlines():
        try:
            lines.append(json.dumps(_scrub_json(json.loads(line), redactor), ensure_ascii=False) if line.strip() else line)
        except ValueError:
            lines.append(redactor.redact(line))
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def scrub_evidence_file(path: Any, redactor: Redactor) -> None:
    """Rewrite a Playwright trace (.zip) or HAR file in place without typed secrets, cookies or credential headers.

    Traces record call parameters (including filled passwords), DOM snapshots with input values and the network log.
    """
    import os
    import zipfile
    from pathlib import Path

    path = Path(path)
    if not path.is_file():
        return
    if path.suffix.lower() != ".zip":
        text = path.read_text(encoding="utf-8", errors="replace")
        path.write_text(scrub_json_text(text, redactor), encoding="utf-8")
        return
    tmp = path.with_name(path.name + ".scrub")
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info)
            if not info.filename.lower().endswith(_BINARY_SUFFIXES):
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is not None:
                    structured = info.filename.endswith((".trace", ".network", ".har")) or text.lstrip()[:1] in ("{", "[")
                    data = (scrub_json_text(text, redactor) if structured else redactor.redact(text)).encode("utf-8")
            dst.writestr(info, data)
    os.replace(tmp, path)
