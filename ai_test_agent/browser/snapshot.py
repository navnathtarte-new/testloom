"""Page snapshots with stable element references across frames."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ai_test_agent.core.errors import StaleRefError, ToolError

if TYPE_CHECKING:  # pragma: no cover
    from ai_test_agent.browser.session import BrowserSession

SNAPSHOT_JS = (Path(__file__).with_name("snapshot.js")).read_text(encoding="utf-8")

_RESOLVE_JS = "(ref) => { const s = window.__ata; const el = s && s.refs && s.refs.get(ref); return (el && el.isConnected) ? el : null; }"


@dataclass
class RefInfo:
    ref: str
    frame: Any
    role: str
    name: str
    testid: str
    nav_gen: int


class Snapshotter:
    def __init__(self, session: "BrowserSession"):
        self.session = session
        self.counter = 0
        self.refs: Dict[str, RefInfo] = {}

    def _frames(self) -> List[Tuple[str, Any]]:
        page = self.session.page
        frames: List[Tuple[str, Any]] = [("", page.main_frame)]
        for frame in page.frames:
            if frame == page.main_frame or frame.is_detached():
                continue
            try:
                element = frame.frame_element()
                if not element.is_visible():
                    continue
            except Exception:
                continue
            frames.append((frame.name or frame.url, frame))
        return frames

    def _evaluate(self, frame: Any, opts: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            return frame.evaluate(SNAPSHOT_JS, opts)
        except Exception as exc:  # cross-origin restrictions, navigation races
            if "Execution context was destroyed" in str(exc) or "navigat" in str(exc).lower():
                self.session.settle()
                try:
                    return frame.evaluate(SNAPSHOT_JS, opts)
                except Exception:
                    return None
            return None

    def take(self, contains: str = "", scope_ref: str = "", viewport_only: bool = False,
             max_chars: Optional[int] = None) -> str:
        session = self.session
        page = session.page
        max_chars = int(max_chars or session.cfg.get("agent.snapshot_max_chars", 24000))
        base_opts = {
            "contains": contains or "",
            "viewportOnly": bool(viewport_only),
            "testIdAttributes": session.test_id_attributes,
        }
        try:
            title = page.title()
        except Exception:
            title = ""
        header = [f"Page: {title!r} | URL: {session.display_url(page.url)}"]
        if len(session.pages) > 1:
            header.append(f"Tabs: {len(session.pages)} open, active tab {session.pages.index(page) + 1} (use browser_tabs to switch)")

        sections: List[str] = []
        modals: List[str] = []
        alerts: List[str] = []
        truncated = 0
        frames = self._frames()
        if scope_ref:
            info = self.refs.get(scope_ref)
            handle = self.resolve_ref(scope_ref)
            frames = [("", info.frame if info else page.main_frame)]
            base_opts["root"] = handle
        remaining = max_chars
        for label, frame in frames:
            opts = dict(base_opts, base=self.counter, maxChars=max(2000, remaining))
            result = self._evaluate(frame, opts)
            if not result:
                if label:
                    sections.append(f"[frame {label!r}: not accessible]")
                continue
            self.counter = max(self.counter, int(result.get("max") or 0))
            for ref, meta in (result.get("refs") or {}).items():
                role, name, testid = (list(meta) + ["", "", ""])[:3]
                self.refs[ref] = RefInfo(ref, frame, role, name, testid, session.nav_gen)
            text = result.get("text") or ""
            truncated += int(result.get("truncated") or 0)
            modals.extend(result.get("modals") or [])
            alerts.extend(result.get("alerts") or [])
            if label:
                sections.append(f"[frame {label!r}]\n{text}" if text else f"[frame {label!r}: empty]")
            else:
                sections.append(text or "(page has no visible content)")
            remaining = max(2000, remaining - len(text))
        if modals:
            header.append("Open dialog(s): " + "; ".join(repr(m) for m in modals[:3]))
        if alerts:
            header.append("Alerts/status messages: " + "; ".join(repr(a) for a in dict.fromkeys(alerts)))
        body = "\n".join(sections)
        footer = []
        if truncated:
            footer.append(f"[{truncated} more lines omitted - use browser_snapshot with 'contains' to search, or viewport_only after scrolling]")
        if contains and not body.strip():
            footer.append(f"[no elements matching {contains!r}]")
        return "\n".join(header + [body] + footer)

    def resolve_ref(self, ref: str) -> Any:
        ref = (ref or "").strip()
        if ref.startswith("[ref=") and ref.endswith("]"):
            ref = ref[5:-1]
        info = self.refs.get(ref)
        if not info:
            raise ToolError(f"Unknown ref '{ref}'. Take a browser_snapshot and use a ref from it.")
        try:
            if info.frame.is_detached():
                raise StaleRefError(f"Ref '{ref}' belongs to a frame that no longer exists. Take a new browser_snapshot.")
            handle = info.frame.evaluate_handle(_RESOLVE_JS, ref)
            element = handle.as_element()
        except StaleRefError:
            raise
        except Exception as exc:
            raise StaleRefError(f"Ref '{ref}' could not be resolved ({exc}). Take a new browser_snapshot.") from exc
        if element is None:
            raise StaleRefError(
                f"Ref '{ref}' ({info.role} {info.name!r}) is stale - the page changed since the snapshot. "
                "Take a new browser_snapshot and use the new ref."
            )
        return element

    def describe(self, frame: Any, handle: Any) -> Dict[str, Any]:
        try:
            return frame.evaluate(SNAPSHOT_JS, {"describe": handle, "testIdAttributes": self.session.test_id_attributes}) or {}
        except Exception:
            return {}
