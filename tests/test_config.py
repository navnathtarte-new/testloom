from __future__ import annotations

import pytest

from ai_test_agent.config.loader import load_config, parse_dotenv
from ai_test_agent.core.errors import ConfigError
from ai_test_agent.core.redaction import Redactor


def test_layering_interpolation_and_overrides(plain_project, monkeypatch):
    monkeypatch.setenv("APP_PW", "s3cret-value!")
    monkeypatch.setenv("ATA_LLM_MODEL", "from-env")
    monkeypatch.setenv("ATA_SET__agent__max_tool_calls", "42")
    proj = plain_project({
        "project": {"name": "demo"},
        "environments": {"qa": {"base_url": "https://qa.example.com/"},
                         "uat": {"base_url": "https://uat.example.com", "overrides": {"browser": {"engine": "firefox"}}}},
        "personas": {"std": {"username": "bob", "password": "${APP_PW}"}},
        "llm": {"model": "from-file", "max_tokns": 1},
    })
    redactor = Redactor()
    cfg = load_config(str(proj), env_name="uat", overrides=["run.workers=3", "browser.viewport={width: 800, height: 600}"], redactor=redactor)
    assert cfg.env_name == "uat" and cfg.base_url == "https://uat.example.com"
    assert cfg.get("browser.engine") == "firefox"
    assert cfg.get("llm.model") == "from-env"
    assert cfg.get("agent.max_tool_calls") == 42
    assert cfg.get("run.workers") == 3 and cfg.get("browser.viewport") == {"width": 800, "height": 600}
    assert cfg.get("agent.max_minutes") == 20, "defaults must fill unspecified keys"
    assert any("max_tokns" in w and "max_tokens" in w for w in cfg.warnings)
    assert redactor.redact("pw=s3cret-value!") == "pw=***"
    assert cfg.safe_dict()["personas"]["std"]["password"] == "***"


def test_missing_vars_defaults_and_required(plain_project, monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    proj = plain_project({"personas": {"a": {"username": "${NOPE}", "password": "${NOPE_PW:-fallback-pw}"}}})
    cfg = load_config(str(proj))
    assert cfg.persona("a")["password"] == "fallback-pw"
    assert "NOPE" in cfg.missing_vars
    proj2 = plain_project({"llm": {"api_key": "${NEEDED:?set NEEDED please}"}})
    with pytest.raises(ConfigError, match="set NEEDED please"):
        load_config(str(proj2))


def test_type_errors_and_unknown_environment(plain_project):
    proj = plain_project({"browser": {"engine": "netscape"}, "run": {"workers": "many"}})
    with pytest.raises(ConfigError) as exc:
        load_config(str(proj))
    assert "browser.engine" in str(exc.value) and "run.workers" in str(exc.value)
    proj2 = plain_project({"environments": {"qa": {"base_url": "https://x"}}})
    with pytest.raises(ConfigError, match="Unknown environment"):
        load_config(str(proj2), env_name="prod")


def test_env_file_loads_and_masks_secrets(plain_project, tmp_path, monkeypatch):
    monkeypatch.delenv("APP_TOKEN", raising=False)
    monkeypatch.delenv("APP_REGION", raising=False)
    env_file = tmp_path / "ci.env"
    env_file.write_text('export APP_TOKEN="tok-123456789"\nAPP_REGION=eu-west # comment\n# ignored\n', encoding="utf-8")
    assert parse_dotenv(env_file) == {"APP_TOKEN": "tok-123456789", "APP_REGION": "eu-west"}
    proj = plain_project({"data": {"vars": {"region": "${APP_REGION}"}}})
    redactor = Redactor()
    cfg = load_config(str(proj), env_files=[str(env_file)], redactor=redactor)
    assert cfg.get("data.vars.region") == "eu-west"
    assert redactor.redact("tok-123456789") == "***" and redactor.redact("eu-west") == "eu-west"


def test_persona_selection(plain_project):
    proj = plain_project({"default_persona": "b", "personas": {"a": {"username": "x"}, "b": {"username": "y"}}})
    cfg = load_config(str(proj))
    assert cfg.persona()["name"] == "b" and cfg.persona("a")["username"] == "x"
    with pytest.raises(ConfigError, match="Unknown persona"):
        cfg.persona("zzz")


def test_unexpanded_ci_macros_are_treated_as_unset(plain_project, monkeypatch):
    monkeypatch.setenv("ATA_LLM_API_KEY", "$(ATA_LLM_API_KEY)")
    monkeypatch.setenv("APP_USER", "$(APP_USER)")
    proj = plain_project({"llm": {"api_key": ""}, "personas": {"a": {"username": "${APP_USER:-fallback}"}}})
    cfg = load_config(str(proj))
    assert cfg.get("llm.api_key") == "" and cfg.persona("a")["username"] == "fallback"


def test_project_local_extensions_are_importable_and_preflighted(plain_project, monkeypatch):
    import sys

    from ai_test_agent.core.events import Console
    from ai_test_agent.doctor import Doctor

    monkeypatch.setattr(sys, "path", list(sys.path))
    proj = plain_project(
        {"agent": {"tool_plugins": ["ata_ext_probe:register"]}, "auth": {"script": "ata_ext_probe:missing_login"},
         "hooks": {"python_paths": ["lib"], "before_test": "ata_lib_probe:before", "after_run": "cmd: echo done"}},
        files={"ata_ext_probe.py": "def register(registry):\n    pass\n", "lib/ata_lib_probe.py": "def before(**kw):\n    pass\n"})
    cfg = load_config(str(proj))
    cfg.add_import_paths()
    assert str(proj.resolve()) in sys.path and str((proj / "lib").resolve()) in sys.path
    doctor = Doctor(cfg, Console(verbosity=0), Redactor())
    doctor._extensions()
    by_key = {r["detail"].split(":")[0]: r["status"] for r in doctor.results}
    assert by_key == {"agent.tool_plugins": "ok", "auth.script": "fail", "hooks.before_test": "ok"}


def test_cmd_hook_receives_run_context(plain_project):
    import sys
    from types import SimpleNamespace

    from ai_test_agent.core.events import Console
    from ai_test_agent.core.models import TestCase
    from ai_test_agent.modes.base import run_hook

    script = "import os, sys\nkeys = ('ATA_HOOK', 'ATA_TEST_ID', 'ATA_TEST_STATUS', 'ATA_ENVIRONMENT', 'ATA_APP_BASE_URL')\n" \
             "open(sys.argv[1], 'w').write('|'.join(os.environ.get(k, '') for k in keys))\n"
    proj = plain_project({"environment": "qa", "environments": {"qa": {"base_url": "https://qa.example.com"}},
                          "hooks": {"after_test": f'cmd: "{sys.executable}" hook.py out.txt'}}, files={"hook.py": script})
    cfg = load_config(str(proj))
    run_hook(cfg, "after_test", Console(verbosity=0), test=TestCase(id="T-9", title="t"),
             result=SimpleNamespace(status="passed"), config=cfg.data)
    assert (proj / "out.txt").read_text() == "after_test|T-9|passed|qa|https://qa.example.com"

def test_python_hook_errors_become_ata_errors(plain_project):
    from ai_test_agent.core.errors import ATAError, ConfigError
    from ai_test_agent.core.events import Console
    from ai_test_agent.modes.base import run_hook

    proj = plain_project({"hooks": {"before_run": "ata_failing_hook:boom", "after_run": "ata_missing_hook_mod:fn"}},
                         files={"ata_failing_hook.py": "def boom(**kw):\n    raise RuntimeError('seed API down')\n"})
    cfg = load_config(str(proj))
    with pytest.raises(ATAError, match="hook before_run .* RuntimeError: seed API down"):
        run_hook(cfg, "before_run", Console(verbosity=0), config=cfg.data, tests=[])
    with pytest.raises(ConfigError, match="Cannot load hooks.after_run"):
        run_hook(cfg, "after_run", Console(verbosity=0), config=cfg.data, run=None)

def test_header_values_are_treated_as_secrets(plain_project, monkeypatch):
    import json

    monkeypatch.setenv("GW_TOKEN", "gw-token-value-123")
    proj = plain_project({"llm": {"extra_headers": {"Authorization": "Bearer ${GW_TOKEN}", "Content-Type": "application/json"}},
                          "personas": {"svc": {"auth_strategy": "headers", "headers": {"X-Api-Key": "persona-key-456"}}}})
    redactor = Redactor()
    cfg = load_config(str(proj), redactor=redactor)
    safe = json.dumps(cfg.safe_dict())
    assert "gw-token-value-123" not in safe and "persona-key-456" not in safe and "application/json" in safe
    assert redactor.redact("sent persona-key-456 with Bearer gw-token-value-123") == "sent *** with ***"
    assert redactor.redact("echoed gw-token-value-123") == "echoed ***"
