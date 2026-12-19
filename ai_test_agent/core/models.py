"""Provider-neutral domain model: test cases, results and run summaries."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable, Dict, List, Optional

from ai_test_agent.core.util import sha1


class Status:
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"
    ERROR = "error"
    SKIPPED = "skipped"
    NOT_RUN = "not_run"

    ALL = (PASSED, FAILED, BLOCKED, ERROR, SKIPPED, NOT_RUN)
    # Lower rank = worse outcome; used to pick the overall status.
    RANK = {FAILED: 0, ERROR: 1, BLOCKED: 2, NOT_RUN: 3, SKIPPED: 4, PASSED: 5}


FAILURE_CATEGORIES = (
    "product_defect",   # the application does not meet the expected result
    "test_defect",      # the test case/script is wrong or outdated
    "environment",      # environment down, misconfigured, slow
    "test_data",        # required data missing or in the wrong state
    "access",           # login / permission problem unrelated to the feature under test
    "unclear_spec",     # expected result is ambiguous and cannot be judged
    "agent_limit",      # the agent could not complete (budget, tool limits)
    "flaky",            # intermittent behaviour observed
    "other",
)

SEVERITIES = ("critical", "major", "minor", "trivial")
SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}


def _filter_kwargs(cls: Any, data: Dict[str, Any]) -> Dict[str, Any]:
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in (data or {}).items() if k in names}


@dataclass
class TestStep:
    __test__ = False

    index: int
    action: str
    expected: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    do: List[Dict[str, Any]] = field(default_factory=list)
    expect: List[Dict[str, Any]] = field(default_factory=list)
    shared_ref: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TestStep":
        return cls(**_filter_kwargs(cls, data))


@dataclass
class TestCase:
    """A unit of work for the agent: a manual test case, an exploratory charter or an automated test."""

    __test__ = False

    id: str
    title: str
    steps: List[TestStep] = field(default_factory=list)
    description: str = ""
    preconditions: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    priority: Optional[int] = None
    persona: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    start_url: str = ""
    kind: str = "test"  # test | charter | automated
    mission: str = ""
    focus: List[str] = field(default_factory=list)
    time_box_minutes: Optional[float] = None
    source: str = "files"
    source_ref: Dict[str, Any] = field(default_factory=dict)
    external_ids: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        payload = {
            "title": self.title,
            "steps": [[s.action, s.expected, s.do, s.expect] for s in self.steps],
            "data": self.data,
            "start_url": self.start_url,
            "persona": self.persona,
            "mission": self.mission,
        }
        return sha1(json.dumps(payload, sort_keys=True, default=str))[:16]

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["steps"] = [s.to_dict() for s in self.steps]
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TestCase":
        kwargs = _filter_kwargs(cls, data)
        kwargs["steps"] = [s if isinstance(s, TestStep) else TestStep.from_dict(s) for s in kwargs.get("steps") or []]
        return cls(**kwargs)


@dataclass
class StepResult:
    index: int
    action: str = ""
    expected: str = ""
    status: str = Status.NOT_RUN
    observed: str = ""
    notes: str = ""
    failure_category: str = ""
    confidence: Optional[float] = None
    url: str = ""
    screenshots: List[str] = field(default_factory=list)
    checks: List[Dict[str, Any]] = field(default_factory=list)
    replayed: bool = False
    rechecked: bool = False
    reported_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StepResult":
        return cls(**_filter_kwargs(cls, data))


@dataclass
class Finding:
    id: str
    title: str
    severity: str = "minor"
    category: str = "functional"
    url: str = ""
    description: str = ""
    expected: str = ""
    actual: str = ""
    steps_to_reproduce: List[str] = field(default_factory=list)
    screenshots: List[str] = field(default_factory=list)
    source: str = "agent"  # agent | monitor
    confidence: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Finding":
        return cls(**_filter_kwargs(cls, data))


@dataclass
class DefectDraft:
    title: str
    severity: str = "major"
    test_id: str = ""
    step_index: Optional[int] = None
    environment: str = ""
    persona: str = ""
    url: str = ""
    steps_to_reproduce: List[str] = field(default_factory=list)
    expected: str = ""
    actual: str = ""
    evidence: List[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DefectDraft":
        return cls(**_filter_kwargs(cls, data))


@dataclass
class Usage:
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: "Usage") -> None:
        self.llm_calls += other.llm_calls
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cost_usd = round(self.cost_usd + other.cost_usd, 6)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["total_tokens"] = self.total_tokens
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Usage":
        return cls(**_filter_kwargs(cls, data))


@dataclass
class TestResult:
    __test__ = False

    test_id: str
    title: str
    mode: str
    status: str = Status.NOT_RUN
    summary: str = ""
    failure_category: str = ""
    steps: List[StepResult] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)
    defects: List[DefectDraft] = field(default_factory=list)
    artifacts: Dict[str, Any] = field(default_factory=dict)
    started_at: str = ""
    ended_at: str = ""
    duration_s: float = 0.0
    attempt: int = 1
    previous_attempts: List[Dict[str, Any]] = field(default_factory=list)
    flaky: bool = False
    usage: Usage = field(default_factory=Usage)
    tool_calls: int = 0
    persona: str = ""
    environment: str = ""
    error: str = ""
    strategy: str = "ai"  # ai | replay | replay+ai | none
    code_changes: Dict[str, Any] = field(default_factory=dict)
    source: str = ""
    source_ref: Dict[str, Any] = field(default_factory=dict)
    external_ids: Dict[str, Any] = field(default_factory=dict)
    tags: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    worker: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["steps"] = [s.to_dict() for s in self.steps]
        data["findings"] = [f.to_dict() for f in self.findings]
        data["defects"] = [d.to_dict() for d in self.defects]
        data["usage"] = self.usage.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TestResult":
        kwargs = _filter_kwargs(cls, data)
        kwargs["steps"] = [StepResult.from_dict(s) for s in kwargs.get("steps") or []]
        kwargs["findings"] = [Finding.from_dict(f) for f in kwargs.get("findings") or []]
        kwargs["defects"] = [DefectDraft.from_dict(d) for d in kwargs.get("defects") or []]
        kwargs["usage"] = Usage.from_dict(kwargs.get("usage") or {})
        return cls(**kwargs)


@dataclass
class RunResult:
    run_id: str
    project: str
    environment: str
    mode: str
    started_at: str = ""
    ended_at: str = ""
    duration_s: float = 0.0
    tests: List[TestResult] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    totals: Dict[str, int] = field(default_factory=dict)
    exit_code: int = 0
    budget_exhausted: bool = False
    interrupted: bool = False
    meta: Dict[str, Any] = field(default_factory=dict)

    def compute_totals(self) -> Dict[str, int]:
        totals = {s: 0 for s in Status.ALL}
        totals["flaky"] = 0
        usage = Usage()
        for test in self.tests:
            totals[test.status] = totals.get(test.status, 0) + 1
            if test.flaky:
                totals["flaky"] += 1
            usage.add(test.usage)
        totals["total"] = len(self.tests)
        self.totals = totals
        self.usage = usage
        return totals

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["tests"] = [t.to_dict() for t in self.tests]
        data["usage"] = self.usage.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunResult":
        kwargs = _filter_kwargs(cls, data)
        kwargs["tests"] = [TestResult.from_dict(t) for t in kwargs.get("tests") or []]
        kwargs["usage"] = Usage.from_dict(kwargs.get("usage") or {})
        return cls(**kwargs)


def worst_status(statuses: List[str]) -> str:
    if not statuses:
        return Status.NOT_RUN
    return min(statuses, key=lambda s: Status.RANK.get(s, 99))


def combine_results(tests: List["TestResult"], key: Callable[["TestResult"], Any]) -> List["TestResult"]:
    """Merge results that map to one external test (e.g. data-driven iterations sharing a test point or issue key)
    into a single result carrying the worst status, so publishers never report a failed iteration as passed."""
    import copy

    groups: Dict[Any, List[TestResult]] = {}
    for t in tests:
        groups.setdefault(key(t), []).append(t)
    out: List[TestResult] = []
    for items in groups.values():
        if len(items) == 1:
            out.append(items[0])
            continue
        merged = copy.copy(min(items, key=lambda t: Status.RANK.get(t.status, 99)))
        merged.summary = f"{len(items)} iterations - " + "; ".join(f"{t.test_id} {t.status}: {t.summary}" for t in items)
        merged.duration_s = round(sum(t.duration_s for t in items), 2)
        out.append(merged)
    return out
