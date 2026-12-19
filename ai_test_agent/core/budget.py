"""Run-wide budget shared by all workers (cost, tokens, wall clock)."""
from __future__ import annotations

import threading
import time
from typing import Optional

from ai_test_agent.core.models import Usage


class RunBudget:
    def __init__(self, max_cost_usd: float = 0, max_total_tokens: int = 0, max_minutes: float = 0):
        self.max_cost_usd = float(max_cost_usd or 0)
        self.max_total_tokens = int(max_total_tokens or 0)
        self.max_minutes = float(max_minutes or 0)
        self.started = time.monotonic()
        self.usage = Usage()
        self._lock = threading.Lock()
        self.exhausted_reason = ""

    def add(self, usage: Usage) -> None:
        with self._lock:
            self.usage.add(usage)

    def exhausted(self) -> Optional[str]:
        with self._lock:
            if self.exhausted_reason:
                return self.exhausted_reason
            if self.max_cost_usd and self.usage.cost_usd >= self.max_cost_usd:
                self.exhausted_reason = f"run cost budget of ${self.max_cost_usd:.2f} reached"
            elif self.max_total_tokens and self.usage.total_tokens >= self.max_total_tokens:
                self.exhausted_reason = f"run token budget of {self.max_total_tokens} reached"
            elif self.max_minutes and (time.monotonic() - self.started) / 60 >= self.max_minutes:
                self.exhausted_reason = f"run time budget of {self.max_minutes:g} minutes reached"
            return self.exhausted_reason or None
