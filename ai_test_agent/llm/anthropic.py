"""Anthropic Messages API provider (direct API or any compatible gateway/proxy).

Gateway examples (all configuration, no code):
  direct:   base_url https://api.anthropic.com, path /v1/messages, auth_header x-api-key
  bedrock-style proxy: path /<prefix>/model/{model}/messages, model_in_body false,
            anthropic_version "", body_extras {anthropic_version: bedrock-2023-05-31}
  bearer proxy: auth_header Authorization, auth_scheme Bearer
"""
from __future__ import annotations

import copy
import uuid
from typing import Any, Dict, List

from ai_test_agent.core.errors import LLMError
from ai_test_agent.core.models import Usage
from ai_test_agent.llm.base import LLMProvider, LLMResponse, ToolCall, ToolSpec

_STOP_MAP = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
    "guardrail_intervened": "refusal",
    "pause_turn": "end_turn",
}


class AnthropicProvider(LLMProvider):
    name = "anthropic"
    default_api_key_env = "ANTHROPIC_API_KEY"
    cache_read_factor = 0.1     # Anthropic and AWS Bedrock: cache reads cost 10% of input
    cache_write_factor = 1.25   # 5-minute cache writes cost 125% of input

    def __init__(self, settings: Dict[str, Any], redactor: Any = None):
        super().__init__(settings, redactor)
        self.base_url = str(settings.get("base_url") or "https://api.anthropic.com").rstrip("/")
        self.path = str(settings.get("path") or "/v1/messages")
        self.caching = bool(settings.get("prompt_caching", True))

    def url(self) -> str:
        path = self.path.replace("{model}", self.model)
        return f"{self.base_url}{path if path.startswith('/') else '/' + path}"

    def describe(self) -> str:
        return f"anthropic model={self.model} endpoint={self.url()}"

    # ------------------------------------------------------------ conversion
    def _block(self, block: Dict[str, Any]) -> Dict[str, Any]:
        btype = block.get("type")
        if btype == "text":
            return {"type": "text", "text": block.get("text") or " "}
        if btype == "image":
            if not self.vision:
                return {"type": "text", "text": "[image omitted: vision disabled]"}
            return {"type": "image", "source": {"type": "base64", "media_type": block.get("media_type", "image/png"),
                                                "data": block.get("data", "")}}
        if btype == "tool_use":
            return {"type": "tool_use", "id": block["id"], "name": block["name"], "input": block.get("input") or {}}
        if btype == "tool_result":
            content = [self._block(b) for b in block.get("content") or []] or [{"type": "text", "text": "(no output)"}]
            out = {"type": "tool_result", "tool_use_id": block["tool_use_id"], "content": content}
            if block.get("is_error"):
                out["is_error"] = True
            return out
        if btype == "raw" and block.get("provider") == self.name:
            return copy.deepcopy(block.get("block") or {})
        return {"type": "text", "text": str(block.get("text") or "")}

    def _messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = []
        for msg in messages:
            blocks = [self._block(b) for b in msg.get("content") or [] if b.get("type") != "raw" or b.get("provider") == self.name]
            if not blocks:
                blocks = [{"type": "text", "text": " "}]
            out.append({"role": msg["role"], "content": blocks})
        if self.caching and out:
            last = out[-1]["content"][-1]
            last["cache_control"] = {"type": "ephemeral"}
        return out

    def _complete(self, system: str, messages: List[Dict[str, Any]], tools: List[ToolSpec], max_tokens: int) -> LLMResponse:
        body: Dict[str, Any] = {"max_tokens": max_tokens, "messages": self._messages(messages)}
        if self.settings.get("model_in_body", True) and self.model:
            body["model"] = self.model
        if system:
            if self.caching:
                body["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            else:
                body["system"] = system
        if tools:
            tool_defs = [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools]
            if self.caching:
                tool_defs[-1]["cache_control"] = {"type": "ephemeral"}
            body["tools"] = tool_defs
        if self.temperature is not None:
            body["temperature"] = self.temperature
        body.update(copy.deepcopy(self.settings.get("body_extras") or {}))

        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        headers.update(self._auth_headers("x-api-key", ""))
        version = self.settings.get("anthropic_version")
        if version:
            headers["anthropic-version"] = str(version)
        headers.update({str(k): str(v) for k, v in (self.settings.get("extra_headers") or {}).items()})

        data = self._post(self.url(), body, headers)
        if data.get("type") == "error" or ("error" in data and "content" not in data):
            err = data.get("error") or {}
            raise LLMError(f"LLM returned an error: {err.get('message') if isinstance(err, dict) else err}")
        return self._parse(data)

    def _parse(self, data: Dict[str, Any]) -> LLMResponse:
        content: List[Dict[str, Any]] = []
        calls: List[ToolCall] = []
        for block in data.get("content") or []:
            btype = block.get("type")
            if btype == "text":
                content.append({"type": "text", "text": block.get("text", "")})
            elif btype == "tool_use":
                call_id = block.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                content.append({"type": "tool_use", "id": call_id, "name": block.get("name", ""), "input": tool_input})
                calls.append(ToolCall(call_id, block.get("name", ""), tool_input))
            else:
                content.append({"type": "raw", "provider": self.name, "block": block})
        raw_usage = data.get("usage") or {}
        usage = Usage(
            input_tokens=int(raw_usage.get("input_tokens") or 0),
            output_tokens=int(raw_usage.get("output_tokens") or 0),
            cache_read_tokens=int(raw_usage.get("cache_read_input_tokens") or 0),
            cache_write_tokens=int(raw_usage.get("cache_creation_input_tokens") or 0),
        )
        stop = _STOP_MAP.get(str(data.get("stop_reason") or ""), "other")
        if calls and stop != "max_tokens":
            stop = "tool_use"
        return LLMResponse(content, calls, stop, usage, model=str(data.get("model") or self.model))
