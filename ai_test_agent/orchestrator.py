"""Run orchestration: selection -> sharding -> workers -> retries -> reports -> publishing -> exit code."""
from __future__ import annotations

import json
import queue
import random
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ai_test_agent import __version__
from ai_test_agent.agent.nudges import NudgeLibrary
from ai_test_agent.agent.prompts import PromptBuilder
from ai_test_agent.agent.steering import Steering
from ai_test_agent.agent.tools import build_registry
from ai_test_agent.browser.auth import AuthManager
from ai_test_agent.config.loader import Config
from ai_test_agent.core.budget import RunBudget
from ai_test_agent.core.errors import ATAError
from ai_test_agent.core.events import Console, EventLog
from ai_test_agent.core.models import RunResult, Status, TestCase, TestResult
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.core.util import (atomic_write_json, atomic_write_text, ci_metadata, ensure_dir, human_duration, is_ci,
                                     iso_now, parse_bool, short_id, slugify, utc_now)
from ai_test_agent.learning.knowledge import FactStore
from ai_test_agent.learning.replay import ReplayStore
from ai_test_agent.modes import get_mode
from ai_test_agent.modes.base import RunContext, WorkerContext, run_hook
from ai_test_agent.reporting import publish, write_reports

EXIT_OK, EXIT_FAILED, EXIT_ERRORS, EXIT_CONFIG, EXIT_PREFLIGHT, EXIT_BUDGET, EXIT_INTERRUPTED = 0, 1, 2, 3, 4, 5, 130


@dataclass
class RunOptions:
    mode: str = "execute"
    run_id: str = ""
    output_dir: str = ""
    run_dir: str = ""
    workers: int = 1
    retries: int = 0
    retry_on: List[str] = field(default_factory=lambda: [Status.ERROR])
    fail_on: List[str] = field(default_factory=lambda: [Status.FAILED, Status.ERROR])
    shard: Optional[Tuple[int, int]] = None
    resume: str = ""
    publish: List[str] = field(default_factory=list)
    interactive: Optional[bool] = None
    mode_options: Dict[str, Any] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)


def parse_shard(value: str) -> Tuple[int, int]:
    try:
        index, total = (int(x) for x in str(value).split("/", 1))
    except ValueError:
        raise ATAError(f"Invalid --shard '{value}', expected INDEX/TOTAL like 2/4")
    if total < 1 or not 1 <= index <= total:
        raise ATAError(f"Invalid --shard '{value}': index must be between 1 and {total}")
    return index, total


def apply_shard(tests: List[TestCase], shard: Optional[Tuple[int, int]]) -> List[TestCase]:
    if not shard or shard[1] == 1:
        return tests
    index, total = shard
    ordered = sorted(tests, key=lambda t: t.id)
    picked = {t.id for i, t in enumerate(ordered) if i % total == index - 1}
    return [t for t in tests if t.id in picked]


def git_info(cwd: Path) -> Dict[str, str]:
    info: Dict[str, str] = {}
    for key, args in (("sha", ["rev-parse", "HEAD"]), ("branch", ["rev-parse", "--abbrev-ref", "HEAD"])):
        try:
            out = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=10)
            if out.returncode == 0:
                info[key] = out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            break
    return info


def compute_exit_code(run: RunResult, fail_on: List[str]) -> int:
    totals = run.totals or run.compute_totals()
    if run.interrupted:
        return EXIT_INTERRUPTED
    if totals.get(Status.FAILED) and Status.FAILED in fail_on:
        return EXIT_FAILED
    if any(totals.get(s) and s in fail_on for s in (Status.ERROR, Status.BLOCKED, Status.NOT_RUN, Status.SKIPPED)):
        return EXIT_BUDGET if run.budget_exhausted else EXIT_ERRORS
    if run.budget_exhausted:
        return EXIT_BUDGET
    return EXIT_OK


class Orchestrator:
    def __init__(self, cfg: Config, options: RunOptions, console: Console, redactor: Redactor):
        self.cfg = cfg
        self.options = options
        self.console = console
        self.redactor = redactor
        if cfg.project_file:
            cfg.add_import_paths()
        stamp = utc_now().strftime("%Y%m%d-%H%M%S")
        self.run_id = options.run_id or f"{stamp}-{short_id(4)}"
        if options.run_dir:
            self.run_dir = ensure_dir(Path(options.run_dir))
        else:
            out = Path(options.output_dir or cfg.get("reporting.output_dir") or "ata-results")
            out = out if out.is_absolute() else cfg.project_dir / out
            self.run_dir = ensure_dir(out / slugify(self.run_id, 80))
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._interrupts = 0
        self._parallel = False

    # ---------------------------------------------------------------- context
    def build_context(self) -> RunContext:
        cfg = self.cfg
        budget_cfg = cfg.section("agent").get("run_budget") or {}
        learning = bool(cfg.get("learning.enabled", True))
        interactive = self.options.interactive
        if interactive is None:
            setting = cfg.get("agent.interactive", "auto")
            interactive = (not is_ci()) if str(setting).lower() == "auto" else parse_bool(setting)
        return RunContext(
            cfg=cfg, run_id=self.run_id, run_dir=self.run_dir, console=self.console,
            events=EventLog(self.run_dir / "events.jsonl", self.redactor), redactor=self.redactor,
            registry=build_registry(cfg), prompts=PromptBuilder(cfg), nudges=NudgeLibrary(cfg),
            budget=RunBudget(budget_cfg.get("max_cost_usd", 0), budget_cfg.get("max_total_tokens", 0), budget_cfg.get("max_minutes", 0)),
            auth=AuthManager(cfg, self.run_dir, self.console, self.redactor), stop_event=self.stop_event,
            steering=Steering(bool(interactive) and int(self.options.workers or 1) == 1, self.console),
            knowledge=FactStore(cfg.learning_dir, self.run_id, int(cfg.get("learning.facts_max", 300)), cfg.env_name) if learning else None,
            replays=ReplayStore(cfg.learning_dir, self.redactor) if learning else None,
            options=dict(self.options.mode_options),
        )

    def _resume(self, tests: List[TestCase]) -> Dict[str, TestResult]:
        if not self.options.resume:
            return {}
        path = Path(self.options.resume) / "results.json"
        if not path.is_file():
            raise ATAError(f"--resume: no results.json in {self.options.resume}")
        previous = RunResult.from_dict(json.loads(path.read_text(encoding="utf-8")))
        keep = {t.test_id: t for t in previous.tests if t.status in (Status.PASSED, Status.FAILED)}
        wanted = {t.id for t in tests}
        return {k: v for k, v in keep.items() if k in wanted}

    # -------------------------------------------------------------------- run
    def _install_sigint(self) -> Any:
        if threading.current_thread() is not threading.main_thread():
            return None

        def handler(signum: int, frame: Any) -> None:
            self._interrupts += 1
            if self._interrupts == 1:
                self.console.always("\nInterrupt received - finishing in-flight tests gracefully (press Ctrl+C again to abort).")
                self.stop_event.set()
            else:
                raise KeyboardInterrupt

        try:
            return signal.signal(signal.SIGINT, handler)
        except (ValueError, OSError):
            return None

    def run(self, tests: List[TestCase]) -> RunResult:
        cfg, options, console = self.cfg, self.options, self.console
        tests = apply_shard(tests, options.shard)
        if parse_bool(cfg.get("run.shuffle")):
            random.Random(self.run_id).shuffle(tests)
        carried = self._resume(tests)
        run = RunResult(run_id=self.run_id, project=cfg.project_name, environment=cfg.env_name, mode=options.mode, started_at=iso_now())
        ctx = self.build_context()
        mode = get_mode(options.mode, ctx)
        started = time.monotonic()
        meta: Dict[str, Any] = {"version": __version__, "ci": ci_metadata(), "git": git_info(cfg.project_dir),
                                "shard": f"{options.shard[0]}/{options.shard[1]}" if options.shard else "",
                                "workers": options.workers, "config": cfg.safe_dict()}
        meta.update(options.meta)
        run.meta = meta
        atomic_write_json(self.run_dir / "run.json", {"run_id": self.run_id, "started_at": run.started_at, "mode": options.mode,
                                                      "tests": [t.id for t in tests], "meta": self.redactor.redact_obj(meta)})
        latest_parent = self.run_dir.parent
        try:
            atomic_write_text(latest_parent / "latest.txt", str(self.run_dir.resolve()) + "\n")
        except OSError:
            pass
        console.info(f"ai-test-agent {__version__} | project {cfg.project_name} | env {cfg.env_name or '-'} | mode {options.mode} | "
                     f"{len(tests)} test(s) | workers {options.workers} | run dir {self.run_dir}")
        if cfg.warnings:
            for w in cfg.warnings:
                console.warn(w)
        ctx.events.emit("run_started", run_id=self.run_id, mode=options.mode, tests=len(tests))
        run_hook(cfg, "before_run", console, config=cfg.data, tests=tests)
        previous_handler = self._install_sigint()
        results: Dict[str, TestResult] = dict(carried)
        if carried:
            console.info(f"Resuming: {len(carried)} test(s) carried over from {options.resume}")
        work: "queue.Queue[Tuple[int, TestCase]]" = queue.Queue()
        pending = [t for t in tests if t.id not in carried]
        for i, test in enumerate(pending, 1):
            work.put((i, test))
        total = len(pending)

        def worker_loop(worker_id: str) -> None:
            worker = WorkerContext(worker_id, ctx)
            try:
                while True:
                    try:
                        n, test = work.get_nowait()
                    except queue.Empty:
                        return
                    result = self._run_one(mode, test, worker, n, total, ctx)
                    with self._lock:
                        results[test.id] = result
            finally:
                worker.close()

        workers = max(1, min(int(options.workers or 1), max(1, total)))
        if options.mode in ("generate", "heal") and workers > 1:
            # Code modes edit one shared working tree; parallel workers would revert or mis-attribute each other's changes.
            console.warn(f"{options.mode} mode runs with a single worker (requested {workers})")
            workers = 1
        self._parallel = workers > 1
        try:
            if workers == 1:
                worker_loop("w1")
            else:
                threads = [threading.Thread(target=worker_loop, args=(f"w{i + 1}",), name=f"ata-worker-{i + 1}", daemon=True)
                           for i in range(workers)]
                for t in threads:
                    t.start()
                for t in threads:
                    while t.is_alive():
                        t.join(timeout=0.5)
        except KeyboardInterrupt:
            run.interrupted = True
            self.stop_event.set()
        finally:
            if previous_handler is not None:
                try:
                    signal.signal(signal.SIGINT, previous_handler)
                except (ValueError, OSError):
                    pass
            ctx.auth.close()
        run.tests = [results[t.id] for t in tests if t.id in results]
        for t in tests:
            if t.id not in results:
                skipped = TestResult(test_id=t.id, title=t.title, mode=options.mode, status=Status.SKIPPED,
                                     summary="Not executed: run stopped", source=t.source, source_ref=t.source_ref,
                                     external_ids=t.external_ids, tags=t.tags, environment=cfg.env_name)
                run.tests.append(skipped)
        run.ended_at = iso_now()
        run.duration_s = round(time.monotonic() - started, 2)
        run.budget_exhausted = bool(ctx.budget.exhausted())
        run.interrupted = run.interrupted or self.stop_event.is_set() and not run.budget_exhausted and self._interrupts > 0
        run.compute_totals()
        run.exit_code = compute_exit_code(run, options.fail_on)
        self._write_changed_files(run, ctx)
        paths = write_reports(run, self.run_dir, cfg, self.redactor, console)
        names = list(dict.fromkeys(list(options.publish) + list(cfg.get("reporting.publish") or [])))
        if names:
            # Publishers send text to external tools: give them the same redacted view the reports are written from.
            safe_run = RunResult.from_dict(self.redactor.redact_obj(run.to_dict()))
            run.meta["published"] = publish(names, safe_run, self.run_dir, cfg, self.redactor, console)
            write_reports(run, self.run_dir, cfg, self.redactor, None, ci_summary=False)
        try:
            run_hook(cfg, "after_run", console, config=cfg.data, run=run)
        except Exception as exc:
            console.warn(f"after_run hook failed: {exc}")
        ctx.events.emit("run_finished", totals=run.totals, exit_code=run.exit_code, usage=run.usage.to_dict())
        ctx.events.close()
        t = run.totals
        console.always(f"\nResult: {t.get('passed', 0)} passed, {t.get('failed', 0)} failed, {t.get('blocked', 0)} blocked, "
                       f"{t.get('error', 0)} error, {t.get('skipped', 0)} skipped ({t.get('flaky', 0)} flaky) in {human_duration(run.duration_s)}"
                       f" | tokens {run.usage.total_tokens:,} | cost ${run.usage.cost_usd:.2f} | exit code {run.exit_code}")
        for key in ("html", "junit", "json"):
            if key in paths:
                console.always(f"  {key}: {paths[key]}")
        return run

    def _run_one(self, mode: Any, test: TestCase, worker: WorkerContext, n: int, total: int, ctx: RunContext) -> TestResult:
        console, options = self.console, self.options
        if self.stop_event.is_set() or ctx.budget.exhausted():
            reason = ctx.budget.exhausted() or "run interrupted"
            return TestResult(test_id=test.id, title=test.title, mode=options.mode, status=Status.SKIPPED, summary=f"Not executed: {reason}",
                              source=test.source, source_ref=test.source_ref, external_ids=test.external_ids, tags=test.tags,
                              environment=self.cfg.env_name)
        console.info(f"[{n}/{total}] {test.id}: {test.title} ({worker.worker_id})")
        # With parallel workers, lines from different tests interleave: tag this thread's lines with the test id.
        console.set_prefix(f"[{test.id}] " if self._parallel else "")
        ctx.events.emit("test_started", test_id=test.id, worker=worker.worker_id)
        attempt = 1
        result = mode.run_test(test, worker, attempt)
        history: List[Dict[str, Any]] = []
        while (result.status in options.retry_on and attempt <= int(options.retries or 0)
               and not self.stop_event.is_set() and not ctx.budget.exhausted()):
            history.append({"attempt": attempt, "status": result.status, "summary": result.summary,
                            "usage": result.usage.to_dict(), "duration_s": result.duration_s})
            console.info(f"    retrying {test.id} (attempt {attempt + 1}) after {result.status}")
            attempt += 1
            prior_usage = result.usage
            result = mode.run_test(test, worker, attempt)
            result.usage.add(prior_usage)
        if history:
            result.previous_attempts = history
            if result.status == Status.PASSED and any(h["status"] in (Status.FAILED, Status.ERROR) for h in history):
                result.flaky = True
                result.notes.append("Passed on retry after a failure - marked flaky.")
        cost = f", ${result.usage.cost_usd:.3f}" if result.usage.cost_usd else ""
        console.info(f"    -> {result.status.upper()}{' (flaky)' if result.flaky else ''} in {human_duration(result.duration_s)}"
                     f" [{result.strategy}, {result.tool_calls} tool calls{cost}] {result.summary[:140]}")
        console.set_prefix("")
        ctx.events.emit("test_finished", test_id=test.id, status=result.status, duration_s=result.duration_s,
                        usage=result.usage.to_dict(), strategy=result.strategy)
        return result

    def _write_changed_files(self, run: RunResult, ctx: RunContext) -> None:
        files: List[str] = []
        root = self.cfg.code_root
        for t in run.tests:
            cc = t.code_changes or {}
            if cc.get("reverted") or t.status != Status.PASSED:
                continue
            files.extend(str((root / f).resolve()) for f in cc.get("files") or [])
        if ctx.replays is not None:
            files.extend(str(Path(p).resolve()) for p in sorted(ctx.replays.written))
        if ctx.knowledge is not None and ctx.knowledge.written:
            files.extend(str(Path(p).resolve()) for p in sorted(ctx.knowledge.written))
        files = list(dict.fromkeys(files))
        atomic_write_text(self.run_dir / "changed_files.txt", "\n".join(files) + ("\n" if files else ""))
