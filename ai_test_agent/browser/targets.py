"""Resolve agent/replay targets to Playwright elements, and build replay-grade locator descriptors."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from urllib.parse import urlparse

from ai_test_agent.core.errors import ToolError

if TYPE_CHECKING:  # pragma: no cover
    from ai_test_agent.browser.session import BrowserSession

TARGET_KEYS = ("testid", "role", "label", "placeholder", "text", "selector")
_ARIA_ROLES = {
    "alert", "alertdialog", "application", "article", "banner", "blockquote", "button", "caption", "cell", "checkbox",
    "code", "columnheader", "combobox", "complementary", "contentinfo", "definition", "deletion", "dialog", "directory",
    "document", "emphasis", "feed", "figure", "form", "generic", "grid", "gridcell", "group", "heading", "img",
    "insertion", "link", "list", "listbox", "listitem", "log", "main", "marquee", "math", "meter", "menu", "menubar",
    "menuitem", "menuitemcheckbox", "menuitemradio", "navigation", "none", "note", "option", "paragraph",
    "presentation", "progressbar", "radio", "radiogroup", "region", "row", "rowgroup", "rowheader", "scrollbar",
    "search", "searchbox", "separator", "slider", "spinbutton", "status", "strong", "subscript", "superscript",
    "switch", "tab", "table", "tablist", "tabpanel", "term", "textbox", "time", "timer", "toolbar", "tooltip", "tree",
    "treegrid", "treeitem",
}


def css_escape(value: str) -> str:
    return re.sub(r"([^A-Za-z0-9_-])", lambda m: "\\" + m.group(1), value)


def _attr_value(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


@dataclass
class Resolved:
    element: Any
    frame: Any
    kind: str  # handle | locator
    description: str
    ref: str = ""
    role: str = ""
    name: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


def describe_target(target: Dict[str, Any]) -> str:
    if not target:
        return "element"
    if target.get("ref"):
        return f"ref {target['ref']}"
    for key in TARGET_KEYS:
        if target.get(key):
            if key == "role":
                return f"{target['role']} {target.get('name', '')!r}".strip()
            return f"{key} {target[key]!r}"
    return "element"


class TargetResolver:
    def __init__(self, session: "BrowserSession"):
        self.session = session

    # ------------------------------------------------------------------ roots
    def _root(self, frame_hint: Any = None) -> Any:
        page = self.session.ensure_page()
        if not frame_hint:
            return page
        if isinstance(frame_hint, dict):
            name, url_part = frame_hint.get("name") or "", frame_hint.get("url") or ""
        else:
            name, url_part = str(frame_hint), str(frame_hint)
        for frame in page.frames:
            if frame == page.main_frame:
                continue
            if (name and frame.name == name) or (url_part and url_part in frame.url):
                return frame
        raise ToolError(f"Frame {frame_hint!r} not found on the current page")

    def build_locator(self, root: Any, target: Dict[str, Any]) -> Any:
        exact = bool(target.get("exact", False))
        if target.get("testid"):
            attrs = [target["testid_attr"]] if target.get("testid_attr") else self.session.test_id_attributes
            loc = root.locator(", ".join(f'[{a}="{_attr_value(target["testid"])}"]' for a in attrs))
        elif target.get("role"):
            role = str(target["role"]).strip().lower()
            if role not in _ARIA_ROLES:
                raise ToolError(f"'{role}' is not an ARIA role usable as a target. Use a ref from browser_snapshot or a text/selector target.")
            loc = root.get_by_role(role, name=target["name"], exact=exact) if target.get("name") else root.get_by_role(role)
        elif target.get("label"):
            loc = root.get_by_label(str(target["label"]), exact=exact)
        elif target.get("placeholder"):
            loc = root.get_by_placeholder(str(target["placeholder"]), exact=exact)
        elif target.get("text"):
            loc = root.get_by_text(str(target["text"]), exact=exact)
        elif target.get("selector"):
            loc = root.locator(str(target["selector"]))
        else:
            raise ToolError("A target needs 'ref' or one of: " + ", ".join(TARGET_KEYS))
        if target.get("has_text"):
            loc = loc.filter(has_text=str(target["has_text"]))
        if target.get("nth") is not None:
            loc = loc.nth(int(target["nth"]))
        return loc

    # --------------------------------------------------------------- resolve
    def resolve(self, ref: Optional[str] = None, target: Optional[Dict[str, Any]] = None,
                wait_s: Optional[float] = None, require_unique: bool = True) -> Resolved:
        target = dict(target or {})
        ref = ref or target.pop("ref", None)
        if ref:
            handle = self.session.snapshots.resolve_ref(ref)
            info = self.session.snapshots.refs.get(ref)
            role, name = (info.role, info.name) if info else ("", "")
            return Resolved(handle, info.frame if info else self.session.page.main_frame, "handle",
                            f"{role} {name!r} [ref={ref}]".strip(), ref=ref, role=role, name=name)
        if not any(target.get(k) for k in TARGET_KEYS):
            raise ToolError("Provide 'ref' (from browser_snapshot) or a 'target' object with one of: " + ", ".join(TARGET_KEYS))
        root = self._root(target.get("frame"))
        loc = self.build_locator(root, target)
        wait_s = self.session.action_timeout_ms / 1000.0 if wait_s is None else wait_s
        count = self._wait_count(loc, wait_s)
        desc = describe_target(target)
        if count == 0:
            raise ToolError(f"No element found for {desc} (waited {wait_s:.0f}s). Take a browser_snapshot to see what is on the page.")
        if count > 1 and require_unique and target.get("nth") is None:
            visible = [i for i in range(min(count, 25)) if self._safe_visible(loc.nth(i))]
            if len(visible) == 1:
                loc = loc.nth(visible[0])
            else:
                raise ToolError(f"{count} elements match {desc}. Use a ref from browser_snapshot, set exact=true, or add 'nth' (0-based).")
        frame = root.main_frame if hasattr(root, "main_frame") else root
        return Resolved(loc, frame, "locator", desc, role=str(target.get("role") or ""), name=str(target.get("name") or ""))

    @staticmethod
    def _safe_visible(loc: Any) -> bool:
        try:
            return bool(loc.is_visible())
        except Exception:
            return False

    def _wait_count(self, loc: Any, wait_s: float) -> int:
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            try:
                count = loc.count()
            except Exception as exc:
                raise ToolError(f"Invalid target: {str(exc).splitlines()[0]}") from exc
            if count > 0 or time.monotonic() >= deadline:
                return count
            try:
                self.session.page.wait_for_timeout(200)
            except Exception:
                return count

    # ------------------------------------------------------------ descriptors
    def descriptor(self, resolved: Resolved) -> Dict[str, Any]:
        """Build a replay descriptor: ranked, uniqueness-checked locator candidates for an element."""
        try:
            handle = resolved.element if resolved.kind == "handle" else resolved.element.element_handle(timeout=2000)
        except Exception:
            return {}
        frame = resolved.frame
        desc = self.session.snapshots.describe(frame, handle)
        if not desc:
            return {}
        tag = desc.get("tag", "")
        role = desc.get("role") or resolved.role or ""
        name = desc.get("name") or resolved.name or ""
        cands: List[Dict[str, Any]] = []
        if desc.get("testid"):
            attr, value = desc["testid"]
            cands.append({"testid": value, "testid_attr": attr})
        if desc.get("id"):
            cands.append({"selector": f"#{css_escape(desc['id'])}"})
        if role in _ARIA_ROLES and name:
            cands.append({"role": role, "name": name, "exact": True})
        if desc.get("label") and tag in ("input", "select", "textarea"):
            cands.append({"label": desc["label"], "exact": True})
        if desc.get("placeholder"):
            cands.append({"placeholder": desc["placeholder"], "exact": True})
        if desc.get("name_attr") and tag in ("input", "select", "textarea", "button"):
            cands.append({"selector": f'{tag}[name="{_attr_value(desc["name_attr"])}"]'})
        text = desc.get("text") or ""
        if text and len(text) <= 60 and tag not in ("input", "select", "textarea", "body", "html"):
            cands.append({"text": text, "exact": True})
        if desc.get("css"):
            cands.append({"selector": desc["css"]})
        root = frame
        try:
            page = self.session.page
            if frame == page.main_frame:
                root = page
        except Exception:
            pass
        unique: List[Dict[str, Any]] = []
        for cand in cands:
            try:
                if self.build_locator(root, cand).count() == 1:
                    unique.append(cand)
            except Exception:
                continue
            if len(unique) >= 4:
                break
        if not unique and cands:
            unique = [cands[-1]]
        out: Dict[str, Any] = {"primary": unique[0] if unique else {}, "alternatives": unique[1:],
                               "role": role, "name": name[:120]}
        try:
            if frame != self.session.page.main_frame:
                out["frame"] = {"name": frame.name, "url": urlparse(frame.url).path}
        except Exception:
            pass
        return out

    def resolve_descriptor(self, desc: Dict[str, Any], wait_s: float) -> Resolved:
        candidates = [c for c in [desc.get("primary")] + list(desc.get("alternatives") or []) if c]
        if not candidates:
            raise ToolError("Recorded target has no locator candidates")
        root = self._root(desc.get("frame"))
        locs = []
        for cand in candidates:
            try:
                locs.append((cand, self.build_locator(root, cand)))
            except ToolError:
                continue
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            for cand, loc in locs:
                try:
                    count = loc.count()
                except Exception:
                    continue
                if count == 1:
                    frame = root.main_frame if hasattr(root, "main_frame") else root
                    return Resolved(loc, frame, "locator", describe_target(cand), role=desc.get("role", ""), name=desc.get("name", ""))
                if count > 1:
                    visible = [i for i in range(min(count, 10)) if self._safe_visible(loc.nth(i))]
                    if len(visible) == 1:
                        frame = root.main_frame if hasattr(root, "main_frame") else root
                        return Resolved(loc.nth(visible[0]), frame, "locator", describe_target(cand),
                                        role=desc.get("role", ""), name=desc.get("name", ""))
            if time.monotonic() >= deadline:
                break
            self.session.page.wait_for_timeout(250)
        names = ", ".join(describe_target(c) for c in candidates)
        raise ToolError(f"Recorded element not found or not unique ({names})")
