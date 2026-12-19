"""'ata doctor': fail-fast preflight for local setup and CI pipelines."""
from __future__ import annotations

import json
import shutil
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

from ai_test_agent.config.loader import Config, required_missing
from ai_test_agent.core.errors import ATAError
from ai_test_agent.core.events import Console
from ai_test_agent.core.http import HttpClient
from ai_test_agent.core.redaction import Redactor

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"


class Doctor:
    def __init__(self, cfg: Config, console: Console, redactor: Redactor):
        self.cfg = cfg
        self.console = console
        self.redactor = redactor
        self.results: List[Dict[str, str]] = []

    def add(self, name: str, status: str, detail: str) -> None:
        self.results.append({"check": name, "status": status, "detail": self.redactor.redact(detail)})

    def run(self, skip_llm: bool = False, skip_browser: bool = False, auth: bool = False, persona: str = "",
            sources: Optional[List[str]] = None) -> int:
        cfg = self.cfg
        self.add("config", OK if cfg.project_file else WARN, f"{cfg.project_file or 'no project file (defaults only)'}")
        for warning in cfg.warnings:
            self.add("config", WARN, warning)
        for var, paths in required_missing(cfg, ("llm", "personas", "auth", "environments", "sources", "data")).items():
            self.add("env var", WARN, f"${{{var}}} is not set (used by {', '.join(paths[:3])})")
        self._base_url()
        if skip_llm:
            self.add("llm", SKIP, "skipped (--skip-llm)")
        else:
            self._llm()
        if skip_browser:
            self.add("browser", SKIP, "skipped (--skip-browser)")
        else:
            self._browser(auth, persona)
        for name in sources or [cfg.get("sources.default", "files")]:
            self._source(name)
        self._code()
        self._extensions()
        self._learning()
        return 0 if not any(r["status"] == FAIL for r in self.results) else 4

    def _base_url(self) -> None:
        url = self.cfg.base_url
        if not url:
            self.add("environment", WARN, f"environment '{self.cfg.env_name or '-'}' has no base_url")
            return
        try:
            client = HttpClient(timeout=20, max_retries=1, redactor=self.redactor,
                                verify_ssl=not bool(self.cfg.get("browser.ignore_https_errors")))
            start = time.monotonic()
            resp = client.request("GET", url, raise_for_status=False, headers={"Accept": "text/html,*/*"})
            status = OK if resp.status < 500 else WARN
            self.add("environment", status, f"{self.cfg.env_name}: {url} -> HTTP {resp.status} in {time.monotonic() - start:.1f}s")
        except Exception as exc:
            self.add("environment", FAIL, f"{url} is not reachable: {exc}")

    def _llm(self) -> None:
        from ai_test_agent.llm import create_provider

        try:
            provider = create_provider(self.cfg.section("llm"), self.redactor)
        except ATAError as exc:
            self.add("llm", FAIL, str(exc))
            return
        problems = provider.validate()
        if problems:
            self.add("llm", FAIL, "; ".join(problems))
            return
        try:
            start = time.monotonic()
            reply = provider.ping()
            self.add("llm", OK, f"{provider.describe()} replied {reply[:40]!r} in {time.monotonic() - start:.1f}s")
        except Exception as exc:
            self.add("llm", FAIL, f"{provider.describe()}: {exc}")

    def _browser(self, auth: bool, persona: str) -> None:
        from ai_test_agent.browser.auth import AuthManager, persona_vault
        from ai_test_agent.browser.session import BrowserManager

        manager = BrowserManager(self.cfg, self.console, self.redactor)
        tmp = Path(tempfile.mkdtemp(prefix="ata-doctor-"))
        try:
            manager.start()
            self.add("browser", OK, f"{self.cfg.get('browser.engine')} {manager.version()} "
                                    f"({'headless' if manager.headless else 'headed'}{', CDP ' + self.cfg.get('browser.connect_cdp') if self.cfg.get('browser.connect_cdp') else ''})")
            if self.cfg.base_url:
                session = manager.new_session(tmp / "page")
                try:
                    session.goto("/")
                    self.add("page", OK, f"opened {session.display_url(session.current_url())} - title {session.title()!r}")
                finally:
                    session.close(keep_trace=False, keep_video=False)
            if auth:
                names = [persona] if persona else (self.cfg.persona_names() or [""])
                auth_manager = AuthManager(self.cfg, tmp, self.console, self.redactor)
                try:
                    for name in names:
                        p = self.cfg.persona(name or None) if self.cfg.persona_names() else {"name": ""}
                        session = manager.new_session(tmp / f"auth-{name or 'default'}", context_options=auth_manager.context_options(p))
                        try:
                            message = auth_manager.ensure(session, p, persona_vault(p, self.redactor))
                            self.add("auth", OK, f"persona '{p.get('name') or '-'}': {message} ({session.display_url(session.current_url())})")
                        except Exception as exc:
                            self.add("auth", FAIL, f"persona '{p.get('name') or '-'}': {exc}")
                        finally:
                            session.close(keep_trace=False, keep_video=False)
                finally:
                    auth_manager.close()
        except Exception as exc:
            self.add("browser", FAIL, str(exc))
        finally:
            manager.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def _source(self, name: str) -> None:
        from ai_test_agent.sources import get_source

        try:
            self.add(f"source:{name}", OK, get_source(name, self.cfg, self.redactor).check())
        except Exception as exc:
            self.add(f"source:{name}", FAIL, str(exc))

    def _code(self) -> None:
        cmds = self.cfg.section("code").get("commands") or {}
        for key in ("compile", "test", "test_single"):
            cmd = str(cmds.get(key) or "").strip()
            if not cmd:
                continue
            exe = cmd.split()[0].strip("\"'")
            found = shutil.which(exe) or (self.cfg.code_root / exe).exists()
            self.add(f"code:{key}", OK if found else WARN, f"{exe} {'found' if found else 'not found on PATH'}")

    def _extensions(self) -> None:
        """Fail fast on 'package.module:function' references that would only break mid-run."""
        import importlib

        refs = [("agent.tool_plugins", str(r)) for r in self.cfg.get("agent.tool_plugins") or []]
        if str(self.cfg.get("auth.script") or "").strip():
            refs.append(("auth.script", str(self.cfg.get("auth.script")).strip()))
        for hook in ("before_run", "before_test", "after_test", "after_run"):
            ref = str(self.cfg.get(f"hooks.{hook}") or "").strip()
            if ref and not ref.startswith("cmd:"):
                refs.append((f"hooks.{hook}", ref))
        if not refs:
            return
        if self.cfg.project_file:
            self.cfg.add_import_paths()
        for key, ref in refs:
            module_name, _, attr = ref.partition(":")
            try:
                if not attr:
                    raise ValueError("expected 'package.module:function'")
                getattr(importlib.import_module(module_name), attr)
                self.add("extension", OK, f"{key}: {ref}")
            except Exception as exc:
                self.add("extension", FAIL, f"{key}: cannot load '{ref}': {exc}")

    def _learning(self) -> None:
        if not self.cfg.get("learning.enabled", True):
            self.add("learning", SKIP, "disabled")
            return
        directory = self.cfg.learning_dir
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            self.add("learning", OK, f"{directory} is writable")
        except OSError as exc:
            self.add("learning", WARN, f"{directory} is not writable: {exc}")

    def render(self, as_json: bool = False) -> str:
        if as_json:
            return json.dumps(self.results, indent=2)
        width = max(len(r["check"]) for r in self.results) if self.results else 10
        lines = [f"{r['status'].upper():5} {r['check']:<{width}}  {r['detail']}" for r in self.results]
        failed = sum(1 for r in self.results if r["status"] == FAIL)
        warned = sum(1 for r in self.results if r["status"] == WARN)
        lines.append(f"\n{'FAILED' if failed else 'OK'}: {failed} failure(s), {warned} warning(s)")
        return "\n".join(lines)
