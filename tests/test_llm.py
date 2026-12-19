from __future__ import annotations

import http.server
import json
import threading
from typing import Any, Dict, List

import pytest

from ai_test_agent.core.errors import ContextOverflowError, LLMAuthError
from ai_test_agent.llm import create_provider
from ai_test_agent.llm.anthropic import AnthropicProvider
from ai_test_agent.llm.base import ToolSpec, image_block, text_block
from ai_test_agent.llm.openai import OpenAIProvider

MESSAGES = [
    {"role": "user", "content": [text_block("Execute the test")]},
    {"role": "assistant", "content": [text_block("Looking"), {"type": "tool_use", "id": "t1", "name": "browser_snapshot", "input": {}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": False, "_kind": "snapshot", "_short": "x",
                                  "content": [text_block("Page: 'Home'"), image_block("image/png", "aGVsbG8=")]},
                                 text_block("nudge")]},
]
TOOLS = [ToolSpec("browser_snapshot", "Snapshot", {"type": "object", "properties": {}})]


def test_anthropic_payload_caching_and_parse():
    p = AnthropicProvider({"model": "m1", "api_key": "k-123456"})
    msgs = p._messages(MESSAGES)
    tool_result = msgs[2]["content"][0]
    assert tool_result["type"] == "tool_result" and "_kind" not in tool_result
    assert tool_result["content"][1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="}}
    assert msgs[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    resp = p._parse({"content": [{"type": "thinking", "thinking": "hmm", "signature": "s"}, {"type": "text", "text": "ok"},
                                 {"type": "tool_use", "id": "x1", "name": "verify", "input": {"check": "url_contains"}}],
                     "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100}})
    assert resp.text == "ok" and resp.tool_calls[0].name == "verify" and resp.usage.cache_read_tokens == 100
    assert resp.content[0]["type"] == "raw", "unknown blocks (thinking) must be preserved for the next request"
    assert p._messages([{"role": "assistant", "content": resp.content}])[0]["content"][0]["type"] == "thinking"


def test_gateway_configuration_is_pure_config():
    p = AnthropicProvider({"model": "anthropic.claude-x", "api_key": "k-123456", "base_url": "https://gw.example.com",
                           "path": "/llm/anthropic/v1/model/{model}/messages", "auth_header": "Authorization", "auth_scheme": "Bearer"})
    assert p.url() == "https://gw.example.com/llm/anthropic/v1/model/anthropic.claude-x/messages"
    assert p._auth_headers("x-api-key", "") == {"Authorization": "Bearer k-123456"}


def test_unset_cache_prices_follow_the_input_price():
    from ai_test_agent.core.models import Usage

    usage = Usage(input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=10_000_000, cache_write_tokens=1_000_000)
    only_io = {"input_per_mtok": 3.0, "output_per_mtok": 15.0, "cache_read_per_mtok": None, "cache_write_per_mtok": None}
    # 3 input + 1.5 output + 10 x 0.3 cache read + 1 x 3.75 cache write
    assert AnthropicProvider({"model": "m", "api_key": "k", "pricing": only_io}).cost(usage) == pytest.approx(11.25)
    # OpenAI never reports cache writes; cached input defaults to half the input price
    assert OpenAIProvider({"model": "m", "api_key": "k", "pricing": only_io}).cost(usage) == pytest.approx(3 + 1.5 + 15 + 3)
    explicit_free_cache = dict(only_io, cache_read_per_mtok=0, cache_write_per_mtok=0)
    assert AnthropicProvider({"model": "m", "api_key": "k", "pricing": explicit_free_cache}).cost(usage) == pytest.approx(4.5)


def test_openai_conversion_places_images_after_tool_messages():
    p = OpenAIProvider({"model": "gpt-x", "api_key": "k-123456"})
    msgs = p._messages("system text", MESSAGES)
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "tool", "user"]
    assert msgs[2]["tool_calls"][0]["function"] == {"name": "browser_snapshot", "arguments": "{}"}
    assert msgs[3] == {"role": "tool", "tool_call_id": "t1", "content": "Page: 'Home'"}
    assert msgs[4]["content"][1]["type"] == "image_url" and msgs[4]["content"][-1] == {"type": "text", "text": "nudge"}
    resp = p._parse({"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "verify", "arguments": "{bad json"}}]}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 20}}})
    assert resp.stop_reason == "tool_use" and resp.tool_calls[0].parse_error.startswith("Invalid JSON")
    assert (resp.usage.input_tokens, resp.usage.cache_read_tokens) == (30, 20)


def test_azure_url_and_header():
    p = create_provider({"provider": "azure_openai", "base_url": "https://res.openai.azure.com", "deployment": "gpt4o",
                         "api_key": "k-123456", "api_version": "2024-10-21"})
    assert p.url() == "https://res.openai.azure.com/openai/deployments/gpt4o/chat/completions?api-version=2024-10-21"
    assert p._auth_headers("api-key", "") == {"api-key": "k-123456"}


class _Handler(http.server.BaseHTTPRequestHandler):
    responses: List[Any] = []
    bodies: List[Dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        _Handler.bodies.append(json.loads(self.rfile.read(length)))
        status, payload, headers = _Handler.responses.pop(0)
        body = json.dumps(payload).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def stub_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Handler.bodies = []
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_retry_on_429_then_success(stub_server):
    ok = {"content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 1}}
    _Handler.responses = [(429, {"error": "slow down"}, {"Retry-After": "0"}), (200, ok, {})]
    p = AnthropicProvider({"model": "m", "api_key": "k-123456", "base_url": stub_server, "retry_backoff_s": 0.01,
                           "pricing": {"input_per_mtok": 1000000, "output_per_mtok": 1000000}})
    assert p.ping() == "OK"
    assert len(_Handler.bodies) == 2 and _Handler.bodies[1]["max_tokens"] == 16
    resp = None
    _Handler.responses = [(200, ok, {})]
    resp = p.complete("s", [{"role": "user", "content": [text_block("hi")]}], [])
    assert resp.usage.cost_usd == 4.0 and resp.usage.llm_calls == 1


def test_error_mapping(stub_server):
    p = OpenAIProvider({"model": "m", "api_key": "k-123456", "base_url": stub_server, "max_retries": 0})
    _Handler.responses = [(401, {"error": {"message": "bad key"}}, {})]
    with pytest.raises(LLMAuthError):
        p.ping()
    _Handler.responses = [(400, {"error": {"message": "This model's maximum context length is 128000 tokens"}}, {})]
    with pytest.raises(ContextOverflowError):
        p.ping()
