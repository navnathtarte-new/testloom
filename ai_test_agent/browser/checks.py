"""Deterministic verification checks with auto-retry polling (used by the verify tool and replay)."""
from __future__ import annotations

import difflib
import re
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from ai_test_agent.core.errors import StaleRefError, ToolError
from ai_test_agent.core.util import normalize_space

if TYPE_CHECKING:  # pragma: no cover
    from ai_test_agent.browser.session import BrowserSession
    from ai_test_agent.browser.targets import TargetResolver

CHECKS = {
    "text_visible": "The text appears in the visible page (or inside the target element).",
    "text_not_visible": "The text does not appear in the visible page (or target).",
    "element_visible": "The target element is visible.",
    "element_hidden": "The target element is hidden or absent.",
    "element_enabled": "The target element is enabled.",
    "element_disabled": "The target element is disabled.",
    "element_checked": "The target checkbox/radio/switch is checked.",
    "element_unchecked": "The target checkbox/radio/switch is not checked.",
    "value_equals": "The input/select value (or selected option text) equals 'value'.",
    "value_contains": "The input/select value contains 'value'.",
    "text_equals": "The target element's text equals 'value'.",
    "text_contains": "The target element's text contains 'value'.",
    "url_contains": "The current URL contains 'value'.",
    "url_matches": "The current URL matches the regular expression 'value'.",
    "title_contains": "The page title contains 'value'.",
    "count_equals": "The number of elements matching the target equals 'count' (target must not be a ref).",
    "attribute_equals": "The target element's attribute 'attribute' equals 'value'.",
}
ELEMENT_CHECKS = {
    "element_visible", "element_hidden", "element_enabled", "element_disabled", "element_checked", "element_unchecked",
    "value_equals", "value_contains", "text_equals", "text_contains", "count_equals", "attribute_equals",
}

_VISIBLE_TEXT_JS = "() => (document.body ? (document.body.innerText || '') : '')"
_VALUE_JS = ("(el) => el.tagName === 'SELECT' ? [el.value, Array.from(el.selectedOptions).map(o => o.text.trim()).join(', ')]"
             " : [('value' in el ? String(el.value) : (el.innerText || '')), '']")


def _cmp(actual: str, expected: str, exact: bool, mode: str) -> bool:
    a, e = normalize_space(actual), normalize_space(expected)
    if not exact:
        a, e = a.lower(), e.lower()
    return a == e if mode == "equals" else e in a


class CheckRunner:
    def __init__(self, session: "BrowserSession", resolver: "TargetResolver"):
        self.session = session
        self.resolver = resolver

    def _visible_text(self) -> str:
        parts = []
        page = self.session.page
        for frame in page.frames:
            try:
                if frame.is_detached():
                    continue
                parts.append(frame.evaluate(_VISIBLE_TEXT_JS) or "")
            except Exception:
                continue
        return "\n".join(parts)

    def _closest(self, needle: str, haystack: str) -> str:
        lines = [normalize_space(l) for l in haystack.splitlines() if l.strip()][:3000]
        match = difflib.get_close_matches(normalize_space(needle), lines, n=1, cutoff=0.45)
        return f" Closest visible text: {match[0][:200]!r}." if match else ""

    def _poll(self, fn: Callable[[], Tuple[bool, str]], timeout_s: float) -> Tuple[bool, str]:
        deadline = time.monotonic() + max(0.0, timeout_s)
        ok, actual = False, ""
        while True:
            try:
                ok, actual = fn()
            except (ToolError, StaleRefError) as exc:
                ok, actual = False, str(exc)
            except Exception as exc:
                ok, actual = False, str(exc).splitlines()[0]
            if ok or time.monotonic() >= deadline:
                return ok, actual
            try:
                self.session.page.wait_for_timeout(250)
            except Exception:
                return ok, actual

    def run(self, check: str, ref: Optional[str] = None, target: Optional[Dict[str, Any]] = None,
            descriptor: Optional[Dict[str, Any]] = None, text: str = "", value: Any = None, count: Optional[int] = None,
            attribute: str = "", exact: bool = False, timeout_s: float = 5.0) -> Dict[str, Any]:
        if check not in CHECKS:
            raise ToolError(f"Unknown check '{check}'. Valid checks: {', '.join(CHECKS)}")
        expected_value = "" if value is None else str(value)
        has_target = bool(ref or (target and any(target.values())) or descriptor)
        if check in ELEMENT_CHECKS and not has_target:
            raise ToolError(f"Check '{check}' needs a ref or target")
        if check == "count_equals" and ref:
            raise ToolError("count_equals needs a 'target' (role/text/selector), not a ref")

        def element(require_unique: bool = True) -> Any:
            if descriptor:
                return self.resolver.resolve_descriptor(descriptor, wait_s=0).element
            return self.resolver.resolve(ref=ref, target=target, wait_s=0, require_unique=require_unique).element

        page = self.session.page
        result: Tuple[bool, str]
        expected_desc = expected_value
        if check in ("text_visible", "text_not_visible"):
            needle = text or expected_value
            if not needle:
                raise ToolError(f"Check '{check}' needs 'text'")
            expected_desc = needle
            want = check == "text_visible"

            def fn() -> Tuple[bool, str]:
                hay = element().inner_text() if has_target else self._visible_text()
                found = _cmp(hay, needle, exact, "contains")
                return (found == want), ("found" if found else "not found")
            result = self._poll(fn, timeout_s)
            if not result[0] and want:
                try:
                    hay = element().inner_text() if has_target else self._visible_text()
                    result = (False, "not found." + self._closest(needle, hay))
                except Exception:
                    pass
        elif check in ("element_visible", "element_hidden"):
            want = check == "element_visible"

            def fn() -> Tuple[bool, str]:
                try:
                    visible = bool(element().is_visible())
                except (ToolError, StaleRefError):
                    visible = False
                return (visible == want), ("visible" if visible else "hidden/absent")
            result = self._poll(fn, timeout_s)
        elif check in ("element_enabled", "element_disabled"):
            want = check == "element_enabled"
            result = self._poll(lambda: ((e := element().is_enabled()) == want, "enabled" if e else "disabled"), timeout_s)
        elif check in ("element_checked", "element_unchecked"):
            want = check == "element_checked"
            result = self._poll(lambda: ((c := element().is_checked()) == want, "checked" if c else "unchecked"), timeout_s)
        elif check in ("value_equals", "value_contains"):
            mode = "equals" if check == "value_equals" else "contains"

            def fn() -> Tuple[bool, str]:
                raw, label = element().evaluate(_VALUE_JS)
                ok = _cmp(raw, expected_value, exact, mode) or (bool(label) and _cmp(label, expected_value, exact, mode))
                return ok, label or raw
            result = self._poll(fn, timeout_s)
        elif check in ("text_equals", "text_contains"):
            mode = "equals" if check == "text_equals" else "contains"
            result = self._poll(lambda: (_cmp(t := element().inner_text(), expected_value, exact, mode), normalize_space(t)[:300]), timeout_s)
        elif check == "url_contains":
            result = self._poll(lambda: (expected_value in (u := page.url), u), timeout_s)
        elif check == "url_matches":
            pattern = re.compile(expected_value)
            result = self._poll(lambda: (bool(pattern.search(u := page.url)), u), timeout_s)
        elif check == "title_contains":
            result = self._poll(lambda: (_cmp(t := page.title(), expected_value, exact, "contains"), t), timeout_s)
        elif check == "count_equals":
            if count is None:
                raise ToolError("count_equals needs 'count'")
            expected_desc = str(count)

            def fn() -> Tuple[bool, str]:
                if descriptor:
                    loc = self.resolver.build_locator(self.resolver._root(descriptor.get("frame")), descriptor.get("primary") or {})
                else:
                    loc = self.resolver.build_locator(self.resolver._root((target or {}).get("frame")), target or {})
                n = loc.count()
                return n == int(count), str(n)
            result = self._poll(fn, timeout_s)
        else:  # attribute_equals
            if not attribute:
                raise ToolError("attribute_equals needs 'attribute'")
            result = self._poll(lambda: (_cmp(a := (element().get_attribute(attribute) or ""), expected_value, exact, "equals"), a), timeout_s)

        passed, actual = result
        return {
            "check": check,
            "passed": bool(passed),
            "expected": expected_desc,
            "actual": self.session.redactor.redact(str(actual))[:500],
            "exact": bool(exact),
        }


def check_summary(res: Dict[str, Any], label: str = "") -> str:
    status = "PASS" if res.get("passed") else "FAIL"
    target = f" on {label}" if label else ""
    return f"{status} {res['check']}{target}: expected {res.get('expected')!r}, actual {res.get('actual')!r}"


def list_checks() -> List[str]:
    return list(CHECKS)
