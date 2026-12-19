"""Authentication strategies and per-persona session caching.

Strategies: none, form, steps, storage_state, basic, headers, script. Logins are
performed deterministically (never by the LLM), so credentials stay out of prompts.
"""
from __future__ import annotations

import base64
import importlib
import json
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from ai_test_agent.browser.totp import totp
from ai_test_agent.config.loader import Config
from ai_test_agent.core.errors import AuthenticationError, ConfigError
from ai_test_agent.core.events import Console
from ai_test_agent.core.redaction import Redactor, looks_secret_key
from ai_test_agent.core.templating import SecretVault, TemplateContext
from ai_test_agent.core.util import slugify

_PERSONA_LOCKS: Dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def persona_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _PERSONA_LOCKS.setdefault(key, threading.Lock())


def persona_vault(persona: Dict[str, Any], redactor: Redactor, base: Optional[SecretVault] = None) -> SecretVault:
    vault = base.child() if base else SecretVault(redactor)
    for key, value in persona.items():
        if isinstance(value, str) and value and looks_secret_key(key) and key != "totp_secret":
            vault.put(f"persona.{key}", value)
    secret = persona.get("totp_secret")
    if secret:
        redactor.add(secret)
        vault.put("persona.totp", lambda s=secret: totp(s))
    return vault


def public_persona(persona: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in persona.items() if not looks_secret_key(k) and k not in ("storage_state", "headers")}


class AuthManager:
    def __init__(self, cfg: Config, run_dir: Path, console: Console, redactor: Redactor):
        self.cfg = cfg
        self.acfg = cfg.section("auth")
        self.console = console
        self.redactor = redactor
        self.run_dir = Path(run_dir)
        cache = self.acfg.get("session_cache", "run")
        self.cache_mode = "off" if cache is False else ("run" if cache is True else str(cache))
        self._run_cache_dir: Optional[Path] = None
        self._cache_lock = threading.Lock()

    @property
    def strategy(self) -> str:
        return str(self.acfg.get("strategy") or "none")

    def strategy_for(self, persona: Dict[str, Any]) -> str:
        return str(persona.get("auth_strategy") or self.strategy)

    # ------------------------------------------------------------- caching
    def cache_path(self, persona_name: str, strategy: Optional[str] = None) -> Optional[Path]:
        if self.cache_mode == "off" or (strategy or self.strategy) in ("none", "basic", "headers"):
            return None
        name = slugify(persona_name or "default")
        if self.cache_mode == "persistent":
            return self.cfg.learning_dir / "auth" / slugify(self.cfg.env_name or "default") / f"{name}.json"
        # Run-scoped sessions hold live cookies: keep them outside the run directory (which CI uploads) and delete them in close().
        with self._cache_lock:
            if self._run_cache_dir is None:
                self._run_cache_dir = Path(tempfile.mkdtemp(prefix="ata-auth-"))
        return self._run_cache_dir / f"{name}.json"

    def close(self) -> None:
        with self._cache_lock:
            if self._run_cache_dir is not None:
                shutil.rmtree(self._run_cache_dir, ignore_errors=True)
                self._run_cache_dir = None

    def _initial_state(self, persona: Dict[str, Any]) -> Optional[Any]:
        ref = str(persona.get("storage_state") or "")
        if not ref:
            return None
        if ref.startswith("env:"):
            raw = os.environ.get(ref[4:], "")
            if not raw:
                raise AuthenticationError(f"Persona '{persona.get('name')}' storage_state env var {ref[4:]} is empty")
            try:
                text = raw if raw.lstrip().startswith("{") else base64.b64decode(raw).decode("utf-8")
                state = json.loads(text)
            except Exception as exc:
                raise AuthenticationError(f"Persona '{persona.get('name')}' storage_state in {ref[4:]} is not valid JSON/base64 JSON") from exc
            for cookie in state.get("cookies") or []:
                self.redactor.add(cookie.get("value"))
            return state
        path = self.cfg.resolve_path(ref)
        if not path.is_file():
            raise AuthenticationError(f"Persona '{persona.get('name')}' storage_state file not found: {path}")
        return str(path)

    def context_options(self, persona: Dict[str, Any]) -> Dict[str, Any]:
        opts: Dict[str, Any] = {}
        strategy = self.strategy_for(persona)
        if strategy == "none":
            return opts
        if strategy == "basic":
            if not persona.get("username"):
                raise AuthenticationError("auth.strategy basic needs persona username/password")
            opts["http_credentials"] = {"username": persona.get("username", ""), "password": persona.get("password", "")}
        if strategy == "headers":
            headers = {str(k): str(v) for k, v in (persona.get("headers") or {}).items()}
            if not headers:
                raise AuthenticationError("auth.strategy headers needs persona.headers")
            for v in headers.values():
                self.redactor.add(v)
            opts["extra_http_headers"] = headers
        cached = self.cache_path(persona.get("name", ""), strategy)
        if cached is not None and cached.is_file():
            opts["storage_state"] = str(cached)
        else:
            initial = self._initial_state(persona)
            if initial is not None:
                opts["storage_state"] = initial
        return opts

    # ------------------------------------------------------------- checks
    def is_logged_out(self, page: Any) -> bool:
        lo = self.acfg.get("logged_out") or {}
        url = page.url or ""
        for frag in lo.get("url_contains") or []:
            if frag and frag in url:
                return True
        selector = lo.get("selector")
        if selector:
            try:
                return page.locator(selector).first.is_visible()
            except Exception:
                return False
        return False

    def wait_success(self, page: Any, timeout_s: Optional[float] = None) -> bool:
        succ = self.acfg.get("success") or {}
        timeout_ms = float(timeout_s if timeout_s is not None else succ.get("timeout_s") or 45) * 1000
        has_rule = any(succ.get(k) for k in ("url_contains", "url_not_contains", "selector", "text"))
        if not has_rule:
            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 10000))
            except Exception:
                pass
            if self.is_logged_out(page):
                return False
            login_path = urlparse(str(self.acfg.get("login_url") or "")).path
            if login_path not in ("", "/") and login_path in urlparse(page.url or "").path:
                return False
            return True
        deadline_ms = timeout_ms
        step = 250
        waited = 0.0
        while waited <= deadline_ms:
            url = page.url or ""
            ok = True
            if succ.get("url_contains") and succ["url_contains"] not in url:
                ok = False
            if ok and succ.get("url_not_contains") and succ["url_not_contains"] in url:
                ok = False
            if ok and succ.get("selector"):
                try:
                    ok = page.locator(succ["selector"]).first.is_visible()
                except Exception:
                    ok = False
            if ok and succ.get("text"):
                try:
                    ok = page.get_by_text(succ["text"]).first.is_visible()
                except Exception:
                    ok = False
            if ok:
                return True
            try:
                page.wait_for_timeout(step)
            except Exception:
                return False
            waited += step
        return False

    def identity_check(self, page: Any, persona: Dict[str, Any]) -> Optional[str]:
        ic = self.acfg.get("identity_check") or {}
        expr = ic.get("expression")
        if not expr:
            return None
        expected = TemplateContext(persona=public_persona(persona), env=self.cfg.env).render(str(ic.get("expect_contains") or ""))
        try:
            actual = str(page.evaluate(expr) or "")
        except Exception as exc:
            raise AuthenticationError(f"identity_check expression failed: {exc}") from exc
        if expected and expected.lower() not in actual.lower():
            raise AuthenticationError(f"Logged in as {actual!r} but persona '{persona.get('name')}' expects {expected!r}")
        return actual

    # -------------------------------------------------------------- login
    def ensure(self, session: Any, persona: Dict[str, Any], vault: SecretVault, start_url: str = "") -> str:
        """Make sure *session* is authenticated as *persona*. Returns a short status message."""
        strategy = self.strategy_for(persona)
        page = session.ensure_page()
        name = persona.get("name", "")
        if strategy == "none":
            return "no authentication configured"
        if strategy in ("basic", "headers"):
            session.goto(start_url or self.acfg.get("login_url") or "/")
            if self.acfg.get("success") and any((self.acfg.get("success") or {}).get(k) for k in ("url_contains", "selector", "text")):
                if not self.wait_success(page):
                    raise AuthenticationError(f"{strategy} authentication did not reach the success state for persona '{name}'")
            self.identity_check(page, persona)
            return f"{strategy} credentials applied"

        lock = persona_lock(f"{self.cfg.env_name}:{name}")
        with lock:
            cache = self.cache_path(name, strategy)
            # 1) A cached/provided session state was loaded into the context: verify it.
            if (cache is not None and cache.is_file()) or persona.get("storage_state"):
                session.goto(self.acfg.get("verify_url") or start_url or "/")
                if not self.is_logged_out(page) and self.wait_success(page, timeout_s=8):
                    self.identity_check(page, persona)
                    return "reused saved session"
                if strategy == "storage_state":
                    raise AuthenticationError(f"The saved session for persona '{name}' is no longer valid. Recreate it with 'ata auth --persona {name}'.")
                try:
                    session.context.clear_cookies()
                except Exception:
                    pass
            if strategy == "storage_state":
                raise AuthenticationError(f"auth.strategy storage_state needs personas.{name}.storage_state (file path or env:VAR)")
            attempts = int(self.acfg.get("retries", 1)) + 1
            last_error: Optional[Exception] = None
            for attempt in range(attempts):
                try:
                    self._login(session, persona, vault)
                    if not self.wait_success(page):
                        raise AuthenticationError(
                            f"Login as persona '{name}' did not reach the success condition "
                            f"(current URL {session.display_url(page.url)}). Check credentials and auth.success.")
                    self.identity_check(page, persona)
                    if cache is not None:
                        session.storage_state(cache)
                    return "logged in"
                except AuthenticationError as exc:
                    last_error = exc
                except Exception as exc:  # selector timeouts etc.
                    last_error = AuthenticationError(f"Login step failed: {str(exc).splitlines()[0]}")
                if attempt + 1 < attempts:
                    self.console.detail(f"  login attempt {attempt + 1} failed, retrying: {last_error}")
            raise last_error or AuthenticationError("Login failed")

    def _login(self, session: Any, persona: Dict[str, Any], vault: SecretVault) -> None:
        strategy = self.strategy_for(persona)
        if strategy == "form":
            self._form_login(session, persona, vault)
        elif strategy == "steps":
            self._steps_login(session, persona, vault)
        elif strategy == "script":
            self._script_login(session, persona)
        else:
            raise ConfigError(f"Unsupported auth.strategy '{strategy}'")

    def _form_login(self, session: Any, persona: Dict[str, Any], vault: SecretVault) -> None:
        form = self.acfg.get("form") or {}
        page = session.ensure_page()
        for key in ("username_selector", "password_selector"):
            if not form.get(key):
                raise ConfigError(f"auth.form.{key} is required for the form strategy")
        username = persona.get("username") or ""
        password = persona.get("password") or ""
        if not username or not password:
            raise AuthenticationError(
                f"Persona '{persona.get('name')}' has no username/password. Set them in personas (use ${{ENV_VAR}} for secrets).")
        session.goto(self.acfg.get("login_url") or "/")
        timeout = session.action_timeout_ms
        page.locator(form["username_selector"]).first.fill(username, timeout=timeout)
        if form.get("next_selector"):
            page.locator(form["next_selector"]).first.click(timeout=timeout)
        page.locator(form["password_selector"]).first.fill(password, timeout=max(timeout, 30000))
        if form.get("submit_selector"):
            page.locator(form["submit_selector"]).first.click(timeout=timeout)
        else:
            page.locator(form["password_selector"]).first.press("Enter")
        if form.get("totp_selector") and persona.get("totp_secret"):
            field = page.locator(form["totp_selector"]).first
            field.wait_for(state="visible", timeout=30000)
            field.fill(vault.get("persona.totp"))
            if form.get("totp_submit_selector"):
                page.locator(form["totp_submit_selector"]).first.click(timeout=timeout)
            else:
                field.press("Enter")
        session.settle()

    def _steps_login(self, session: Any, persona: Dict[str, Any], vault: SecretVault) -> None:
        from ai_test_agent.browser.targets import TargetResolver

        steps: List[Dict[str, Any]] = list(self.acfg.get("steps") or [])
        if not steps:
            raise ConfigError("auth.steps is empty for the steps strategy")
        tpl = TemplateContext(persona=public_persona(persona), env=self.cfg.env, vault=vault)
        resolver = TargetResolver(session)
        page = session.ensure_page()
        for index, raw in enumerate(steps, 1):
            step = dict(raw)
            optional = bool(step.pop("optional", False))
            timeout_s = float(step.pop("timeout_s", session.action_timeout_ms / 1000))
            try:
                (verb, arg), = step.items()
            except ValueError:
                raise ConfigError(f"auth.steps[{index}] must have exactly one action key (plus optional/timeout_s)")
            if isinstance(arg, dict) and ("timeout_s" in arg or "optional" in arg):
                arg = dict(arg)
                optional = bool(arg.pop("optional", optional))
                timeout_s = float(arg.pop("timeout_s", timeout_s))
            try:
                self._run_auth_step(session, resolver, page, tpl, vault, verb, arg, timeout_s)
            except Exception as exc:
                if optional:
                    continue
                raise AuthenticationError(f"auth.steps[{index}] {verb} failed: {str(exc).splitlines()[0]}") from exc

    def _run_auth_step(self, session: Any, resolver: Any, page: Any, tpl: TemplateContext, vault: SecretVault,
                       verb: str, arg: Any, timeout_s: float) -> None:
        def target_of(a: Any) -> Dict[str, Any]:
            return {"selector": a} if isinstance(a, str) else dict(a)

        def value_of(a: Dict[str, Any]) -> str:
            return vault.resolve_markers(tpl.render(str(a.get("value", ""))))

        if verb in ("goto", "navigate"):
            session.goto(tpl.render(str(arg)))
        elif verb == "fill":
            t = target_of(arg)
            resolver.resolve(target=t, wait_s=timeout_s).element.fill(value_of(t))
        elif verb == "click":
            resolver.resolve(target=target_of(arg), wait_s=timeout_s).element.click()
        elif verb == "click_if_visible":
            try:
                el = resolver.resolve(target=target_of(arg), wait_s=timeout_s).element
                if el.is_visible():
                    el.click()
            except Exception:
                pass
        elif verb == "press":
            t = target_of(arg)
            if t.get("selector") or t.get("role") or t.get("label"):
                resolver.resolve(target=t, wait_s=timeout_s).element.press(str(t.get("key", "Enter")))
            else:
                page.keyboard.press(str(t.get("key", "Enter")))
        elif verb == "totp":
            t = target_of(arg)
            resolver.resolve(target=t, wait_s=timeout_s).element.fill(vault.get("persona.totp"))
        elif verb == "wait_for":
            t = dict(arg) if isinstance(arg, dict) else {"selector": arg}
            if t.get("url_contains"):
                page.wait_for_url(f"**{t['url_contains']}**", timeout=timeout_s * 1000)
            else:
                resolver.resolve(target=t, wait_s=timeout_s).element.wait_for(state=t.get("state", "visible"), timeout=timeout_s * 1000)
        elif verb == "wait":
            page.wait_for_timeout(float(arg) * 1000)
        else:
            raise ConfigError(f"Unknown auth step '{verb}' (use goto, fill, click, click_if_visible, press, totp, wait_for, wait)")
        session.settle(max_ms=1500)

    def _script_login(self, session: Any, persona: Dict[str, Any]) -> None:
        ref = str(self.acfg.get("script") or "")
        if ":" not in ref:
            raise ConfigError("auth.script must be 'package.module:function'")
        module_name, _, func_name = ref.partition(":")
        try:
            func = getattr(importlib.import_module(module_name), func_name)
        except (ImportError, AttributeError) as exc:
            raise ConfigError(f"Cannot load auth.script '{ref}': {exc}") from exc
        func(page=session.ensure_page(), persona=dict(persona), env=dict(self.cfg.env), config=self.cfg.data)
