"""Optional live operator steering for local runs (type guidance while the agent works)."""
from __future__ import annotations

import queue
import sys
import threading
from typing import List, Optional

from ai_test_agent.core.events import Console

HELP = "Steering: type guidance + Enter to redirect the agent; '!stop' ends the current test gracefully; '!help' shows this."


class Steering:
    def __init__(self, enabled: bool, console: Optional[Console] = None):
        self.console = console
        self.enabled = bool(enabled) and bool(sys.stdin) and sys.stdin.isatty()
        self._queue: "queue.Queue[str]" = queue.Queue()
        self.stop_requested = threading.Event()
        if self.enabled:
            threading.Thread(target=self._reader, name="ata-steering", daemon=True).start()
            if console:
                console.info(HELP)

    def _reader(self) -> None:
        for line in sys.stdin:
            text = line.strip()
            if not text:
                continue
            if text == "!stop":
                self.stop_requested.set()
            elif text == "!help":
                if self.console:
                    self.console.info(HELP)
            else:
                self._queue.put(text)

    def poll(self) -> List[str]:
        items: List[str] = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                return items

    def consume_stop(self) -> bool:
        if self.stop_requested.is_set():
            self.stop_requested.clear()
            return True
        return False
