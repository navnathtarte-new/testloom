"""Guardrails: navigation allowlist, destructive-action protection and read-only environments."""
from __future__ import annotations

import re
from typing import Iterable, List, Optional
from urllib.parse import urlparse

from ai_test_agent.config.loader import Config
from ai_test_agent.core.errors import GuardViolation

_SAFE_SCHEMES = {"about", "blob", "chrome-error", "chrome", "edge"}


def _stem(word: str) -> str:
    word = word.lower().strip()
    if len(word) > 4:
        word = re.sub(r"(ing|ed|es|e|s)$", "", word)
    return word


class Guards:
    def __init__(self, cfg: Config):
        self.base_url = cfg.base_url
        env = cfg.env
        patterns: List[str] = []
        for url in (self.base_url, cfg.get("auth.login_url")):
            host = urlparse(str(url or "")).hostname
            if host:
                patterns.append(host)
        patterns.extend(str(p) for p in cfg.get("guardrails.allowed_domains") or [])
        patterns.extend(str(p) for p in env.get("allowed_domains") or [])
        self.allowed = [p.lower().strip() for p in patterns if p and str(p).strip()]
        self.block_external = bool(cfg.get("guardrails.block_external_navigation", True))
        self.keywords = [str(k).lower().strip() for k in cfg.get("guardrails.destructive_keywords") or [] if str(k).strip()]
        self.policy = str(cfg.get("guardrails.destructive_policy") or "confirm")
        self.read_only = cfg.read_only

    # ------------------------------------------------------------ navigation
    def host_allowed(self, url: str) -> bool:
        parsed = urlparse(url or "")
        if parsed.scheme in _SAFE_SCHEMES or not parsed.scheme:
            return True
        if parsed.scheme not in ("http", "https"):
            return False
        if not self.allowed:
            return True
        host = (parsed.hostname or "").lower()
        for pattern in self.allowed:
            pat_host = urlparse(pattern).hostname if "://" in pattern else pattern.split(":")[0]
            pat_host = (pat_host or "").lower()
            if pat_host.startswith("*."):
                root = pat_host[2:]
                if host == root or host.endswith("." + root):
                    return True
            elif host == pat_host:
                return True
        return False

    def check_navigation(self, url: str) -> None:
        parsed = urlparse(url or "")
        if parsed.scheme in ("javascript", "data", "file", "vbscript"):
            raise GuardViolation(f"Navigation to '{parsed.scheme}:' URLs is not allowed")
        if self.block_external and not self.host_allowed(url):
            raise GuardViolation(
                f"Navigation to {parsed.hostname} is blocked: it is outside the allowed domains "
                f"({', '.join(self.allowed) or 'base_url host'}). Add it to environments.<env>.allowed_domains if the test needs it."
            )

    # ----------------------------------------------------------- destructive
    def destructive_keyword(self, label: str) -> Optional[str]:
        text = " " + re.sub(r"\s+", " ", (label or "").lower()) + " "
        for kw in self.keywords:
            if re.search(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])", text):
                return kw
        return None

    def check_destructive(self, label: str, context_texts: Iterable[str], confirm: bool = False,
                          justification: str = "") -> Optional[str]:
        """Return an audit note when allowed, raise GuardViolation when blocked, None when not destructive."""
        kw = self.destructive_keyword(label)
        if not kw:
            return None
        if self.read_only:
            raise GuardViolation(f"This environment is read-only: '{label}' looks destructive (keyword '{kw}') and is blocked.")
        if self.policy == "allow":
            return None
        stem = _stem(kw.split()[0])
        mentioned = any(stem in (t or "").lower() for t in context_texts)
        if mentioned:
            return None
        if self.policy == "block":
            raise GuardViolation(f"'{label}' looks destructive (keyword '{kw}') and the current test step does not call for it.")
        if confirm and (justification or "").strip():
            return f"Destructive action on '{label}' confirmed by the agent: {justification.strip()}"
        raise GuardViolation(
            f"'{label}' looks destructive (keyword '{kw}') and the current test step does not mention it. "
            "If the step genuinely requires it, repeat the call with confirm_destructive=true and a justification quoting the step."
        )
