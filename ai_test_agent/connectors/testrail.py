"""TestRail connector: source (cases by id, section, suite or run) and publisher (results + screenshot attachments)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from ai_test_agent.config.loader import Config, env_value
from ai_test_agent.core.errors import ConfigError, HttpError, PublishError, SourceError
from ai_test_agent.core.http import HttpClient, basic_auth_header, multipart_body
from ai_test_agent.core.models import RunResult, Status, TestCase, TestStep, combine_results
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.sources import Selection, Source
from ai_test_agent.sources.html_text import html_to_text

DEFAULT_STATUS = {Status.PASSED: 1, Status.BLOCKED: 2, Status.FAILED: 5, Status.ERROR: 4}


class TestRailClient:
    __test__ = False

    def __init__(self, settings: Dict[str, Any], redactor: Redactor):
        url = str(settings.get("url") or "").rstrip("/")
        if not url:
            raise ConfigError("sources.testrail.url is required")
        user = env_value(str(settings.get("user_env") or "TESTRAIL_USER")) or ""
        key = env_value(str(settings.get("api_key_env") or "TESTRAIL_API_KEY")) or ""
        if not user or not key:
            raise ConfigError("TestRail credentials missing: set the user_env and api_key_env environment variables")
        redactor.add(key)
        self.base = f"{url}/index.php?/api/v2/"
        self.http = HttpClient(timeout=60, max_retries=4, redactor=redactor)
        self.headers = {"Authorization": basic_auth_header(user, key)}

    def get(self, endpoint: str) -> Any:
        return self.http.request("GET", self.base + endpoint, headers=self.headers).json()

    def post(self, endpoint: str, body: Any) -> Any:
        return self.http.request("POST", self.base + endpoint, headers=self.headers, json_body=body).json()

    def paged(self, endpoint: str, key: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        next_ep: Optional[str] = endpoint
        for _ in range(500):
            data = self.get(next_ep)
            if isinstance(data, list):
                return items + data
            items.extend(data.get(key) or [])
            nxt = (data.get("_links") or {}).get("next")
            if not nxt:
                break
            next_ep = nxt.split("/api/v2/", 1)[-1]
        return items

    def attach(self, result_id: int, path: Path) -> None:
        body, ctype = multipart_body({}, {"attachment": (path.name, path.read_bytes(), "image/png" if path.suffix == ".png" else "image/jpeg")})
        headers = dict(self.headers)
        headers["Content-Type"] = ctype
        self.http.request("POST", self.base + f"add_attachment_to_result/{result_id}", headers=headers, data=body)


def case_to_test(case: Dict[str, Any], ref: Dict[str, Any]) -> TestCase:
    steps: List[TestStep] = []
    for i, s in enumerate(case.get("custom_steps_separated") or [], 1):
        action = html_to_text(s.get("content") or "")
        if s.get("additional_info"):
            action += "\n" + html_to_text(s["additional_info"])
        steps.append(TestStep(i, action, html_to_text(s.get("expected") or "")))
    if not steps and case.get("custom_steps"):
        steps = [TestStep(1, html_to_text(case["custom_steps"]), html_to_text(case.get("custom_expected") or ""))]
    pre = html_to_text(case.get("custom_preconds") or "")
    refs = [r.strip() for r in str(case.get("refs") or "").split(",") if r.strip()]
    return TestCase(id=f"C{case['id']}", title=str(case.get("title") or case["id"]), steps=steps,
                    preconditions=[p.lstrip("- ") for p in pre.splitlines() if p.strip()], tags=refs,
                    priority=case.get("priority_id"), source="testrail", source_ref=dict(ref, case_id=case["id"]),
                    external_ids={"testrail": case["id"]})


class TestRailSource(Source):
    __test__ = False
    name = "testrail"

    def __init__(self, cfg: Config, redactor: Redactor):
        super().__init__(cfg, redactor)
        self._client: Optional[TestRailClient] = None

    @property
    def client(self) -> TestRailClient:
        if self._client is None:
            self._client = TestRailClient(self.settings, self.redactor)
        return self._client

    def check(self) -> str:
        user = self.client.get("get_current_user")
        return f"authenticated as {user.get('email') or user.get('name')}"

    def load(self, selection: Selection) -> List[TestCase]:
        client = self.client
        if selection.run:
            tests = client.paged(f"get_tests/{int(selection.run)}", "tests")
            out = []
            for t in tests:
                case = client.get(f"get_case/{t['case_id']}")
                out.append(case_to_test(case, {"run_id": int(selection.run), "test_id": t.get("id")}))
            return out
        if selection.ids:
            out = []
            for raw in selection.ids:
                digits = re.sub(r"\D", "", str(raw))
                if digits:
                    out.append(case_to_test(client.get(f"get_case/{digits}"), {}))
            return out
        project = int(self.settings.get("project_id") or 0)
        if not project:
            raise SourceError("Select TestRail cases with --tests C123,..., --run <id>, or configure sources.testrail.project_id")
        endpoint = f"get_cases/{project}"
        suite = selection.suite or self.settings.get("suite_id")
        if suite:
            endpoint += f"&suite_id={int(suite)}"
        if selection.section:
            endpoint += f"&section_id={int(selection.section)}"
        return [case_to_test(c, {"suite_id": suite}) for c in client.paged(endpoint, "cases")]


class TestRailPublisher:
    __test__ = False
    name = "testrail"

    def __init__(self, cfg: Config, redactor: Redactor, console: Any):
        self.cfg = cfg
        self.settings = cfg.section("sources").get("testrail") or {}
        self.redactor = redactor
        self.console = console

    def publish(self, run: RunResult, run_dir: Path) -> Dict[str, Any]:
        tests = [t for t in run.tests if (t.external_ids or {}).get("testrail")]
        if not tests:
            return {"skipped": "no TestRail linked tests in this run"}
        tests = combine_results(tests, lambda t: str(t.external_ids["testrail"]))
        client = TestRailClient(self.settings, self.redactor)
        status_map = dict(DEFAULT_STATUS)
        status_map.update({k: int(v) for k, v in (self.settings.get("status_map") or {}).items()})
        run_ids = {(t.source_ref or {}).get("run_id") for t in tests} - {None}
        try:
            if len(run_ids) == 1:
                run_id = run_ids.pop()
            else:
                project = int(self.settings.get("project_id") or 0)
                if not project:
                    raise PublishError("sources.testrail.project_id is required to create a test run")
                body = {"name": f"ai-test-agent {run.mode} {run.run_id} ({run.environment})", "include_all": False,
                        "case_ids": [int(t.external_ids["testrail"]) for t in tests]}
                if self.settings.get("suite_id"):
                    body["suite_id"] = int(self.settings["suite_id"])
                run_id = client.post(f"add_run/{project}", body)["id"]
            results = []
            published = []
            for t in tests:
                status_id = status_map.get(t.status)
                if not status_id:
                    continue
                steps = "\n".join(f"{s.index}. [{s.status}] {s.action} -> {s.observed}" for s in t.steps)
                results.append({"case_id": int(t.external_ids["testrail"]), "status_id": status_id,
                                "comment": f"{t.summary}\n\n{steps}"[:8000], "elapsed": f"{max(1, int(t.duration_s))}s"})
                published.append(t)
            created = client.post(f"add_results_for_cases/{run_id}", {"results": results}) if results else []
            if self.settings.get("attach_screenshots", True):
                for t, res in zip(published, created or []):
                    if t.status in (Status.FAILED, Status.BLOCKED, Status.ERROR):
                        shot = next((run_dir / s.screenshots[-1] for s in reversed(t.steps) if s.screenshots), None)
                        if shot is not None and shot.is_file():
                            try:
                                client.attach(res["id"], shot)
                            except HttpError as exc:
                                self.console.warn(f"TestRail attachment failed: {exc}")
        except HttpError as exc:
            raise PublishError(f"TestRail publish failed: {exc}") from exc
        return {"run_id": run_id, "results": len(results)}
