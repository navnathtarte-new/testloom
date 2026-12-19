"""Browser actions shared by agent tools and deterministic replay."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Tuple

from ai_test_agent.browser.guards import Guards
from ai_test_agent.browser.targets import Resolved, TargetResolver
from ai_test_agent.core.errors import ToolError
from ai_test_agent.core.templating import SECRET_MARKER_RE, SecretVault, TemplateContext

if TYPE_CHECKING:  # pragma: no cover
    from ai_test_agent.browser.session import BrowserSession

_ALERTS_JS = """() => Array.from(document.querySelectorAll(
  '[role=alert],[role=status],[aria-live=assertive],[aria-live=polite],.error,.alert,.toast,.notification'))
  .filter(e => { const s = getComputedStyle(e); return s.display !== 'none' && s.visibility !== 'hidden' && (e.innerText || '').trim(); })
  .map(e => e.innerText.replace(/\\s+/g, ' ').trim().slice(0, 200)).filter((t, i, a) => a.indexOf(t) === i).slice(0, 5)"""

_MODIFIERS = {"alt": "Alt", "control": "Control", "ctrl": "Control", "meta": "Meta", "shift": "Shift", "controlormeta": "ControlOrMeta"}


class ActionRunner:
    def __init__(
        self,
        session: "BrowserSession",
        resolver: TargetResolver,
        guards: Guards,
        vault: SecretVault,
        tpl: Optional[TemplateContext] = None,
        recorder: Any = None,
        context_texts: Optional[Callable[[], Iterable[str]]] = None,
        files_dir: Optional[Path] = None,
        auto_snapshot: str = "auto",
    ):
        self.session = session
        self.resolver = resolver
        self.guards = guards
        self.vault = vault
        self.tpl = tpl
        self.recorder = recorder
        self.context_texts = context_texts or (lambda: [])
        self.files_dir = Path(files_dir) if files_dir else None
        self.auto_snapshot = auto_snapshot
        self.audit_notes: List[str] = []

    # ---------------------------------------------------------------- utils
    def _record(self, action: Dict[str, Any], resolved: Optional[Resolved] = None, descriptor: Optional[Dict[str, Any]] = None) -> None:
        if self.recorder is None or not getattr(self.recorder, "enabled", False):
            return
        if resolved is not None and descriptor is None:
            descriptor = self.resolver.descriptor(resolved)
        if descriptor is not None:
            if not descriptor.get("primary"):
                self.recorder.mark_unreplayable(f"could not build a stable locator for {action.get('action')}")
                return
            action["target"] = descriptor
        self.recorder.add_action(action)

    def _descriptor_if_recording(self, resolved: Resolved) -> Optional[Dict[str, Any]]:
        if self.recorder is not None and getattr(self.recorder, "enabled", False):
            return self.resolver.descriptor(resolved)
        return None

    def _label(self, resolved: Resolved, descriptor: Optional[Dict[str, Any]] = None) -> str:
        name = resolved.name or (descriptor or {}).get("name") or ""
        if not name:
            try:
                name = (resolved.element.inner_text(timeout=1000) or "")[:120]
            except Exception:
                name = ""
            if not name:
                try:
                    name = resolved.element.get_attribute("aria-label", timeout=1000) or resolved.element.get_attribute("value", timeout=1000) or ""
                except Exception:
                    name = ""
        return " ".join(str(name).split())

    def _after(self, verb: str) -> str:
        session = self.session
        before_url = session.current_url()
        session.settle()
        url = session.current_url()
        notes = list(session.drain_notices())
        if url and not self.guards.host_allowed(url) and self.guards.block_external:
            try:
                session.page.go_back(wait_until="domcontentloaded")
            except Exception:
                pass
            notes.append(f"The action navigated outside the allowed domains ({url}); navigation was reverted.")
        parts = [f"{verb}. {session.page_state()}"]
        try:
            alerts = session.page.evaluate(_ALERTS_JS)
        except Exception:
            alerts = []
        if alerts:
            parts.append("Visible alerts/messages: " + "; ".join(repr(a) for a in alerts))
        parts.extend(notes)
        if self.audit_notes:
            parts.extend(self.audit_notes)
            self.audit_notes = []
        if self.auto_snapshot == "always" or (self.auto_snapshot == "auto" and url != before_url):
            parts.append("Updated snapshot:\n" + session.snapshots.take())
        return "\n".join(parts)

    def _guard(self, label: str, confirm: bool, justification: str) -> None:
        note = self.guards.check_destructive(label, list(self.context_texts()), confirm, justification)
        if note:
            self.audit_notes.append(note)

    def _resolve_text(self, text: Optional[str], secret: Optional[str]) -> Tuple[str, str, str]:
        """Return (value_to_type, display_value, recorded_value)."""
        if secret:
            value = self.vault.get(secret)
            return value, f"<secret {secret}>", f"<<secret:{secret}>>"
        text = "" if text is None else str(text)
        if SECRET_MARKER_RE.search(text):
            return self.vault.resolve_markers(text), SECRET_MARKER_RE.sub(lambda m: f"<secret {m.group(1)}>", text), text
        recorded = self.tpl.templatize(text) if self.tpl else text
        return text, text, recorded

    # -------------------------------------------------------------- actions
    def navigate(self, url: str) -> str:
        target = self.session.resolve_url(url)
        self.guards.check_navigation(target)
        status = self.session.goto(url)
        recorded = url
        if self.session.base_url and target.startswith(self.session.base_url):
            recorded = target[len(self.session.base_url):] or "/"
        self._record({"action": "navigate", "url": recorded})
        note = f" (HTTP {status})" if status and status >= 400 else ""
        return self._after(f"Navigated to {self.session.display_url(target)}{note}")

    def history(self, direction: str) -> str:
        page = self.session.ensure_page()
        if direction == "back":
            page.go_back(wait_until="domcontentloaded")
        elif direction == "forward":
            page.go_forward(wait_until="domcontentloaded")
        else:
            page.reload(wait_until="domcontentloaded")
        self._record({"action": direction})
        return self._after({"back": "Went back", "forward": "Went forward"}.get(direction, "Reloaded the page"))

    def click(self, resolved: Resolved, button: str = "left", double: bool = False, modifiers: Optional[List[str]] = None,
              confirm: bool = False, justification: str = "") -> str:
        descriptor = self._descriptor_if_recording(resolved)
        label = self._label(resolved, descriptor)
        self._guard(label, confirm, justification)
        mods = [_MODIFIERS.get(str(m).lower(), str(m)) for m in modifiers or []]
        kwargs: Dict[str, Any] = {"button": button or "left"}
        if mods:
            kwargs["modifiers"] = mods
        el = resolved.element
        try:
            el.dblclick(**kwargs) if double else el.click(**kwargs)
        except Exception as exc:
            msg = str(exc).splitlines()[0]
            if "intercepts pointer events" in str(exc) or "not visible" in msg or "outside of the viewport" in msg:
                raise ToolError(f"Could not click {resolved.description}: {msg}. Another element may cover it (e.g. a dialog or overlay) - take a browser_snapshot.") from exc
            raise ToolError(f"Could not click {resolved.description}: {msg}") from exc
        self._record({"action": "dblclick" if double else "click", "button": button or "left", "modifiers": mods}, descriptor=descriptor)
        return self._after(f"{'Double-clicked' if double else 'Clicked'} {label!r}" if label else f"Clicked {resolved.description}")

    def type_text(self, resolved: Resolved, text: Optional[str] = None, secret: Optional[str] = None, submit: bool = False,
                  slowly: bool = False, clear: bool = True) -> str:
        value, display, recorded = self._resolve_text(text, secret)
        descriptor = self._descriptor_if_recording(resolved)
        el = resolved.element
        try:
            if slowly or not clear:
                if clear:
                    el.fill("")
                else:
                    el.press("End")
                if hasattr(el, "press_sequentially"):
                    el.press_sequentially(value, delay=35)
                else:
                    el.type(value, delay=35)
            else:
                el.fill(value)
            if submit:
                el.press("Enter")
        except Exception as exc:
            raise ToolError(f"Could not type into {resolved.description}: {str(exc).splitlines()[0]}") from exc
        action = {"action": "type" if (slowly or not clear) else "fill", "value": recorded, "submit": bool(submit), "clear": bool(clear)}
        self._record(action, descriptor=descriptor)
        return self._after(f"Typed {display!r} into {resolved.description}" + (" and pressed Enter" if submit else ""))

    def select(self, resolved: Resolved, values: List[str]) -> str:
        descriptor = self._descriptor_if_recording(resolved)
        el = resolved.element
        values = [str(v) for v in values]
        try:
            try:
                el.select_option(label=values)
            except Exception:
                el.select_option(value=values)
        except Exception as exc:
            raise ToolError(f"Could not select {values} in {resolved.description}: {str(exc).splitlines()[0]}. "
                            "For custom dropdowns, click the control and then click the option.") from exc
        self._record({"action": "select", "values": [self.tpl.templatize(v) if self.tpl else v for v in values]}, descriptor=descriptor)
        return self._after(f"Selected {values} in {resolved.description}")

    def set_checked(self, resolved: Resolved, checked: bool) -> str:
        descriptor = self._descriptor_if_recording(resolved)
        el = resolved.element
        try:
            el.set_checked(bool(checked))
        except Exception:
            try:
                if bool(el.is_checked()) != bool(checked):
                    el.click()
            except Exception as exc:
                raise ToolError(f"Could not {'check' if checked else 'uncheck'} {resolved.description}: {str(exc).splitlines()[0]}") from exc
        self._record({"action": "check" if checked else "uncheck"}, descriptor=descriptor)
        return self._after(f"{'Checked' if checked else 'Unchecked'} {resolved.description}")

    def hover(self, resolved: Resolved) -> str:
        descriptor = self._descriptor_if_recording(resolved)
        try:
            resolved.element.hover()
        except Exception as exc:
            raise ToolError(f"Could not hover {resolved.description}: {str(exc).splitlines()[0]}") from exc
        self._record({"action": "hover"}, descriptor=descriptor)
        return self._after(f"Hovered over {resolved.description}")

    def press(self, key: str, resolved: Optional[Resolved] = None) -> str:
        descriptor = self._descriptor_if_recording(resolved) if resolved else None
        try:
            if resolved is not None:
                resolved.element.press(key)
            else:
                self.session.ensure_page().keyboard.press(key)
        except Exception as exc:
            raise ToolError(f"Could not press {key!r}: {str(exc).splitlines()[0]}") from exc
        self._record({"action": "press", "key": key}, descriptor=descriptor)
        return self._after(f"Pressed {key}")

    def upload(self, resolved: Resolved, files: List[str]) -> str:
        if not self.files_dir:
            raise ToolError("File uploads need data.files_dir to be configured")
        base = self.files_dir.resolve()
        paths = []
        for f in files:
            p = (base / f).resolve()
            try:
                p.relative_to(base)
            except ValueError:
                raise ToolError(f"Upload path '{f}' is outside the test data folder")
            if not p.is_file():
                raise ToolError(f"Upload file not found: {f} (looked in {base})")
            paths.append(str(p))
        descriptor = self._descriptor_if_recording(resolved)
        el = resolved.element
        try:
            el.set_input_files(paths)
        except Exception:
            try:
                with self.session.page.expect_file_chooser(timeout=5000) as chooser:
                    el.click()
                chooser.value.set_files(paths)
            except Exception as exc:
                raise ToolError(f"Could not upload to {resolved.description}: {str(exc).splitlines()[0]}") from exc
        self._record({"action": "upload", "files": list(files)}, descriptor=descriptor)
        return self._after(f"Uploaded {', '.join(files)} via {resolved.description}")

    def drag(self, source: Resolved, target: Resolved) -> str:
        src_desc = self._descriptor_if_recording(source)
        dst_desc = self._descriptor_if_recording(target)
        page = self.session.ensure_page()
        try:
            source.element.scroll_into_view_if_needed()
            a = source.element.bounding_box()
            b = target.element.bounding_box()
            if not a or not b:
                raise ToolError("Drag source or target is not visible")
            page.mouse.move(a["x"] + a["width"] / 2, a["y"] + a["height"] / 2)
            page.mouse.down()
            page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2, steps=12)
            page.mouse.up()
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"Drag failed: {str(exc).splitlines()[0]}") from exc
        if self.recorder is not None and getattr(self.recorder, "enabled", False):
            if src_desc and dst_desc and src_desc.get("primary") and dst_desc.get("primary"):
                self.recorder.add_action({"action": "drag", "target": src_desc, "to": dst_desc})
            else:
                self.recorder.mark_unreplayable("drag target without stable locator")
        return self._after(f"Dragged {source.description} onto {target.description}")

    def scroll(self, resolved: Optional[Resolved] = None, direction: str = "down", pixels: Optional[int] = None) -> str:
        page = self.session.ensure_page()
        try:
            if resolved is not None:
                resolved.element.scroll_into_view_if_needed()
            else:
                height = (page.viewport_size or {}).get("height") or 800
                amount = int(pixels or height * 0.8)
                dy = {"down": amount, "up": -amount}.get(direction, 0)
                dx = {"right": amount, "left": -amount}.get(direction, 0)
                page.mouse.wheel(dx, dy)
        except Exception as exc:
            raise ToolError(f"Scroll failed: {str(exc).splitlines()[0]}") from exc
        return self._after(f"Scrolled {'to ' + resolved.description if resolved else direction}")
