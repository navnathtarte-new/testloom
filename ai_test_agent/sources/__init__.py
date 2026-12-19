"""Test case sources: selection model, common filtering and the source registry."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional

from ai_test_agent.config.loader import Config
from ai_test_agent.core.errors import ConfigError, SourceError
from ai_test_agent.core.models import TestCase
from ai_test_agent.core.redaction import Redactor


@dataclass
class Selection:
    source: str = ""
    ids: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    exclude_tags: List[str] = field(default_factory=list)
    grep: str = ""
    priority: Optional[int] = None
    files: List[str] = field(default_factory=list)
    limit: int = 0
    kind: str = "test"  # test | charter | automated
    plan: Optional[int] = None
    suite: Optional[int] = None
    recursive: bool = True
    query: str = ""
    run: Optional[int] = None
    section: Optional[int] = None
    jql: str = ""
    test_plan: str = ""
    test_execution: str = ""
    junit: List[str] = field(default_factory=list)


class Source:
    name = "base"

    def __init__(self, cfg: Config, redactor: Redactor):
        self.cfg = cfg
        self.redactor = redactor
        self.settings = cfg.section("sources").get(self.name) or {}

    def load(self, selection: Selection) -> List[TestCase]:  # pragma: no cover - interface
        raise NotImplementedError

    def check(self) -> str:
        """Connectivity/config check for 'ata doctor'. Return a short description or raise."""
        return "ok"


def get_source(name: str, cfg: Config, redactor: Redactor) -> Source:
    key = (name or "files").lower().replace("-", "_")
    if key == "files":
        from ai_test_agent.sources.files import FileSource

        return FileSource(cfg, redactor)
    if key in ("azure_devops", "ado"):
        from ai_test_agent.connectors.azure_devops import AzureDevOpsSource

        return AzureDevOpsSource(cfg, redactor)
    if key == "testrail":
        from ai_test_agent.connectors.testrail import TestRailSource

        return TestRailSource(cfg, redactor)
    if key in ("jira_xray", "xray"):
        from ai_test_agent.connectors.jira_xray import XraySource

        return XraySource(cfg, redactor)
    if key == "junit":
        from ai_test_agent.sources.junit_source import JUnitSource

        return JUnitSource(cfg, redactor)
    if ":" in str(name):
        from ai_test_agent.core.util import import_ref

        return import_ref(name, "custom source")(cfg, redactor)
    raise ConfigError(f"Unknown source '{name}'. Sources: files, azure_devops, testrail, jira_xray, junit, or 'package.module:Class'")


def _matches_id(test: TestCase, wanted: List[str]) -> bool:
    candidates = {test.id.lower()}
    candidates.update(str(v).lower() for v in (test.external_ids or {}).values())
    base_id = test.id.split("#")[0].lower()
    candidates.add(base_id)
    return any(w.lower() in candidates for w in wanted)


def apply_filters(tests: List[TestCase], selection: Selection) -> List[TestCase]:
    out = []
    grep = re.compile(selection.grep, re.I) if selection.grep else None
    for test in tests:
        if selection.ids and not _matches_id(test, selection.ids):
            continue
        tags = {t.lower() for t in test.tags}
        if selection.tags and not tags & {t.lower().lstrip("@") for t in selection.tags}:
            continue
        if selection.exclude_tags and tags & {t.lower().lstrip("@") for t in selection.exclude_tags}:
            continue
        if grep and not grep.search(f"{test.id} {test.title} {test.description}"):
            continue
        if selection.priority is not None and test.priority is not None and test.priority > selection.priority:
            continue
        out.append(test)
    seen = set()
    unique = []
    for test in out:
        if test.id in seen:
            raise SourceError(f"Duplicate test id '{test.id}' ({test.source_ref}) - test ids must be unique")
        seen.add(test.id)
        unique.append(test)
    return unique[: selection.limit] if selection.limit else unique


def load_tests(cfg: Config, selection: Selection, redactor: Redactor) -> List[TestCase]:
    name = selection.source or ("junit" if selection.junit else cfg.get("sources.default", "files"))
    source = get_source(name, cfg, redactor)
    tests = source.load(selection)
    return apply_filters(tests, selection)
