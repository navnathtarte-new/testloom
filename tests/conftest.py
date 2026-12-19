from __future__ import annotations

import functools
import glob
import http.server
import os
import socketserver
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ai_test_agent.core.util import deep_merge  # noqa: E402

SITE = ROOT / "examples" / "demo-app" / "site"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("ATA_") and key not in ("ATA_TEST_BROWSER_EXECUTABLE", "ATA_LIVE_LLM"):
            monkeypatch.delenv(key, raising=False)
    for key in ("GITHUB_STEP_SUMMARY", "TF_BUILD"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(scope="session")
def demo_url() -> Any:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(SITE)))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _find_browser() -> Optional[Dict[str, Any]]:
    from playwright.sync_api import sync_playwright

    candidates: List[Dict[str, Any]] = []
    if os.environ.get("ATA_TEST_BROWSER_EXECUTABLE"):
        candidates.append({"executable_path": os.environ["ATA_TEST_BROWSER_EXECUTABLE"]})
    candidates.append({})
    base = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.cache"), "ms-playwright")
    for pattern in ("chromium_headless_shell-*/*/chrome-headless-shell*", "chromium_headless_shell-*/*/headless_shell*",
                    "chromium-*/*/chrome.exe", "chromium-*/*/chrome"):
        for exe in sorted(glob.glob(os.path.join(base, pattern)), reverse=True):
            if os.path.isfile(exe):
                candidates.append({"executable_path": exe})
    candidates += [{"channel": "chrome"}, {"channel": "msedge"}]
    with sync_playwright() as p:
        for cand in candidates:
            try:
                browser = p.chromium.launch(headless=True, **cand)
                browser.close()
                return cand
            except Exception:
                continue
    return None


@pytest.fixture(scope="session")
def browser_overrides() -> Dict[str, Any]:
    try:
        found = _find_browser()
    except Exception:
        found = None
    if found is None:
        pytest.skip("No launchable Chromium/Chrome/Edge found for browser tests")
    return found


def base_config(demo_url: str, browser: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "project": {"name": "e2e"},
        "environments": {"local": {"base_url": demo_url}},
        "default_persona": "shopper",
        "personas": {"shopper": {"username": "demo.user", "password": "demo-pass-123"},
                     "anonymous": {"auth_strategy": "none"}},
        "auth": {"strategy": "form", "login_url": "/login.html",
                 "form": {"username_selector": "#username", "password_selector": "#password",
                          "submit_selector": "[data-test=login-button]"},
                 "success": {"url_contains": "/inventory.html", "timeout_s": 15},
                 "logged_out": {"url_contains": ["/login.html"]}},
        "browser": dict({"headless": True, "test_id_attributes": ["data-test"]}, **browser),
        "llm": {"provider": "tests.fakes:ScriptedProvider", "model": "scripted", "pricing": {"input_per_mtok": 1, "output_per_mtok": 1}},
        "learning": {"dir": ".ata"},
        "reporting": {"output_dir": "results"},
        "agent": {"interactive": False, "max_minutes": 5},
        "data": {"vars": {"locked_user": "locked.user", "locked_password": "demo-pass-123"}},
    }


@pytest.fixture
def make_project(tmp_path: Path, demo_url: str, browser_overrides: Dict[str, Any]) -> Any:
    def _make(tests: Optional[List[Dict[str, Any]]] = None, overrides: Optional[Dict[str, Any]] = None,
              charters: Optional[List[Dict[str, Any]]] = None) -> Path:
        project = tmp_path / "proj"
        (project / "testcases").mkdir(parents=True, exist_ok=True)
        cfg = deep_merge(base_config(demo_url, browser_overrides), overrides or {})
        (project / "project.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        if tests is not None:
            (project / "testcases" / "tests.yaml").write_text(yaml.safe_dump({"tests": tests}, sort_keys=False), encoding="utf-8")
        if charters is not None:
            (project / "charters").mkdir(exist_ok=True)
            (project / "charters" / "c.yaml").write_text(yaml.safe_dump({"charters": charters}, sort_keys=False), encoding="utf-8")
        return project

    return _make


@pytest.fixture
def plain_project(tmp_path: Path) -> Any:
    """A project without browser requirements (for config/source/unit tests)."""
    def _make(cfg: Dict[str, Any], files: Optional[Dict[str, str]] = None) -> Path:
        project = tmp_path / "plain"
        project.mkdir(parents=True, exist_ok=True)
        (project / "project.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        for rel, text in (files or {}).items():
            path = project / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
        return project

    return _make
