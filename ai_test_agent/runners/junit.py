"""JUnit XML parsing (pytest, Playwright, Maven Surefire, Jest, Cypress, NUnit/xUnit converters, ...)."""
from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

from ai_test_agent.core.util import glob_to_regex


@dataclass
class JUnitCase:
    classname: str
    name: str
    status: str  # passed | failed | error | skipped
    time_s: float = 0.0
    file: str = ""
    message: str = ""
    details: str = ""
    system_out: str = ""
    system_err: str = ""
    report: str = ""

    @property
    def id(self) -> str:
        return f"{self.classname}::{self.name}" if self.classname else self.name


def find_reports(globs: Iterable[str], root: Path, newer_than: Optional[float] = None) -> List[Path]:
    root = Path(root)
    found: List[Path] = []
    patterns = [glob_to_regex(g) for g in globs or []]
    if not patterns:
        return found
    for path in root.rglob("*.xml"):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if any(p.match(rel) for p in patterns):
            if newer_than is None or path.stat().st_mtime >= newer_than - 1:
                found.append(path)
    return sorted(found, key=lambda p: p.stat().st_mtime)


def parse_junit(paths: Iterable[Path]) -> List[JUnitCase]:
    cases: List[JUnitCase] = []
    for path in paths:
        try:
            root = ET.parse(str(path)).getroot()
        except (ET.ParseError, OSError):
            continue
        for tc in root.iter("testcase"):
            status, message, details = "passed", "", ""
            for tag in ("failure", "error"):
                node = tc.find(tag)
                if node is not None:
                    status = "failed" if tag == "failure" else "error"
                    message = node.get("message") or ""
                    details = (node.text or "").strip()
                    break
            if status == "passed" and tc.find("skipped") is not None:
                status = "skipped"
                message = tc.find("skipped").get("message") or ""
            out = tc.find("system-out")
            err = tc.find("system-err")
            try:
                t = float(tc.get("time") or 0)
            except ValueError:
                t = 0.0
            cases.append(JUnitCase(
                classname=tc.get("classname") or "", name=tc.get("name") or "", status=status, time_s=t,
                file=tc.get("file") or "", message=message, details=details,
                system_out=(out.text or "").strip() if out is not None else "",
                system_err=(err.text or "").strip() if err is not None else "", report=str(path),
            ))
    return cases


def summarize(cases: List[JUnitCase]) -> str:
    counts = {}
    for c in cases:
        counts[c.status] = counts.get(c.status, 0) + 1
    return ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "no test cases found"


def now() -> float:
    return time.time()
