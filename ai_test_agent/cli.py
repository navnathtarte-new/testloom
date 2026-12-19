"""Command-line interface: ata <command> [options]. Run 'ata <command> -h' for details."""
from __future__ import annotations

import argparse
import functools
import http.server
import json
import shutil
import socketserver
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from ai_test_agent import __version__
from ai_test_agent.config.loader import Config, load_config
from ai_test_agent.core.errors import ATAError, ConfigError, SourceError
from ai_test_agent.core.events import Console
from ai_test_agent.core.models import RunResult, TestCase
from ai_test_agent.core.redaction import Redactor
from ai_test_agent.core.util import as_list, atomic_write_text, ensure_dir, slugify

SCAFFOLD = Path(__file__).with_name("scaffold")
MODES = ("execute", "explore", "replay", "generate", "heal")


# --------------------------------------------------------------------- args
def _common(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("project")
    g.add_argument("-p", "--project", help="project.yaml path or its directory (default: ATA_PROJECT or ./project.yaml)")
    g.add_argument("--env", help="environment name from the project file")
    g.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="override any config key, e.g. llm.model=x")
    g.add_argument("--env-file", action="append", default=[], help="dotenv file to load (secret-looking keys are masked)")
    g.add_argument("--secrets-file", action="append", default=[], help="dotenv file whose values are all treated as secrets")
    g.add_argument("-v", "--verbose", action="count", default=0, help="show every tool call")
    g.add_argument("-q", "--quiet", action="store_true", help="only print the final result")


def _selection(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("test selection")
    g.add_argument("--source", help="files | azure_devops | testrail | jira_xray | junit (default: sources.default)")
    g.add_argument("--tests", action="append", default=[], help="test ids/keys (comma separated, repeatable)")
    g.add_argument("--tags", action="append", default=[], help="run tests having any of these tags")
    g.add_argument("--exclude-tags", action="append", default=[])
    g.add_argument("--grep", default="", help="regex on id/title/description")
    g.add_argument("--priority", type=int, help="maximum priority value (1 = highest)")
    g.add_argument("--file", action="append", default=[], help="test case file(s) or globs (files source)")
    g.add_argument("--charter", action="append", default=[], help="charter file(s) for explore mode")
    g.add_argument("--limit", type=int, default=0)
    g.add_argument("--plan", type=int, help="Azure DevOps test plan id")
    g.add_argument("--suite", type=int, help="Azure DevOps suite id / TestRail suite id")
    g.add_argument("--no-recursive", action="store_true", help="Azure DevOps: do not include child suites")
    g.add_argument("--query", default="", help="Azure DevOps WIQL query")
    g.add_argument("--testrail-run", type=int, help="TestRail run id")
    g.add_argument("--section", type=int, help="TestRail section id")
    g.add_argument("--jql", default="", help="Jira/Xray JQL")
    g.add_argument("--test-plan", default="", help="Xray test plan key")
    g.add_argument("--test-execution", default="", help="Xray test execution key (results are imported into it)")
    g.add_argument("--from-junit", action="append", default=[], help="JUnit XML report(s)/globs; failing tests feed heal mode")


def _run_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("run")
    g.add_argument("--mode", choices=MODES, help="default: run.mode (execute)")
    g.add_argument("--strategy", choices=("auto", "ai", "replay"), help="execute mode: replay learned flows first (auto), AI only, or replay only")
    g.add_argument("--workers", type=int)
    g.add_argument("--shard", help="INDEX/TOTAL, e.g. 2/4 (deterministic split for CI matrices)")
    g.add_argument("--retries", type=int)
    g.add_argument("--retry-failed", action="store_true", help="also retry failed tests (flaky detection)")
    g.add_argument("--fail-on", help="comma list of statuses that cause a non-zero exit (default run.fail_on)")
    g.add_argument("--output", help="parent folder for run directories (default reporting.output_dir)")
    g.add_argument("--run-dir", help="exact run directory (useful in CI)")
    g.add_argument("--run-id", help="run id (e.g. the CI run number)")
    g.add_argument("--resume", help="previous run directory: skip tests that already passed/failed there")
    g.add_argument("--publish", action="append", default=[], help="publish results: azure_devops, testrail, jira_xray")
    vis = g.add_mutually_exclusive_group()
    vis.add_argument("--headed", action="store_true")
    vis.add_argument("--headless", action="store_true")
    g.add_argument("--browser", choices=("chromium", "firefox", "webkit"))
    g.add_argument("--channel", help="installed browser channel: chrome, msedge, ...")
    g.add_argument("--cdp", help="attach to a running Chrome at this CDP URL")
    g.add_argument("--max-cost", type=float, help="run budget in USD")
    g.add_argument("--max-minutes", type=float, help="per-test time budget")
    inter = g.add_mutually_exclusive_group()
    inter.add_argument("--interactive", dest="interactive", action="store_true", default=None, help="enable live steering from the console")
    inter.add_argument("--no-interactive", dest="interactive", action="store_false")
    g.add_argument("--diagnose-only", action="store_true", help="heal mode: classify failures without editing code")
    g.add_argument("--skip-walkthrough", action="store_true", help="generate mode: do not walk the test live first")
    g.add_argument("--no-rerun", action="store_true", help="heal mode: do not re-run the failing test before diagnosing")
    g.add_argument("--dry-run", action="store_true", help="resolve config and selection, print the plan, do not run")


def _console(args: argparse.Namespace, redactor: Redactor) -> Console:
    verbosity = 0 if getattr(args, "quiet", False) else 1 + int(getattr(args, "verbose", 0) or 0)
    return Console(verbosity=verbosity, redactor=redactor)


def _cli_overrides(args: argparse.Namespace) -> Dict[str, Any]:
    o: Dict[str, Any] = {}
    if getattr(args, "headed", False):
        o["browser.headless"] = False
    if getattr(args, "headless", False):
        o["browser.headless"] = True
    for attr, key in (("browser", "browser.engine"), ("channel", "browser.channel"), ("cdp", "browser.connect_cdp"),
                      ("max_cost", "agent.run_budget.max_cost_usd"), ("max_minutes", "agent.max_minutes"),
                      ("workers", "run.workers"), ("retries", "run.retries"), ("mode", "run.mode"), ("strategy", "run.strategy")):
        value = getattr(args, attr, None)
        if value is not None:
            o[key] = value
    return o


def _load(args: argparse.Namespace, redactor: Redactor, require_project: bool = True, extra: Optional[Dict[str, Any]] = None) -> Config:
    overrides = _cli_overrides(args)
    overrides.update(extra or {})
    cfg = load_config(getattr(args, "project", None), env_name=getattr(args, "env", None), overrides=getattr(args, "set", []),
                      cli=overrides, env_files=getattr(args, "env_file", []), secrets_files=getattr(args, "secrets_file", []),
                      redactor=redactor, require_project=require_project)
    if cfg.project_file:
        cfg.add_import_paths()
    return cfg


def _flat(values: List[str]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        out.extend(as_list(v))
    return out


def _select(cfg: Config, args: argparse.Namespace, mode: str, redactor: Redactor) -> List[TestCase]:
    from ai_test_agent.sources import Selection, load_tests

    ids = _flat(args.tests)
    if mode == "heal" and not args.from_junit and ids and not args.source:
        return [TestCase(id=t, title=t, kind="automated", source="cli", metadata={"test_name": t}) for t in ids]
    selection = Selection(
        source=args.source or "", ids=ids, tags=_flat(args.tags), exclude_tags=_flat(args.exclude_tags), grep=args.grep,
        priority=args.priority, files=list(args.file) + list(args.charter), limit=args.limit,
        kind="charter" if mode == "explore" else "test", plan=args.plan, suite=args.suite, recursive=not args.no_recursive,
        query=args.query, run=args.testrail_run, section=args.section, jql=args.jql, test_plan=args.test_plan,
        test_execution=args.test_execution, junit=list(args.from_junit))
    if mode == "heal" and not args.from_junit and not args.source:
        raise ConfigError("heal mode needs --from-junit <report.xml> or --tests <test names>")
    if mode == "explore" and selection.source and selection.source != "files":
        raise ConfigError("explore mode reads charters from files (sources.files.charters or --charter)")
    return load_tests(cfg, selection, redactor)


# ------------------------------------------------------------------ commands
def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.dir)
    name = args.name or slugify(target.resolve().name)
    files = {
        "project.yaml": (SCAFFOLD / "project.yaml").read_text(encoding="utf-8").replace("__PROJECT_NAME__", name),
        "testcases/example.yaml": (SCAFFOLD / "testcases" / "example.yaml").read_text(encoding="utf-8"),
        "charters/example.yaml": (SCAFFOLD / "charters" / "example.yaml").read_text(encoding="utf-8"),
        "context.md": (SCAFFOLD / "context.md").read_text(encoding="utf-8"),
        ".gitignore": (SCAFFOLD / "gitignore.txt").read_text(encoding="utf-8"),
    }
    existing = [rel for rel in files if (target / rel).exists()]
    if existing and not args.force:
        print(f"Refusing to overwrite existing files in {target}: {', '.join(existing)} (use --force)")
        return 3
    for rel, text in files.items():
        atomic_write_text(target / rel, text)
    ensure_dir(target / "data")
    ensure_dir(target / "rules")
    print(f"Created project '{name}' in {target.resolve()}")
    print("Next steps:\n  1. Edit project.yaml (environments, personas, auth, llm)\n  2. Export secrets, e.g. APP_USER, APP_PASSWORD, ANTHROPIC_API_KEY\n"
          f"  3. ata doctor -p {target}\n  4. ata run -p {target}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from ai_test_agent.doctor import Doctor

    redactor = Redactor()
    cfg = _load(args, redactor, require_project=False)
    console = _console(args, redactor)
    doctor = Doctor(cfg, console, redactor)
    code = doctor.run(skip_llm=args.skip_llm, skip_browser=args.skip_browser, auth=args.auth, persona=args.persona or "",
                      sources=_flat(args.source) or None)
    print(doctor.render(args.json))
    return code


def cmd_list(args: argparse.Namespace) -> int:
    redactor = Redactor()
    cfg = _load(args, redactor)
    mode = args.mode or cfg.get("run.mode", "execute")
    tests = _select(cfg, args, mode, redactor)
    if args.json:
        print(json.dumps([t.to_dict() for t in tests], indent=2, default=str))
        return 0
    for t in tests:
        meta = [f"{len(t.steps)} step(s)"] + ([f"tags: {','.join(t.tags)}"] if t.tags else []) + ([f"persona: {t.persona}"] if t.persona else [])
        print(f"{t.id:<20} {t.title}  [{'; '.join(meta)}]  ({t.source} {t.source_ref.get('file', '')})")
    print(f"\n{len(tests)} {'charter' if mode == 'explore' else 'test'}(s) selected")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from ai_test_agent.orchestrator import Orchestrator, RunOptions, parse_shard

    redactor = Redactor()
    cfg = _load(args, redactor)
    console = _console(args, redactor)
    mode = args.mode or str(cfg.get("run.mode") or "execute")
    tests = _select(cfg, args, mode, redactor)
    if not tests:
        console.error("No tests selected - check the selection options and sources configuration.")
        return 3
    fail_on = as_list(args.fail_on) if args.fail_on else list(cfg.get("run.fail_on") or ["failed", "error"])
    retry_on = list(cfg.get("run.retry_on") or ["error"]) + (["failed"] if args.retry_failed else [])
    options = RunOptions(
        mode=mode, run_id=args.run_id or "", output_dir=args.output or "", run_dir=args.run_dir or "",
        workers=int(args.workers or cfg.get("run.workers", 1)), retries=int(args.retries if args.retries is not None else cfg.get("run.retries", 0)),
        retry_on=retry_on, fail_on=fail_on, shard=parse_shard(args.shard) if args.shard else None, resume=args.resume or "",
        publish=_flat(args.publish), interactive=args.interactive,
        mode_options={"strategy": args.strategy, "diagnose_only": args.diagnose_only, "skip_walkthrough": args.skip_walkthrough,
                      "no_rerun": args.no_rerun},
        meta={"xray_test_execution": args.test_execution, "xray_test_plan": args.test_plan,
              "selection": {k: v for k, v in vars(args).items() if k in ("source", "tests", "tags", "plan", "suite", "jql", "grep") and v}})
    if args.dry_run:
        from ai_test_agent.orchestrator import apply_shard

        planned = apply_shard(tests, options.shard)
        print(f"Dry run: mode={mode} env={cfg.env_name} workers={options.workers} retries={options.retries} fail_on={fail_on}")
        print(f"LLM: {cfg.get('llm.provider')} {cfg.get('llm.model')} | browser: {cfg.get('browser.engine')} {cfg.get('browser.channel') or ''}")
        for t in planned:
            print(f"  {t.id}: {t.title} ({len(t.steps)} steps)")
        print(f"{len(planned)} test(s) would run")
        return 0
    run = Orchestrator(cfg, options, console, redactor).run(tests)
    return run.exit_code


def cmd_auth(args: argparse.Namespace) -> int:
    from ai_test_agent.browser.auth import AuthManager, persona_vault
    from ai_test_agent.browser.session import BrowserManager

    redactor = Redactor()
    cfg = _load(args, redactor, extra={"browser.headless": bool(args.headless)})
    console = _console(args, redactor)
    persona = cfg.persona(args.persona)
    target = cfg.learning_dir / "auth" / slugify(cfg.env_name or "default") / f"{slugify(persona.get('name') or 'default')}.json"
    manager = BrowserManager(cfg, console, redactor).start()
    tmp = Path(tempfile.mkdtemp(prefix="ata-auth-"))
    auth = AuthManager(cfg, tmp, console, redactor)
    try:
        session = manager.new_session(tmp)
        if args.manual or auth.strategy in ("none", "storage_state"):
            session.goto(cfg.get("auth.login_url") or "/")
            input(f"Log in as persona '{persona.get('name')}' in the browser window, then press Enter here to save the session... ")
        else:
            print(auth.ensure(session, persona, persona_vault(persona, redactor)))
        session.storage_state(target)
        session.close(keep_trace=False, keep_video=False)
    finally:
        manager.close()
        auth.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"Saved session to {target} (gitignored - it contains live cookies).")
    print("Reuse locally: set auth.session_cache: persistent.\n"
          f"Use in CI: store base64 of that file as a secret, then set personas.{persona.get('name')}.storage_state: env:<SECRET_NAME>")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from ai_test_agent.orchestrator import compute_exit_code
    from ai_test_agent.reporting import merge_runs, publish, write_reports

    redactor = Redactor()
    cfg = _load(args, redactor, require_project=False)
    console = _console(args, redactor)
    if args.formats:
        cfg.data.setdefault("reporting", {})["formats"] = _flat(args.formats)
    if args.action == "merge":
        out = Path(args.out)
        run = merge_runs([Path(d) for d in args.dirs], out)
        paths = write_reports(run, out, cfg, redactor, console)
        code = compute_exit_code(run, as_list(args.fail_on) if args.fail_on else list(cfg.get("run.fail_on") or ["failed", "error"]))
        print(f"Merged {len(args.dirs)} run(s), {len(run.tests)} test(s) -> {paths.get('html', out)} (exit code {code})")
        return code
    run_dir = Path(args.dirs[0])
    run = RunResult.from_dict(json.loads((run_dir / "results.json").read_text(encoding="utf-8")))
    if args.action == "publish":
        targets = _flat(args.to) or list(cfg.get("reporting.publish") or [])
        if not targets:
            raise ConfigError("report publish needs --to azure_devops|testrail|jira_xray")
        result = publish(targets, run, run_dir, cfg, redactor, console)
        print(json.dumps(result, indent=2, default=str))
        return 0 if not any(isinstance(v, dict) and v.get("error") for v in result.values()) else 4
    paths = write_reports(run, run_dir, cfg, redactor, console)
    print("\n".join(f"{k}: {v}" for k, v in paths.items()))
    return 0


def cmd_knowledge(args: argparse.Namespace) -> int:
    from ai_test_agent.learning.knowledge import FactStore

    redactor = Redactor()
    cfg = _load(args, redactor)
    store = FactStore(cfg.learning_dir, "cli", int(cfg.get("learning.facts_max", 300)), cfg.env_name)
    if args.action == "compact":
        print(f"Compacted knowledge: {store.compact()} fact(s) in {store.main_file}")
    elif args.action == "forget":
        print("Removed." if store.forget(args.id or "") else f"No fact with id {args.id}")
    else:
        for fact in sorted(store.all(), key=lambda f: -int(f.get("count", 1))):
            print(f"{fact['id']}  x{fact.get('count', 1):<3} {fact.get('scope', 'app'):<5} {fact['text']}")
        print(f"\n{len(store.all())} fact(s) in {store.dir}")
    return 0


def cmd_replays(args: argparse.Namespace) -> int:
    import yaml

    redactor = Redactor()
    cfg = _load(args, redactor)
    directory = cfg.learning_dir / "replays"
    files = sorted(directory.glob("*.yaml")) if directory.is_dir() else []
    if args.action == "list":
        for path in files:
            flow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            stats = flow.get("stats") or {}
            print(f"{flow.get('test_id', path.stem):<24} passes={stats.get('passes', 0)} failures={stats.get('failures', 0)} "
                  f"last={stats.get('last_status', '-')} steps={len(flow.get('steps') or [])} {flow.get('title', '')}")
        print(f"\n{len(files)} replay flow(s) in {directory}")
        return 0
    path = directory / f"{slugify(args.id or '', 100)}.yaml"
    if not path.is_file():
        print(f"No replay flow for {args.id}")
        return 3
    if args.action == "show":
        print(path.read_text(encoding="utf-8"))
    else:
        path.unlink()
        print(f"Deleted {path}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    site = Path(args.dir) if args.dir else Path(__file__).resolve().parents[1] / "examples" / "demo-app" / "site"
    if not site.is_dir():
        print(f"Demo site not found at {site} (pass --dir)")
        return 3

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

    with socketserver.ThreadingTCPServer(("127.0.0.1", args.port), functools.partial(Quiet, directory=str(site))) as httpd:
        print(f"Acme Shop demo running at http://127.0.0.1:{args.port}/  (accounts: demo.user / locked.user, password demo-pass-123)")
        print("Seeded defects: add ?bug=badge, ?bug=total or ?bug=console to any URL. Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


# ---------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ata", description="ai-test-agent: LLM-driven QA agent for web applications")
    parser.add_argument("--version", action="version", version=f"ai-test-agent {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="scaffold a new project folder")
    p.add_argument("dir", nargs="?", default="ata-project")
    p.add_argument("--name")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("doctor", help="validate config, secrets, LLM, browser, login and sources (CI preflight)")
    _common(p)
    p.add_argument("--skip-llm", action="store_true")
    p.add_argument("--skip-browser", action="store_true")
    p.add_argument("--auth", action="store_true", help="also log in as each persona")
    p.add_argument("--persona")
    p.add_argument("--source", action="append", default=[])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("list", help="show which tests a selection resolves to")
    _common(p)
    _selection(p)
    p.add_argument("--mode", choices=MODES)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("run", help="run tests (execute, explore, replay, generate, heal)")
    _common(p)
    _selection(p)
    _run_args(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("auth", help="log in once (headed) and save the session for reuse (SSO/MFA)")
    _common(p)
    p.add_argument("--persona")
    p.add_argument("--manual", action="store_true", help="log in by hand in the opened browser")
    p.add_argument("--headless", action="store_true")
    p.set_defaults(func=cmd_auth)

    p = sub.add_parser("report", help="regenerate, merge (CI shards) or publish reports")
    _common(p)
    p.add_argument("action", choices=("regenerate", "merge", "publish"))
    p.add_argument("dirs", nargs="+", help="run directory (or several for merge)")
    p.add_argument("--out", default="ata-results/merged", help="merge output directory")
    p.add_argument("--formats", action="append", default=[])
    p.add_argument("--to", action="append", default=[], help="publish targets")
    p.add_argument("--fail-on", help="merge: statuses that make the exit code non-zero")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("knowledge", help="list, compact or forget learned facts")
    _common(p)
    p.add_argument("action", choices=("list", "compact", "forget"))
    p.add_argument("id", nargs="?")
    p.set_defaults(func=cmd_knowledge)

    p = sub.add_parser("replays", help="list, show or delete learned replay flows")
    _common(p)
    p.add_argument("action", choices=("list", "show", "delete"))
    p.add_argument("id", nargs="?")
    p.set_defaults(func=cmd_replays)

    p = sub.add_parser("demo", help="serve the bundled demo application")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--dir")
    p.set_defaults(func=cmd_demo)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (ConfigError, SourceError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 3
    except ATAError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 4
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:  # never let a crash look like "tests failed" (exit 1) to a pipeline
        if getattr(args, "verbose", 0):
            import traceback

            traceback.print_exc()
        print(f"Unexpected error: {type(exc).__name__}: {Redactor().redact(str(exc))} (run with -v for the traceback)",
              file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
