"""Failing tests from JUnit XML reports - the input for heal mode (and CI failure triage)."""
from __future__ import annotations

from pathlib import Path
from typing import List

from ai_test_agent.core.errors import SourceError
from ai_test_agent.core.models import TestCase
from ai_test_agent.runners.junit import parse_junit
from ai_test_agent.sources import Selection, Source

_EXTENSIONS = (".java", ".kt", ".cs", ".py", ".ts", ".js", ".tsx", ".jsx", ".rb", ".go")


class JUnitSource(Source):
    name = "junit"

    def _reports(self, patterns: List[str]) -> List[Path]:
        found: List[Path] = []
        for pattern in patterns:
            p = Path(pattern)
            if p.is_file():
                found.append(p)
                continue
            for base in (Path.cwd(), self.cfg.project_dir, self.cfg.code_root):
                if p.is_absolute():
                    found.extend(sorted(p.parent.glob(p.name)))
                    break
                found.extend(sorted(base.glob(pattern)))
        return list(dict.fromkeys(f.resolve() for f in found if f.is_file()))

    def _guess_file(self, classname: str, name: str) -> str:
        root = self.cfg.code_root
        candidates = []
        if any(classname.endswith(ext) for ext in _EXTENSIONS) or "/" in classname:
            candidates.append(classname)
        if classname:
            simple = classname.replace("\\", "/").split("/")[-1].split(".")[-1] if "/" not in classname else ""
            if simple:
                for ext in _EXTENSIONS:
                    for path in root.rglob(f"{simple}{ext}"):
                        if "node_modules" not in path.parts:
                            candidates.append(path.relative_to(root).as_posix())
                            break
        for cand in candidates:
            if (root / cand).is_file():
                return cand
        return ""

    def load(self, selection: Selection) -> List[TestCase]:
        patterns = selection.junit or self.cfg.get("code.results.junit_globs") or []
        reports = self._reports(list(patterns))
        if not reports:
            raise SourceError(f"No JUnit XML reports found for {patterns}")
        tests: List[TestCase] = []
        for case in parse_junit(reports):
            if case.status not in ("failed", "error"):
                continue
            file = case.file or self._guess_file(case.classname, case.name)
            tests.append(TestCase(
                id=case.id, title=case.name, kind="automated", source="junit",
                source_ref={"report": case.report}, tags=[],
                metadata={"classname": case.classname, "test_name": case.name, "file": file,
                          "failure_message": case.message, "failure_details": case.details,
                          "system_out": case.system_out[-4000:], "system_err": case.system_err[-2000:]}))
        return tests
