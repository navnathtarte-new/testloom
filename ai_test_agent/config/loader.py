"""Configuration loading: defaults < project.yaml < env overrides < ATA_* env < --set < CLI flags."""
from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import yaml

from ai_test_agent.config.schema import validate
from ai_test_agent.core.errors import ConfigError
from ai_test_agent.core.redaction import HEADER_CONTAINER_KEYS, MASK, Redactor, looks_secret_key, register_secret_fields, secret_header
from ai_test_agent.core.util import deep_merge, get_path, parse_scalar, set_path

DEFAULTS_FILE = Path(__file__).with_name("defaults.yaml")
PROJECT_FILE_NAMES = ("project.yaml", "project.yml", "ata.yaml", "ata.yml")

_VAR_RE = re.compile(r"\$\$\{|\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:-|:\?)([^}]*))?\}")
_UNEXPANDED_MACRO = re.compile(r"^\$\([A-Za-z0-9_.]+\)$")


def env_value(name: str, environ: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Read an environment variable, treating unexpanded CI macros such as '$(SECRET)' as unset."""
    value = (environ if environ is not None else os.environ).get(name)
    if value is None or _UNEXPANDED_MACRO.match(value.strip()):
        return None
    return value

# Convenience environment variables -> config paths. Any other path can be set
# with ATA_SET__section__key=value (double underscores separate path parts).
ENV_OVERLAY = {
    "ATA_ENV": "environment",
    "ATA_PERSONA": "default_persona",
    "ATA_MODE": "run.mode",
    "ATA_WORKERS": "run.workers",
    "ATA_RETRIES": "run.retries",
    "ATA_LLM_PROVIDER": "llm.provider",
    "ATA_LLM_MODEL": "llm.model",
    "ATA_LLM_BASE_URL": "llm.base_url",
    "ATA_LLM_PATH": "llm.path",
    "ATA_LLM_API_KEY": "llm.api_key",
    "ATA_LLM_MAX_TOKENS": "llm.max_tokens",
    "ATA_HEADLESS": "browser.headless",
    "ATA_BROWSER": "browser.engine",
    "ATA_BROWSER_CHANNEL": "browser.channel",
    "ATA_BROWSER_EXECUTABLE": "browser.executable_path",
    "ATA_CDP_URL": "browser.connect_cdp",
    "ATA_OUTPUT_DIR": "reporting.output_dir",
    "ATA_MAX_COST_USD": "agent.run_budget.max_cost_usd",
    "ATA_CA_BUNDLE": "llm.ca_bundle",
}


def parse_dotenv(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    text = Path(path).read_text(encoding="utf-8-sig")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            quote = value[0]
            value = value[1:-1]
            if quote == '"':
                value = value.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key:
            values[key] = value
    return values


def load_env_files(env_files: Iterable[str], secrets_files: Iterable[str], redactor: Redactor) -> List[str]:
    """Load dotenv files into os.environ (existing variables win). Returns loaded keys."""
    loaded: List[str] = []
    for path, all_secret in [(p, False) for p in env_files or []] + [(p, True) for p in secrets_files or []]:
        if not path:
            continue
        file_path = Path(path)
        if not file_path.is_file():
            raise ConfigError(f"Env file not found: {file_path}")
        for key, value in parse_dotenv(file_path).items():
            if all_secret or looks_secret_key(key):
                redactor.add(value)
            if key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded


def find_project_file(project: Optional[str]) -> Optional[Path]:
    candidates: List[Path] = []
    if project:
        p = Path(project)
        if p.is_dir():
            candidates = [p / n for n in PROJECT_FILE_NAMES]
        else:
            candidates = [p]
    else:
        env_project = os.environ.get("ATA_PROJECT")
        if env_project:
            return find_project_file(env_project)
        candidates = [Path.cwd() / n for n in PROJECT_FILE_NAMES]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    if project:
        raise ConfigError(f"Project file not found: {project} (expected a file or a directory containing one of {', '.join(PROJECT_FILE_NAMES)})")
    return None


def _read_yaml(path: Path) -> Dict[str, Any]:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8-sig")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    return data


class _Interpolator:
    def __init__(self, environ: Dict[str, str], redactor: Redactor):
        self.environ = environ
        self.redactor = redactor
        self.missing: Dict[str, List[str]] = {}
        self.errors: List[str] = []

    def walk(self, obj: Any, path: str = "") -> Any:
        if isinstance(obj, dict):
            return {k: self.walk(v, f"{path}.{k}" if path else str(k)) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.walk(v, f"{path}[{i}]") for i, v in enumerate(obj)]
        if isinstance(obj, str) and "$" in obj:
            return self._interpolate(obj, path)
        return obj

    def _interpolate(self, text: str, path: str) -> str:
        used_env = False

        def sub(match: "re.Match[str]") -> str:
            nonlocal used_env
            if match.group(0) == "$${":
                return "${"
            name, op, arg = match.group(1), match.group(2), match.group(3)
            value = env_value(name, self.environ)
            if value is None or value == "":
                if op == ":-":
                    return arg or ""
                if op == ":?":
                    self.errors.append(f"{path}: {arg or f'environment variable {name} is required'}")
                    return ""
                self.missing.setdefault(name, []).append(path)
                return ""
            used_env = True
            return value

        out = _VAR_RE.sub(sub, text)
        leaf = path.split(".")[-1].split("[")[0]
        if used_env and out and looks_secret_key(leaf):
            self.redactor.add(out)
        return out


class Config:
    """Merged, interpolated, validated configuration plus helpers."""

    def __init__(self, data: Dict[str, Any], project_file: Optional[Path], redactor: Redactor,
                 missing_vars: Dict[str, List[str]], warnings: List[str]):
        self.data = data
        self.project_file = project_file
        self.project_dir = project_file.parent if project_file else Path.cwd()
        self.redactor = redactor
        self.missing_vars = missing_vars
        self.warnings = warnings

    # ------------------------------------------------------------- accessors
    def get(self, dotted: str, default: Any = None) -> Any:
        value = get_path(self.data, dotted, default)
        return default if value is None else value

    def section(self, name: str) -> Dict[str, Any]:
        value = self.data.get(name)
        return value if isinstance(value, dict) else {}

    def resolve_path(self, value: str, base: Optional[Path] = None) -> Path:
        p = Path(os.path.expanduser(str(value)))
        return p if p.is_absolute() else (base or self.project_dir) / p

    @property
    def project_name(self) -> str:
        return self.get("project.name") or self.project_dir.name

    @property
    def env_name(self) -> str:
        return self.get("environment", "")

    @property
    def env(self) -> Dict[str, Any]:
        envs = self.section("environments")
        env = dict(envs.get(self.env_name) or {})
        env.setdefault("vars", {})
        env.setdefault("allowed_domains", [])
        env["name"] = self.env_name
        return env

    @property
    def base_url(self) -> str:
        return (self.env.get("base_url") or "").rstrip("/")

    @property
    def read_only(self) -> bool:
        return bool(self.env.get("read_only") or self.get("guardrails.read_only"))

    def persona_names(self) -> List[str]:
        return list(self.section("personas").keys())

    def persona(self, name: Optional[str] = None) -> Dict[str, Any]:
        personas = self.section("personas")
        chosen = name or self.get("default_persona") or (next(iter(personas)) if personas else "")
        if not chosen:
            return {"name": ""}
        if chosen not in personas:
            raise ConfigError(f"Unknown persona '{chosen}'. Defined personas: {', '.join(personas) or 'none'}")
        persona = dict(personas.get(chosen) or {})
        persona["name"] = chosen
        return persona

    @property
    def code_root(self) -> Path:
        return self.resolve_path(self.get("code.root", ".")).resolve()

    @property
    def learning_dir(self) -> Path:
        return self.resolve_path(self.get("learning.dir", ".ata"))

    def add_import_paths(self) -> List[str]:
        """Make project-local Python extensions (hooks, auth scripts, tool plugins, custom LLM providers) importable."""
        import sys

        paths = [str(self.project_dir.resolve())] + [str(self.resolve_path(p).resolve()) for p in self.get("hooks.python_paths") or []]
        for path in reversed(paths):
            if path not in sys.path:
                sys.path.insert(0, path)
        return paths

    def safe_dict(self) -> Dict[str, Any]:
        """A redacted copy suitable for writing into run metadata."""
        data = copy.deepcopy(self.data)

        def scrub(obj: Any, key: str = "") -> Any:
            if isinstance(obj, dict):
                if key.lower() in HEADER_CONTAINER_KEYS:
                    return {k: (MASK if isinstance(v, str) and v and secret_header(str(k)) else v) for k, v in obj.items()}
                return {k: scrub(v, str(k)) for k, v in obj.items()}
            if isinstance(obj, list):
                return [scrub(v, key) for v in obj]
            if isinstance(obj, str) and obj and looks_secret_key(key) and not key.endswith("_env"):
                return "***"
            return obj

        return self.redactor.redact_obj(scrub(data))


def load_config(
    project: Optional[str] = None,
    *,
    env_name: Optional[str] = None,
    overrides: Iterable[str] = (),
    cli: Optional[Dict[str, Any]] = None,
    env_files: Iterable[str] = (),
    secrets_files: Iterable[str] = (),
    redactor: Optional[Redactor] = None,
    require_project: bool = True,
) -> Config:
    redactor = redactor or Redactor()
    load_env_files(env_files, secrets_files, redactor)

    project_file = find_project_file(project)
    if project_file is None and require_project:
        raise ConfigError(
            "No project file found. Pass -p/--project <path>, set ATA_PROJECT, or run 'ata init' to create one."
        )
    data = _read_yaml(DEFAULTS_FILE)
    if project_file is not None:
        data = deep_merge(data, _read_yaml(project_file))

    # Environment selection (CLI > ATA_ENV > project) and per-environment overrides.
    selected = env_name or env_value("ATA_ENV") or data.get("environment") or ""
    envs = data.get("environments") or {}
    if not selected and envs:
        selected = next(iter(envs))
    if envs and selected not in envs:
        raise ConfigError(f"Unknown environment '{selected}'. Defined environments: {', '.join(envs)}")
    data["environment"] = selected
    if selected and isinstance(envs.get(selected), dict):
        env_overrides = envs[selected].get("overrides") or {}
        if env_overrides:
            data = deep_merge(data, env_overrides)

    # ATA_* convenience variables and generic ATA_SET__a__b=value.
    for var, dotted in ENV_OVERLAY.items():
        if var == "ATA_ENV":
            continue
        value = env_value(var)
        if value:
            set_path(data, dotted, parse_scalar(value) if dotted != "llm.api_key" else value)
    if env_value("ATA_BASE_URL") and selected:
        set_path(data, f"environments.{selected}.base_url", os.environ["ATA_BASE_URL"])
    for key, value in os.environ.items():
        if key.startswith("ATA_SET__") and len(key) > 9 and env_value(key) is not None:
            set_path(data, ".".join(p.lower() for p in key[9:].split("__") if p), parse_scalar(value))

    for item in overrides or []:
        if "=" not in item:
            raise ConfigError(f"Invalid --set value '{item}', expected key.path=value")
        key, _, value = item.partition("=")
        set_path(data, key.strip(), parse_scalar(value))
    for key, value in (cli or {}).items():
        if value is not None:
            set_path(data, key, value)

    interp = _Interpolator(dict(os.environ), redactor)
    data = interp.walk(data)
    register_secret_fields(data, redactor)

    errors, warnings = validate(data)
    errors.extend(interp.errors)
    if errors:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(errors))
    for pattern in data.get("guardrails", {}).get("redact_patterns") or []:
        redactor.add_pattern(pattern)
    return Config(data, project_file, redactor, interp.missing, warnings)


def required_missing(config: Config, prefixes: Tuple[str, ...]) -> Dict[str, List[str]]:
    """Missing ${VAR}s referenced under the given config path prefixes."""
    out: Dict[str, List[str]] = {}
    for var, paths in config.missing_vars.items():
        hits = [p for p in paths if p.startswith(prefixes)]
        if hits:
            out[var] = hits
    return out
