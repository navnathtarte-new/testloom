"""Opt-in smoke tests against a real LLM endpoint (they cost tokens).

Enable with ATA_LIVE_LLM=1 plus the usual provider settings, for example:
    ATA_LLM_PROVIDER=anthropic  ATA_LLM_MODEL=claude-sonnet-4-5  ANTHROPIC_API_KEY=...
    ATA_LLM_PROVIDER=openai     ATA_LLM_MODEL=gpt-4o             OPENAI_API_KEY=...
Gateways work too (ATA_LLM_BASE_URL, ATA_LLM_PATH, ATA_SET__llm__auth_header, ...).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from ai_test_agent.cli import main
from ai_test_agent.config.loader import load_config
from ai_test_agent.llm import ToolSpec, create_provider, text_block

# Captured at import time, before the autouse fixture strips ATA_* variables for test isolation.
_LIVE_ENV = {k: v for k, v in os.environ.items() if k.startswith(("ATA_LLM_", "ATA_SET__llm__", "ATA_CA_BUNDLE"))}

pytestmark = [pytest.mark.llm,
              pytest.mark.skipif(os.environ.get("ATA_LIVE_LLM") != "1", reason="set ATA_LIVE_LLM=1 to run live LLM tests")]


def _live_llm(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    for key, value in _LIVE_ENV.items():
        monkeypatch.setenv(key, value)
    return load_config(None, require_project=False).section("llm")


def test_live_provider_returns_structured_tool_call(monkeypatch):
    provider = create_provider(_live_llm(monkeypatch))
    assert provider.validate() == []
    tool = ToolSpec("record_answer", "Record the final numeric answer.",
                    {"type": "object", "properties": {"answer": {"type": "integer"}}, "required": ["answer"]})
    resp = provider.complete("You are a calculator. Always answer by calling the record_answer tool.",
                             [{"role": "user", "content": [text_block("What is 17 + 25?")]}], [tool], max_tokens=512)
    assert resp.tool_calls, f"expected a tool call, got stop_reason={resp.stop_reason} text={resp.text!r}"
    assert resp.tool_calls[0].name == "record_answer" and int(resp.tool_calls[0].input["answer"]) == 42
    assert resp.usage.input_tokens > 0 and resp.usage.output_tokens > 0


@pytest.mark.browser
def test_live_agent_passes_a_working_flow_and_fails_a_seeded_bug(make_project, monkeypatch):
    llm = _live_llm(monkeypatch)
    step = {"action": "Add the Trail Backpack to the cart from the products page",
            "expected": "The cart badge in the header shows 1"}
    proj = make_project(
        tests=[{"id": "LIVE-OK", "title": "Add backpack", "start_url": "/inventory.html", "steps": [step]},
               {"id": "LIVE-BUG", "title": "Add backpack (seeded badge bug)", "start_url": "/inventory.html?bug=badge", "steps": [step]}],
        overrides={"llm": {"provider": llm["provider"], "model": llm["model"]}, "learning": {"replay": "off"}})
    code = main(["run", "-p", str(proj), "--run-dir", str(proj / "live"), "--max-cost", "2"])
    tests = {t["test_id"]: t for t in json.loads((Path(proj) / "live" / "results.json").read_text(encoding="utf-8"))["tests"]}
    assert tests["LIVE-OK"]["status"] == "passed", tests["LIVE-OK"]["summary"]
    assert tests["LIVE-BUG"]["status"] == "failed" and tests["LIVE-BUG"]["failure_category"] == "product_defect", tests["LIVE-BUG"]["summary"]
    assert code == 1
