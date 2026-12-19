"""Standard-library HTTP client with retries, backoff, Retry-After, proxies and custom CA bundles.

Used by the LLM providers and all test-management connectors so restricted CI
runners need no third-party HTTP packages.
"""
from __future__ import annotations

import email.utils
import http.client
import json
import os
import random
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Optional

from ai_test_agent.core.errors import HttpError
from ai_test_agent.core.redaction import Redactor

DEFAULT_RETRY_STATUSES = (408, 425, 429, 500, 502, 503, 504, 529)


@dataclass
class HttpResponse:
    status: int
    url: str
    headers: Dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.text())


def _ssl_context(ca_bundle: str = "", verify: bool = True) -> ssl.SSLContext:
    cafile = ca_bundle or os.environ.get("ATA_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE") or None
    if cafile and not os.path.exists(cafile):
        cafile = None
    ctx = ssl.create_default_context(cafile=cafile)
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _retry_after_seconds(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except Exception:
        return None


class HttpClient:
    def __init__(
        self,
        *,
        timeout: float = 60,
        max_retries: int = 3,
        backoff: float = 1.5,
        max_backoff: float = 60,
        ca_bundle: str = "",
        verify_ssl: bool = True,
        proxy: str = "",
        user_agent: str = "ai-test-agent/1.0",
        redactor: Optional[Redactor] = None,
        retry_statuses: Iterable[int] = DEFAULT_RETRY_STATUSES,
    ):
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff = backoff
        self.max_backoff = max_backoff
        self.user_agent = user_agent
        self.redactor = redactor or Redactor()
        self.retry_statuses = set(retry_statuses)
        handlers = [urllib.request.HTTPSHandler(context=_ssl_context(ca_bundle, verify_ssl))]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        self._opener = urllib.request.build_opener(*handlers)

    def _sleep_for(self, attempt: int, retry_after: Optional[float]) -> float:
        if retry_after is not None:
            return min(self.max_backoff, retry_after) + random.uniform(0, 0.5)
        return min(self.max_backoff, self.backoff * (2 ** attempt)) + random.uniform(0, 1.0)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        json_body: Any = None,
        data: Optional[bytes] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
        raise_for_status: bool = True,
    ) -> HttpResponse:
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
            url = f"{url}{'&' if '?' in url else '?'}{query}"
        hdrs = {"User-Agent": self.user_agent, "Accept": "application/json"}
        hdrs.update(headers or {})
        body = data
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        max_retries = self.max_retries if retries is None else max(0, retries)
        attempt = 0
        while True:
            req = urllib.request.Request(url, data=body, headers=hdrs, method=method.upper())
            try:
                with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                    result = HttpResponse(resp.status, url, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
            except urllib.error.HTTPError as exc:
                try:
                    payload = exc.read()
                except Exception:
                    payload = b""
                result = HttpResponse(exc.code, url, {k.lower(): v for k, v in (exc.headers or {}).items()}, payload)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
                if attempt < max_retries:
                    time.sleep(self._sleep_for(attempt, None))
                    attempt += 1
                    continue
                reason = getattr(exc, "reason", exc)
                raise HttpError(0, self.redactor.redact(url), message=self.redactor.redact(f"Network error calling {url}: {reason}")) from exc

            if result.status in self.retry_statuses and attempt < max_retries:
                time.sleep(self._sleep_for(attempt, _retry_after_seconds(result.headers.get("retry-after"))))
                attempt += 1
                continue
            if raise_for_status and result.status >= 400:
                raise HttpError(result.status, self.redactor.redact(url), self.redactor.redact(result.text()[:2000]))
            return result

    def get_json(self, url: str, **kwargs: Any) -> Any:
        return self.request("GET", url, **kwargs).json()

    def post_json(self, url: str, payload: Any, **kwargs: Any) -> Any:
        return self.request("POST", url, json_body=payload, **kwargs).json()


def basic_auth_header(user: str, password: str) -> str:
    import base64

    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def multipart_body(fields: Dict[str, str], files: Dict[str, tuple]) -> tuple:
    """Build a multipart/form-data body. files: name -> (filename, bytes, content_type)."""
    boundary = "----ata" + os.urandom(12).hex()
    lines = []
    for name, value in fields.items():
        lines.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    for name, (filename, content, ctype) in files.items():
        lines.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n"
        )
    lines.append(f"--{boundary}--\r\n".encode())
    return b"".join(lines), f"multipart/form-data; boundary={boundary}"
