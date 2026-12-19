"""Exception hierarchy. Every error carries a message that is safe to show to users."""
from __future__ import annotations

from typing import Optional


class ATAError(Exception):
    """Base class for all agent errors."""


class ConfigError(ATAError):
    """The project configuration or CLI usage is invalid."""


class SourceError(ATAError):
    """A test case source could not load or parse test cases."""


class PublishError(ATAError):
    """Publishing results to an external system failed."""


class HttpError(ATAError):
    def __init__(self, status: int, url: str, body: str = "", message: str = ""):
        self.status = status
        self.url = url
        self.body = body
        super().__init__(message or f"HTTP {status} from {url}: {body[:300]}")


class LLMError(ATAError):
    def __init__(self, message: str, status: Optional[int] = None, retryable: bool = False):
        self.status = status
        self.retryable = retryable
        super().__init__(message)


class LLMAuthError(LLMError):
    """The LLM endpoint rejected the credentials (401/403)."""


class ContextOverflowError(LLMError):
    """The request exceeded the model context window."""


class BrowserError(ATAError):
    """The browser could not be launched, connected or driven."""


class AuthenticationError(BrowserError):
    """Logging in to the application under test failed."""


class GuardViolation(ATAError):
    """A guardrail blocked an action (navigation outside allowlist, destructive click, ...)."""


class ToolError(ATAError):
    """An error returned to the model as a failed tool result."""


class StaleRefError(ToolError):
    """An element reference from an older snapshot no longer resolves."""


class BudgetExceeded(ATAError):
    """A token, cost or time budget was exhausted."""
