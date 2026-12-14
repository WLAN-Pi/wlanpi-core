"""POST /oauth/token, authorization_code grant."""

import base64
import json
import sqlite3
from functools import partial
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

import wlanpi_core.api.oauth_api as oauth_api_module
import wlanpi_core.core.config as config_module
import wlanpi_core.core.database as database_module
import wlanpi_core.core.oauth as oauth_module
import wlanpi_core.core.token as token_module
from wlanpi_core.asgi import app
from wlanpi_core.core.auth import PAM_CLIENT_DEVICE_ID
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.models import (
    OAuthAccessToken,
    OAuthAuthorizationCode,
    OAuthGrant,
    OAuthRefreshToken,
)
from wlanpi_core.core.oauth import pkce_s256_matches
from wlanpi_core.core.repositories import OAuthRepository, oauth_secret_hash
from wlanpi_core.core.token import TokenManager
from wlanpi_core.profiler import service as profiler_service
from wlanpi_core.schemas.auth import PAMAccountResponse

ISSUER = "https://wlanpi-abc.local"
CORE = "https://wlanpi-abc.local:31415"
MCP = "https://wlanpi-abc.local:8767/mcp"
CALLBACK = "http://127.0.0.1:33418/callback"
# RFC 7636 Appendix B.
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
INTERNAL = "/api/v1/oauth/internal"
TOKEN = "/oauth/token"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture
def clocks(monkeypatch):
    """Pin the clock sources; tests move them instead of sleeping."""
    state = {"boot_id": "boot-a", "boottime": 1_000.0, "wall": 1_000_000.0}
    monkeypatch.setattr(token_module, "current_boot_id", lambda: state["boot_id"])
    monkeypatch.setattr(token_module, "current_boottime", lambda: state["boottime"])
    monkeypatch.setattr(token_module, "current_wall_time", lambda: state["wall"])
    monkeypatch.setattr(token_module.system_service, "get_hostname", lambda: "wlanpi")
    return state


@pytest.fixture
def account(monkeypatch):
    """Pin what _account_status reports; tests change it."""
    state = {"status": PAMAccountResponse(active=True, password_fingerprint="fp1")}
    monkeypatch.setattr(oauth_module, "_account_status", lambda _: state["status"])
    monkeypatch.setattr(oauth_module, "_account_checks", {})
    return state


@pytest.fixture
def live(tmp_path, monkeypatch, clocks, account):
    """Run the asgi app on a fresh database with a real TokenManager."""
    monkeypatch.setattr(database_module, "DATABASE_PATH", str(tmp_path))
    monkeypatch.setattr(profiler_service, "DATA_ROOT", str(tmp_path / "absent"))
    for name, value in (
        ("OAUTH_ISSUER", ISSUER),
        ("OAUTH_CORE_AUDIENCE", CORE),
        ("OAUTH_MCP_RESOURCE", MCP),
    ):
        monkeypatch.setattr(config_module.settings, name, value)
    monkeypatch.setattr(token_module.settings, "OAUTH_CORE_AUDIENCE", CORE)

    async def _open_db():
        db = DatabaseManager(
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"
        )
        await db.initialize_models()
        async with db.session() as session:
            repo = OAuthRepository(session)
            await repo.add_client("dcr-1", [CALLBACK], client_name="opencode")
            await repo.add_client("dcr-2", [CALLBACK], client_name="other")
            await session.commit()
        return db

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        db = client.portal.call(_open_db)
        manager = TokenManager(SimpleNamespace(db_manager=db))
        monkeypatch.setattr(app.state, "db_manager", db, raising=False)
        monkeypatch.setattr(app.state, "token_manager", manager, raising=False)
        webui = client.portal.call(partial(manager.create_token, PAM_CLIENT_DEVICE_ID))
        yield SimpleNamespace(
            client=client, db=db, webui={"Authorization": f"Bearer {webui}"}
        )
        client.portal.call(db.cleanup)


def _code(live, **params):
    """Run authorize and approve through the internal endpoints; return the code."""
    query = {
        "client_id": "dcr-1",
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "state": "s",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        **params,
    }
    authorize = live.client.post(
        f"{INTERNAL}/authorize", json=query, headers=live.webui
    )
    request_id = authorize.json()["request_id"]
    decision = live.client.post(
        f"{INTERNAL}/requests/{request_id}/decision",
        json={"username": "wlanpi", "approve": True},
        headers=live.webui,
    )
    url = decision.json()["redirect_url"]
    return parse_qs(urlsplit(url).query)["code"][0]


def _form(code_value, **overrides):
    form = {
        "grant_type": "authorization_code",
        "code": code_value,
        "redirect_uri": CALLBACK,
        "client_id": "dcr-1",
        "code_verifier": VERIFIER,
    }
    form.update(overrides)
    return {key: value for key, value in form.items() if value is not None}


def _token(live, form, headers=None):
    body = form if isinstance(form, str) else urlencode(form, doseq=True)
    return live.client.post(
        TOKEN, content=body, headers=FORM if headers is None else headers
    )


def _error(resp, error, status=400):
    assert resp.status_code == status
    assert resp.json()["error"] == error
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Pragma"] == "no-cache"


def _claims(token):
    """Read a JWT's claims without verifying (an MCP-only token fails core's check)."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _whoami(live, token):
    return live.client.get("/api/v1/auth/whoami", headers=_bearer(token))


def _query(live, statement):
    async def _run():
        async with live.db.session() as session:
            return list((await session.execute(statement)).scalars())

    return live.client.portal.call(_run)


def test_rfc7636_appendix_b_vector():
    assert pkce_s256_matches(VERIFIER, CHALLENGE)
    assert not pkce_s256_matches(VERIFIER[:-1] + "V", CHALLENGE)


def test_code_exchange_issues_tokens(live):
    resp = _token(live, _form(_code(live)))

    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {
        "access_token",
        "refresh_token",
        "token_type",
        "expires_in",
        "scope",
    }
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert body["scope"] == "wlanpi"
    assert len(body["refresh_token"]) >= 43
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Pragma"] == "no-cache"


def test_rows_are_stored_and_the_refresh_token_only_by_hash(live, clocks):
    body = _token(live, _form(_code(live))).json()

    (grant,) = _query(live, select(OAuthGrant))
    assert (grant.username, grant.client_id, grant.scope) == (
        "wlanpi",
        "dcr-1",
        "wlanpi",
    )
    assert grant.resources == [CORE, MCP]
    assert grant.password_fingerprint == "fp1"
    assert grant.revoked is False
    (refresh,) = _query(live, select(OAuthRefreshToken))
    assert refresh.token_hash == oauth_secret_hash(body["refresh_token"])
    assert refresh.grant_id == grant.id
    assert refresh.boottime_deadline == clocks["boottime"] + 30 * 24 * 3600
    (link,) = _query(live, select(OAuthAccessToken))
    assert link.grant_id == grant.id


def test_access_token_works_on_api_routes_and_whoami(live):
    token = _token(live, _form(_code(live))).json()["access_token"]

    files = live.client.get("/api/v1/profiler/files", headers=_bearer(token))
    whoami = _whoami(live, token).json()

    assert files.status_code == 200
    assert whoami["did"] == "oauth:dcr-1"
    assert whoami["usr"] == "wlanpi"
    assert whoami["cid"] == "dcr-1"
    assert whoami["scope"] == "wlanpi"
    assert whoami["exp"] - 1_000_000 == 3600


@pytest.mark.parametrize(
    ("authorize_resource", "token_resource", "aud"),
    [
        (None, None, [CORE, MCP]),
        (None, MCP, [CORE, MCP]),
        (None, CORE, [CORE]),
        (None, "https://WLANPI-abc.local:8767/mcp/", [CORE, MCP]),
        (MCP, None, [CORE, MCP]),
        (MCP, MCP, [CORE, MCP]),
        (CORE, None, [CORE]),
        ([CORE, MCP], None, [CORE, MCP]),
    ],
)
def test_audience_follows_the_resource(live, authorize_resource, token_resource, aud):
    params = {} if authorize_resource is None else {"resource": authorize_resource}
    code = _code(live, **params)

    resp = _token(live, _form(code, resource=token_resource))

    assert resp.status_code == 200
    token = resp.json()["access_token"]
    assert _claims(token)["aud"] == aud
    # Only a token for the core audience is accepted on /api/v1.
    assert (_whoami(live, token).status_code == 200) == (CORE in aud)


def test_resource_outside_the_code_is_invalid_target(live):
    code = _code(live, resource=CORE)

    _error(_token(live, _form(code, resource=MCP)), "invalid_target")


def test_explicit_mcp_resource_token_works_through_passthrough_and_directly(live):
    """A client that sends resource=<MCP URL> (RFC 8707) gets [core, MCP].

    wlanpi-mcp forwards the token unchanged to core, so core must accept it.
    """
    code = _code(live, resource=MCP)
    token = _token(live, _form(code, resource=MCP)).json()["access_token"]

    assert _claims(token)["aud"] == [CORE, MCP]
    forwarded = live.client.get(
        "/api/v1/profiler/files", headers={"Authorization": f"Bearer {token}"}
    )
    assert forwarded.status_code == 200
    assert _whoami(live, token).status_code == 200


def test_wrong_verifier_is_invalid_grant(live):
    code = _code(live)

    _error(_token(live, _form(code, code_verifier="a" * 43)), "invalid_grant")


def test_malformed_verifier_is_invalid_request(live):
    _error(_token(live, _form(_code(live), code_verifier="short")), "invalid_request")


def test_replayed_code_revokes_the_first_grant(live):
    code = _code(live)
    first = _token(live, _form(code)).json()["access_token"]
    assert _whoami(live, first).status_code == 200

    _error(_token(live, _form(code)), "invalid_grant")

    assert _whoami(live, first).status_code == 401
    (grant,) = _query(live, select(OAuthGrant))
    assert grant.revoked is True


def test_failed_exchange_does_not_use_up_the_code(live):
    code = _code(live)

    _error(_token(live, _form(code, code_verifier="a" * 43)), "invalid_grant")

    assert _token(live, _form(code)).status_code == 200


def test_expired_code_is_invalid_grant(live, clocks):
    code = _code(live)
    clocks["boottime"] += 60

    _error(_token(live, _form(code)), "invalid_grant")


def test_code_still_valid_just_before_sixty_seconds(live, clocks):
    code = _code(live)
    clocks["boottime"] += 59

    assert _token(live, _form(code)).status_code == 200


def test_code_after_reboot_before_ntp_is_503(live, clocks):
    code = _code(live)
    clocks["boot_id"] = "boot-b"
    clocks["wall"] -= 3600

    resp = _token(live, _form(code))

    assert resp.status_code == 503
    assert resp.json() == {
        "error": "AUTH_CLOCK_NOT_SET",
        "error_description": "NTP needs set; cannot proceed",
    }
    assert resp.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"redirect_uri": "http://127.0.0.1:33418/other"}, "invalid_grant"),
        ({"redirect_uri": "http://127.0.0.1:1/callback"}, "invalid_grant"),
        ({"client_id": "dcr-2"}, "invalid_grant"),
        ({"code": "not-a-code"}, "invalid_grant"),
        ({"code": ""}, "invalid_request"),
        ({"code_verifier": None}, "invalid_request"),
        ({"redirect_uri": None}, "invalid_request"),
        ({"grant_type": None}, "invalid_request"),
        ({"grant_type": "password"}, "unsupported_grant_type"),
    ],
)
def test_request_mismatches(live, override, error):
    _error(_token(live, _form(_code(live), **override)), error)


def test_lock_wait_timeout_is_503_not_500(live, monkeypatch):
    async def _busy(*args, **kwargs):
        raise OperationalError(
            "INSERT", {}, sqlite3.OperationalError("database is locked")
        )

    monkeypatch.setattr(oauth_api_module, "exchange_token", _busy)

    resp = _token(live, {"grant_type": "authorization_code"})

    assert resp.status_code == 503
    assert resp.json()["error"] == "temporarily_unavailable"
    assert resp.headers["Retry-After"] == "1"
    assert resp.headers["Cache-Control"] == "no-store"


def test_unknown_client_is_401_invalid_client(live):
    _error(_token(live, _form(_code(live), client_id="nobody")), "invalid_client", 401)


def test_unknown_refresh_token_is_invalid_grant(live):
    # The refresh grant is tested in test_oauth_refresh_revoke.py.
    form = {"grant_type": "refresh_token", "refresh_token": "x", "client_id": "dcr-1"}

    _error(_token(live, form), "invalid_grant")


def test_json_body_is_400_not_422(live):
    resp = live.client.post(TOKEN, json=_form(_code(live)))

    _error(resp, "invalid_request")


def test_duplicated_code_parameter_is_invalid_request(live):
    code = _code(live)
    body = urlencode(_form(code)) + "&" + urlencode({"code": code})

    _error(_token(live, body), "invalid_request")
    # The code was not redeemed by the refused request.
    assert _token(live, _form(code)).status_code == 200


def test_form_content_type_with_charset_is_accepted(live):
    headers = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}

    assert _token(live, _form(_code(live)), headers=headers).status_code == 200


@pytest.mark.parametrize(
    "status",
    [
        PAMAccountResponse(active=False, password_fingerprint="fp1"),
        PAMAccountResponse(active=True, password_fingerprint="changed"),
    ],
)
def test_account_change_since_consent_is_invalid_grant(live, account, status):
    code = _code(live)
    account["status"] = status

    _error(_token(live, _form(code)), "invalid_grant")
    assert _query(live, select(OAuthGrant)) == []


def test_token_endpoint_is_limited_per_address(live):
    for _ in range(30):
        assert _token(live, {"grant_type": "password"}).status_code == 400

    resp = _token(live, {"grant_type": "password"})

    _error(resp, "temporarily_unavailable", 429)
    assert "Retry-After" in resp.headers


DAY = 86_400


def test_cleanup_revokes_an_expired_grant_so_its_client_can_be_evicted(
    live, clocks, monkeypatch
):
    monkeypatch.setattr(oauth_module, "MAX_DCR_CLIENTS", 2)
    monkeypatch.setattr(config_module.settings, "OAUTH_DCR_ENABLED", True)
    for client_id in ("dcr-1", "dcr-2"):
        code = _code(live, client_id=client_id)
        assert _token(live, _form(code, client_id=client_id)).status_code == 200
    clocks["boottime"] += 400 * DAY

    live.client.portal.call(oauth_module.cleanup_expired, live.db)

    registered = live.client.post("/oauth/register", json={"redirect_uris": [CALLBACK]})
    assert registered.status_code == 201
    assert all(grant.revoked for grant in _query(live, select(OAuthGrant)))


def test_replay_after_the_code_deadline_still_revokes_the_grant(live, clocks):
    code = _code(live)
    access = _token(live, _form(code)).json()["access_token"]
    clocks["boottime"] += 61
    _code(live)  # a new authorize purges the client's expired rows

    _error(_token(live, _form(code)), "invalid_grant")

    assert _whoami(live, access).status_code == 401
    assert _query(live, select(OAuthGrant))[0].revoked is True


def test_cleanup_deletes_a_used_code_only_after_its_grant_expires(live, clocks):
    code = _code(live)
    _token(live, _form(code))
    clocks["boottime"] += 61

    live.client.portal.call(oauth_module.cleanup_expired, live.db)
    assert len(_query(live, select(OAuthAuthorizationCode))) == 1

    clocks["boottime"] += 90 * DAY
    live.client.portal.call(oauth_module.cleanup_expired, live.db)
    assert _query(live, select(OAuthAuthorizationCode)) == []
