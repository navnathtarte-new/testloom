from __future__ import annotations

import json
import xml.etree.ElementTree as ET

from ai_test_agent.core.models import Finding, RunResult, Status, StepResult, TestResult, Usage
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.orchestrator import apply_shard, compute_exit_code, parse_shard
from ai_test_agent.reporting import markdown_summary, merge_runs, write_junit, write_reports
from ai_test_agent.core.models import TestCase


def _run(statuses, run_id="r1"):
    tests = []
    for i, status in enumerate(statuses, 1):
        t = TestResult(test_id=f"T-{i}", title=f"Test {i}", mode="execute", status=status, summary=f"summary {i}",
                       usage=Usage(input_tokens=10, output_tokens=5, cost_usd=0.01), duration_s=1.5)
        t.steps = [StepResult(1, "Do it", "It works", status, observed="observed text", screenshots=[f"tests/T-{i}/screenshots/001.jpg"])]
        tests.append(t)
    run = RunResult(run_id=run_id, project="p", environment="qa", mode="execute", tests=tests, started_at="2026-01-01T00:00:00Z")
    run.compute_totals()
    return run


def test_exit_codes():
    assert compute_exit_code(_run([Status.PASSED]), ["failed", "error"]) == 0
    assert compute_exit_code(_run([Status.PASSED, Status.FAILED, Status.ERROR]), ["failed", "error"]) == 1
    assert compute_exit_code(_run([Status.ERROR]), ["failed", "error"]) == 2
    assert compute_exit_code(_run([Status.BLOCKED]), ["failed", "error"]) == 0
    assert compute_exit_code(_run([Status.BLOCKED]), ["failed", "error", "blocked"]) == 2
    budget = _run([Status.PASSED, Status.SKIPPED])
    budget.budget_exhausted = True
    assert compute_exit_code(budget, ["failed", "error"]) == 5


def test_junit_mapping(tmp_path):
    path = tmp_path / "junit.xml"
    write_junit(_run([Status.PASSED, Status.FAILED, Status.BLOCKED, Status.ERROR]), path, blocked_as="skipped")
    suite = ET.parse(path).getroot().find("testsuite")
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors"), suite.get("skipped")) == ("4", "1", "1", "1")
    cases = suite.findall("testcase")
    assert cases[1].find("failure").get("message") == "summary 2" and "observed text" in cases[1].find("failure").text
    assert cases[2].find("skipped").get("message").startswith("BLOCKED")
    write_junit(_run([Status.BLOCKED]), path, blocked_as="failure")
    assert ET.parse(path).getroot().find("testsuite").get("failures") == "1"


def test_reports_and_merge(tmp_path, monkeypatch):
    summary_file = tmp_path / "gh_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    shard1, shard2 = tmp_path / "s1", tmp_path / "s2"
    run1, run2 = _run([Status.PASSED], "a"), _run([Status.FAILED], "b")
    run2.tests[0].test_id = "T-9"
    run2.tests[0].findings = [Finding(id="F1", title="Broken image", severity="minor", screenshots=["tests/T-9/f.jpg"])]
    shard1.mkdir()
    shard2.mkdir()
    write_reports(run1, shard1, None, Redactor())
    write_reports(run2, shard2, None, Redactor())
    assert (shard1 / "report.html").is_file() and "## ai-test-agent" in summary_file.read_text(encoding="utf-8")
    merged = merge_runs([shard1, shard2], tmp_path / "merged")
    assert [t.test_id for t in merged.tests] == ["T-1", "T-9"] and merged.totals["failed"] == 1
    assert merged.tests[1].steps[0].screenshots == ["../s2/tests/T-1/screenshots/001.jpg"]
    assert merged.tests[1].findings[0].screenshots == ["../s2/tests/T-9/f.jpg"]
    md = markdown_summary(merged)
    assert "Tests needing attention" in md and "Broken image" in md


def test_reports_redact_secrets(tmp_path):
    redactor = Redactor()
    redactor.add("hunter2-pass")
    run = _run([Status.FAILED])
    run.tests[0].summary = "typed hunter2-pass into field"
    write_reports(run, tmp_path, None, redactor)
    for name in ("results.json", "junit.xml", "report.html", "summary.md"):
        assert "hunter2-pass" not in (tmp_path / name).read_text(encoding="utf-8"), name
    assert json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["tests"][0]["summary"] == "typed *** into field"


def test_sharding_is_deterministic_and_complete():
    tests = [TestCase(id=f"T-{i}", title="t") for i in range(7)]
    parts = [apply_shard(tests, parse_shard(f"{i}/3")) for i in (1, 2, 3)]
    ids = sorted(t.id for part in parts for t in part)
    assert ids == sorted(t.id for t in tests) and all(part for part in parts)


def test_trace_and_har_scrubbing(tmp_path):
    import zipfile

    from ai_test_agent.core.redaction import scrub_evidence_file

    redactor = Redactor()
    redactor.add("S3cret pass!")
    fill = {"type": "before", "apiName": "locator.fill", "params": {"selector": "#password", "value": "S3cret pass!"}}
    request = {"type": "resource-snapshot", "snapshot": {"request": {
        "url": "https://app.test/login", "postData": {"text": "user=bob&password=S3cret+pass%21"},
        "headers": [{"name": "Cookie", "value": "sid=live-session-1"}, {"name": "Authorization", "value": "Bearer tok-777777"},
                    {"name": "Accept", "value": "text/html"}],
        "cookies": [{"name": "sid", "value": "live-session-1"}]}}}
    image = b"\xff\xd8\xff\xe0 binary S3cret pass! bytes"
    trace = tmp_path / "trace.zip"
    with zipfile.ZipFile(trace, "w") as z:
        z.writestr("trace.trace", json.dumps(fill) + "\n")
        z.writestr("trace.network", json.dumps(request) + "\n")
        z.writestr("resources/page.html", "<input value='S3cret pass!'>")
        z.writestr("resources/shot.jpeg", image)
    scrub_evidence_file(trace, redactor)
    with zipfile.ZipFile(trace) as z:
        text = "".join(z.read(n).decode("utf-8") for n in ("trace.trace", "trace.network", "resources/page.html"))
        assert z.read("resources/shot.jpeg") == image
    assert "S3cret" not in text and "live-session-1" not in text and "tok-777777" not in text and "text/html" in text
    har = tmp_path / "network.har"
    har.write_text(json.dumps({"log": {"entries": [request["snapshot"]]}}), encoding="utf-8")
    scrub_evidence_file(har, redactor)
    assert "live-session-1" not in har.read_text(encoding="utf-8")


def test_console_prefix_is_per_thread():
    import io
    import threading

    from ai_test_agent.core.events import Console

    stream = io.StringIO()
    console = Console(verbosity=1, stream=stream)

    def worker(test_id):
        console.set_prefix(f"[{test_id}] ")
        console.info("    step 1: PASSED - ok")
        console.info("[1/2] header lines are not prefixed")

    threads = [threading.Thread(target=worker, args=(t,)) for t in ("T-1", "T-2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    console.info("    main thread has no prefix")
    lines = stream.getvalue().splitlines()
    assert sorted(l for l in lines if "step 1" in l) == ["    [T-1] step 1: PASSED - ok", "    [T-2] step 1: PASSED - ok"]
    assert lines.count("[1/2] header lines are not prefixed") == 2 and lines[-1] == "    main thread has no prefix"
