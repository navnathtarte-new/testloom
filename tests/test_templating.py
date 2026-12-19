from __future__ import annotations

import datetime as dt

from ai_test_agent.browser.totp import totp
from ai_test_agent.core.redaction import Redactor, looks_secret_key
from ai_test_agent.core.templating import SecretVault, TemplateContext


def test_generated_values_are_memoised_and_reversible():
    tpl = TemplateContext(data={"name": "{{unique:Cust}}", "qty": 3}, run_id="r1", test_id="T1")
    first = tpl.render("Create {{data.name}} x{{qty}}")
    second = tpl.render("Find {{name}}")
    created = first.split()[1]
    assert created.startswith("Cust-") and second == f"Find {created}"
    assert tpl.templatize(f"typed {created}") == "typed {{unique:Cust}}"
    assert tpl.render("{{date:+1d:%Y-%m-%d}}") == (dt.date.today() + dt.timedelta(days=1)).isoformat()
    assert tpl.render("{{missing}}") == "{{missing}}" and "missing" in tpl.unresolved


def test_secrets_render_as_markers_and_resolve_only_in_vault():
    redactor = Redactor()
    vault = SecretVault(redactor)
    vault.put("persona.password", "hunter2-pass")
    tpl = TemplateContext(persona={"username": "bob"}, vault=vault, redactor=redactor)
    rendered = tpl.render("Login {{persona.username}} / {{persona.password}}")
    assert rendered == "Login bob / <<secret:persona.password>>"
    assert vault.resolve_markers(rendered).endswith("hunter2-pass")
    assert redactor.redact("value hunter2-pass") == "value ***"


def test_redaction_patterns_and_key_heuristic():
    redactor = Redactor()
    text = 'Authorization: Bearer abcdefghijklmnop12345 and "password": "p@ssw0rd!" and https://user:pw@host/x'
    out = redactor.redact(text)
    assert "abcdefghijklmnop12345" not in out and "p@ssw0rd!" not in out and "user:pw@" not in out
    assert redactor.redact("Error: Password is required") == "Error: Password is required"
    assert looks_secret_key("client_secret") and not looks_secret_key("max_tokens") and not looks_secret_key("password_selector")
    assert looks_secret_key("Authorization") and looks_secret_key("X-Api-Key") and looks_secret_key("Ocp-Apim-Subscription-Key")
    assert not looks_secret_key("auth_header") and not looks_secret_key("auth_strategy")


def test_secret_lookups_become_resolvable_markers_never_raw_values():
    redactor = Redactor()
    redactor.add("env-level-secret-1")
    vault = SecretVault(redactor)
    tpl = TemplateContext(env={"vars": {"service_key": "env-level-secret-1", "region": "eu"}}, data={"api_token": "data-token-22"},
                          os_env={"DEPLOY_TOKEN": "deploy-token-333", "REGION": "eu-west"}, vault=vault, redactor=redactor)
    rendered = tpl.render("{{env.vars.service_key}} {{data.api_token}} {{envvar:DEPLOY_TOKEN}} {{envvar:REGION}} {{env.vars.region}}")
    assert rendered == ("<<secret:env.vars.service_key>> <<secret:data.api_token>> <<secret:envvar.DEPLOY_TOKEN>> "
                        "eu-west eu")
    assert vault.resolve_markers(rendered) == "env-level-secret-1 data-token-22 deploy-token-333 eu-west eu"
    assert redactor.redact("leak deploy-token-333") == "leak ***"


def test_totp_matches_rfc6238_vector():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32("12345678901234567890")
    assert totp(secret, at=59) == "287082"
    assert totp(secret, at=1111111109) == "081804"
