"""Record AI-driven runs as deterministic replay flows, store them, and replay them with zero LLM calls."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from ai_test_agent.browser.actions import ActionRunner
from ai_test_agent.browser.checks import ELEMENT_CHECKS, CheckRunner, check_summary
from ai_test_agent.browser.targets import TargetResolver
from ai_test_agent.core.errors import ATAError
from ai_test_agent.core.models import Status, StepResult, TestCase
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.core.templating import TemplateContext
from ai_test_agent.core.util import FileLock, atomic_write_text, ensure_dir, iso_now, slugify


class ActionRecorder:
    """Collects successful actions and passing checks, then assigns them to the step being reported."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.pending_actions: List[Dict[str, Any]] = []
        self.pending_checks: List[Dict[str, Any]] = []
        self.steps: Dict[int, Dict[str, List[Dict[str, Any]]]] = {}
        self.unreplayable: List[str] = []

    def add_action(self, action: Dict[str, Any]) -> None:
        if self.enabled:
            self.pending_actions.append(action)

    def add_check(self, check: Dict[str, Any]) -> None:
        if self.enabled:
            self.pending_checks.append(check)

    def mark_unreplayable(self, reason: str) -> None:
        self.unreplayable.append(reason)

    def on_step_reported(self, index: int) -> None:
        entry = self.steps.setdefault(index, {"actions": [], "checks": []})
        entry["actions"].extend(self.pending_actions)
        entry["checks"].extend(self.pending_checks)
        self.pending_actions, self.pending_checks = [], []

    def preload(self, index: int, actions: List[Dict[str, Any]], checks: List[Dict[str, Any]]) -> None:
        self.steps[index] = {"actions": list(actions), "checks": list(checks)}

    def build_flow(self, test: TestCase, persona: str, env_name: str) -> Dict[str, Any]:
        steps = []
        for step in test.steps:
            entry = self.steps.get(step.index, {"actions": [], "checks": []})
            steps.append({"index": step.index, "action": step.action, "expected": step.expected,
                          "actions": entry["actions"], "checks": entry["checks"]})
        return {
            "version": 1,
            "test_id": test.id,
            "title": test.title,
            "fingerprint": test.fingerprint(),
            "persona": persona,
            "start_url": test.start_url,
            "recorded_at": iso_now(),
            "recorded_env": env_name,
            "unreplayable": list(dict.fromkeys(self.unreplayable)),
            "stats": {"passes": 0, "failures": 0, "last_status": "", "last_run": ""},
            "steps": steps,
        }


class ReplayStore:
    def __init__(self, directory: Path, redactor: Optional[Redactor] = None):
        self.dir = Path(directory) / "replays"
        self.redactor = redactor
        self._lock = threading.Lock()
        self.written: set = set()

    def path(self, test_id: str) -> Path:
        return self.dir / f"{slugify(test_id, 100)}.yaml"

    def load(self, test: TestCase) -> Optional[Dict[str, Any]]:
        path = self.path(test.id)
        if not path.is_file():
            return None
        try:
            flow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return None
        if flow.get("fingerprint") != test.fingerprint():
            return None
        return flow

    def save(self, flow: Dict[str, Any], previous: Optional[Dict[str, Any]] = None) -> Path:
        if previous and previous.get("stats"):
            flow["stats"] = dict(previous["stats"])
        path = self.path(flow["test_id"])
        text = yaml.safe_dump(flow, sort_keys=False, allow_unicode=True, width=120)
        if self.redactor is not None and any(secret in text for secret in self.redactor.values(min_length=4)):
            # Flows are committed via pull request: never persist a literal secret (the next run simply uses the AI).
            raise ATAError("the recorded flow contains a secret value typed literally; it was not saved")
        with self._lock, FileLock(path):
            ensure_dir(path.parent)
            atomic_write_text(path, text)
        self.written.add(str(path))
        return path

    def record_outcome(self, test: TestCase, status: str) -> None:
        path = self.path(test.id)
        with self._lock, FileLock(path):
            flow = self.load(test)
            if flow is None:
                return
            stats = flow.setdefault("stats", {})
            key = "passes" if status == Status.PASSED else "failures"
            stats[key] = int(stats.get(key, 0)) + 1
            stats["last_status"] = status
            stats["last_run"] = iso_now()
            atomic_write_text(path, yaml.safe_dump(flow, sort_keys=False, allow_unicode=True, width=120))
            self.written.add(str(path))

    @staticmethod
    def assess(flow: Optional[Dict[str, Any]], test: TestCase, min_passes: int = 1, require_checks: bool = True) -> Tuple[bool, str]:
        if not flow:
            return False, "no recorded flow"
        if flow.get("unreplayable"):
            return False, "flow has unreplayable actions: " + "; ".join(flow["unreplayable"][:3])
        stats = flow.get("stats") or {}
        if int(stats.get("passes", 0)) < min_passes:
            return False, f"flow has {stats.get('passes', 0)} verified pass(es), needs {min_passes}"
        if stats.get("last_status") == Status.FAILED:
            return False, "last replay failed"
        steps = {s.get("index"): s for s in flow.get("steps") or []}
        for step in test.steps:
            recorded = steps.get(step.index)
            if recorded is None:
                return False, f"step {step.index} missing from flow"
            if require_checks and step.expected.strip() and not recorded.get("checks"):
                return False, f"step {step.index} has no recorded checks"
        return True, "confident"


def scripted_flow(test: TestCase) -> Optional[Dict[str, Any]]:
    """Build a flow from hand-written deterministic steps (step.do / step.expect) - prefix only."""
    steps = []
    for step in test.steps:
        if not step.do and not step.expect:
            break
        steps.append({"index": step.index, "action": step.action, "expected": step.expected,
                      "actions": [_normalize_scripted(a) for a in step.do], "checks": [_normalize_scripted(c) for c in step.expect]})
    return {"test_id": test.id, "steps": steps, "scripted": True} if steps else None


def _normalize_scripted(item: Dict[str, Any]) -> Dict[str, Any]:
    """Accept the compact authoring form ({click: {role: button, name: Save}}) as well as the recorded form."""
    item = dict(item or {})
    if "action" in item or "check" in item:
        target = item.get("target")
        if isinstance(target, dict) and "primary" not in target:
            item["target"] = {"primary": target}
        return item
    if len(item) == 1:
        (verb, arg), = item.items()
        if verb in ("navigate", "goto"):
            return {"action": "navigate", "url": arg}
        if verb in ("back", "forward", "reload"):
            return {"action": verb}
        if verb in ("click", "dblclick", "hover", "check", "uncheck"):
            return {"action": verb, "target": {"primary": arg if isinstance(arg, dict) else {"selector": arg}}}
        if verb in ("fill", "type", "select", "press", "upload"):
            arg = dict(arg)
            out: Dict[str, Any] = {"action": verb}
            for key in ("value", "values", "key", "files", "submit"):
                if key in arg:
                    out[key] = arg.pop(key)
            if arg:
                out["target"] = {"primary": arg}
            return out
        if verb in ("url_contains", "url_matches", "title_contains"):
            return {"check": verb, "value": arg}
        if verb in ("text_visible", "text_not_visible"):
            return {"check": verb, "text": arg}
        if isinstance(arg, dict):
            arg = dict(arg)
            out = {"check": verb}
            for key in ("value", "text", "count", "attribute", "exact", "timeout_s"):
                if key in arg:
                    out[key] = arg.pop(key)
            if arg:
                out["target"] = {"primary": arg}
            return out
    raise ATAError(f"Cannot interpret scripted step entry: {item}")


@dataclass
class ReplayOutcome:
    status: str  # passed | drift
    steps: List[StepResult] = field(default_factory=list)
    failed_step: int = 0
    kind: str = ""  # action | check
    error: str = ""


class ReplayEngine:
    def __init__(self, session: Any, resolver: TargetResolver, actions: ActionRunner, checks: CheckRunner,
                 tpl: TemplateContext, screenshot_policy: str = "each_step"):
        self.session = session
        self.resolver = resolver
        self.actions = actions
        self.checks = checks
        self.tpl = tpl
        self.screenshot_policy = screenshot_policy

    def _wait(self) -> float:
        return self.session.action_timeout_ms / 1000.0

    def _target(self, action: Dict[str, Any], key: str = "target") -> Any:
        desc = action.get(key) or {}
        return self.resolver.resolve_descriptor(desc, wait_s=self._wait())

    def _perform(self, action: Dict[str, Any]) -> None:
        verb = action.get("action")
        render = self.tpl.render
        if verb == "navigate":
            self.actions.navigate(render(str(action.get("url") or "/")))
        elif verb in ("back", "forward", "reload"):
            self.actions.history(verb)
        elif verb in ("click", "dblclick"):
            self.actions.click(self._target(action), button=action.get("button") or "left", double=verb == "dblclick",
                               modifiers=action.get("modifiers") or [], confirm=True, justification="replaying a verified flow")
        elif verb in ("fill", "type"):
            self.actions.type_text(self._target(action), text=render(str(action.get("value", ""))), submit=bool(action.get("submit")),
                                   slowly=verb == "type", clear=action.get("clear", True) is not False)
        elif verb == "select":
            self.actions.select(self._target(action), [render(str(v)) for v in action.get("values") or []])
        elif verb in ("check", "uncheck"):
            self.actions.set_checked(self._target(action), verb == "check")
        elif verb == "hover":
            self.actions.hover(self._target(action))
        elif verb == "press":
            self.actions.press(str(action.get("key") or "Enter"), self._target(action) if action.get("target") else None)
        elif verb == "upload":
            self.actions.upload(self._target(action), [str(f) for f in action.get("files") or []])
        elif verb == "drag":
            self.actions.drag(self._target(action), self._target(action, "to"))
        else:
            raise ATAError(f"Unknown recorded action '{verb}'")

    def _check(self, check: Dict[str, Any]) -> Dict[str, Any]:
        kind = check.get("check")
        render = self.tpl.render
        descriptor = check.get("target") if kind in ELEMENT_CHECKS or check.get("target") else None
        if kind == "count_equals" and descriptor:
            descriptor = {"primary": descriptor.get("primary") or {}}
        return self.checks.run(
            kind, descriptor=descriptor, text=render(str(check.get("text") or "")),
            value=render(str(check["value"])) if check.get("value") is not None else None,
            count=check.get("count"), attribute=str(check.get("attribute") or ""), exact=bool(check.get("exact")),
            timeout_s=max(5.0, float(check.get("timeout_s") or 5)),
        )

    def run(self, flow: Dict[str, Any], test: TestCase, upto_step: Optional[int] = None) -> ReplayOutcome:
        recorded = {int(s.get("index")): s for s in flow.get("steps") or []}
        out = ReplayOutcome("passed")
        for step in test.steps:
            if upto_step is not None and step.index > upto_step:
                break
            entry = recorded.get(step.index)
            if entry is None:
                out.status, out.failed_step, out.kind, out.error = "drift", step.index, "action", "step not recorded"
                return out
            for action in entry.get("actions") or []:
                try:
                    self._perform(action)
                except Exception as exc:
                    out.status, out.failed_step, out.kind = "drift", step.index, "action"
                    out.error = f"{action.get('action')} failed: {str(exc).splitlines()[0]}"
                    return out
            results = []
            for check in entry.get("checks") or []:
                try:
                    res = self._check(check)
                except Exception as exc:
                    res = {"check": check.get("check"), "passed": False, "expected": "", "actual": str(exc).splitlines()[0]}
                results.append(res)
                if not res.get("passed"):
                    out.status, out.failed_step, out.kind = "drift", step.index, "check"
                    out.error = check_summary(res)
                    return out
            shots = []
            if self.screenshot_policy == "each_step":
                path = self.session.screenshot(f"step-{step.index:02d}-replayed")
                if path:
                    shots.append(str(path))
            observed = f"Replayed {len(entry.get('actions') or [])} action(s) deterministically"
            if results:
                observed += "; " + "; ".join(check_summary(r) for r in results)
            out.steps.append(StepResult(step.index, step.action, step.expected, Status.PASSED, observed=observed,
                                        url=self.session.current_url(), screenshots=shots, checks=results, replayed=True,
                                        reported_at=iso_now()))
        return out
