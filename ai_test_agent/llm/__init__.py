"""LLM provider factory."""
from __future__ import annotations

import importlib
from typing import Any, Dict, Optional

from ai_test_agent.core.errors import ConfigError
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.llm.base import LLMProvider, LLMResponse, ToolCall, ToolSpec, image_block, text_block


def create_provider(settings: Dict[str, Any], redactor: Optional[Redactor] = None) -> LLMProvider:
    name = str(settings.get("provider") or "anthropic").strip()
    key = name.lower().replace("-", "_")
    if key == "anthropic":
        from ai_test_agent.llm.anthropic import AnthropicProvider

        return AnthropicProvider(settings, redactor)
    if key in ("openai", "openai_compatible"):
        from ai_test_agent.llm.openai import OpenAIProvider

        return OpenAIProvider(settings, redactor)
    if key == "azure_openai":
        from ai_test_agent.llm.openai import OpenAIProvider

        return OpenAIProvider(settings, redactor, azure=True)
    if ":" in name:
        module_name, _, class_name = name.partition(":")
        try:
            cls = getattr(importlib.import_module(module_name), class_name)
        except (ImportError, AttributeError) as exc:
            raise ConfigError(f"Cannot load custom LLM provider '{name}': {exc}") from exc
        return cls(settings, redactor)
    raise ConfigError(
        f"Unknown llm.provider '{name}'. Use anthropic, openai, azure_openai, or 'package.module:ClassName' for a custom provider."
    )


__all__ = ["LLMProvider", "LLMResponse", "ToolCall", "ToolSpec", "create_provider", "image_block", "text_block"]
