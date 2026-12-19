"""Browser lifecycle: one BrowserManager per worker thread, one BrowserSession (context) per test."""
from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from ai_test_agent.config.loader import Config
from ai_test_agent.core.errors import BrowserError
from ai_test_agent.core.events import Console
from ai_test_agent.core.redaction import Redactor, scrub_evidence_file
from ai_test_agent.core.util import ensure_dir, has_display, is_ci, parse_bool, slugify

_MAX_LOG = 300
_IGNORED_RESOURCE_TYPES = {"websocket", "eventsource", "manifest", "other"}


def _mode(value: Any, default: str = "off") -> str:
    if value is True:
        return "on"
    if value is False or value is None:
        return "off"
    return str(value or default)


class BrowserManager:
    """Owns a Playwright instance and a browser. Not thread-safe: create one per worker thread."""

    def __init__(self, cfg: Config, console: Console, redactor: Redactor):
        self.cfg = cfg
        self.console = console
        self.redactor = redactor
        self.bcfg = cfg.section("browser")
        self._pw = None
        self.browser = None
        self.connected_over_cdp = False

    @property
    def headless(self) -> bool:
        value = self.bcfg.get("headless", "auto")
        if isinstance(value, str) and value.lower() == "auto":
            return is_ci() or not has_display()
        return parse_bool(value, True)

    def start(self) -> "BrowserManager":
        if self.browser is not None and self.browser.is_connected():
            return self
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise BrowserError("Playwright is not installed. Run: pip install playwright") from exc
        if self._pw is None:
            self._pw = sync_playwright().start()
        cdp = str(self.bcfg.get("connect_cdp") or "").strip()
        try:
            if cdp:
                self.browser = self._pw.chromium.connect_over_cdp(cdp, timeout=30000)
                self.connected_over_cdp = True
            else:
                engine_name = str(self.bcfg.get("engine") or "chromium")
                engine = getattr(self._pw, engine_name)
                kwargs: Dict[str, Any] = {"headless": self.headless, "args": list(self.bcfg.get("args") or [])}
                if self.bcfg.get("channel"):
                    kwargs["channel"] = self.bcfg["channel"]
                if self.bcfg.get("executable_path"):
                    kwargs["executable_path"] = self.bcfg["executable_path"]
                if self.bcfg.get("slow_mo_ms"):
                    kwargs["slow_mo"] = float(self.bcfg["slow_mo_ms"])
                if self.bcfg.get("proxy"):
                    kwargs["proxy"] = {"server": self.bcfg["proxy"]}
                self.browser = engine.launch(**kwargs)
        except Exception as exc:
            hint = ""
            if "Executable doesn't exist" in str(exc) or "executable" in str(exc).lower():
                hint = (" Install a browser with 'python -m playwright install chromium', or use an installed one via "
                        "browser.channel: chrome|msedge or browser.executable_path.")
            raise BrowserError(f"Could not start the browser: {str(exc).splitlines()[0]}.{hint}") from exc
        return self

    def version(self) -> str:
        try:
            return self.browser.version if self.browser else ""
        except Exception:
            return ""

    def devices(self) -> Dict[str, Any]:
        return self._pw.devices if self._pw else {}

    def new_session(self, test_dir: Path, context_options: Optional[Dict[str, Any]] = None,
                    label: str = "", trace_title: str = "") -> "BrowserSession":
        self.start()
        bcfg = self.bcfg
        record = bcfg.get("record") or {}
        ensure_dir(test_dir)
        reuse = self.connected_over_cdp and bool(bcfg.get("reuse_cdp_context")) and self.browser.contexts
        if reuse:
            context = self.browser.contexts[0]
            owns = False
        else:
            opts: Dict[str, Any] = {"accept_downloads": bool(bcfg.get("downloads", True)),
                                    "ignore_https_errors": bool(bcfg.get("ignore_https_errors"))}
            base_url = self.cfg.base_url
            if base_url:
                opts["base_url"] = base_url + "/"
            device = str(bcfg.get("device") or "")
            if device:
                if device not in self.devices():
                    raise BrowserError(f"Unknown browser.device '{device}'")
                opts.update(self.devices()[device])
            elif bcfg.get("viewport"):
                opts["viewport"] = {"width": int(bcfg["viewport"].get("width", 1440)), "height": int(bcfg["viewport"].get("height", 900))}
            else:
                opts["no_viewport"] = True
            if bcfg.get("locale"):
                opts["locale"] = bcfg["locale"]
            if bcfg.get("timezone"):
                opts["timezone_id"] = bcfg["timezone"]
            if _mode(record.get("video")) != "off":
                opts["record_video_dir"] = str(ensure_dir(test_dir / "video"))
            if record.get("har"):
                opts["record_har_path"] = str(test_dir / "network.har")
                opts["record_har_omit_content"] = True
            opts.update(context_options or {})
            context = self.browser.new_context(**opts)
            owns = True
        for script in bcfg.get("init_scripts") or []:
            path = self.cfg.resolve_path(script)
            if not path.is_file():
                raise BrowserError(f"browser.init_scripts file not found: {path}")
            context.add_init_script(path=str(path))
        tracing = _mode(record.get("trace"), "retain-on-failure") != "off"
        if tracing:
            try:
                context.tracing.start(screenshots=True, snapshots=True, sources=False, title=trace_title or label)
            except Exception:
                tracing = False
        session = BrowserSession(self, context, test_dir, owns_context=owns, tracing=tracing)
        return session

    def close(self) -> None:
        try:
            if self.browser is not None and not self.connected_over_cdp:
                self.browser.close()
        except Exception:
            pass
        self.browser = None
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None


class BrowserSession:
    """One isolated browser context for a test, with evidence capture and agent-facing helpers."""

    def __init__(self, manager: BrowserManager, context: Any, test_dir: Path, owns_context: bool = True, tracing: bool = False):
        from ai_test_agent.browser.snapshot import Snapshotter

        self.manager = manager
        self.cfg = manager.cfg
        self.redactor = manager.redactor
        self.context = context
        self.test_dir = Path(test_dir)
        self.owns_context = owns_context
        self.tracing = tracing
        bcfg = manager.bcfg
        self.action_timeout_ms = float(bcfg.get("action_timeout_s") or 15) * 1000
        self.navigation_timeout_ms = float(bcfg.get("navigation_timeout_s") or 45) * 1000
        self.test_id_attributes = list(bcfg.get("test_id_attributes") or ["data-testid"])
        self.default_dialog_accept = str(bcfg.get("dialogs") or "accept") == "accept"
        self.screenshot_format = str((bcfg.get("record") or {}).get("screenshot_format") or "jpeg")
        self.base_url = manager.cfg.base_url
        self.pages: List[Any] = []
        self.page: Any = None
        self.console_log: List[Dict[str, Any]] = []
        self.page_errors: List[Dict[str, Any]] = []
        self.http_errors: List[Dict[str, Any]] = []
        self.request_failures: List[Dict[str, Any]] = []
        self.dialogs: List[Dict[str, Any]] = []
        self.downloads: List[str] = []
        self.notices: List[str] = []
        self.visited: List[str] = []
        self.nav_gen = 0
        self._inflight: Dict[int, float] = {}
        self._armed_dialog: Optional[Dict[str, Any]] = None
        self._lock = threading.Lock()
        self._screenshot_seq = 0
        self.closed = False
        self.on_navigation: List[Callable[[str], None]] = []
        context.set_default_timeout(self.action_timeout_ms)
        context.set_default_navigation_timeout(self.navigation_timeout_ms)
        existing = list(context.pages) or [context.new_page()]
        for p in existing:
            self._attach(p)
        self.page = existing[0]
        context.on("page", self._on_new_page)
        self.snapshots = Snapshotter(self)

    # ----------------------------------------------------------- listeners
    def _attach(self, page: Any) -> None:
        if page in self.pages:
            return
        self.pages.append(page)
        page.on("console", lambda msg, p=page: self._on_console(p, msg))
        page.on("pageerror", lambda exc, p=page: self._append(self.page_errors, {"message": str(exc)[:1000], "url": self._safe_url(p)}))
        page.on("response", self._on_response)
        page.on("requestfailed", self._on_request_failed)
        page.on("request", self._on_request)
        page.on("requestfinished", self._on_request_done)
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)
        page.on("framenavigated", lambda frame, p=page: self._on_navigated(p, frame))
        page.on("close", lambda p=page: self._on_close(p))

    def _append(self, bucket: List[Dict[str, Any]], item: Dict[str, Any]) -> None:
        with self._lock:
            if len(bucket) < _MAX_LOG:
                bucket.append(item)

    @staticmethod
    def _safe_url(page: Any) -> str:
        try:
            return page.url
        except Exception:
            return ""

    def _on_console(self, page: Any, msg: Any) -> None:
        try:
            if msg.type in ("error", "warning"):
                self._append(self.console_log, {"type": msg.type, "text": self.redactor.redact(msg.text[:1000]), "url": self._safe_url(page)})
        except Exception:
            pass

    def _on_response(self, response: Any) -> None:
        try:
            if response.status >= 400:
                self._append(self.http_errors, {"status": response.status, "method": response.request.method,
                                                "url": self.redactor.redact(response.url[:500]), "type": response.request.resource_type})
        except Exception:
            pass

    def _on_request(self, request: Any) -> None:
        try:
            if request.resource_type not in _IGNORED_RESOURCE_TYPES:
                self._inflight[id(request)] = time.monotonic()
        except Exception:
            pass

    def _on_request_done(self, request: Any) -> None:
        self._inflight.pop(id(request), None)

    def _on_request_failed(self, request: Any) -> None:
        self._inflight.pop(id(request), None)
        try:
            failure = request.failure
            if failure and "ERR_ABORTED" not in str(failure):
                self._append(self.request_failures, {"url": self.redactor.redact(request.url[:500]), "error": str(failure), "method": request.method})
        except Exception:
            pass

    def _on_dialog(self, dialog: Any) -> None:
        armed = self._armed_dialog
        accept = armed["accept"] if armed else self.default_dialog_accept
        if dialog.type == "beforeunload":
            accept = True
        prompt_text = (armed or {}).get("prompt_text")
        try:
            if accept:
                dialog.accept(prompt_text) if prompt_text is not None and dialog.type == "prompt" else dialog.accept()
            else:
                dialog.dismiss()
        except Exception:
            pass
        self._armed_dialog = None
        entry = {"type": dialog.type, "message": dialog.message[:500], "action": "accepted" if accept else "dismissed"}
        self._append(self.dialogs, entry)
        self.notices.append(f"A browser {dialog.type} dialog appeared with message {dialog.message[:300]!r} and was {entry['action']}.")

    def _on_download(self, download: Any) -> None:
        try:
            target = ensure_dir(self.test_dir / "downloads") / slugify(download.suggested_filename or "download", 120)
            download.save_as(str(target))
            self.downloads.append(str(target))
            self.notices.append(f"File downloaded: {target.name} (saved as evidence).")
        except Exception as exc:
            self.notices.append(f"A download started but could not be saved: {exc}")

    def _on_navigated(self, page: Any, frame: Any) -> None:
        try:
            if frame == page.main_frame:
                self.nav_gen += 1
                url = frame.url
                if url and url != "about:blank":
                    self.visited.append(url)
                    for cb in list(self.on_navigation):
                        cb(url)
        except Exception:
            pass

    def _on_new_page(self, page: Any) -> None:
        self._attach(page)
        self.page = page
        self.notices.append(f"A new tab opened ({self.display_url(self._safe_url(page))}) and is now the active tab (tab {len(self.pages)}).")

    def _on_close(self, page: Any) -> None:
        if page in self.pages:
            self.pages.remove(page)
        if self.page is page:
            self.page = self.pages[-1] if self.pages else None
            if self.page is not None:
                self.notices.append(f"The active tab was closed; switched to tab {len(self.pages)} ({self.display_url(self._safe_url(self.page))}).")

    # -------------------------------------------------------------- helpers
    def display_url(self, url: str) -> str:
        return self.redactor.redact(url or "")

    def resolve_url(self, url: str) -> str:
        url = (url or "").strip()
        if not url:
            return self.base_url or "about:blank"
        if urlparse(url).scheme:
            return url
        if not self.base_url:
            raise BrowserError(f"Relative URL '{url}' needs environments.<env>.base_url to be configured")
        return urljoin(self.base_url + "/", url.lstrip("/"))

    def ensure_page(self) -> Any:
        if self.page is None or self.page.is_closed():
            self.page = self.context.new_page()
        return self.page

    def goto(self, url: str) -> Optional[int]:
        page = self.ensure_page()
        response = page.goto(self.resolve_url(url), wait_until="domcontentloaded", timeout=self.navigation_timeout_ms)
        self.settle()
        return response.status if response else None

    def settle(self, max_ms: int = 2500, quiet_ms: int = 300) -> None:
        """Wait until in-flight requests finish (bounded), so observations reflect the page state."""
        page = self.page
        if page is None:
            return
        deadline = time.monotonic() + max_ms / 1000.0
        quiet_since: Optional[float] = None
        while time.monotonic() < deadline:
            now = time.monotonic()
            stale = [k for k, started in self._inflight.items() if now - started > 10]
            for k in stale:
                self._inflight.pop(k, None)
            if not self._inflight:
                quiet_since = quiet_since or now
                if (now - quiet_since) * 1000 >= quiet_ms:
                    break
            else:
                quiet_since = None
            try:
                page.wait_for_timeout(50)
            except Exception:
                break
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass

    def arm_dialog(self, accept: bool, prompt_text: Optional[str] = None) -> None:
        self._armed_dialog = {"accept": accept, "prompt_text": prompt_text}

    def drain_notices(self) -> List[str]:
        notes, self.notices = self.notices, []
        return notes

    def screenshot(self, name: str = "", full_page: bool = False, element: Any = None) -> Optional[Path]:
        page = self.page
        if page is None:
            return None
        self._screenshot_seq += 1
        ext = "png" if self.screenshot_format == "png" else "jpg"
        fname = f"{self._screenshot_seq:03d}-{slugify(name or 'screenshot', 50)}.{ext}"
        path = ensure_dir(self.test_dir / "screenshots") / fname
        kwargs: Dict[str, Any] = {"path": str(path), "type": "png" if ext == "png" else "jpeg", "timeout": 15000}
        if ext == "jpg":
            kwargs["quality"] = 70
        try:
            if element is not None:
                element.screenshot(**kwargs)
            else:
                page.screenshot(full_page=full_page, **kwargs)
            return path
        except Exception:
            return None

    def current_url(self) -> str:
        return self._safe_url(self.page) if self.page is not None else ""

    def title(self) -> str:
        try:
            return self.page.title() if self.page is not None else ""
        except Exception:
            return ""

    def page_state(self) -> str:
        return f"Page: {self.title()!r} | URL: {self.display_url(self.current_url())}"

    def storage_state(self, path: Path) -> None:
        ensure_dir(Path(path).parent)
        self.context.storage_state(path=str(path))

    def close(self, keep_trace: bool, keep_video: bool) -> Dict[str, str]:
        artifacts: Dict[str, str] = {}
        if self.closed:
            return artifacts
        self.closed = True
        if self.tracing:
            try:
                if keep_trace:
                    trace_path = self.test_dir / "trace.zip"
                    self.context.tracing.stop(path=str(trace_path))
                    try:
                        scrub_evidence_file(trace_path, self.redactor)
                        artifacts["trace"] = str(trace_path)
                    except Exception:
                        trace_path.unlink(missing_ok=True)  # never keep a trace that could not be scrubbed
                else:
                    self.context.tracing.stop()
            except Exception:
                pass
        videos = []
        for page in list(self.pages):
            try:
                if page.video:
                    videos.append(page.video)
            except Exception:
                pass
        if self.owns_context:
            try:
                self.context.close()
            except Exception:
                pass
        video_dir = self.test_dir / "video"
        if videos and keep_video:
            try:
                artifacts["video"] = str(videos[0].path())
            except Exception:
                pass
        elif video_dir.exists() and not keep_video:
            shutil.rmtree(video_dir, ignore_errors=True)
        har = self.test_dir / "network.har"
        if har.exists():
            try:
                scrub_evidence_file(har, self.redactor)
                artifacts["har"] = str(har)
            except Exception:
                har.unlink(missing_ok=True)
        return artifacts
