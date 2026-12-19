"""Mode registry."""
from __future__ import annotations

from typing import Any

from ai_test_agent.core.errors import ConfigError

MODES = ("execute", "explore", "replay", "generate", "heal")


def get_mode(name: str, run: Any) -> Any:
    if name == "execute":
        from ai_test_agent.modes.execute import ExecuteMode

        return ExecuteMode(run)
    if name == "replay":
        from ai_test_agent.modes.execute import ExecuteMode

        mode = ExecuteMode(run, strategy="replay")
        mode.name = "replay"
        return mode
    if name == "explore":
        from ai_test_agent.modes.explore import ExploreMode

        return ExploreMode(run)
    if name == "generate":
        from ai_test_agent.modes.code import GenerateMode

        return GenerateMode(run)
    if name == "heal":
        from ai_test_agent.modes.code import HealMode

        return HealMode(run)
    raise ConfigError(f"Unknown mode '{name}'. Modes: {', '.join(MODES)}")
