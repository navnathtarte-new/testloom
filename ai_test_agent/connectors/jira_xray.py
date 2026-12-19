"""Jira Xray connector (Cloud via GraphQL, Server/Data Center via REST): source and execution import."""
from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from ai_test_agent.config.loader import Config, env_value
from ai_test_agent.core.errors import ConfigError, HttpError, PublishError, SourceError
from ai_test_agent.core.http import HttpClient
from ai_test_agent.core.models import RunResult, Status, TestCase, TestStep, combine_results
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.sources import Selection, Source
from ai_test_agent.sources.gherkin import parse_feature, scenario_instances, to_action_expected
from ai_test_agent.sources.html_text import html_to_text

CLOUD_STATUS = {Status.PASSED: "PASSED", Status.FAILED: "FAILED", Status.ERROR: "FAILED", Status.BLOCKED: "TODO",
                Status.SKIPPED: "TODO", Status.NOT_RUN: "TODO"}
SERVER_STATUS = {Status.PASSED: "PASS", Status.FAILED: "FAIL", Status.ERROR: "FAIL", Status.BLOCKED: "TODO",
                 Status.SKIPPED: "TODO", Status.NOT_RUN: "TODO"}

_TESTS_QUERY = """query($jql: String, $limit: Int!, $start: Int) {
  getTests(jql: $jql, limit: $limit, start: $start) {
    total start limit
    results {
      issueId
      testType { name kind }
      steps { action data result }
      gherkin
      unstructured
      preconditions(limit: 10) { results { definition jira(fields: ["summary"]) } }
      jira(fields: ["key", "summary", "labels", "priority", "description"])
    }
  }
}"""


def _key_list(ids: List[str]) -> List[str]:
    return [str(i).strip().upper() for i in ids if re.match(r"^[A-Za-z][A-Za-z0-9_]*-\d+$", str(i).strip())]


def build_jql(selection: Selection, project_key: str = "") -> str:
    if selection.jql:
        return selection.jql
    if selection.ids:
        keys = _key_list(selection.ids)
        if not keys:
            raise SourceError("Xray test ids must be Jira keys like PROJ-123")
        return f"key in ({', '.join(keys)})"
    if selection.test_plan:
        return f'issue in testPlanTests("{selection.test_plan}")'
    if selection.test_execution:
        return f'issue in testExecutionTests("{selection.test_execution}")'
    if project_key:
        return f'project = "{project_key}" AND issuetype = Test'
    raise SourceError("Select Xray tests with --tests KEY-1,..., --jql, --test-plan KEY or --test-execution KEY")


def _priority(value: Any) -> Optional[int]:
    if isinstance(value, dict):
        value = value.get("id") or value.get("name")
    try:
        return int(value)
    except (TypeError, ValueError):
        return {"highest": 1, "high": 2, "medium": 3, "low": 4, "lowest": 5}.get(str(value or "").lower())


class XrayClient:
    def __init__(self, settings: Dict[str, Any], redactor: Redactor):
        self.settings = settings
        self.redactor = redactor
        self.cloud = str(settings.get("deployment") or "cloud") == "cloud"
        self.http = HttpClient(timeout=90, max_retries=4, redactor=redactor)
        self.xray_url = str(settings.get("xray_url") or "https://xray.cloud.getxray.app").rstrip("/")
        self.jira_url = str(settings.get("jira_url") or "").rstrip("/")
        self._token = ""
        if not self.cloud:
            token = env_value(str(settings.get("token_env") or "JIRA_TOKEN")) or ""
            if not self.jira_url or not token:
                raise ConfigError("Xray Server/DC needs sources.jira_xray.jira_url and a personal access token in token_env")
            redactor.add(token)
            self._token = token

    def token(self) -> str:
        if self._token:
            return self._token
        cid = env_value(str(self.settings.get("client_id_env") or "XRAY_CLIENT_ID")) or ""
        secret = env_value(str(self.settings.get("client_secret_env") or "XRAY_CLIENT_SECRET")) or ""
        if not cid or not secret:
            raise ConfigError("Xray Cloud needs client_id_env and client_secret_env environment variables")
        self.redactor.add(secret)
        resp = self.http.request("POST", f"{self.xray_url}/api/v2/authenticate", json_body={"client_id": cid, "client_secret": secret})
        token = resp.json()
        self._token = token if isinstance(token, str) else str(token)
        self.redactor.add(self._token)
        return self._token

    def headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}"}

    def graphql(self, query: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        data = self.http.request("POST", f"{self.xray_url}/api/v2/graphql", headers=self.headers(),
                                 json_body={"query": query, "variables": variables}).json() or {}
        if data.get("errors"):
            raise SourceError("Xray GraphQL error: " + "; ".join(str(e.get("message")) for e in data["errors"]))
        return data.get("data") or {}

    def server_get(self, path: str, **params: Any) -> Any:
        return self.http.request("GET", f"{self.jira_url}{path}", headers=self.headers(), params=params or None).json()


def _cucumber_tests(key: str, title: str, gherkin: str, base: Dict[str, Any]) -> List[TestCase]:
    text = gherkin if gherkin.lstrip().lower().startswith("feature") else f"Feature: {title}\nScenario: {title}\n{gherkin}"
    feature = parse_feature(text)
    out = []
    for scenario in feature.scenarios:
        for name, _tags, steps, row, ex_index in scenario_instances(feature, scenario):
            pairs = to_action_expected(steps, row)
            out.append(TestCase(id=f"{key}#{ex_index}" if ex_index else key, title=name or title,
                                steps=[TestStep(i, a, e) for i, (a, e) in enumerate(pairs, 1)], data=dict(row), **base))
    return out


class XraySource(Source):
    name = "jira_xray"

    def __init__(self, cfg: Config, redactor: Redactor):
        super().__init__(cfg, redactor)
        self._client: Optional[XrayClient] = None

    @property
    def client(self) -> XrayClient:
        if self._client is None:
            self._client = XrayClient(self.settings, self.redactor)
        return self._client

    def check(self) -> str:
        self.client.token() if self.client.cloud else self.client.server_get("/rest/api/2/myself")
        return "authenticated"

    def load(self, selection: Selection) -> List[TestCase]:
        jql = build_jql(selection, str(self.settings.get("project_key") or ""))
        return self._load_cloud(jql) if self.client.cloud else self._load_server(jql)

    def _load_cloud(self, jql: str) -> List[TestCase]:
        tests: List[TestCase] = []
        start = 0
        while True:
            data = self.client.graphql(_TESTS_QUERY, {"jql": jql, "limit": 100, "start": start}).get("getTests") or {}
            results = data.get("results") or []
            for item in results:
                jira = item.get("jira") or {}
                key = jira.get("key") or item.get("issueId")
                title = jira.get("summary") or key
                pre = [html_to_text((p.get("jira") or {}).get("summary") or "") + (": " + html_to_text(p.get("definition") or "") if p.get("definition") else "")
                       for p in ((item.get("preconditions") or {}).get("results") or [])]
                base = dict(description=html_to_text(jira.get("description") or "") if isinstance(jira.get("description"), str) else "",
                            preconditions=[p for p in pre if p], tags=list(jira.get("labels") or []), priority=_priority(jira.get("priority")),
                            source="jira_xray", source_ref={"issue_id": item.get("issueId"), "key": key}, external_ids={"jira_xray": key})
                kind = ((item.get("testType") or {}).get("kind") or "").lower()
                if kind == "gherkin" or item.get("gherkin"):
                    tests.extend(_cucumber_tests(key, title, item.get("gherkin") or "", base))
                elif item.get("steps"):
                    steps = []
                    for i, s in enumerate(item["steps"], 1):
                        action = html_to_text(s.get("action") or "")
                        if s.get("data"):
                            action += "\nData: " + html_to_text(s["data"])
                        steps.append(TestStep(i, action, html_to_text(s.get("result") or "")))
                    tests.append(TestCase(id=key, title=title, steps=steps, **base))
                else:
                    tests.append(TestCase(id=key, title=title, steps=[TestStep(1, html_to_text(item.get("unstructured") or title))], **base))
            start += len(results)
            if not results or start >= int(data.get("total") or 0):
                break
        return tests

    def _load_server(self, jql: str) -> List[TestCase]:
        client = self.client
        issues: List[Dict[str, Any]] = []
        start = 0
        while True:
            data = client.server_get("/rest/api/2/search", jql=jql, startAt=start, maxResults=100,
                                     fields="summary,labels,priority,description")
            batch = data.get("issues") or []
            issues.extend(batch)
            start += len(batch)
            if not batch or start >= int(data.get("total") or 0):
                break
        tests: List[TestCase] = []
        for issue in issues:
            key = issue["key"]
            f = issue.get("fields") or {}
            base = dict(description=html_to_text(f.get("description") or ""), tags=list(f.get("labels") or []),
                        priority=_priority(f.get("priority")), source="jira_xray", source_ref={"key": key}, external_ids={"jira_xray": key})
            title = f.get("summary") or key
            steps: List[TestStep] = []
            try:
                raw = client.server_get(f"/rest/raven/2.0/api/test/{quote(key)}/steps")
                for i, s in enumerate((raw or {}).get("steps") or [], 1):
                    fields = {fd.get("name", "").lower(): fd.get("value") for fd in s.get("fields") or []} if s.get("fields") else {}
                    action = fields.get("action") or (s.get("step") or {}).get("raw") or s.get("action") or ""
                    data = fields.get("data") or (s.get("data") or {}).get("raw") or ""
                    result = fields.get("expected result") or (s.get("result") or {}).get("raw") or s.get("result") or ""
                    steps.append(TestStep(i, html_to_text(str(action)) + (f"\nData: {html_to_text(str(data))}" if data else ""), html_to_text(str(result))))
            except HttpError:
                legacy = client.server_get("/rest/raven/1.0/api/test", keys=key) or []
                item = legacy[0] if legacy else {}
                if str(item.get("type", "")).lower() == "cucumber" and item.get("definition"):
                    tests.extend(_cucumber_tests(key, title, str(item["definition"]), base))
                    continue
                for i, s in enumerate(((item.get("definition") or {}).get("steps") or []) if isinstance(item.get("definition"), dict) else [], 1):
                    steps.append(TestStep(i, html_to_text((s.get("step") or {}).get("raw") or ""), html_to_text((s.get("result") or {}).get("raw") or "")))
            tests.append(TestCase(id=key, title=title, steps=steps or [TestStep(1, title)], **base))
        return tests


class XrayPublisher:
    name = "jira_xray"

    def __init__(self, cfg: Config, redactor: Redactor, console: Any):
        self.cfg = cfg
        self.settings = cfg.section("sources").get("jira_xray") or {}
        self.redactor = redactor
        self.console = console

    def payload(self, run: RunResult, run_dir: Path, cloud: bool) -> Dict[str, Any]:
        status_map = dict(CLOUD_STATUS if cloud else SERVER_STATUS)
        status_map.update(self.settings.get("status_map") or {})
        tests = []
        linked = [t for t in run.tests if (t.external_ids or {}).get("jira_xray")]
        # Rows of a data-driven test share one test key: import a single entry per key with the worst status.
        for t in combine_results(linked, lambda t: str(t.external_ids["jira_xray"]).split("#")[0]):
            key = t.external_ids["jira_xray"]
            entry: Dict[str, Any] = {"testKey": str(key).split("#")[0], "start": _xray_time(t.started_at), "finish": _xray_time(t.ended_at),
                                     "status": status_map.get(t.status, status_map[Status.FAILED]), "comment": t.summary[:4000]}
            if t.steps:
                entry["steps"] = [{"status": status_map.get(s.status, "TODO"), "actualResult": s.observed[:4000]} for s in t.steps]
            if self.settings.get("attach_screenshots", True) and t.status in (Status.FAILED, Status.BLOCKED, Status.ERROR):
                shot = next((run_dir / s.screenshots[-1] for s in reversed(t.steps) if s.screenshots), None)
                if shot is not None and shot.is_file():
                    entry["evidence" if cloud else "evidences"] = [{
                        "data": base64.b64encode(shot.read_bytes()).decode("ascii"), "filename": shot.name,
                        "contentType": "image/png" if shot.suffix == ".png" else "image/jpeg"}]
            tests.append(entry)
        info: Dict[str, Any] = {"summary": f"ai-test-agent {run.mode} {run.run_id}", "description": f"Environment: {run.environment}",
                                "startDate": _xray_time(run.started_at), "finishDate": _xray_time(run.ended_at)}
        if run.environment:
            info["testEnvironments"] = [run.environment]
        if self.settings.get("project_key"):
            info["project"] = self.settings["project_key"]
        body: Dict[str, Any] = {"info": info, "tests": tests}
        execution = (run.meta or {}).get("xray_test_execution")
        plan = (run.meta or {}).get("xray_test_plan")
        if execution:
            body["testExecutionKey"] = execution
        if plan:
            info["testPlanKey"] = plan
        return body

    def publish(self, run: RunResult, run_dir: Path) -> Dict[str, Any]:
        client = XrayClient(self.settings, self.redactor)
        body = self.payload(run, run_dir, client.cloud)
        if not body["tests"]:
            return {"skipped": "no Xray linked tests in this run"}
        url = f"{client.xray_url}/api/v2/import/execution" if client.cloud else f"{client.jira_url}/rest/raven/1.0/import/execution"
        try:
            data = client.http.request("POST", url, headers=client.headers(), json_body=body).json() or {}
        except HttpError as exc:
            raise PublishError(f"Xray publish failed: {exc}") from exc
        key = data.get("key") or (data.get("testExecIssue") or {}).get("key")
        return {"test_execution": key, "results": len(body["tests"])}


def _xray_time(iso: str) -> str:
    return iso.replace("Z", "+00:00") if iso else ""
