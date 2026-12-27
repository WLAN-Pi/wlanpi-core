"""OAUTH_ENABLED: the master switch that 404s the OAuth surface."""

import pytest

import wlanpi_core.core.config as config_module
from tests import test_oauth_refresh_revoke as core8

# Reuse the live app (localhost client, WebUI bearer) and fixtures of test_oauth_refresh_revoke.
clocks = core8.clocks
account = core8.account
live = core8.live

INTERNAL = "/api/v1/oauth/internal"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}

PUBLIC = [
    ("GET", "/.well-known/oauth-authorization-server", None),
    ("POST", "/oauth/register", None),
    ("POST", "/oauth/token", "grant_type=refresh_token&refresh_token=x&client_id=x"),
    ("POST", "/oauth/revoke", "token=x&client_id=x"),
]
INTERNAL_ROUTES = [
    ("POST", f"{INTERNAL}/authorize", None),
    ("GET", f"{INTERNAL}/requests/abc", None),
    ("POST", f"{INTERNAL}/requests/abc/decision", None),
    ("GET", f"{INTERNAL}/grants?username=wlanpi", None),
    ("DELETE", f"{INTERNAL}/grants/1?username=wlanpi", None),
]


def _call(live, method, path, form, headers=None):
    if method == "POST" and form is not None:
        return live.client.post(path, content=form, headers={**FORM, **(headers or {})})
    if method == "POST":
        return live.client.post(path, json={}, headers=headers)
    return live.client.request(method, path, headers=headers)


def test_enabled_by_default():
    assert config_module.Settings(_env_file=None).OAUTH_ENABLED is True


@pytest.mark.parametrize(("method", "path", "form"), PUBLIC)
def test_disabled_public_endpoints_answer_404(live, monkeypatch, method, path, form):
    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", False)

    resp = _call(live, method, path, form)

    assert resp.status_code == 404


@pytest.mark.parametrize(("method", "path", "form"), INTERNAL_ROUTES)
def test_disabled_internal_endpoints_answer_404_even_to_the_webui(
    live, monkeypatch, method, path, form
):
    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", False)

    resp = _call(live, method, path, form, headers=live.webui)

    assert resp.status_code == 404


def test_disabled_oauth_path_looks_like_an_unknown_one(live, monkeypatch):
    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", False)

    disabled = live.client.post("/oauth/token", content="x=1", headers=FORM)
    unknown = live.client.post("/oauth/introspect", content="x=1", headers=FORM)

    assert disabled.status_code == unknown.status_code == 404
    assert disabled.json() == unknown.json()
    assert disabled.headers["Cache-Control"] == "no-store"


def test_disabled_answers_before_the_rate_limit_spends_budget(live, monkeypatch):
    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", False)
    for _ in range(40):  # /oauth/token allows 30 a minute
        assert _call(live, "POST", "/oauth/token", "x=1").status_code == 404

    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", True)
    resp = _call(live, "POST", "/oauth/token", "grant_type=refresh_token")
    assert resp.status_code == 400


def test_reenabling_restores_the_flow(live, monkeypatch):
    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", False)
    assert core8._api(live, "not-a-token") == 401  # the rest of core is unaffected

    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", True)
    tokens = core8._login(live)
    assert core8._api(live, tokens["access_token"]) == 200


def test_disabled_refuses_oauth_tokens_issued_before_and_keeps_legacy_ones(
    live, monkeypatch
):
    tokens = core8._login(live)
    legacy = live.mint()
    assert core8._api(live, tokens["access_token"]) == 200

    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", False)

    assert core8._api(live, tokens["access_token"]) == 401
    assert core8._api(live, legacy) == 200

    monkeypatch.setattr(config_module.settings, "OAUTH_ENABLED", True)

    assert core8._api(live, tokens["access_token"]) == 200
