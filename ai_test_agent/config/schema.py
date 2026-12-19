"""Lightweight schema validation: type errors are fatal, unknown keys produce 'did you mean' warnings."""
from __future__ import annotations

import difflib
from typing import Any, Dict, List, Tuple

STR = (str,)
INT = (int,)
NUM = (int, float)
OPT_NUM = (int, float, type(None))
BOOL = (bool,)
LIST = (list,)
DICT = (dict,)
ANY = None


class OpenDict:
    """A mapping with arbitrary keys whose values follow *value_schema* (or anything when None)."""

    def __init__(self, value_schema: Any = ANY):
        self.value_schema = value_schema


class Enum:
    def __init__(self, *values: Any, allow_bool: bool = False):
        self.values = values
        self.allow_bool = allow_bool


PERSONA = OpenDict(ANY)

ENVIRONMENT = {
    "base_url": STR,
    "allowed_domains": LIST,
    "read_only": BOOL,
    "vars": OpenDict(),
    "overrides": OpenDict(),
    "description": STR,
}

SCHEMA: Dict[str, Any] = {
    "version": INT,
    "project": {"name": STR, "description": STR},
    "environment": STR,
    "environments": OpenDict(ENVIRONMENT),
    "default_persona": STR,
    "personas": OpenDict(PERSONA),
    "auth": {
        "strategy": Enum("none", "form", "steps", "storage_state", "basic", "headers", "script"),
        "login_url": STR,
        "verify_url": STR,
        "form": {
            "username_selector": STR, "password_selector": STR, "submit_selector": STR,
            "next_selector": STR, "totp_selector": STR, "totp_submit_selector": STR,
        },
        "steps": LIST,
        "script": STR,
        "success": {"url_contains": STR, "url_not_contains": STR, "selector": STR, "text": STR, "timeout_s": NUM},
        "logged_out": {"url_contains": LIST, "selector": STR},
        "session_cache": Enum("off", "run", "persistent", allow_bool=True),
        "identity_check": {"expression": STR, "expect_contains": STR},
        "retries": INT,
    },
    "browser": {
        "engine": Enum("chromium", "firefox", "webkit"),
        "channel": STR,
        "executable_path": STR,
        "headless": (bool, str),
        "connect_cdp": STR,
        "reuse_cdp_context": BOOL,
        "args": LIST,
        "viewport": (dict, type(None)),
        "device": STR,
        "locale": STR,
        "timezone": STR,
        "ignore_https_errors": BOOL,
        "proxy": STR,
        "slow_mo_ms": NUM,
        "action_timeout_s": NUM,
        "navigation_timeout_s": NUM,
        "test_id_attributes": LIST,
        "init_scripts": LIST,
        "dialogs": Enum("accept", "dismiss"),
        "downloads": BOOL,
        "record": {
            "trace": Enum("off", "on", "retain-on-failure", allow_bool=True),
            "video": Enum("off", "on", "retain-on-failure", allow_bool=True),
            "har": BOOL,
            "screenshots": Enum("each_step", "failures", "off", allow_bool=True),
            "screenshot_format": Enum("jpeg", "png"),
            "full_page_on_failure": BOOL,
        },
    },
    "llm": {
        "provider": STR, "model": STR, "base_url": STR, "path": STR, "api_key": STR, "api_key_env": STR,
        "auth_header": STR, "auth_scheme": STR, "anthropic_version": STR, "model_in_body": BOOL,
        "extra_headers": OpenDict(), "body_extras": OpenDict(), "api_version": STR, "deployment": STR,
        "max_tokens_param": Enum("max_tokens", "max_completion_tokens"), "max_tokens": INT,
        "temperature": (int, float, type(None)), "timeout_s": NUM, "max_retries": INT, "retry_backoff_s": NUM,
        "prompt_caching": BOOL, "vision": BOOL, "context_window": INT, "ca_bundle": STR, "verify_ssl": BOOL,
        "proxy": STR,
        "pricing": {"input_per_mtok": NUM, "output_per_mtok": NUM, "cache_read_per_mtok": OPT_NUM, "cache_write_per_mtok": OPT_NUM},
    },
    "agent": {
        "max_tool_calls": INT, "max_minutes": NUM, "max_input_tokens": INT, "max_output_tokens": INT,
        "max_nudges": INT, "max_consecutive_errors": INT, "repeat_limit": INT, "eval_streak_limit": INT,
        "progress_window": INT, "tool_output_max_chars": INT, "snapshot_max_chars": INT, "keep_snapshots": INT,
        "keep_images": INT, "compaction_threshold": NUM,
        "verdict_review": {"enabled": BOOL, "challenge_unverified_pass": BOOL, "double_check_failures": BOOL, "max_challenges": INT},
        "allow_evaluate": BOOL, "auto_snapshot": Enum("auto", "always", "off", allow_bool=True),
        "interactive": (bool, str), "tool_plugins": LIST,
        "run_budget": {"max_cost_usd": NUM, "max_total_tokens": INT, "max_minutes": NUM},
    },
    "run": {
        "mode": Enum("execute", "explore", "replay", "generate", "heal"),
        "strategy": Enum("auto", "ai", "replay"),
        "workers": INT, "retries": INT, "retry_on": LIST, "fail_on": LIST, "shuffle": BOOL,
    },
    "guardrails": {
        "allowed_domains": LIST, "block_external_navigation": BOOL, "destructive_keywords": LIST,
        "destructive_policy": Enum("confirm", "block", "allow"), "read_only": BOOL, "redact_patterns": LIST,
    },
    "http_tool": {"enabled": BOOL, "allowed_hosts": LIST, "allow_app_host": BOOL, "timeout_s": NUM},
    "data": {"vars": OpenDict(), "unique_prefix": STR, "files_dir": STR},
    "sources": {
        "default": STR,
        "files": {"paths": LIST, "charters": LIST, "id_tag_pattern": STR},
        "azure_devops": {
            "org_url": STR, "project": STR, "pat_env": STR, "auth_scheme": Enum("", "basic", "bearer"), "api_version": STR,
            "persona_tag_prefix": STR, "configuration": STR, "outcome_map": OpenDict(), "attach": LIST,
        },
        "testrail": {
            "url": STR, "user_env": STR, "api_key_env": STR, "project_id": INT, "suite_id": INT,
            "status_map": OpenDict(), "attach_screenshots": BOOL,
        },
        "jira_xray": {
            "deployment": Enum("cloud", "server"), "jira_url": STR, "xray_url": STR, "client_id_env": STR,
            "client_secret_env": STR, "token_env": STR, "project_key": STR, "status_map": OpenDict(),
            "attach_screenshots": BOOL,
        },
        "*": OpenDict(),
    },
    "code": {
        "root": STR, "language": STR, "framework": STR, "test_path_template": STR, "examples": LIST,
        "conventions": STR, "conventions_file": STR, "read_globs": LIST, "write_globs": LIST, "deny_globs": LIST,
        "newline": Enum("auto", "lf", "crlf"), "max_file_chars": INT,
        "commands": {
            "compile": STR, "test": STR, "test_single": STR, "allow": LIST, "timeout_s": NUM,
            "env": OpenDict(), "output_tail_lines": INT,
        },
        "results": {"junit_globs": LIST},
        "max_iterations": INT,
        "revert_on_failure": BOOL,
        "quality_gates": {
            "forbid_hardcoded_base_url": BOOL, "forbid_secret_values": BOOL, "anti_weakening": BOOL, "forbid_patterns": LIST,
        },
        "heal": {"verify_runs": INT, "flaky_reruns": INT},
    },
    "explore": {
        "time_box_minutes": NUM,
        "fail_on_severity": Enum("critical", "major", "minor", "trivial", "never"),
        "monitors": {
            "console_errors": BOOL, "page_errors": BOOL, "http_errors": BOOL, "http_error_min_status": INT,
            "broken_images": BOOL, "accessibility": BOOL,
        },
    },
    "learning": {
        "enabled": BOOL, "dir": STR, "replay": Enum("off", "record", "auto", "only", allow_bool=True),
        "replay_min_passes": INT, "require_checks": BOOL, "facts_max": INT, "facts_inject_max": INT,
    },
    "reporting": {
        "output_dir": STR, "formats": LIST, "embed_screenshots": BOOL, "defect_drafts": BOOL, "publish": LIST,
        "junit_suite_name": STR, "junit_blocked_as": Enum("skipped", "failure", "error"), "github_step_summary": (bool, str),
    },
    "prompts": {"app_context": STR, "app_context_file": STR, "overrides_dir": STR, "extra_instructions": STR},
    "rules": {"dirs": LIST, "disable": LIST},
    "hooks": {
        "python_paths": LIST, "before_run": STR, "before_test": STR, "after_test": STR, "after_run": STR,
    },
}


def _type_name(spec: Tuple[type, ...]) -> str:
    return " or ".join("null" if t is type(None) else t.__name__ for t in spec)


def validate(data: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Return (errors, warnings) for *data* against SCHEMA."""
    errors: List[str] = []
    warnings: List[str] = []
    _walk(data, SCHEMA, "", errors, warnings)
    return errors, warnings


def _walk(value: Any, spec: Any, path: str, errors: List[str], warnings: List[str]) -> None:
    where = path or "<root>"
    if spec is ANY:
        return
    if isinstance(spec, OpenDict):
        if value is None:
            return
        if not isinstance(value, dict):
            errors.append(f"{where}: expected a mapping, got {type(value).__name__}")
            return
        for key, item in value.items():
            _walk(item, spec.value_schema, f"{path}.{key}" if path else str(key), errors, warnings)
        return
    if isinstance(spec, dict):
        if value is None:
            return
        if not isinstance(value, dict):
            errors.append(f"{where}: expected a mapping, got {type(value).__name__}")
            return
        for key, item in value.items():
            sub_path = f"{path}.{key}" if path else str(key)
            if key not in spec:
                # '*' allows extra keys (e.g. settings of plugin sources) unless the key looks like a typo of a known one.
                known = [k for k in spec if k != "*"]
                hint = difflib.get_close_matches(str(key), known, n=1, cutoff=0.8 if "*" in spec else 0.6)
                if "*" in spec and not hint:
                    _walk(item, spec["*"], sub_path, errors, warnings)
                    continue
                warnings.append(f"Unknown key '{sub_path}'" + (f" (did you mean '{hint[0]}'?)" if hint else ""))
                continue
            _walk(item, spec[key], sub_path, errors, warnings)
        return
    if isinstance(spec, Enum):
        if isinstance(value, bool) and spec.allow_bool:
            return
        if value not in spec.values:
            errors.append(f"{where}: '{value}' is not one of {', '.join(map(str, spec.values))}")
        return
    if isinstance(spec, tuple):
        if value is None and type(None) not in spec:
            if spec in (STR, LIST, DICT):
                return
            errors.append(f"{where}: must not be empty (expected {_type_name(spec)})")
            return
        if bool in spec or not isinstance(value, bool):
            if isinstance(value, spec):
                return
        if spec == NUM and isinstance(value, (int, float)) and not isinstance(value, bool):
            return
        errors.append(f"{where}: expected {_type_name(spec)}, got {type(value).__name__} ({value!r})")
