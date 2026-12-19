"""File-based test cases: YAML/JSON, Markdown, CSV and Gherkin .feature files (plus exploratory charters)."""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import yaml

from ai_test_agent.core.errors import SourceError
from ai_test_agent.core.models import TestCase, TestStep
from ai_test_agent.core.util import as_list, deep_merge, glob_to_regex, slugify
from ai_test_agent.sources import Selection, Source
from ai_test_agent.sources.gherkin import parse_feature, scenario_instances, to_action_expected

_MD_HEADING = re.compile(r"^(#{1,3})\s+(.*\S)\s*$")
_MD_ID_TITLE = re.compile(r"^(?P<id>[A-Za-z][\w.\-]*\d[\w.\-]*)\s*[:\-\u2013]\s*(?P<title>.+)$")
_MD_FIELD = re.compile(r"^\s*(?:[-*]\s*)?\**(id|tags|persona|priority|start url|start_url|description|data|time box|mission)\**\s*:\s*(.*)$", re.I)
_MD_NUMBERED = re.compile(r"^\s*(\d+)[.)]\s+(.*)$")
_MD_EXPECTED = re.compile(r"^\s*(?:[-*]\s*)?\**(expected(?: result)?|result|then)\**\s*:\s*(.*)$", re.I)
_CSV_ALIASES = {
    "id": ("id", "test_id", "test id", "case id", "testcase", "key"),
    "title": ("title", "name", "test name", "summary"),
    "step": ("step", "step_no", "step no", "step #", "#", "seq"),
    "action": ("action", "step action", "steps", "step description", "description of step"),
    "expected": ("expected", "expected result", "expected results", "result"),
    "persona": ("persona", "user", "role"),
    "tags": ("tags", "labels"),
    "priority": ("priority",),
    "start_url": ("start_url", "start url", "url"),
    "preconditions": ("preconditions", "precondition", "prerequisites"),
    "description": ("description",),
}


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _scripted(value: Any) -> List[Dict[str, Any]]:
    if not value:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    return []


def step_from(raw: Any, index: int) -> TestStep:
    if isinstance(raw, str):
        if " => " in raw:
            action, expected = raw.split(" => ", 1)
            return TestStep(index, action.strip(), expected.strip())
        return TestStep(index, raw.strip())
    if not isinstance(raw, dict):
        raise SourceError(f"Step {index} must be a string or a mapping")
    expect = raw.get("expect")
    expected = raw.get("expected", raw.get("result", expect if isinstance(expect, str) else ""))
    if isinstance(expected, list):
        expected = "\n".join(str(e) for e in expected)
    checks = _scripted(raw.get("checks")) or (_scripted(expect) if not isinstance(expect, str) else [])
    action = raw.get("action") or raw.get("step") or raw.get("do_text") or ("Perform the scripted actions" if raw.get("do") else "")
    return TestStep(index, str(action).strip(), str(expected or "").strip(), dict(raw.get("data") or {}),
                    _scripted(raw.get("do")), checks)


def case_from_dict(raw: Dict[str, Any], defaults: Dict[str, Any], ref: Dict[str, Any], kind: str = "test") -> TestCase:
    data = deep_merge(defaults or {}, raw)
    tags = list(dict.fromkeys([str(t).lstrip("@") for t in as_list((defaults or {}).get("tags")) + as_list(raw.get("tags"))]))
    title = str(data.get("title") or data.get("name") or data.get("id") or "").strip()
    if not title:
        raise SourceError(f"Test case without id/title in {ref.get('file')}")
    test_id = str(data.get("id") or data.get("key") or slugify(title, 60))
    is_charter = kind == "charter" or data.get("kind") == "charter" or "mission" in data
    raw_steps = data.get("steps") or (data.get("tour") if is_charter else None) or []
    steps = [step_from(s, i) for i, s in enumerate(raw_steps, 1)]
    external = dict(data.get("external_ids") or {})
    for key, name in (("ado_id", "azure_devops"), ("testrail_id", "testrail"), ("xray_key", "jira_xray")):
        if data.get(key):
            external[name] = data[key]
    return TestCase(
        id=test_id, title=title, steps=steps, description=str(data.get("description") or "").strip(),
        preconditions=[str(p) for p in as_list(data.get("preconditions") or data.get("setup"))],
        tags=tags, priority=_to_int(data.get("priority")), persona=str(data.get("persona") or ""),
        data=dict(data.get("data") or {}), start_url=str(data.get("start_url") or ""),
        kind="charter" if is_charter else str(data.get("kind") or "test"), mission=str(data.get("mission") or ""),
        focus=[str(f) for f in as_list(data.get("focus") or data.get("heuristics"))],
        time_box_minutes=float(data["time_box_minutes"]) if data.get("time_box_minutes") else None,
        source="files", source_ref=ref, external_ids=external, metadata=dict(data.get("metadata") or {}),
    )


def parse_yaml_cases(text: str, ref: Dict[str, Any], kind: str = "test") -> List[TestCase]:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SourceError(f"Invalid YAML in {ref.get('file')}: {exc}") from exc
    if doc is None:
        return []
    defaults: Dict[str, Any] = {}
    items: List[Any]
    if isinstance(doc, list):
        items = doc
    elif isinstance(doc, dict) and any(k in doc for k in ("tests", "cases", "charters", "testcases")):
        defaults = dict(doc.get("defaults") or {})
        if doc.get("suite"):
            defaults.setdefault("metadata", {})["suite"] = doc["suite"]
        items = doc.get("tests") or doc.get("cases") or doc.get("testcases") or []
        if doc.get("charters"):
            kind = "charter"
            items = list(items) + list(doc["charters"])
    elif isinstance(doc, dict):
        items = [doc]
    else:
        raise SourceError(f"{ref.get('file')}: expected a test case, a list, or a mapping with 'tests'")
    out = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise SourceError(f"{ref.get('file')}: item {i} is not a mapping")
        out.append(case_from_dict(item, defaults, dict(ref, index=i), kind))
    return out


def parse_markdown(text: str, ref: Dict[str, Any]) -> List[TestCase]:
    sections: List[tuple] = []
    current: Optional[List[Any]] = None
    for line in text.splitlines():
        m = _MD_HEADING.match(line)
        if m and len(m.group(1)) in (2, 3):
            current = [m.group(2).strip(), []]
            sections.append(current)
        elif m and len(m.group(1)) == 1:
            current = None
        elif current is not None:
            current[1].append(line)
    cases = []
    for heading, lines in sections:
        mm = _MD_ID_TITLE.match(heading)
        test_id, title = (mm.group("id"), mm.group("title").strip()) if mm else (slugify(heading, 60), heading)
        fields: Dict[str, Any] = {"id": test_id, "title": title}
        preconditions: List[str] = []
        steps: List[TestStep] = []
        table_cols: Optional[Dict[str, int]] = None
        mode = ""
        for raw in lines:
            line = raw.rstrip()
            if not line.strip():
                continue
            fm = _MD_FIELD.match(line)
            if fm and not line.lstrip().startswith("|"):
                key, value = fm.group(1).lower().replace(" ", "_"), fm.group(2).strip()
                if key == "time_box":
                    key = "time_box_minutes"
                fields[key] = value
                mode = ""
                continue
            if re.match(r"^\s*\**(preconditions?|setup)\**\s*:\s*$", line, re.I):
                mode = "pre"
                continue
            if re.match(r"^\s*\**(steps?|test steps)\**\s*:?\s*$", line, re.I):
                mode = "steps"
                continue
            if line.lstrip().startswith("|"):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                    continue
                if table_cols is None:
                    lower = [c.lower() for c in cells]
                    act = next((i for i, c in enumerate(lower) if c in ("action", "step", "steps", "step action")), None)
                    exp = next((i for i, c in enumerate(lower) if "expect" in c or c == "result"), None)
                    if act is not None:
                        table_cols = {"action": act, "expected": exp if exp is not None else -1}
                    continue
                action = cells[table_cols["action"]] if table_cols["action"] < len(cells) else ""
                expected = cells[table_cols["expected"]] if 0 <= table_cols["expected"] < len(cells) else ""
                if action:
                    steps.append(TestStep(len(steps) + 1, action.replace("<br>", "\n"), expected.replace("<br>", "\n")))
                continue
            em = _MD_EXPECTED.match(line)
            if em and steps:
                steps[-1].expected = (steps[-1].expected + "\n" + em.group(2)).strip()
                continue
            nm = _MD_NUMBERED.match(line)
            if nm:
                body = nm.group(2).strip()
                action, _, expected = body.partition(" => ")
                steps.append(TestStep(len(steps) + 1, action.strip(), expected.strip()))
                mode = "steps"
                continue
            bullet = re.match(r"^\s*[-*]\s+(.*)$", line)
            if bullet and mode == "pre":
                preconditions.append(bullet.group(1).strip())
                continue
            if mode == "" and not steps:
                fields["description"] = (str(fields.get("description", "")) + "\n" + line.strip()).strip()
        if not steps:
            continue
        data = {}
        if fields.get("data"):
            try:
                data = json.loads(fields["data"]) if fields["data"].strip().startswith("{") else yaml.safe_load(fields["data"]) or {}
            except Exception:
                data = {}
        cases.append(TestCase(
            id=str(fields.get("id")), title=str(fields.get("title")), steps=steps, description=str(fields.get("description", "")),
            preconditions=preconditions, tags=[t.lstrip("@") for t in as_list(fields.get("tags"))], priority=_to_int(fields.get("priority")),
            persona=str(fields.get("persona", "")), start_url=str(fields.get("start_url", "")), data=data if isinstance(data, dict) else {},
            source="files", source_ref=dict(ref, heading=heading)))
    return cases


def parse_csv(text: str, ref: Dict[str, Any]) -> List[TestCase]:
    sample = text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        return []
    column: Dict[str, str] = {}
    for name in reader.fieldnames:
        key = (name or "").strip().lower()
        for canonical, aliases in _CSV_ALIASES.items():
            if key in aliases and canonical not in column:
                column[canonical] = name
    if "action" not in column:
        raise SourceError(f"{ref.get('file')}: CSV needs an 'action' column (found: {', '.join(reader.fieldnames)})")
    grouped: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    last_id = ""
    for n, row in enumerate(reader, 2):
        get = lambda k: (row.get(column[k]) or "").strip() if k in column else ""  # noqa: E731
        test_id = get("id") or last_id
        if not test_id:
            raise SourceError(f"{ref.get('file')}: row {n} has no test id")
        last_id = test_id
        if test_id not in grouped:
            grouped[test_id] = {"id": test_id, "title": get("title") or test_id, "steps": [], "persona": get("persona"),
                                "tags": as_list(get("tags").replace(";", ",")), "priority": _to_int(get("priority")),
                                "start_url": get("start_url"), "preconditions": [p for p in re.split(r"\n|;", get("preconditions")) if p.strip()],
                                "description": get("description"), "row": n}
            order.append(test_id)
        g = grouped[test_id]
        for key in ("title", "persona", "start_url", "description"):
            if not g.get(key) or (key == "title" and g["title"] == test_id):
                g[key] = get(key) or g.get(key)
        if get("action"):
            g["steps"].append((_to_int(get("step")) or len(g["steps"]) + 1, get("action"), get("expected")))
    cases = []
    for test_id in order:
        g = grouped[test_id]
        steps = [TestStep(i, a, e) for i, (_, a, e) in enumerate(sorted(g["steps"], key=lambda s: s[0]), 1)]
        cases.append(TestCase(id=test_id, title=g["title"], steps=steps, description=g.get("description") or "",
                              preconditions=g["preconditions"], tags=g["tags"], priority=g["priority"],
                              persona=g.get("persona") or "", start_url=g.get("start_url") or "", source="files",
                              source_ref=dict(ref, row=g["row"])))
    return cases


def parse_gherkin(text: str, ref: Dict[str, Any], id_pattern: str) -> List[TestCase]:
    feature = parse_feature(text)
    rx = re.compile(id_pattern) if id_pattern else None
    cases = []
    for scenario in feature.scenarios:
        for name, tags, steps, row, ex_index in scenario_instances(feature, scenario):
            clean_tags = [t.lstrip("@") for t in tags]
            test_id = ""
            if rx:
                for tag in tags:
                    m = rx.match(tag)
                    if m:
                        test_id = m.group(1)
                        break
            if not test_id:
                test_id = slugify(f"{feature.name}-{scenario.name}", 70).lower()
            if ex_index:
                test_id = f"{test_id}#{ex_index}"
            pairs = to_action_expected(steps, row)
            persona = next((t.split(":", 1)[1] for t in clean_tags if t.lower().startswith("persona:")), "")
            cases.append(TestCase(
                id=test_id, title=name, steps=[TestStep(i, a, e) for i, (a, e) in enumerate(pairs, 1)],
                description="\n".join(x for x in (feature.description, scenario.description) if x),
                tags=[t for t in clean_tags if not rx or not rx.match("@" + t)], persona=persona, data=dict(row),
                source="files", source_ref=dict(ref, line=scenario.line, feature=feature.name)))
    return cases


class FileSource(Source):
    name = "files"

    def _paths(self, patterns: Iterable[str]) -> List[Path]:
        import os

        base = self.cfg.project_dir
        found: List[Path] = []
        regexes = []
        for pattern in patterns:
            p = Path(pattern)
            candidate = p if p.is_absolute() else base / pattern
            if candidate.is_file():
                found.append(candidate)
            else:
                regexes.append(glob_to_regex(pattern))
        if regexes:
            skip = {".git", "node_modules", ".ata", "ata-results", "__pycache__", ".venv", ".ata-venv", ".pytest_cache"}
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(d for d in dirnames if d not in skip)
                for filename in sorted(filenames):
                    path = Path(dirpath) / filename
                    rel = path.relative_to(base).as_posix()
                    if any(rx.match(rel) for rx in regexes):
                        found.append(path)
        return list(dict.fromkeys(found))

    def parse_file(self, path: Path, kind: str = "test") -> List[TestCase]:
        text = path.read_text(encoding="utf-8-sig")
        try:
            rel = path.relative_to(self.cfg.project_dir).as_posix()
        except ValueError:
            rel = str(path)
        ref = {"file": rel}
        suffix = path.suffix.lower()
        if suffix in (".yaml", ".yml", ".json"):
            return parse_yaml_cases(text, ref, kind)
        if suffix in (".md", ".markdown"):
            return parse_markdown(text, ref)
        if suffix == ".csv":
            return parse_csv(text, ref)
        if suffix == ".feature":
            return parse_gherkin(text, ref, str(self.settings.get("id_tag_pattern") or ""))
        raise SourceError(f"Unsupported test case file type: {path.name}")

    def load(self, selection: Selection) -> List[TestCase]:
        if selection.files:
            patterns = selection.files
        elif selection.kind == "charter":
            patterns = self.settings.get("charters") or []
        else:
            patterns = self.settings.get("paths") or []
        tests: List[TestCase] = []
        for path in self._paths(patterns):
            for case in self.parse_file(path, "charter" if selection.kind == "charter" else "test"):
                if selection.kind == "charter" or case.kind != "charter":
                    tests.append(case)
        return tests

    def check(self) -> str:
        tests = self.load(Selection())
        charters = self.load(Selection(kind="charter"))
        return f"{len(tests)} test case(s), {len(charters)} charter(s) found"
