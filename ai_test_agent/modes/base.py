"""Shared infrastructure for all modes: run/worker context, sessions, templating, hooks and evidence."""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ai_test_agent.agent.nudges import NudgeLibrary
from ai_test_agent.agent.prompts import PromptBuilder
from ai_test_agent.agent.steering import Steering
from ai_test_agent.agent.tools import ToolRegistry
from ai_test_agent.browser.actions import ActionRunner
from ai_test_agent.browser.auth import AuthManager, persona_vault, public_persona
from ai_test_agent.browser.checks import CheckRunner
from ai_test_agent.browser.guards import Guards
from ai_test_agent.browser.session import BrowserManager, BrowserSession
from ai_test_agent.browser.targets import TargetResolver
from ai_test_agent.config.loader import Config
from ai_test_agent.core.budget import RunBudget
from ai_test_agent.core.errors import ATAError, ConfigError
from ai_test_agent.core.events import Console, EventLog, Transcript
from ai_test_agent.core.models import Status, TestCase, TestResult
from ai_test_agent.core.redaction import Redactor, looks_secret_key
from ai_test_agent.core.templating import SecretVault, TemplateContext
from ai_test_agent.core.util import atomic_write_json, ensure_dir, import_ref, iso_now, slugify
from ai_test_agent.learning.knowledge import FactStore
from ai_test_agent.learning.replay import ReplayStore
from ai_test_agent.llm import LLMProvider, create_provider


@dataclass
class RunContext:
    cfg: Config
    run_id: str
    run_dir: Path
    console: Console
    events: EventLog
    redactor: Redactor
    registry: ToolRegistry
    prompts: PromptBuilder
    nudges: NudgeLibrary
    budget: RunBudget
    auth: AuthManager
    stop_event: threading.Event
    steering: Optional[Steering] = None
    knowledge: Optional[FactStore] = None
    replays: Optional[ReplayStore] = None
    options: Dict[str, Any] = field(default_factory=dict)
    _provider: Optional[LLMProvider] = None
    _provider_lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def provider(self) -> LLMProvider:
        with self._provider_lock:
            if self._provider is None:
                provider = create_provider(self.cfg.section("llm"), self.redactor)
                problems = provider.validate()
                if problems:
                    raise ConfigError("LLM configuration problem: " + "; ".join(problems))
                self._provider = provider
            return self._provider

    def base_vault(self) -> SecretVault:
        vault = SecretVault(self.redactor)
        data = self.cfg.get("data.vars") or {}
        for key, value in data.items():
            if isinstance(value, str) and value and looks_secret_key(key):
                vault.put(f"data.{key}", value)
        return vault


class WorkerContext:
    def __init__(self, worker_id: str, run: RunContext):
        self.worker_id = worker_id
        self.run = run
        self._browser: Optional[BrowserManager] = None

    @property
    def browser(self) -> BrowserManager:
        if self._browser is None:
            self._browser = BrowserManager(self.run.cfg, self.run.console, self.run.redactor)
        return self._browser

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None


def run_hook(cfg: Config, name: str, console: Console, **kwargs: Any) -> Any:
    ref = str(cfg.get(f"hooks.{name}") or "").strip()
    if not ref:
        return None
    if ref.startswith("cmd:"):
        import subprocess

        env = dict(os.environ)
        env.update({"ATA_HOOK": name, "ATA_ENVIRONMENT": cfg.env_name, "ATA_APP_BASE_URL": cfg.base_url})
        test, result, run = kwargs.get("test"), kwargs.get("result"), kwargs.get("run")
        if test is not None:
            env["ATA_TEST_ID"] = str(getattr(test, "id", "") or "")
        if result is not None:
            env["ATA_TEST_STATUS"] = str(getattr(result, "status", "") or "")
        if run is not None:
            env["ATA_RUN_ID"] = str(getattr(run, "run_id", "") or "")
        console.detail(f"    hook {name}: {ref}")
        proc = subprocess.run(ref[4:].strip(), shell=True, cwd=str(cfg.project_dir), env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise ATAError(f"hook {name} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-500:]}")
        return None
    cfg.add_import_paths()
    if ":" not in ref:
        raise ConfigError(f"hooks.{name} must be 'package.module:function' or 'cmd: <command>'")
    func = import_ref(ref, f"hooks.{name}")
    console.detail(f"    hook {name}: {ref}")
    try:
        return func(**kwargs)
    except ATAError:
        raise
    except Exception as exc:
        raise ATAError(f"hook {name} ({ref}) failed: {type(exc).__name__}: {exc}") from exc


@dataclass
class TestEnv:
    """Per-test resources prepared by BaseMode.prepare()."""

    __test__ = False

    test: TestCase
    raw: TestCase
    persona: Dict[str, Any]
    vault: SecretVault
    tpl: TemplateContext
    test_dir: Path
    result: TestResult
    started: float
    session: Optional[BrowserSession] = None
    resolver: Optional[TargetResolver] = None
    guards: Optional[Guards] = None
    checks: Optional[CheckRunner] = None
    transcript: Optional[Transcript] = None
    hook_data: Dict[str, Any] = field(default_factory=dict)


class BaseMode:
    name = "base"
    needs_browser = True
    needs_llm = True
    dir_suffix = ""

    def __init__(self, run: RunContext):
        self.run = run
        self.cfg = run.cfg
        self.console = run.console

    # --------------------------------------------------------------- public
    def run_test(self, test: TestCase, worker: WorkerContext, attempt: int = 1) -> TestResult:
        raise NotImplementedError

    # -------------------------------------------------------------- helpers
    def test_dir(self, test: TestCase, attempt: int) -> Path:
        suffix = f"-attempt{attempt}" if attempt > 1 else ""
        return ensure_dir(self.run.run_dir / "tests" / f"{slugify(test.id, 80)}{self.dir_suffix}{suffix}")

    def new_result(self, test: TestCase, persona: str = "") -> TestResult:
        return TestResult(
            test_id=test.id, title=test.title, mode=self.name, started_at=iso_now(), persona=persona,
            environment=self.cfg.env_name, source=test.source, source_ref=dict(test.source_ref),
            external_ids=dict(test.external_ids), tags=list(test.tags),
        )

    def rel(self, path: Any) -> str:
        try:
            return Path(path).resolve().relative_to(self.run.run_dir.resolve()).as_posix()
        except (ValueError, OSError):
            return str(path)

    def prepare(self, test: TestCase, attempt: int, worker: WorkerContext) -> TestEnv:
        cfg = self.cfg
        persona = cfg.persona(test.persona or None) if (test.persona or cfg.persona_names()) else {"name": ""}
        vault = persona_vault(persona, self.run.redactor, base=self.run.base_vault())
        data: Dict[str, Any] = {}
        data.update(cfg.get("data.vars") or {})
        data.update(cfg.env.get("vars") or {})
        data.update(test.data or {})
        for key, value in data.items():
            if isinstance(value, str) and value and looks_secret_key(key):
                vault.put(f"data.{key}", value)
        env_public = {k: v for k, v in cfg.env.items() if k not in ("overrides",)}
        tpl = TemplateContext(data=data, env=env_public, persona=public_persona(persona), vault=vault, run_id=self.run.run_id,
                              test_id=test.id, unique_prefix=str(cfg.get("data.unique_prefix") or "ATA"),
                              os_env=dict(os.environ), redactor=self.run.redactor)
        test_dir = self.test_dir(test, attempt)
        result = self.new_result(test, persona.get("name", ""))
        result.attempt = attempt
        result.worker = worker.worker_id
        hook_data = run_hook(cfg, "before_test", self.console, test=test, config=cfg.data, persona=public_persona(persona)) or {}
        if isinstance(hook_data, dict):
            data.update(hook_data)
        rendered = TestCase.from_dict(tpl.render_obj(test.to_dict()))
        if tpl.unresolved:
            result.notes.append("Unresolved template expressions: " + ", ".join(sorted(set(tpl.unresolved))))
        env = TestEnv(rendered, test, persona, vault, tpl, test_dir, result, time.monotonic(), hook_data=hook_data if isinstance(hook_data, dict) else {})
        env.transcript = Transcript(test_dir / "transcript.jsonl", self.run.redactor)
        return env

    def open_browser(self, env: TestEnv, worker: WorkerContext) -> str:
        """Create the browser context, authenticate, open the start URL. Returns an auth status message."""
        cfg = self.cfg
        options = self.run.auth.context_options(env.persona)
        env.session = worker.browser.new_session(env.test_dir, context_options=options, label=env.test.id,
                                                 trace_title=f"{env.test.id} {env.test.title}")
        env.resolver = TargetResolver(env.session)
        env.guards = Guards(cfg)
        env.checks = CheckRunner(env.session, env.resolver)
        message = self.run.auth.ensure(env.session, env.persona, env.vault, start_url=env.test.start_url)
        start = env.test.start_url
        if start:
            env.guards.check_navigation(env.session.resolve_url(start))
            current = env.session.current_url().rstrip("/")
            if current != env.session.resolve_url(start).rstrip("/"):
                env.session.goto(start)
        elif env.session.current_url() in ("", "about:blank") and cfg.base_url:
            env.session.goto("/")
        return message

    def action_runner(self, env: TestEnv, recorder: Any = None, context_texts: Optional[Callable[[], List[str]]] = None) -> ActionRunner:
        files_dir = self.cfg.resolve_path(self.cfg.get("data.files_dir") or "data")
        return ActionRunner(env.session, env.resolver, env.guards, env.vault, tpl=env.tpl, recorder=recorder,
                            context_texts=context_texts, files_dir=files_dir,
                            auto_snapshot=str(self.cfg.get("agent.auto_snapshot") or "auto"))

    def close(self, env: TestEnv, worker: WorkerContext) -> None:
        result = env.result
        record = self.cfg.section("browser").get("record") or {}

        def keep(mode_value: Any) -> bool:
            mode_value = "on" if mode_value is True else ("off" if mode_value in (False, None) else str(mode_value))
            return mode_value == "on" or (mode_value == "retain-on-failure" and result.status != Status.PASSED)

        if env.session is not None:
            try:
                logs = {
                    "console": env.session.console_log, "page_errors": env.session.page_errors,
                    "http_errors": env.session.http_errors, "request_failures": env.session.request_failures,
                    "dialogs": env.session.dialogs, "downloads": [self.rel(d) for d in env.session.downloads],
                    "visited": list(dict.fromkeys(env.session.visited))[:200],
                }
                atomic_write_json(env.test_dir / "browser-log.json", self.run.redactor.redact_obj(logs))
                result.artifacts["browser_log"] = self.rel(env.test_dir / "browser-log.json")
            except Exception:
                pass
            artifacts = env.session.close(keep_trace=keep(record.get("trace", "retain-on-failure")), keep_video=keep(record.get("video", "off")))
            for key, value in artifacts.items():
                result.artifacts[key] = self.rel(value)
        if env.transcript is not None:
            env.transcript.close()
            result.artifacts["transcript"] = self.rel(env.test_dir / "transcript.jsonl")
        try:
            run_hook(self.cfg, "after_test", self.console, test=env.raw, result=result, config=self.cfg.data)
        except Exception as exc:
            result.notes.append(f"after_test hook failed: {exc}")
        result.ended_at = iso_now()
        result.duration_s = round(time.monotonic() - env.started, 2)
        atomic_write_json(env.test_dir / "result.json", self.run.redactor.redact_obj(result.to_dict()))

    def screenshot(self, env: TestEnv, name: str, full_page: bool = False) -> Optional[str]:
        if env.session is None:
            return None
        path = env.session.screenshot(name, full_page=full_page)
        return self.rel(path) if path else None

    def knowledge_block(self, test: TestCase, url: str = "") -> str:
        if self.run.knowledge is None:
            return ""
        facts = self.run.knowledge.relevant(test, url, limit=int(self.cfg.get("learning.facts_inject_max", 25)))
        return self.run.knowledge.render(facts)

    def persona_block(self, env: TestEnv) -> str:
        persona = env.persona
        if not persona.get("name"):
            return ""
        lines = [f"Persona: {persona['name']}"]
        if persona.get("description"):
            lines.append(f"  Description: {persona['description']}")
        if persona.get("username"):
            lines.append(f"  Username: {persona['username']}")
        secrets = env.vault.names()
        if secrets:
            lines.append("  Secret names usable with browser_type(secret=...): " + ", ".join(secrets))
        lines.append("  You are already logged in as this persona (the orchestrator handled authentication).")
        return "\n".join(lines)

    def page_block(self, env: TestEnv) -> str:
        if env.session is None:
            return ""
        try:
            return env.session.snapshots.take()
        except Exception as exc:
            return f"(could not capture the initial page: {exc})"

    @staticmethod
    def data_block(env: TestEnv) -> str:
        data = env.tpl.render_obj(env.tpl.data)
        items = []
        for key, value in (data or {}).items():
            if looks_secret_key(key):
                items.append(f"- {key}: <<secret:data.{key}>>")
            elif isinstance(value, (str, int, float, bool)):
                items.append(f"- {key}: {value}")
            else:
                items.append(f"- {key}: {json.dumps(value, default=str)[:300]}")
        return "\n".join(items)

    def error_result(self, env_or_result: Any, status: str, message: str, category: str = "") -> TestResult:
        result = env_or_result.result if isinstance(env_or_result, TestEnv) else env_or_result
        result.status = status
        result.summary = message
        result.error = message if status == Status.ERROR else result.error
        result.failure_category = category or result.failure_category
        return result


def render_steps(test: TestCase, start_at: int = 1) -> str:
    lines = []
    for step in test.steps:
        marker = "" if step.index >= start_at else " (already executed)"
        lines.append(f"{step.index}. Action: {step.action}{marker}")
        if step.expected:
            lines.append(f"   Expected: {step.expected}")
        if step.data:
            lines.append(f"   Data: {json.dumps(step.data, default=str)[:300]}")
        if step.do or step.expect:
            lines.append(f"   Scripted hint: actions={json.dumps(step.do)[:300]} checks={json.dumps(step.expect)[:300]}")
    return "\n".join(lines)


def describe_test(test: TestCase) -> str:
    lines = [f"# Test case {test.id}: {test.title}"]
    meta = []
    if test.priority is not None:
        meta.append(f"priority {test.priority}")
    if test.tags:
        meta.append("tags " + ", ".join(test.tags))
    if meta:
        lines.append("(" + "; ".join(meta) + ")")
    if test.description:
        lines.append(f"\nDescription:\n{test.description}")
    if test.preconditions:
        lines.append("\nPreconditions:\n" + "\n".join(f"- {p}" for p in test.preconditions))
    if test.start_url:
        lines.append(f"\nStart URL: {test.start_url}")
    return "\n".join(lines)


def split_status(steps: List[Any]) -> Tuple[List[int], List[int], List[int]]:
    failed = [s.index for s in steps if s.status == Status.FAILED]
    blocked = [s.index for s in steps if s.status == Status.BLOCKED]
    missing = [s.index for s in steps if s.status == Status.NOT_RUN]
    return failed, blocked, missing
