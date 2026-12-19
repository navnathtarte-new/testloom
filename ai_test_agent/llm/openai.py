"""OpenAI Chat Completions provider: OpenAI, Azure OpenAI and any OpenAI-compatible server
(Ollama, vLLM, LM Studio, LiteLLM proxy, ...)."""
from __future__ import annotations

import copy
import json
import uuid
from typing import Any, Dict, List

from ai_test_agent.core.errors import LLMError
from ai_test_agent.core.models import Usage
from ai_test_agent.llm.base import LLMProvider, LLMResponse, ToolCall, ToolSpec

_FINISH_MAP = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}


class OpenAIProvider(LLMProvider):
    name = "openai"
    default_api_key_env = "OPENAI_API_KEY"
    cache_read_factor = 0.5     # cached input is 50% of input on older models and cheaper on newer ones
    cache_write_factor = 1.0    # no cache-write surcharge (and none reported)

    def __init__(self, settings: Dict[str, Any], redactor: Any = None, azure: bool = False):
        self.azure = azure
        if azure:
            self.name = "azure_openai"
            self.default_api_key_env = "AZURE_OPENAI_API_KEY"
        super().__init__(settings, redactor)
        default_base = "" if azure else "https://api.openai.com/v1"
        self.base_url = str(settings.get("base_url") or default_base).rstrip("/")
        self.deployment = str(settings.get("deployment") or self.model)
        default_path = "/openai/deployments/{deployment}/chat/completions" if azure else "/chat/completions"
        self.path = str(settings.get("path") or default_path)

    def url(self) -> str:
        path = self.path.replace("{deployment}", self.deployment).replace("{model}", self.model)
        url = f"{self.base_url}{path if path.startswith('/') else '/' + path}"
        if self.azure and "api-version=" not in url:
            version = self.settings.get("api_version") or "2024-10-21"
            url += f"{'&' if '?' in url else '?'}api-version={version}"
        return url

    def describe(self) -> str:
        return f"{self.name} model={self.model or self.deployment} endpoint={self.url()}"

    def validate(self) -> List[str]:
        problems = super().validate()
        if self.azure:
            problems = [p for p in problems if not p.startswith("llm.model")]
            if not self.base_url:
                problems.append("llm.base_url must be the Azure OpenAI endpoint, e.g. https://<resource>.openai.azure.com")
            if not self.deployment:
                problems.append("llm.deployment (or llm.model) must name the Azure OpenAI deployment")
        return problems

    # ------------------------------------------------------------ conversion
    def _image_part(self, block: Dict[str, Any]) -> Dict[str, Any]:
        return {"type": "image_url", "image_url": {"url": f"data:{block.get('media_type', 'image/png')};base64,{block.get('data', '')}"}}

    def _messages(self, system: str, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if system:
            out.append({"role": "system", "content": system})
        for msg in messages:
            blocks = msg.get("content") or []
            if msg["role"] == "assistant":
                text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
                calls = [b for b in blocks if b.get("type") == "tool_use"]
                item: Dict[str, Any] = {"role": "assistant", "content": text or None}
                if calls:
                    item["tool_calls"] = [{
                        "id": c["id"], "type": "function",
                        "function": {"name": c["name"], "arguments": json.dumps(c.get("input") or {})},
                    } for c in calls]
                if item["content"] is None and not calls:
                    item["content"] = " "
                out.append(item)
                continue
            pending_images: List[Dict[str, Any]] = []
            parts: List[Dict[str, Any]] = []
            for b in blocks:
                btype = b.get("type")
                if btype == "tool_result":
                    texts = []
                    for inner in b.get("content") or []:
                        if inner.get("type") == "text":
                            texts.append(inner.get("text", ""))
                        elif inner.get("type") == "image":
                            if self.vision:
                                pending_images.append(self._image_part(inner))
                            else:
                                texts.append("[image omitted: vision disabled]")
                    content = "\n".join(texts).strip() or "(no output)"
                    if b.get("is_error"):
                        content = "ERROR: " + content
                    out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": content})
                elif btype == "text":
                    parts.append({"type": "text", "text": b.get("text", "")})
                elif btype == "image":
                    parts.append(self._image_part(b) if self.vision else {"type": "text", "text": "[image omitted]"})
            if pending_images:
                parts = [{"type": "text", "text": "Image(s) returned by the previous tool call(s):"}] + pending_images + parts
            if parts:
                if all(p["type"] == "text" for p in parts):
                    out.append({"role": "user", "content": "\n\n".join(p["text"] for p in parts)})
                else:
                    out.append({"role": "user", "content": parts})
        return out

    def _complete(self, system: str, messages: List[Dict[str, Any]], tools: List[ToolSpec], max_tokens: int) -> LLMResponse:
        body: Dict[str, Any] = {"messages": self._messages(system, messages)}
        if self.model:
            body["model"] = self.model
        body[str(self.settings.get("max_tokens_param") or "max_tokens")] = max_tokens
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                                "parameters": t.input_schema}} for t in tools]
            body["tool_choice"] = "auto"
        if self.temperature is not None:
            body["temperature"] = self.temperature
        body.update(copy.deepcopy(self.settings.get("body_extras") or {}))
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        headers.update(self._auth_headers("api-key" if self.azure else "Authorization", "" if self.azure else "Bearer"))
        headers.update({str(k): str(v) for k, v in (self.settings.get("extra_headers") or {}).items()})
        data = self._post(self.url(), body, headers)
        if "error" in data and not data.get("choices"):
            err = data["error"]
            raise LLMError(f"LLM returned an error: {err.get('message') if isinstance(err, dict) else err}")
        return self._parse(data)

    def _parse(self, data: Dict[str, Any]) -> LLMResponse:
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("LLM response contained no choices")
        choice = choices[0]
        message = choice.get("message") or {}
        raw_content = message.get("content")
        if isinstance(raw_content, list):
            text = "\n".join(str(p.get("text", "")) for p in raw_content if isinstance(p, dict))
        else:
            text = str(raw_content or "")
        content: List[Dict[str, Any]] = []
        if text.strip():
            content.append({"type": "text", "text": text})
        calls: List[ToolCall] = []
        for tc in message.get("tool_calls") or []:
            fn = tc.get("function") or {}
            call_id = tc.get("id") or f"call_{uuid.uuid4().hex[:20]}"
            args = fn.get("arguments")
            parse_error = ""
            if isinstance(args, dict):
                parsed = args
            else:
                try:
                    parsed = json.loads(args or "{}")
                    if not isinstance(parsed, dict):
                        raise ValueError("arguments must be a JSON object")
                except ValueError as exc:
                    parsed, parse_error = {}, f"Invalid JSON arguments: {exc}. Raw: {str(args)[:300]}"
            content.append({"type": "tool_use", "id": call_id, "name": fn.get("name", ""), "input": parsed})
            calls.append(ToolCall(call_id, fn.get("name", ""), parsed, parse_error))
        raw_usage = data.get("usage") or {}
        cached = int(((raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
        usage = Usage(
            input_tokens=max(0, int(raw_usage.get("prompt_tokens") or 0) - cached),
            output_tokens=int(raw_usage.get("completion_tokens") or 0),
            cache_read_tokens=cached,
        )
        stop = _FINISH_MAP.get(str(choice.get("finish_reason") or ""), "other")
        if calls and stop != "max_tokens":
            stop = "tool_use"
        return LLMResponse(content, calls, stop, usage, model=str(data.get("model") or self.model))
