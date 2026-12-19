"""Provider-neutral LLM types.

Canonical message format (Anthropic-style content blocks):
  {"role": "user"|"assistant", "content": [block, ...]}
  block types: text, image, tool_use, tool_result, raw (provider-specific passthrough)
Keys starting with "_" are private metadata and are never sent to a provider.
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ai_test_agent.core.errors import ContextOverflowError, HttpError, LLMAuthError, LLMError
from ai_test_agent.core.http import HttpClient
from ai_test_agent.core.models import Usage
from ai_test_agent.core.redaction import Redactor

_CONTEXT_HINTS = (
    "prompt is too long", "maximum context length", "context_length_exceeded", "context length",
    "too many tokens", "input is too long", "reduce the length",
)


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: Dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    input: Dict[str, Any] = field(default_factory=dict)
    parse_error: str = ""


@dataclass
class LLMResponse:
    content: List[Dict[str, Any]]
    tool_calls: List[ToolCall]
    stop_reason: str  # end_turn | tool_use | max_tokens | refusal | other
    usage: Usage
    model: str = ""
    latency_s: float = 0.0

    @property
    def text(self) -> str:
        return "\n".join(b.get("text", "") for b in self.content if b.get("type") == "text").strip()


def text_block(text: str) -> Dict[str, Any]:
    return {"type": "text", "text": text}


def image_block(media_type: str, data_b64: str) -> Dict[str, Any]:
    return {"type": "image", "media_type": media_type, "data": data_b64}


class LLMProvider(ABC):
    name = "base"
    default_api_key_env = ""
    # Multipliers of the input price used when llm.pricing leaves cache prices unset (conservative where vendors vary).
    cache_read_factor = 1.0
    cache_write_factor = 1.0

    def __init__(self, settings: Dict[str, Any], redactor: Optional[Redactor] = None):
        self.settings = settings
        self.redactor = redactor or Redactor()
        self.model = str(settings.get("model") or "")
        self.max_tokens = int(settings.get("max_tokens") or 4096)
        self.temperature = settings.get("temperature")
        self.vision = bool(settings.get("vision", True))
        self.pricing = settings.get("pricing") or {}
        self.http = HttpClient(
            timeout=float(settings.get("timeout_s") or 180),
            max_retries=int(settings.get("max_retries") if settings.get("max_retries") is not None else 4),
            backoff=float(settings.get("retry_backoff_s") or 2),
            ca_bundle=str(settings.get("ca_bundle") or ""),
            verify_ssl=bool(settings.get("verify_ssl", True)),
            proxy=str(settings.get("proxy") or ""),
            redactor=self.redactor,
        )
        self.api_key = self._resolve_api_key()

    # --------------------------------------------------------------- helpers
    def _resolve_api_key(self) -> str:
        from ai_test_agent.config.loader import env_value

        key = str(self.settings.get("api_key") or "")
        env_name = str(self.settings.get("api_key_env") or self.default_api_key_env or "")
        if not key and env_name:
            key = env_value(env_name) or ""
        if key:
            self.redactor.add(key)
        return key

    def _auth_headers(self, default_header: str, default_scheme: str) -> Dict[str, str]:
        header = str(self.settings.get("auth_header") or default_header)
        scheme = self.settings.get("auth_scheme")
        scheme = default_scheme if scheme in (None, "") and not self.settings.get("auth_header") else (scheme or "")
        if header.lower() == "none" or not self.api_key:
            return {}
        return {header: f"{scheme} {self.api_key}".strip()}

    def _post(self, url: str, body: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        try:
            resp = self.http.request("POST", url, json_body=body, headers=headers)
        except HttpError as exc:
            raise self._map_error(exc) from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError(f"LLM endpoint returned non-JSON response: {resp.text()[:300]}") from exc
        if not isinstance(data, dict):
            raise LLMError("LLM endpoint returned an unexpected payload")
        return data

    def _map_error(self, exc: HttpError) -> LLMError:
        body = (exc.body or "").lower()
        if exc.status in (401, 403):
            return LLMAuthError(
                f"LLM endpoint rejected the credentials (HTTP {exc.status}). Check llm.api_key / llm.api_key_env "
                f"and llm.auth_header. Response: {exc.body[:300]}", status=exc.status)
        if exc.status in (400, 413) and any(h in body for h in _CONTEXT_HINTS):
            return ContextOverflowError(f"Request exceeded the model context window: {exc.body[:300]}", status=exc.status)
        if exc.status == 0:
            return LLMError(str(exc), status=0, retryable=True)
        return LLMError(f"LLM request failed (HTTP {exc.status}): {exc.body[:500]}", status=exc.status,
                        retryable=exc.status >= 500 or exc.status == 429)

    def cost(self, usage: Usage) -> float:
        p = self.pricing
        input_price = float(p.get("input_per_mtok") or 0)

        def cache_price(key: str, factor: float) -> float:
            # Unset cache prices follow the input price: costing cache traffic at $0 would let budgets undercount.
            value = p.get(key)
            return input_price * factor if value is None else float(value or 0)

        total = (
            usage.input_tokens * input_price
            + usage.output_tokens * float(p.get("output_per_mtok") or 0)
            + usage.cache_read_tokens * cache_price("cache_read_per_mtok", self.cache_read_factor)
            + usage.cache_write_tokens * cache_price("cache_write_per_mtok", self.cache_write_factor)
        ) / 1_000_000
        return round(total, 6)

    def _timed(self, fn: Any, *args: Any) -> Any:
        start = time.monotonic()
        result = fn(*args)
        if isinstance(result, LLMResponse):
            result.latency_s = round(time.monotonic() - start, 3)
            result.usage.llm_calls = 1
            result.usage.cost_usd = self.cost(result.usage)
        return result

    # ----------------------------------------------------------------- API
    @abstractmethod
    def _complete(self, system: str, messages: List[Dict[str, Any]], tools: List[ToolSpec], max_tokens: int) -> LLMResponse:
        ...

    def complete(self, system: str, messages: List[Dict[str, Any]], tools: List[ToolSpec],
                 max_tokens: Optional[int] = None) -> LLMResponse:
        return self._timed(self._complete, system, messages, tools, int(max_tokens or self.max_tokens))

    def ping(self) -> str:
        resp = self.complete(
            "You are a connectivity probe. Follow the instruction exactly.",
            [{"role": "user", "content": [text_block("Reply with the single word OK.")]}],
            [],
            max_tokens=16,
        )
        return resp.text or f"(empty reply, stop_reason={resp.stop_reason})"

    def describe(self) -> str:
        return f"{self.name} model={self.model or '-'}"

    def validate(self) -> List[str]:
        problems = []
        if not self.model:
            problems.append("llm.model is not set")
        if not self.api_key and str(self.settings.get("auth_header") or "").lower() != "none":
            env_name = self.settings.get("api_key_env") or self.default_api_key_env
            problems.append(f"No API key: set llm.api_key or the {env_name or 'llm.api_key_env'} environment variable "
                            "(use llm.auth_header: none for unauthenticated local endpoints)")
        return problems


def public_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Strip private ('_'-prefixed) keys from canonical blocks."""
    return [{k: v for k, v in b.items() if not str(k).startswith("_")} for b in blocks]
