"""Report writers: results.json, junit.xml, report.html, summary.md, defect drafts; shard merging; publishing."""
from __future__ import annotations

import base64
import html
import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ai_test_agent.core.errors import ATAError, PublishError
from ai_test_agent.core.models import RunResult, Status, TestResult
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.core.util import atomic_write_json, atomic_write_text, ensure_dir, human_duration, slugify, truncate

STATUS_LABEL = {Status.PASSED: "PASSED", Status.FAILED: "FAILED", Status.BLOCKED: "BLOCKED", Status.ERROR: "ERROR",
                Status.SKIPPED: "SKIPPED", Status.NOT_RUN: "NOT RUN"}


# ----------------------------------------------------------------------- junit
def write_junit(run: RunResult, path: Path, suite_name: str = "", blocked_as: str = "skipped") -> None:
    totals = run.totals or run.compute_totals()
    failures = totals.get(Status.FAILED, 0) + (totals.get(Status.BLOCKED, 0) if blocked_as == "failure" else 0)
    errors = totals.get(Status.ERROR, 0) + (totals.get(Status.BLOCKED, 0) if blocked_as == "error" else 0)
    skipped = totals.get(Status.SKIPPED, 0) + totals.get(Status.NOT_RUN, 0) + (totals.get(Status.BLOCKED, 0) if blocked_as == "skipped" else 0)
    root = ET.Element("testsuites", name="ai-test-agent", tests=str(len(run.tests)), failures=str(failures),
                      errors=str(errors), skipped=str(skipped), time=f"{run.duration_s:.2f}")
    suite = ET.SubElement(root, "testsuite", name=suite_name or f"{run.project}.{run.mode}", tests=str(len(run.tests)),
                          failures=str(failures), errors=str(errors), skipped=str(skipped), time=f"{run.duration_s:.2f}",
                          timestamp=run.started_at or "")
    props = ET.SubElement(suite, "properties")
    for key, value in (("environment", run.environment), ("mode", run.mode), ("run_id", run.run_id),
                       ("cost_usd", f"{run.usage.cost_usd:.4f}"), ("total_tokens", str(run.usage.total_tokens))):
        ET.SubElement(props, "property", name=key, value=str(value))
    for t in run.tests:
        classname = str((t.source_ref or {}).get("file") or t.source or run.project).replace("/", ".")
        case = ET.SubElement(suite, "testcase", classname=classname, name=f"{t.test_id}: {t.title}", time=f"{t.duration_s:.2f}")
        tprops = ET.SubElement(case, "properties")
        for key, value in (("status", t.status), ("strategy", t.strategy), ("persona", t.persona), ("flaky", str(t.flaky).lower()),
                           ("failure_category", t.failure_category), ("tags", ",".join(t.tags))):
            if value:
                ET.SubElement(tprops, "property", name=key, value=str(value))
        detail = _plain_details(t)
        message = truncate(t.summary or t.error or t.status, 900)
        if t.status == Status.FAILED or (t.status == Status.BLOCKED and blocked_as == "failure"):
            node = ET.SubElement(case, "failure", message=message, type=t.failure_category or t.status)
            node.text = detail
        elif t.status == Status.ERROR or (t.status == Status.BLOCKED and blocked_as == "error"):
            node = ET.SubElement(case, "error", message=message, type=t.failure_category or "error")
            node.text = detail
        elif t.status in (Status.SKIPPED, Status.NOT_RUN, Status.BLOCKED):
            ET.SubElement(case, "skipped", message=f"{STATUS_LABEL.get(t.status, t.status)}: {message}")
        out = ET.SubElement(case, "system-out")
        attachments = [f"[[ATTACHMENT|{p}]]" for p in _evidence(t)[:10]]
        out.text = detail + ("\n" + "\n".join(attachments) if attachments else "")
    ET.indent(root) if hasattr(ET, "indent") else None
    atomic_write_text(path, '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n")


def _plain_details(t: TestResult) -> str:
    lines = [f"{STATUS_LABEL.get(t.status, t.status)} ({t.strategy}) - {t.summary}"]
    for s in t.steps:
        lines.append(f"  Step {s.index} [{s.status}] {truncate(s.action, 200)}")
        if s.expected:
            lines.append(f"    expected: {truncate(s.expected, 300)}")
        if s.observed:
            lines.append(f"    observed: {truncate(s.observed, 500)}")
    for f in t.findings:
        lines.append(f"  Finding {f.id} [{f.severity}/{f.category}] {f.title}")
    for note in t.notes:
        lines.append(f"  Note: {truncate(note, 300)}")
    return "\n".join(lines)


def _evidence(t: TestResult) -> List[str]:
    paths: List[str] = []
    for s in t.steps:
        paths.extend(s.screenshots)
    for f in t.findings:
        paths.extend(f.screenshots)
    for key in ("trace", "video"):
        if t.artifacts.get(key):
            paths.append(t.artifacts[key])
    return list(dict.fromkeys(paths))


# ------------------------------------------------------------------- markdown
def markdown_summary(run: RunResult, max_rows: int = 50) -> str:
    totals = run.totals or run.compute_totals()
    lines = [f"## ai-test-agent: {run.project} ({run.environment or 'default'}, {run.mode})", ""]
    lines.append("| Passed | Failed | Blocked | Error | Skipped/Not run | Flaky | Total | Duration | LLM tokens | Cost |")
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    lines.append(f"| {totals.get('passed', 0)} | {totals.get('failed', 0)} | {totals.get('blocked', 0)} | {totals.get('error', 0)} | "
                 f"{totals.get('skipped', 0) + totals.get('not_run', 0)} | {totals.get('flaky', 0)} | {totals.get('total', 0)} | "
                 f"{human_duration(run.duration_s)} | {run.usage.total_tokens:,} | ${run.usage.cost_usd:.2f} |")
    if run.budget_exhausted:
        lines.append("\n> Run budget exhausted - remaining tests were skipped.")
    if run.interrupted:
        lines.append("\n> Run was interrupted.")
    bad = [t for t in run.tests if t.status != Status.PASSED]
    if bad:
        lines += ["", "### Tests needing attention", "", "| Test | Status | Category | Summary |", "|---|---|---|---|"]
        for t in bad[:max_rows]:
            lines.append(f"| {_md(t.test_id)}: {_md(truncate(t.title, 60))} | {STATUS_LABEL.get(t.status, t.status)} | "
                         f"{t.failure_category or '-'} | {_md(truncate(t.summary, 160))} |")
    findings = [(t, f) for t in run.tests for f in t.findings]
    if findings:
        lines += ["", "### Exploratory findings", "", "| Charter | Severity | Finding |", "|---|---|---|"]
        for t, f in findings[:max_rows]:
            lines.append(f"| {_md(t.test_id)} | {f.severity} | {_md(truncate(f.title, 140))} |")
    changed = sorted({f for t in run.tests for f in (t.code_changes or {}).get("files", []) if not (t.code_changes or {}).get("reverted")})
    if changed:
        lines += ["", "### Code changes proposed", ""] + [f"- `{f}`" for f in changed[:max_rows]]
    lines += ["", "<details><summary>All tests</summary>", "", "| Test | Status | Strategy | Duration |", "|---|---|---|---:|"]
    for t in run.tests[:500]:
        lines.append(f"| {_md(t.test_id)}: {_md(truncate(t.title, 70))} | {STATUS_LABEL.get(t.status, t.status)}{' (flaky)' if t.flaky else ''} "
                     f"| {t.strategy} | {human_duration(t.duration_s)} |")
    lines += ["", "</details>"]
    if (run.meta or {}).get("ci", {}).get("run_url"):
        lines += ["", f"Evidence (screenshots, traces, HTML report) is in the run artifacts: {run.meta['ci']['run_url']}"]
    return "\n".join(lines) + "\n"


def _md(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ")


# ----------------------------------------------------------------------- html
_CSS = """
body{font-family:Segoe UI,Arial,sans-serif;margin:0;background:#f4f6f8;color:#1d2733}
header{background:#1f3a5f;color:#fff;padding:18px 28px}header h1{margin:0 0 6px;font-size:22px}
.meta{opacity:.85;font-size:13px}.wrap{padding:18px 28px}
.cards{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}.card{background:#fff;border-radius:6px;padding:10px 16px;min-width:90px;box-shadow:0 1px 2px #0002}
.card b{display:block;font-size:22px}table{border-collapse:collapse;width:100%;background:#fff;margin:8px 0;font-size:13px}
th,td{border-bottom:1px solid #e3e7ec;padding:6px 8px;text-align:left;vertical-align:top}th{background:#eef1f5}
.badge{display:inline-block;border-radius:4px;padding:1px 7px;font-size:12px;font-weight:600;color:#fff}
.passed{background:#2e7d32}.failed{background:#c62828}.blocked{background:#ef6c00}.error{background:#6a1b9a}.skipped,.not_run{background:#78909c}
details{background:#fff;border-radius:6px;margin:10px 0;padding:8px 14px;box-shadow:0 1px 2px #0002}summary{cursor:pointer;font-weight:600}
img.shot{max-width:220px;max-height:150px;border:1px solid #ccd;margin:2px;border-radius:3px}.small{font-size:12px;color:#4b5866}
pre{white-space:pre-wrap;background:#f7f9fb;padding:8px;border-radius:4px;font-size:12px;max-height:420px;overflow:auto}
"""


def _img(src: str, run_dir: Path, embed: bool) -> str:
    path = run_dir / src
    if embed and path.is_file() and path.stat().st_size < 400_000:
        mime = "image/png" if path.suffix == ".png" else "image/jpeg"
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        return f'<img class="shot" src="data:{mime};base64,{data}" alt="{html.escape(path.name)}">'
    return f'<a href="{html.escape(src)}"><img class="shot" loading="lazy" src="{html.escape(src)}" alt="{html.escape(Path(src).name)}"></a>'


def write_html(run: RunResult, path: Path, run_dir: Path, embed: bool = False) -> None:
    e = html.escape
    totals = run.totals or run.compute_totals()
    ci = (run.meta or {}).get("ci") or {}
    out = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>ai-test-agent - {e(run.project)}</title><style>{_CSS}</style></head><body>"]
    out.append(f"<header><h1>{e(run.project)} - {e(run.mode)} run</h1><div class='meta'>Environment <b>{e(run.environment or 'default')}</b> | "
               f"Run {e(run.run_id)} | Started {e(run.started_at)} | Duration {human_duration(run.duration_s)}"
               + (f" | <a style='color:#fff' href='{e(ci['run_url'])}'>CI run</a>" if ci.get("run_url") else "") + "</div></header><div class='wrap'>")
    out.append("<div class='cards'>" + "".join(
        f"<div class='card'><b>{totals.get(k, 0)}</b>{label}</div>"
        for k, label in (("passed", "Passed"), ("failed", "Failed"), ("blocked", "Blocked"), ("error", "Error"),
                         ("skipped", "Skipped"), ("not_run", "Not run"), ("flaky", "Flaky"), ("total", "Total")))
               + f"<div class='card'><b>{run.usage.total_tokens:,}</b>LLM tokens</div><div class='card'><b>${run.usage.cost_usd:.2f}</b>Cost</div></div>")
    out.append("<table><tr><th>Status</th><th>Test</th><th>Strategy</th><th>Steps</th><th>Findings</th><th>Duration</th><th>Summary</th></tr>")
    for t in run.tests:
        passed = sum(1 for s in t.steps if s.status == Status.PASSED)
        out.append(f"<tr><td><span class='badge {t.status}'>{STATUS_LABEL.get(t.status, t.status)}</span>{' flaky' if t.flaky else ''}</td>"
                   f"<td><a href='#{e(slugify(t.test_id, 80))}'>{e(t.test_id)}</a> {e(t.title)}</td><td>{e(t.strategy)}</td>"
                   f"<td>{passed}/{len(t.steps)}</td><td>{len(t.findings)}</td><td>{human_duration(t.duration_s)}</td>"
                   f"<td>{e(truncate(t.summary, 220))}</td></tr>")
    out.append("</table>")
    for t in run.tests:
        is_open = " open" if t.status != Status.PASSED else ""
        out.append(f"<details id='{e(slugify(t.test_id, 80))}'{is_open}><summary><span class='badge {t.status}'>{STATUS_LABEL.get(t.status, t.status)}</span> "
                   f"{e(t.test_id)}: {e(t.title)}</summary>")
        out.append(f"<p>{e(t.summary)}</p><p class='small'>Mode {e(t.mode)} | strategy {e(t.strategy)} | persona {e(t.persona or '-')} | "
                   f"category {e(t.failure_category or '-')} | attempt {t.attempt} | tool calls {t.tool_calls} | "
                   f"tokens {t.usage.total_tokens:,} | ${t.usage.cost_usd:.3f}</p>")
        if t.steps:
            out.append("<table><tr><th>#</th><th>Action</th><th>Expected</th><th>Observed</th><th>Status</th><th>Evidence</th></tr>")
            for s in t.steps:
                shots = "".join(_img(p, run_dir, embed) for p in s.screenshots[-2:])
                checks = "".join(f"<div class='small'>{'PASS' if c.get('passed') else 'FAIL'} {e(str(c.get('check')))}: "
                                 f"{e(truncate(str(c.get('expected')), 80))}</div>" for c in s.checks[:6])
                out.append(f"<tr><td>{s.index}</td><td>{e(s.action)}</td><td>{e(s.expected)}</td><td>{e(s.observed)}{checks}"
                           f"{'<div class=small>' + e(s.notes) + '</div>' if s.notes else ''}</td><td><span class='badge {s.status}'>"
                           f"{STATUS_LABEL.get(s.status, s.status)}</span>{' (replay)' if s.replayed else ''}</td><td>{shots}</td></tr>")
            out.append("</table>")
        if t.findings:
            out.append("<table><tr><th>ID</th><th>Severity</th><th>Category</th><th>Finding</th><th>Evidence</th></tr>")
            for f in t.findings:
                shots = "".join(_img(p, run_dir, embed) for p in f.screenshots[-1:])
                repro = "".join(f"<li>{e(x)}</li>" for x in f.steps_to_reproduce)
                out.append(f"<tr><td>{e(f.id)}</td><td>{e(f.severity)}</td><td>{e(f.category)} ({e(f.source)})</td><td><b>{e(f.title)}</b>"
                           f"<div>{e(f.actual)}</div>{'<ol>' + repro + '</ol>' if repro else ''}<div class='small'>{e(f.url)}</div></td><td>{shots}</td></tr>")
            out.append("</table>")
        if t.defects:
            out.append("<p><b>Defect drafts</b></p><ul>" + "".join(f"<li>[{e(d.severity)}] {e(d.title)}</li>" for d in t.defects) + "</ul>")
        if t.code_changes:
            cc = t.code_changes
            out.append("<p><b>Code changes</b>: " + e(", ".join(cc.get("files") or [])) + (" (reverted)" if cc.get("reverted") else "") + "</p>")
            if cc.get("patch"):
                out.append(f"<p><a href='{e(cc['patch'])}'>changes.patch</a></p>")
            if cc.get("gates"):
                out.append(f"<pre>{e(truncate(cc['gates'], 6000))}</pre>")
        if t.notes:
            out.append("<ul class='small'>" + "".join(f"<li>{e(n)}</li>" for n in t.notes) + "</ul>")
        links = []
        for key, label in (("trace", "Playwright trace (open at trace.playwright.dev or 'npx playwright show-trace')"),
                           ("video", "Video"), ("browser_log", "Browser console/network log"), ("transcript", "Agent transcript"),
                           ("har", "HAR")):
            if t.artifacts.get(key):
                links.append(f"<a href='{e(str(t.artifacts[key]))}'>{label}</a>")
        if links:
            out.append("<p class='small'>" + " | ".join(links) + "</p>")
        out.append("</details>")
    out.append("<p class='small'>Generated by ai-test-agent. Verdicts are produced by an AI agent with deterministic checks; review failed and blocked results before filing defects.</p></div></body></html>")
    atomic_write_text(path, "\n".join(out))


# ---------------------------------------------------------------- defect docs
def write_defects(run: RunResult, directory: Path) -> int:
    count = 0
    for t in run.tests:
        for i, d in enumerate(t.defects, 1):
            ensure_dir(directory)
            lines = [f"# {d.title}", "", f"- Severity: {d.severity}", f"- Test: {t.test_id} - {t.title}",
                     f"- Environment: {d.environment or run.environment}", f"- Persona: {d.persona or '-'}", f"- URL: {d.url or '-'}", "",
                     "## Steps to reproduce", ""] + [f"{n}. {s}" for n, s in enumerate(d.steps_to_reproduce, 1)] + [
                     "", "## Expected", "", d.expected or "-", "", "## Actual", "", d.actual or "-", "", "## Evidence", ""] + [
                     f"- {p}" for p in d.evidence] + ["", "_Draft generated by ai-test-agent - review before filing._"]
            atomic_write_text(directory / f"{slugify(t.test_id, 60)}-{i}.md", "\n".join(lines) + "\n")
            count += 1
    return count


# ------------------------------------------------------------------- writers
def write_reports(run: RunResult, run_dir: Path, cfg: Any, redactor: Redactor, console: Any = None,
                  ci_summary: bool = True) -> Dict[str, str]:
    run.compute_totals()
    formats = [str(f).lower() for f in (cfg.get("reporting.formats") if cfg else None) or ["json", "junit", "html", "markdown"]]
    safe = RunResult.from_dict(redactor.redact_obj(run.to_dict()))
    safe.compute_totals()
    paths: Dict[str, str] = {}
    if "json" in formats:
        atomic_write_json(run_dir / "results.json", safe.to_dict())
        paths["json"] = str(run_dir / "results.json")
    if "junit" in formats:
        write_junit(safe, run_dir / "junit.xml", str(cfg.get("reporting.junit_suite_name") or "") if cfg else "",
                    str(cfg.get("reporting.junit_blocked_as") or "skipped") if cfg else "skipped")
        paths["junit"] = str(run_dir / "junit.xml")
    if "html" in formats:
        write_html(safe, run_dir / "report.html", run_dir, bool(cfg.get("reporting.embed_screenshots")) if cfg else False)
        paths["html"] = str(run_dir / "report.html")
    if "markdown" in formats:
        text = markdown_summary(safe)
        atomic_write_text(run_dir / "summary.md", text)
        paths["markdown"] = str(run_dir / "summary.md")
        gh = cfg.get("reporting.github_step_summary", "auto") if cfg else "auto"
        target = os.environ.get("GITHUB_STEP_SUMMARY")
        if ci_summary and target and gh not in (False, "false", "off"):
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        if ci_summary and os.environ.get("TF_BUILD") and console is not None:
            console.always(f"##vso[task.uploadsummary]{(run_dir / 'summary.md').resolve()}")
    if (cfg.get("reporting.defect_drafts", True) if cfg else True) and any(t.defects for t in safe.tests):
        n = write_defects(safe, run_dir / "defects")
        paths["defects"] = f"{n} draft(s) in {run_dir / 'defects'}"
    return paths


def merge_runs(run_dirs: Iterable[Path], out_dir: Path) -> RunResult:
    out_dir = ensure_dir(Path(out_dir))
    merged: Optional[RunResult] = None
    for run_dir in run_dirs:
        run_dir = Path(run_dir)
        data_path = run_dir / "results.json"
        if not data_path.is_file():
            raise ATAError(f"No results.json in {run_dir}")
        run = RunResult.from_dict(json.loads(data_path.read_text(encoding="utf-8")))
        prefix = os.path.relpath(run_dir.resolve(), out_dir.resolve()).replace("\\", "/")

        def rebase(p: str) -> str:
            return f"{prefix}/{p}" if p and not os.path.isabs(p) and prefix != "." else p

        for t in run.tests:
            for s in t.steps:
                s.screenshots = [rebase(p) for p in s.screenshots]
            for f in t.findings:
                f.screenshots = [rebase(p) for p in f.screenshots]
            t.artifacts = {k: rebase(v) if isinstance(v, str) and ("/" in v or "." in v) else v for k, v in t.artifacts.items()}
            if t.code_changes.get("patch"):
                t.code_changes["patch"] = rebase(t.code_changes["patch"])
        if merged is None:
            merged = run
            merged.run_id = f"{run.run_id}-merged"
        else:
            merged.tests.extend(run.tests)
            merged.started_at = min(merged.started_at, run.started_at) if merged.started_at and run.started_at else merged.started_at or run.started_at
            merged.ended_at = max(merged.ended_at, run.ended_at)
            merged.duration_s = max(merged.duration_s, run.duration_s)
            merged.budget_exhausted = merged.budget_exhausted or run.budget_exhausted
            merged.interrupted = merged.interrupted or run.interrupted
    if merged is None:
        raise ATAError("Nothing to merge")
    merged.compute_totals()
    return merged


# ----------------------------------------------------------------- publishing
def get_publisher(name: str, cfg: Any, redactor: Redactor, console: Any) -> Any:
    key = name.lower().replace("-", "_")
    if key in ("azure_devops", "ado"):
        from ai_test_agent.connectors.azure_devops import AzureDevOpsPublisher

        return AzureDevOpsPublisher(cfg, redactor, console)
    if key == "testrail":
        from ai_test_agent.connectors.testrail import TestRailPublisher

        return TestRailPublisher(cfg, redactor, console)
    if key in ("jira_xray", "xray"):
        from ai_test_agent.connectors.jira_xray import XrayPublisher

        return XrayPublisher(cfg, redactor, console)
    if ":" in name:
        from ai_test_agent.core.util import import_ref

        return import_ref(name, "custom publisher")(cfg, redactor, console)
    raise ATAError(f"Unknown publisher '{name}'. Publishers: azure_devops, testrail, jira_xray, or 'package.module:Class'")


def publish(names: Iterable[str], run: RunResult, run_dir: Path, cfg: Any, redactor: Redactor, console: Any) -> Dict[str, Any]:
    outcome: Dict[str, Any] = {}
    for name in names:
        if not name:
            continue
        try:
            outcome[name] = get_publisher(name, cfg, redactor, console).publish(run, run_dir)
            console.info(f"Published to {name}: {outcome[name]}")
        except (ATAError, PublishError) as exc:
            outcome[name] = {"error": str(exc)}
            console.error(f"Publishing to {name} failed: {exc}")
    return outcome
