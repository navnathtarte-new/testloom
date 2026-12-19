"""Passive quality monitors used by explore mode (and recorded for every test)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List

from ai_test_agent.core.util import sha1

if TYPE_CHECKING:  # pragma: no cover
    from ai_test_agent.browser.session import BrowserSession

AUDIT_JS = r"""() => {
  const issues = [];
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const vis = (el) => { const s = getComputedStyle(el); const r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && (r.width > 0 || r.height > 0); };
  const desc = (el) => { let d = el.tagName.toLowerCase(); if (el.id) d += '#' + el.id;
    else if (typeof el.className === 'string' && el.className.trim()) d += '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.');
    return d; };
  document.querySelectorAll('img').forEach((img) => {
    if (vis(img) && img.complete && img.naturalWidth === 0 && img.getAttribute('src'))
      issues.push({type: 'broken_image', severity: 'minor', message: 'Image failed to load: ' + img.getAttribute('src'), element: desc(img)});
    if (vis(img) && !img.hasAttribute('alt'))
      issues.push({type: 'accessibility', rule: 'image-alt', severity: 'minor', message: 'Image has no alt attribute', element: desc(img)});
  });
  document.querySelectorAll('input:not([type=hidden]):not([type=button]):not([type=submit]):not([type=reset]):not([type=image]),select,textarea').forEach((el) => {
    if (!vis(el)) return;
    const named = (el.labels && el.labels.length) || el.getAttribute('aria-label') || el.getAttribute('aria-labelledby') || el.getAttribute('title');
    if (!named) issues.push({type: 'accessibility', rule: 'label', severity: 'minor',
      message: 'Form control has no label' + (el.getAttribute('placeholder') ? ' (placeholder only: "' + el.getAttribute('placeholder') + '")' : ''), element: desc(el)});
  });
  document.querySelectorAll('button,a[href],[role=button],[role=link]').forEach((el) => {
    if (!vis(el)) return;
    const img = el.querySelector('img[alt]');
    const name = norm(el.getAttribute('aria-label') || el.innerText || el.getAttribute('title') || (img ? img.alt : ''));
    if (!name && !el.getAttribute('aria-labelledby'))
      issues.push({type: 'accessibility', rule: 'name', severity: 'minor', message: el.tagName.toLowerCase() + ' has no accessible name', element: desc(el)});
  });
  const ids = {};
  document.querySelectorAll('[id]').forEach((el) => { ids[el.id] = (ids[el.id] || 0) + 1; });
  Object.entries(ids).filter(([, v]) => v > 1).slice(0, 5).forEach(([k, v]) =>
    issues.push({type: 'accessibility', rule: 'duplicate-id', severity: 'trivial', message: 'Duplicate id "' + k + '" used ' + v + ' times'}));
  if (!document.documentElement.getAttribute('lang'))
    issues.push({type: 'accessibility', rule: 'html-lang', severity: 'trivial', message: '<html> element has no lang attribute'});
  if (!norm(document.title))
    issues.push({type: 'accessibility', rule: 'document-title', severity: 'minor', message: 'Page has no title'});
  return issues.slice(0, 60);
}"""


class Monitor:
    """Collects deduplicated quality signals from a browser session."""

    def __init__(self, session: "BrowserSession", settings: Dict[str, Any]):
        self.session = session
        self.settings = settings or {}
        self.signals: Dict[str, Dict[str, Any]] = {}
        self._audited: set = set()

    def _add(self, kind: str, severity: str, message: str, url: str, extra: Dict[str, Any] = None) -> None:
        key = sha1(f"{kind}|{message}|{url.split('?')[0]}")
        if key in self.signals:
            self.signals[key]["count"] += 1
            return
        item = {"type": kind, "severity": severity, "message": message[:500], "url": url, "count": 1}
        item.update(extra or {})
        self.signals[key] = item

    def audit_current_page(self) -> None:
        s = self.settings
        page = self.session.page
        url = self.session.current_url()
        path_key = url.split("#")[0].split("?")[0]
        if not page or path_key in self._audited or not (s.get("accessibility", True) or s.get("broken_images", True)):
            return
        self._audited.add(path_key)
        try:
            issues = page.evaluate(AUDIT_JS) or []
        except Exception:
            return
        for issue in issues:
            if issue.get("type") == "broken_image" and not s.get("broken_images", True):
                continue
            if issue.get("type") == "accessibility" and not s.get("accessibility", True):
                continue
            message = issue.get("message", "")
            if issue.get("element"):
                message += f" ({issue['element']})"
            self._add(issue.get("type", "accessibility"), issue.get("severity", "minor"), message, url, {"rule": issue.get("rule", "")})

    def collect(self) -> List[Dict[str, Any]]:
        s = self.settings
        sess = self.session
        if s.get("console_errors", True):
            for entry in sess.console_log:
                if entry.get("type") == "error":
                    self._add("console_error", "minor", entry.get("text", ""), entry.get("url", ""))
        if s.get("page_errors", True):
            for entry in sess.page_errors:
                self._add("page_error", "major", entry.get("message", ""), entry.get("url", ""))
        if s.get("http_errors", True):
            min_status = int(s.get("http_error_min_status", 500))
            for entry in sess.http_errors:
                if int(entry.get("status", 0)) >= min_status:
                    sev = "major" if int(entry["status"]) >= 500 else "minor"
                    self._add("http_error", sev, f"HTTP {entry['status']} {entry.get('method', '')} {entry.get('url', '')}", entry.get("url", ""))
            for entry in sess.request_failures:
                self._add("request_failed", "minor", f"{entry.get('method', '')} {entry.get('url', '')}: {entry.get('error', '')}", entry.get("url", ""))
        return list(self.signals.values())
