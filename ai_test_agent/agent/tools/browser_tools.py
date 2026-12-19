"""Browser tools exposed to the model."""
from __future__ import annotations

import base64
import json
from typing import Any, Dict, List
from urllib.parse import urlparse

from ai_test_agent.agent.tools import BROWSER_MODES, ELEMENT, REF, TARGET, Tool, ToolContext, ToolResult
from ai_test_agent.core.errors import GuardViolation, ToolError
from ai_test_agent.core.util import truncate

_INSPECT_JS = """(el) => {
  const attrs = {};
  for (const a of el.attributes) {
    if (/^(id|class|name|type|href|src|placeholder|title|role|value|for|disabled|readonly|required|maxlength|min|max|pattern)$|^(aria-|data-)/.test(a.name)) attrs[a.name] = String(a.value).slice(0, 120);
  }
  const r = el.getBoundingClientRect();
  const st = getComputedStyle(el);
  return {
    tag: el.tagName.toLowerCase(), text: (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 300),
    value: ('value' in el && el.type !== 'password') ? String(el.value).slice(0, 200) : null,
    checked: ('checked' in el) ? el.checked : null, disabled: !!el.disabled, attrs,
    visible: st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0,
    box: {x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height)},
    color: st.color, background: st.backgroundColor, font_size: st.fontSize,
  };
}"""


def _resolve(ctx: ToolContext, args: Dict[str, Any], key_ref: str = "ref", key_target: str = "target") -> Any:
    ctx.require_session()
    return ctx.resolver.resolve(ref=args.get(key_ref), target=args.get(key_target))


def _after_page_hook(ctx: ToolContext) -> None:
    hook = ctx.hooks.get("on_page")
    if hook:
        hook()


# --------------------------------------------------------------------- tools
def snapshot(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    text = session.snapshots.take(contains=args.get("contains") or "", scope_ref=args.get("scope_ref") or "",
                                  viewport_only=bool(args.get("viewport_only")))
    _after_page_hook(ctx)
    notes = session.drain_notices()
    if notes:
        text += "\n" + "\n".join(notes)
    return ToolResult(text, kind="snapshot", observation=True)


def navigate(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ctx.require_session()
    action = args.get("action") or "goto"
    if action == "goto":
        if not args.get("url"):
            raise ToolError("'url' is required for action 'goto'")
        text = ctx.actions.navigate(args["url"])
    else:
        text = ctx.actions.history(action)
    _after_page_hook(ctx)
    return ToolResult(text, kind="snapshot" if "Updated snapshot:" in text else "")


def click(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    resolved = _resolve(ctx, args)
    text = ctx.actions.click(resolved, button=args.get("button") or "left", double=bool(args.get("double")),
                             modifiers=args.get("modifiers") or [], confirm=bool(args.get("confirm_destructive")),
                             justification=args.get("justification") or "")
    _after_page_hook(ctx)
    return ToolResult(text, kind="snapshot" if "Updated snapshot:" in text else "")


def type_text(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    if args.get("text") is None and not args.get("secret"):
        raise ToolError("Provide 'text' or 'secret'")
    resolved = _resolve(ctx, args)
    text = ctx.actions.type_text(resolved, text=args.get("text"), secret=args.get("secret"), submit=bool(args.get("submit")),
                                 slowly=bool(args.get("slowly")), clear=args.get("clear", True) is not False)
    _after_page_hook(ctx)
    return ToolResult(text, kind="snapshot" if "Updated snapshot:" in text else "")


def fill_form(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ctx.require_session()
    fields = args.get("fields") or []
    if not fields:
        raise ToolError("'fields' must contain at least one field")
    lines: List[str] = []
    for i, f in enumerate(fields, 1):
        if not isinstance(f, dict):
            raise ToolError(f"fields[{i}] must be an object")
        resolved = ctx.resolver.resolve(ref=f.get("ref"), target=f.get("target"))
        ftype = (f.get("type") or "textbox").lower()
        value = f.get("value")
        if ftype in ("checkbox", "radio", "switch"):
            checked = str(value).lower() not in ("false", "0", "no", "off", "unchecked") if value is not None else True
            msg = ctx.actions.set_checked(resolved, checked)
        elif ftype in ("combobox", "select", "listbox"):
            msg = ctx.actions.select(resolved, value if isinstance(value, list) else [str(value)])
        else:
            msg = ctx.actions.type_text(resolved, text=None if f.get("secret") else ("" if value is None else str(value)),
                                        secret=f.get("secret"))
        lines.append(msg if i == len(fields) else msg.split(". Page:")[0])
    _after_page_hook(ctx)
    return ToolResult("\n".join(lines))


def select_option(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    resolved = _resolve(ctx, args)
    return ToolResult(ctx.actions.select(resolved, [str(v) for v in args.get("values") or []]))


def set_checked(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    resolved = _resolve(ctx, args)
    return ToolResult(ctx.actions.set_checked(resolved, args.get("checked", True) is not False))


def hover(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    return ToolResult(ctx.actions.hover(_resolve(ctx, args)))


def press_key(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ctx.require_session()
    resolved = ctx.resolver.resolve(ref=args.get("ref"), target=args.get("target")) if (args.get("ref") or args.get("target")) else None
    return ToolResult(ctx.actions.press(str(args["key"]), resolved))


def wait_for(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    timeout = float(args.get("timeout_s") or 10)
    if args.get("seconds"):
        seconds = min(float(args["seconds"]), 30.0)
        session.page.wait_for_timeout(seconds * 1000)
        return ToolResult(f"Waited {seconds:g}s. {session.page_state()}", observation=True)
    if args.get("text"):
        res = ctx.checks.run("text_visible", text=args["text"], timeout_s=timeout)
    elif args.get("text_gone"):
        res = ctx.checks.run("text_not_visible", text=args["text_gone"], timeout_s=timeout)
    elif args.get("url_contains"):
        res = ctx.checks.run("url_contains", value=args["url_contains"], timeout_s=timeout)
    elif args.get("ref") or args.get("target"):
        res = ctx.checks.run("element_visible", ref=args.get("ref"), target=args.get("target"), timeout_s=timeout)
    else:
        raise ToolError("Provide one of: text, text_gone, url_contains, ref/target, seconds")
    session.settle()
    if res["passed"]:
        return ToolResult(f"Condition met ({res['check']} {res['expected']!r}). {session.page_state()}", observation=True)
    return ToolResult(f"Condition NOT met after {timeout:g}s ({res['check']} {res['expected']!r}): {res['actual']}. {session.page_state()}",
                      is_error=True, observation=True)


def screenshot(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    element = None
    if args.get("ref") or args.get("target"):
        element = ctx.resolver.resolve(ref=args.get("ref"), target=args.get("target")).element
    path = session.screenshot(args.get("name") or "screenshot", full_page=bool(args.get("full_page")), element=element)
    if path is None:
        raise ToolError("Screenshot failed")
    ctx.state.setdefault("screenshots", []).append(str(path))
    rel = path.name
    images = []
    if ctx.cfg.get("llm.vision", True):
        media = "image/png" if path.suffix == ".png" else "image/jpeg"
        images.append((media, base64.b64encode(path.read_bytes()).decode("ascii")))
    return ToolResult(f"Screenshot saved as {rel}. {session.page_state()}", images=images, observation=True)


def evaluate(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    expression = str(args["expression"])
    if args.get("ref") or args.get("target"):
        element = ctx.resolver.resolve(ref=args.get("ref"), target=args.get("target")).element
        value = element.evaluate(expression if expression.strip().startswith(("(", "function", "async")) else f"(el) => {expression}")
    else:
        value = session.page.evaluate(expression)
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    ctx.state["eval_count"] = ctx.state.get("eval_count", 0) + 1
    return ToolResult("Result: " + truncate(ctx.redactor.redact(text), 6000), observation=True)


def tabs(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    action = args.get("action") or "list"
    if action == "select":
        idx = int(args.get("index") or 1) - 1
        if not 0 <= idx < len(session.pages):
            raise ToolError(f"Tab index out of range (1..{len(session.pages)})")
        session.page = session.pages[idx]
        session.page.bring_to_front()
    elif action == "close":
        idx = int(args.get("index") or (session.pages.index(session.page) + 1)) - 1
        if not 0 <= idx < len(session.pages):
            raise ToolError(f"Tab index out of range (1..{len(session.pages)})")
        session.pages[idx].close()
    elif action == "new":
        page = session.context.new_page()
        session.page = page
        if args.get("url"):
            ctx.actions.navigate(args["url"])
    lines = []
    for i, page in enumerate(session.pages, 1):
        marker = "*" if page is session.page else " "
        try:
            title = page.title()
        except Exception:
            title = ""
        lines.append(f"{marker} tab {i}: {title!r} {session.display_url(page.url)}")
    return ToolResult("Tabs (* = active):\n" + "\n".join(lines), observation=True)


def dialog_policy(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    accept = args.get("accept", True) is not False
    session.arm_dialog(accept, args.get("prompt_text"))
    return ToolResult(f"The next browser dialog will be {'accepted' if accept else 'dismissed'}"
                      + (f" with text {args['prompt_text']!r}" if args.get("prompt_text") else "") + ". Now perform the action that opens it.")


def upload(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    return ToolResult(ctx.actions.upload(_resolve(ctx, args), [str(f) for f in args.get("files") or []]))


def drag(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ctx.require_session()
    source = ctx.resolver.resolve(ref=args.get("source_ref"), target=args.get("source_target"))
    target = ctx.resolver.resolve(ref=args.get("target_ref"), target=args.get("target_target"))
    return ToolResult(ctx.actions.drag(source, target))


def scroll(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    ctx.require_session()
    resolved = ctx.resolver.resolve(ref=args.get("ref"), target=args.get("target")) if (args.get("ref") or args.get("target")) else None
    return ToolResult(ctx.actions.scroll(resolved, args.get("direction") or "down", args.get("pixels")))


def console_messages(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    level = args.get("level") or "error"
    entries = [e for e in session.console_log if level == "all" or e.get("type") == level or (level == "warning" and e.get("type") == "error")]
    lines = [f"[{e['type']}] {e['text']} ({session.display_url(e.get('url', ''))})" for e in entries[-40:]]
    lines += [f"[pageerror] {e['message']} ({session.display_url(e.get('url', ''))})" for e in session.page_errors[-20:]]
    if args.get("clear"):
        session.console_log.clear()
        session.page_errors.clear()
    return ToolResult("\n".join(lines) or "No console errors or uncaught page errors recorded.", observation=True)


def network(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    lines = [f"HTTP {e['status']} {e['method']} {e['url']} ({e.get('type', '')})" for e in session.http_errors[-40:]]
    lines += [f"FAILED {e.get('method', '')} {e['url']}: {e.get('error', '')}" for e in session.request_failures[-20:]]
    if args.get("clear"):
        session.http_errors.clear()
        session.request_failures.clear()
    return ToolResult("\n".join(lines) or "No failed network requests (HTTP >= 400 or transport errors) recorded.", observation=True)


def inspect(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    resolved = _resolve(ctx, args)
    info = resolved.element.evaluate(_INSPECT_JS)
    info["description"] = resolved.description
    return ToolResult(ctx.redactor.redact(json.dumps(info, ensure_ascii=False)), observation=True)


def http_request(ctx: ToolContext, args: Dict[str, Any]) -> ToolResult:
    session = ctx.require_session()
    cfg = ctx.cfg
    url = session.resolve_url(str(args["url"]))
    host = (urlparse(url).hostname or "").lower()
    allowed = [str(h).lower() for h in cfg.get("http_tool.allowed_hosts") or []]
    if cfg.get("http_tool.allow_app_host", True) and session.base_url:
        allowed.append((urlparse(session.base_url).hostname or "").lower())
    if not any(host == h or (h.startswith("*.") and host.endswith(h[1:])) for h in allowed):
        raise GuardViolation(f"http_request to {host} is not allowed (http_tool.allowed_hosts)")
    method = str(args.get("method") or "GET").upper()
    if method not in ("GET", "HEAD", "OPTIONS") and ctx.cfg.read_only:
        raise GuardViolation(f"{method} requests are blocked in a read-only environment")
    kwargs: Dict[str, Any] = {"method": method, "headers": {str(k): str(v) for k, v in (args.get("headers") or {}).items()},
                              "timeout": float(cfg.get("http_tool.timeout_s", 30)) * 1000}
    if args.get("json") is not None:
        kwargs["data"] = json.dumps(args["json"])
        kwargs["headers"].setdefault("Content-Type", "application/json")
    elif args.get("body") is not None:
        kwargs["data"] = str(args["body"])
    resp = session.context.request.fetch(url, **kwargs)
    body = resp.text()
    try:
        body = json.dumps(json.loads(body), indent=1, ensure_ascii=False)
    except Exception:
        pass
    ctype = resp.headers.get("content-type", "")
    return ToolResult(ctx.redactor.redact(f"HTTP {resp.status} {method} {session.display_url(url)} ({ctype})\n{truncate(body, 8000)}"),
                      observation=True)


TOOLS = [
    Tool("browser_snapshot",
         "Capture an accessibility outline of the current page: roles, names, values, states and [ref=eN] element references. "
         "Use it to observe the page before acting and after significant changes. Refs stay valid while the element exists.",
         {"properties": {"contains": {"type": "string", "description": "Only show elements whose line contains this text (plus context)"},
                         "scope_ref": {"type": "string", "description": "Only snapshot inside this element ref"},
                         "viewport_only": {"type": "boolean", "description": "Only elements in the current viewport"}}},
         snapshot, BROWSER_MODES),
    Tool("browser_navigate",
         "Navigate the active tab. action=goto needs 'url' (absolute, or a path relative to the environment base URL); "
         "action=back|forward|reload uses history.",
         {"properties": {"url": {"type": "string"}, "action": {"type": "string", "enum": ["goto", "back", "forward", "reload"]}}},
         navigate, BROWSER_MODES),
    Tool("browser_click",
         "Click an element (by ref from the latest snapshot, or by target). Waits for the element to be actionable. "
         "Destructive-looking actions not requested by the current test step are blocked unless confirm_destructive=true with a justification.",
         {"properties": {"ref": REF, "target": TARGET, "element": ELEMENT,
                         "button": {"type": "string", "enum": ["left", "right", "middle"]},
                         "double": {"type": "boolean"}, "modifiers": {"type": "array", "items": {"type": "string"}},
                         "confirm_destructive": {"type": "boolean"}, "justification": {"type": "string"}}},
         click, BROWSER_MODES),
    Tool("browser_type",
         "Type into an input/textarea/contenteditable (replaces the current value by default). Use 'secret' with a secret name "
         "(e.g. persona.password) for values shown as <<secret:NAME>> - never type secret values yourself. "
         "slowly=true types key by key (for autocomplete widgets); submit=true presses Enter afterwards.",
         {"properties": {"ref": REF, "target": TARGET, "element": ELEMENT, "text": {"type": "string"},
                         "secret": {"type": "string"}, "submit": {"type": "boolean"}, "slowly": {"type": "boolean"},
                         "clear": {"type": "boolean", "description": "Replace existing value (default true)"}}},
         type_text, BROWSER_MODES),
    Tool("browser_fill_form",
         "Fill several form fields in one call. Each field: ref or target, type (textbox|checkbox|radio|combobox), "
         "value (or secret for secret values).",
         {"properties": {"fields": {"type": "array", "items": {"type": "object", "properties": {
             "ref": REF, "target": TARGET, "type": {"type": "string"}, "value": {"type": ["string", "boolean", "number", "array"]},
             "secret": {"type": "string"}}}}}, "required": ["fields"]},
         fill_form, BROWSER_MODES),
    Tool("browser_select_option",
         "Select option(s) in a native <select> by visible text (or value). For custom dropdowns click the control, then the option.",
         {"properties": {"ref": REF, "target": TARGET, "element": ELEMENT, "values": {"type": "array", "items": {"type": "string"}}},
          "required": ["values"]},
         select_option, BROWSER_MODES),
    Tool("browser_set_checked",
         "Check or uncheck a checkbox, radio button or switch.",
         {"properties": {"ref": REF, "target": TARGET, "element": ELEMENT, "checked": {"type": "boolean"}}},
         set_checked, BROWSER_MODES),
    Tool("browser_hover", "Hover the mouse over an element (menus, tooltips).",
         {"properties": {"ref": REF, "target": TARGET, "element": ELEMENT}}, hover, BROWSER_MODES),
    Tool("browser_press_key",
         "Press a key or chord (e.g. Enter, Escape, Tab, ArrowDown, Control+A), optionally focused on an element.",
         {"properties": {"key": {"type": "string"}, "ref": REF, "target": TARGET}, "required": ["key"]},
         press_key, BROWSER_MODES),
    Tool("browser_wait_for",
         "Wait (polling) until text appears/disappears, an element becomes visible, or the URL contains a fragment. "
         "Prefer this over fixed waits; 'seconds' is a last resort (max 30).",
         {"properties": {"text": {"type": "string"}, "text_gone": {"type": "string"}, "url_contains": {"type": "string"},
                         "ref": REF, "target": TARGET, "timeout_s": {"type": "number"}, "seconds": {"type": "number"}}},
         wait_for, BROWSER_MODES),
    Tool("browser_take_screenshot",
         "Save a screenshot (viewport, full page, or one element) as evidence; the image is shown to you when vision is enabled.",
         {"properties": {"name": {"type": "string"}, "full_page": {"type": "boolean"}, "ref": REF, "target": TARGET}},
         screenshot, BROWSER_MODES),
    Tool("browser_evaluate",
         "Run a JavaScript expression or function in the page (or on an element: the function receives it). "
         "Use only to read state the snapshot cannot show; never use it to perform the actions under test.",
         {"properties": {"expression": {"type": "string"}, "ref": REF, "target": TARGET}, "required": ["expression"]},
         evaluate, BROWSER_MODES, enabled=lambda cfg: bool(cfg.get("agent.allow_evaluate", True))),
    Tool("browser_tabs", "List, select (1-based index), close or open tabs.",
         {"properties": {"action": {"type": "string", "enum": ["list", "select", "close", "new"]},
                         "index": {"type": "integer"}, "url": {"type": "string"}}},
         tabs, BROWSER_MODES),
    Tool("browser_dialog_policy",
         "Decide how the NEXT alert/confirm/prompt dialog is handled (default: accept). Call before the action that opens it.",
         {"properties": {"accept": {"type": "boolean"}, "prompt_text": {"type": "string"}}},
         dialog_policy, BROWSER_MODES),
    Tool("browser_upload_file",
         "Upload file(s) from the project's test data folder (paths relative to data.files_dir) via a file input or upload button.",
         {"properties": {"ref": REF, "target": TARGET, "files": {"type": "array", "items": {"type": "string"}}}, "required": ["files"]},
         upload, BROWSER_MODES),
    Tool("browser_drag", "Drag one element onto another.",
         {"properties": {"source_ref": REF, "source_target": TARGET, "target_ref": REF, "target_target": TARGET}},
         drag, BROWSER_MODES),
    Tool("browser_scroll", "Scroll an element into view, or scroll the page up/down/left/right (e.g. to load more items).",
         {"properties": {"ref": REF, "target": TARGET, "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                         "pixels": {"type": "integer"}}},
         scroll, BROWSER_MODES),
    Tool("browser_console", "Show captured browser console errors/warnings and uncaught page errors.",
         {"properties": {"level": {"type": "string", "enum": ["error", "warning", "all"]}, "clear": {"type": "boolean"}}},
         console_messages, BROWSER_MODES),
    Tool("browser_network", "Show failed network requests (HTTP >= 400 and transport failures) captured so far.",
         {"properties": {"clear": {"type": "boolean"}}}, network, BROWSER_MODES),
    Tool("browser_inspect",
         "Inspect one element in detail: tag, text, value, checked/disabled, key attributes, visibility, size, colours.",
         {"properties": {"ref": REF, "target": TARGET, "element": ELEMENT}}, inspect, BROWSER_MODES),
    Tool("http_request",
         "Call an HTTP API (allowed hosts only) using the logged-in browser session's cookies - e.g. to verify backend state "
         "that the UI cannot show. Paths are relative to the environment base URL.",
         {"properties": {"method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]},
                         "url": {"type": "string"}, "headers": {"type": "object"}, "json": {"type": ["object", "array"]},
                         "body": {"type": "string"}}, "required": ["url"]},
         http_request, BROWSER_MODES, category="http", enabled=lambda cfg: bool(cfg.get("http_tool.enabled"))),
]
