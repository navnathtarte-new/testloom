"""Azure DevOps Test Plans connector: source (work items, plans/suites, shared steps, parameters) and publisher."""
from __future__ import annotations

import base64
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

from ai_test_agent.config.loader import Config, env_value
from ai_test_agent.core.errors import ConfigError, HttpError, PublishError, SourceError
from ai_test_agent.core.http import HttpClient, basic_auth_header
from ai_test_agent.core.models import RunResult, Status, TestCase, TestStep, combine_results
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.sources import Selection, Source
from ai_test_agent.sources.html_text import html_to_text

FIELDS = [
    "System.Id", "System.Title", "System.Description", "System.Tags", "System.State", "System.WorkItemType",
    "Microsoft.VSTS.Common.Priority", "Microsoft.VSTS.TCM.Steps", "Microsoft.VSTS.TCM.Parameters",
    "Microsoft.VSTS.TCM.LocalDataSource", "System.AreaPath",
]
DEFAULT_OUTCOMES = {Status.PASSED: "Passed", Status.FAILED: "Failed", Status.BLOCKED: "Blocked",
                    Status.ERROR: "Failed", Status.SKIPPED: "NotExecuted", Status.NOT_RUN: "NotExecuted"}


class AzureDevOpsClient:
    def __init__(self, settings: Dict[str, Any], redactor: Redactor):
        org_url = str(settings.get("org_url") or "").rstrip("/")
        project = str(settings.get("project") or "")
        if not org_url or not project:
            raise ConfigError("sources.azure_devops.org_url and .project are required")
        pat_env = str(settings.get("pat_env") or "ADO_PAT")
        pat = env_value(pat_env) or ""
        if not pat:
            raise ConfigError(f"Azure DevOps PAT missing: set the {pat_env} environment variable")
        redactor.add(pat)
        self.org_url = org_url
        self.project = project
        self.base = f"{org_url}/{quote(project)}"
        self.api = str(settings.get("api_version") or "7.1")
        self.http = HttpClient(timeout=60, max_retries=4, redactor=redactor)
        # Pipeline job tokens (System.AccessToken) and Entra ID tokens are bearer tokens; PATs use basic auth.
        scheme = str(settings.get("auth_scheme") or ("bearer" if pat_env.upper() == "SYSTEM_ACCESSTOKEN" else "basic")).lower()
        self.headers = {"Authorization": f"Bearer {pat}" if scheme == "bearer" else basic_auth_header("", pat)}

    def _url(self, path: str, preview: bool = False) -> str:
        sep = "&" if "?" in path else "?"
        return f"{self.base}/_apis/{path}{sep}api-version={self.api}{'-preview.1' if preview else ''}"

    def get(self, path: str, **params: Any) -> Any:
        return self.http.request("GET", self._url(path), headers=self.headers, params=params or None).json()

    def send(self, method: str, path: str, body: Any, preview: bool = False) -> Any:
        return self.http.request(method, self._url(path, preview), headers=self.headers, json_body=body).json()

    def paged(self, path: str, key: str = "value", **params: Any) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        token = None
        for _ in range(200):
            query = dict(params)
            if token:
                query["continuationToken"] = token
            resp = self.http.request("GET", self._url(path), headers=self.headers, params=query or None)
            data = resp.json() or {}
            items.extend(data.get(key) or [])
            token = resp.headers.get("x-ms-continuationtoken")
            if not token:
                break
        return items

    def work_items(self, ids: Iterable[int]) -> List[Dict[str, Any]]:
        ids = [int(i) for i in dict.fromkeys(ids)]
        out: List[Dict[str, Any]] = []
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            data = self.get("wit/workitems", ids=",".join(map(str, chunk)), fields=",".join(FIELDS), errorPolicy="omit")
            out.extend(w for w in data.get("value") or [] if w)
        return out

    def suites(self, plan: int) -> List[Dict[str, Any]]:
        return self.paged(f"testplan/Plans/{plan}/suites")

    def suite_test_cases(self, plan: int, suite: int) -> List[Dict[str, Any]]:
        return self.paged(f"testplan/Plans/{plan}/Suites/{suite}/TestCase")

    def wiql(self, query: str) -> List[int]:
        data = self.send("POST", "wit/wiql", {"query": query})
        return [int(w["id"]) for w in data.get("workItems") or []]


def parse_steps_xml(xml_text: str) -> List[Tuple[str, Any, Any]]:
    """Return nodes: ('step', action, expected) or ('compref', shared_id, [child nodes])."""
    if not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise SourceError(f"Invalid test steps XML: {exc}") from exc

    def walk(el: ET.Element) -> List[Tuple[str, Any, Any]]:
        nodes: List[Tuple[str, Any, Any]] = []
        for child in el:
            if child.tag == "step":
                strings = child.findall("parameterizedString")
                action = html_to_text(strings[0].text or "") if strings else ""
                expected = html_to_text(strings[1].text or "") if len(strings) > 1 else ""
                nodes.append(("step", action, expected))
            elif child.tag == "compref":
                nodes.append(("compref", child.get("ref"), walk(child)))
        return nodes

    return walk(root)


def parse_parameters(params_xml: str) -> List[str]:
    if not params_xml:
        return []
    try:
        root = ET.fromstring(params_xml)
    except ET.ParseError:
        return []
    return [p.get("name") for p in root.iter("param") if p.get("name")]


def parse_local_datasource(text: str) -> Tuple[List[Dict[str, str]], Optional[Dict[str, Any]]]:
    """Rows from a local data source (XML NewDataSet) or the shared-parameter mapping (JSON)."""
    if not text:
        return [], None
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            return [], json.loads(stripped)
        except ValueError:
            return [], None
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError:
        return [], None
    rows = []
    for table in root:
        if table.tag.endswith("schema"):
            continue
        row = {child.tag: (child.text or "") for child in table}
        if row:
            rows.append(row)
    return rows, None


def parse_shared_parameter_set(xml_text: str) -> List[Dict[str, str]]:
    if not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    rows = []
    for row in root.iter("dataRow"):
        rows.append({kvp.get("key"): kvp.get("value", "") for kvp in row.iter("kvp") if kvp.get("key")})
    return rows


def substitute_params(text: str, row: Dict[str, str]) -> str:
    for key in sorted(row, key=len, reverse=True):
        text = re.sub(r"@" + re.escape(key) + r"\b", lambda m, v=row[key]: v, text)
    return text


class AzureDevOpsSource(Source):
    name = "azure_devops"

    def __init__(self, cfg: Config, redactor: Redactor):
        super().__init__(cfg, redactor)
        self._client: Optional[AzureDevOpsClient] = None

    @property
    def client(self) -> AzureDevOpsClient:
        if self._client is None:
            self._client = AzureDevOpsClient(self.settings, self.redactor)
        return self._client

    def check(self) -> str:
        data = self.client.http.request("GET", f"{self.client.org_url}/_apis/projects/{quote(self.client.project)}?api-version=7.1",
                                        headers=self.client.headers).json()
        return f"project '{data.get('name')}' reachable"

    def _expand(self, nodes: List[Tuple[str, Any, Any]], cache: Dict[int, Dict[str, Any]], depth: int = 0) -> List[Tuple[str, str]]:
        steps: List[Tuple[str, str]] = []
        for kind, a, b in nodes:
            if kind == "step":
                steps.append((a, b))
                continue
            shared_id = int(a)
            if depth > 5:
                raise SourceError(f"Shared steps nesting too deep at {shared_id}")
            if shared_id not in cache:
                fetched = self.client.work_items([shared_id])
                cache[shared_id] = fetched[0] if fetched else {"fields": {}}
            shared_xml = (cache[shared_id].get("fields") or {}).get("Microsoft.VSTS.TCM.Steps", "")
            steps.extend(self._expand(parse_steps_xml(shared_xml), cache, depth + 1))
            steps.extend(self._expand(b, cache, depth + 1))
        return steps

    def _rows(self, fields: Dict[str, Any], cache: Dict[int, Dict[str, Any]]) -> List[Dict[str, str]]:
        rows, mapping = parse_local_datasource(fields.get("Microsoft.VSTS.TCM.LocalDataSource", ""))
        if mapping and mapping.get("sharedParameterDataSetIds"):
            shared_rows: List[Dict[str, str]] = []
            for set_id in mapping["sharedParameterDataSetIds"]:
                set_id = int(set_id)
                if set_id not in cache:
                    fetched = self.client.work_items([set_id])
                    cache[set_id] = fetched[0] if fetched else {"fields": {}}
                shared_rows.extend(parse_shared_parameter_set((cache[set_id].get("fields") or {}).get("Microsoft.VSTS.TCM.Parameters", "")))
            renames = {m.get("sharedParameterName"): m.get("localParamName") for m in mapping.get("parameterMap") or []}
            rows = [{renames.get(k, k): v for k, v in r.items()} for r in shared_rows]
        return rows

    def to_tests(self, item: Dict[str, Any], cache: Dict[int, Dict[str, Any]], ref: Dict[str, Any]) -> List[TestCase]:
        fields = item.get("fields") or {}
        wid = int(item.get("id") or fields.get("System.Id"))
        steps = self._expand(parse_steps_xml(fields.get("Microsoft.VSTS.TCM.Steps", "")), cache)
        tags = [t.strip() for t in str(fields.get("System.Tags") or "").split(";") if t.strip()]
        prefix = str(self.settings.get("persona_tag_prefix") or "persona:")
        persona = next((t[len(prefix):].strip() for t in tags if t.lower().startswith(prefix.lower())), "")
        base = dict(title=str(fields.get("System.Title") or wid), description=html_to_text(fields.get("System.Description") or ""),
                    tags=[t for t in tags if not t.lower().startswith(prefix.lower())], persona=persona,
                    priority=fields.get("Microsoft.VSTS.Common.Priority"), source="azure_devops",
                    external_ids={"azure_devops": wid}, metadata={"state": fields.get("System.State", ""), "area": fields.get("System.AreaPath", "")})
        rows = self._rows(fields, cache) if parse_parameters(fields.get("Microsoft.VSTS.TCM.Parameters", "")) else []
        if not rows:
            return [TestCase(id=str(wid), steps=[TestStep(i, a, e) for i, (a, e) in enumerate(steps, 1)],
                             source_ref=dict(ref, work_item_id=wid), **base)]
        out = []
        for n, row in enumerate(rows, 1):
            out.append(TestCase(id=f"{wid}#{n}", steps=[TestStep(i, substitute_params(a, row), substitute_params(e, row))
                                                         for i, (a, e) in enumerate(steps, 1)],
                                data=dict(row), source_ref=dict(ref, work_item_id=wid, iteration=n), **base))
        return out

    def load(self, selection: Selection) -> List[TestCase]:
        client = self.client
        refs: Dict[int, Dict[str, Any]] = {}
        if selection.plan and selection.suite:
            suite_ids = [int(selection.suite)]
            if selection.recursive:
                all_suites = client.suites(int(selection.plan))
                children: Dict[int, List[int]] = {}
                for s in all_suites:
                    parent = (s.get("parentSuite") or {}).get("id")
                    if parent:
                        children.setdefault(int(parent), []).append(int(s["id"]))
                queue = [int(selection.suite)]
                while queue:
                    current = queue.pop(0)
                    for child in children.get(current, []):
                        suite_ids.append(child)
                        queue.append(child)
            wanted_config = str(self.settings.get("configuration") or "")
            for suite_id in suite_ids:
                for entry in client.suite_test_cases(int(selection.plan), suite_id):
                    wid = int((entry.get("workItem") or {}).get("id"))
                    points = entry.get("pointAssignments") or []
                    point = next((p for p in points if not wanted_config or p.get("configurationName") == wanted_config), None)
                    refs.setdefault(wid, {"plan_id": int(selection.plan), "suite_id": suite_id,
                                          "point_id": point.get("id") if point else None,
                                          "configuration": point.get("configurationName") if point else None})
        elif selection.ids:
            for raw in selection.ids:
                digits = re.sub(r"\D", "", str(raw).split("#")[0])
                if digits:
                    refs.setdefault(int(digits), {})
        elif selection.query:
            for wid in client.wiql(selection.query):
                refs.setdefault(wid, {})
        else:
            raise SourceError("Select Azure DevOps test cases with --tests <ids>, --plan <id> --suite <id>, or --query <WIQL>")
        items = client.work_items(refs.keys())
        cache: Dict[int, Dict[str, Any]] = {}
        tests: List[TestCase] = []
        for item in items:
            if (item.get("fields") or {}).get("System.WorkItemType") not in (None, "Test Case"):
                continue
            tests.extend(self.to_tests(item, cache, refs.get(int(item["id"]), {})))
        return tests


class AzureDevOpsPublisher:
    name = "azure_devops"

    def __init__(self, cfg: Config, redactor: Redactor, console: Any):
        self.cfg = cfg
        self.settings = cfg.section("sources").get("azure_devops") or {}
        self.redactor = redactor
        self.console = console

    def publish(self, run: RunResult, run_dir: Path) -> Dict[str, Any]:
        tests = [t for t in run.tests if t.source == "azure_devops" or (t.external_ids or {}).get("azure_devops")]
        if not tests:
            return {"skipped": "no Azure DevOps linked tests in this run"}
        # Iterations of a parameterised test case share one test point / work item: publish one result each.
        tests = combine_results(tests, lambda t: ("point", (t.source_ref or {}).get("point_id")) if (t.source_ref or {}).get("point_id")
                                else ("work_item", (t.external_ids or {}).get("azure_devops") or (t.source_ref or {}).get("work_item_id")
                                      or t.test_id))
        client = AzureDevOpsClient(self.settings, self.redactor)
        outcomes = dict(DEFAULT_OUTCOMES)
        outcomes.update(self.settings.get("outcome_map") or {})
        attach = set(self.settings.get("attach") or [])
        pointed = [t for t in tests if (t.source_ref or {}).get("point_id")]
        plan_ids = {t.source_ref.get("plan_id") for t in pointed}
        name = f"ai-test-agent {run.mode} {run.run_id} ({run.environment})"
        try:
            if pointed and len(plan_ids) == 1:
                point_ids = list(dict.fromkeys(t.source_ref["point_id"] for t in pointed))
                created = client.send("POST", "test/runs", {"name": name, "plan": {"id": plan_ids.pop()}, "pointIds": point_ids, "automated": False})
                run_id = created["id"]
                existing = client.paged(f"test/Runs/{run_id}/results")
                by_point = {int((r.get("testPoint") or {}).get("id", 0)): r["id"] for r in existing}
                updates, result_ids = [], {}
                for t in pointed:
                    rid = by_point.get(int(t.source_ref["point_id"]))
                    if rid is None:
                        continue
                    result_ids[t.test_id] = rid
                    updates.append(self._result_body(t, outcomes, rid))
                for i in range(0, len(updates), 500):
                    client.send("PATCH", f"test/Runs/{run_id}/results", updates[i:i + 500])
                others = [t for t in tests if t not in pointed]
                if others:
                    created_results = client.send("POST", f"test/Runs/{run_id}/results", [self._result_body(t, outcomes) for t in others])
                    for t, r in zip(others, created_results.get("value") or []):
                        result_ids[t.test_id] = r["id"]
            else:
                created = client.send("POST", "test/runs", {"name": name, "automated": True})
                run_id = created["id"]
                created_results = client.send("POST", f"test/Runs/{run_id}/results", [self._result_body(t, outcomes) for t in tests])
                result_ids = {t.test_id: r["id"] for t, r in zip(tests, created_results.get("value") or [])}
            for t in tests:
                rid = result_ids.get(t.test_id)
                if rid is None:
                    continue
                for path in self._attachments(t, run_dir, attach):
                    self._attach(client, f"test/Runs/{run_id}/Results/{rid}/attachments", path)
            if "html_report" in attach and (run_dir / "report.html").is_file():
                self._attach(client, f"test/Runs/{run_id}/attachments", run_dir / "report.html")
            client.send("PATCH", f"test/runs/{run_id}", {"state": "Completed"})
        except HttpError as exc:
            raise PublishError(f"Azure DevOps publish failed: {exc}") from exc
        url = f"{client.org_url}/{quote(client.project)}/_testManagement/runs?_a=runCharts&runId={run_id}"
        return {"run_id": run_id, "url": url, "results": len(tests)}

    @staticmethod
    def _result_body(t: Any, outcomes: Dict[str, str], result_id: Optional[int] = None) -> Dict[str, Any]:
        steps = "; ".join(f"{s.index}:{s.status}" for s in t.steps)
        comment = f"{t.status.upper()}: {t.summary}"[:900] + (f" | steps {steps}"[:90] if steps else "")
        body: Dict[str, Any] = {"outcome": outcomes.get(t.status, "Failed"), "state": "Completed", "comment": comment[:1000],
                                "durationInMs": int(t.duration_s * 1000)}
        if t.status in (Status.FAILED, Status.ERROR, Status.BLOCKED):
            body["errorMessage"] = (t.error or t.summary)[:1000]
        if result_id is not None:
            body["id"] = result_id
        else:
            wid = (t.external_ids or {}).get("azure_devops") or (t.source_ref or {}).get("work_item_id")
            body.update({"testCaseTitle": t.title[:250], "automatedTestName": t.test_id, "automatedTestType": "ai-test-agent"})
            if wid:
                body["testCase"] = {"id": str(wid)}
        return body

    @staticmethod
    def _attachments(t: Any, run_dir: Path, attach: set) -> List[Path]:
        paths: List[Path] = []
        if "failed_step_screenshots" in attach:
            for s in t.steps:
                if s.status in (Status.FAILED, Status.BLOCKED):
                    paths.extend(run_dir / p for p in s.screenshots[-1:])
        if "final_screenshot" in attach:
            for s in reversed(t.steps):
                if s.screenshots:
                    paths.append(run_dir / s.screenshots[-1])
                    break
        return [p for p in dict.fromkeys(paths) if p.is_file()][:5]

    def _attach(self, client: AzureDevOpsClient, path: str, file: Path) -> None:
        body = {"stream": base64.b64encode(file.read_bytes()).decode("ascii"), "fileName": file.name,
                "comment": "ai-test-agent evidence", "attachmentType": "GeneralAttachment"}
        try:
            client.send("POST", path, body, preview=True)
        except HttpError as exc:
            self.console.warn(f"Could not attach {file.name}: {exc}")
