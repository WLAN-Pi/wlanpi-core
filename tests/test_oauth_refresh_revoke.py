"""Refresh rotation, revocation, revocation hooks and cleanup."""

import base64
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import wlanpi_core.core.config as config_module
import wlanpi_core.core.database as database_module
import wlanpi_core.core.oauth as oauth_module
import wlanpi_core.core.token as token_module
from wlanpi_core.asgi import app
from wlanpi_core.core.auth import PAM_CLIENT_DEVICE_ID
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.models import (
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthGrant,
    OAuthPendingRequest,
    OAuthRefreshToken,
)
from wlanpi_core.core.oauth import cleanup_expired
from wlanpi_core.core.repositories import OAuthRepository, oauth_secret_hash
from wlanpi_core.core.token import TokenManager
from wlanpi_core.schemas.auth import PAMAccountResponse

ISSUER = "https://wlanpi-abc.local"
CORE = "https://wlanpi-abc.local:31415"
MCP = "https://wlanpi-abc.local:8767/mcp"
CALLBACK = "http://127.0.0.1:33418/callback"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
INTERNAL = "/api/v1/oauth/internal"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
DAY = 24 * 3600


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
    for name, value in (
        ("OAUTH_ISSUER", ISSUER),
        ("OAUTH_CORE_AUDIENCE", CORE),
        ("OAUTH_MCP_RESOURCE", MCP),
    ):
        monkeypatch.setattr(config_module.settings, name, value)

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
            client=client,
            db=db,
            webui={"Authorization": f"Bearer {webui}"},
            mint=lambda: client.portal.call(
                partial(manager.create_token, PAM_CLIENT_DEVICE_ID)
            ),
        )
        client.portal.call(db.cleanup)


def _authorize(live, client_id="dcr-1"):
    query = {
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "state": "s",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    resp = live.client.post(f"{INTERNAL}/authorize", json=query, headers=live.webui)
    return resp.json()["request_id"]


def _code(live, client_id="dcr-1"):
    request_id = _authorize(live, client_id)
    decision = live.client.post(
        f"{INTERNAL}/requests/{request_id}/decision",
        json={"username": "wlanpi", "approve": True},
        headers=live.webui,
    )
    return parse_qs(urlsplit(decision.json()["redirect_url"]).query)["code"][0]


def _post(live, path, form):
    body = form if isinstance(form, str) else urlencode(form)
    return live.client.post(path, content=body, headers=FORM)


def _login(live, client_id="dcr-1"):
    """Return the token response for a fresh grant."""
    form = {
        "grant_type": "authorization_code",
        "code": _code(live, client_id),
        "redirect_uri": CALLBACK,
        "client_id": client_id,
        "code_verifier": VERIFIER,
    }
    resp = _post(live, "/oauth/token", form)
    assert resp.status_code == 200
    return resp.json()


def _refresh(live, refresh_token, client_id="dcr-1", **extra):
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        **extra,
    }
    return _post(live, "/oauth/token", form)


def _revoke(live, token, client_id="dcr-1", **extra):
    return _post(
        live, "/oauth/revoke", {"token": token, "client_id": client_id, **extra}
    )


def _api(live, access_token):
    """Status of a real authenticated /api/v1 call."""
    headers = {"Authorization": f"Bearer {access_token}"}
    return live.client.get("/api/v1/auth/whoami", headers=headers).status_code


def _error(resp, error, status=400):
    assert resp.status_code == status
    assert resp.json()["error"] == error
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Pragma"] == "no-cache"


def _rows(live, model):
    async def _run():
        async with live.db.session() as session:
            return list((await session.execute(select(model))).scalars())

    return live.client.portal.call(_run)


def _grant_revoked(live):
    (grant,) = _rows(live, OAuthGrant)
    return grant.revoked


# --- rotation and reuse --------------------------------------------------------


def test_refresh_rotates_the_refresh_token(live, clocks):
    first = _login(live)

    resp = _refresh(live, first["refresh_token"])

    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"
    second = resp.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["expires_in"] == 3600
    assert _api(live, second["access_token"]) == 200
    rows = {row.token_hash: row for row in _rows(live, OAuthRefreshToken)}
    old = rows[oauth_secret_hash(first["refresh_token"])]
    new = rows[oauth_secret_hash(second["refresh_token"])]
    assert old.rotated_at is not None
    assert new.rotated_at is None
    assert new.boottime_deadline == clocks["boottime"] + 30 * DAY
    assert _refresh(live, second["refresh_token"]).status_code == 200


def test_reusing_a_rotated_refresh_token_revokes_the_family(live):
    first = _login(live)
    second = _refresh(live, first["refresh_token"]).json()

    _error(_refresh(live, first["refresh_token"]), "invalid_grant")

    assert _grant_revoked(live)
    assert _api(live, first["access_token"]) == 401
    assert _api(live, second["access_token"]) == 401
    _error(_refresh(live, second["refresh_token"]), "invalid_grant")


def test_refresh_for_another_client_is_refused_without_revoking(live):
    tokens = _login(live)

    _error(_refresh(live, tokens["refresh_token"], client_id="dcr-2"), "invalid_grant")

    assert not _grant_revoked(live)
    assert _refresh(live, tokens["refresh_token"]).status_code == 200


def test_refresh_resource_and_scope_stay_within_the_grant(live):
    tokens = _login(live)

    narrowed = _refresh(live, tokens["refresh_token"], resource=MCP)
    assert narrowed.status_code == 200
    refresh = narrowed.json()["refresh_token"]
    _error(_refresh(live, refresh, scope="admin"), "invalid_scope")
    _error(
        _refresh(live, refresh, resource="https://evil.example/mcp"), "invalid_target"
    )
    assert _refresh(live, refresh, scope="wlanpi").status_code == 200


def _aud(access_token):
    """Read the aud claim without verifying it."""
    payload = access_token.split(".")[1]
    padded = payload + "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))["aud"]


@pytest.mark.parametrize(
    ("resource", "aud"),
    [(None, [CORE, MCP]), (MCP, [CORE, MCP]), (CORE, [CORE])],
    ids=["omitted", "mcp", "core"],
)
def test_refresh_keeps_mcp_implying_core(live, resource, aud):
    tokens = _login(live)

    extra = {} if resource is None else {"resource": resource}
    refreshed = _refresh(live, tokens["refresh_token"], **extra)

    assert refreshed.status_code == 200
    access = refreshed.json()["access_token"]
    assert _aud(access) == aud
    # Every shape carries core, so the MCP server can forward it to core.
    assert _api(live, access) == 200


def test_unknown_client_on_refresh_is_invalid_client(live):
    tokens = _login(live)

    _error(
        _refresh(live, tokens["refresh_token"], client_id="nobody"),
        "invalid_client",
        401,
    )


# --- deadlines and the clock ---------------------------------------------------


def test_refresh_token_expires_after_thirty_days(live, clocks):
    tokens = _login(live)
    clocks["boottime"] += 30 * DAY

    _error(_refresh(live, tokens["refresh_token"]), "invalid_grant")


def test_grant_expires_after_ninety_days_despite_rotation(live, clocks):
    refresh = _login(live)["refresh_token"]
    for _ in range(3):
        clocks["boottime"] += 29 * DAY
        resp = _refresh(live, refresh)
        assert resp.status_code == 200
        refresh = resp.json()["refresh_token"]
    clocks["boottime"] += 3 * DAY

    _error(_refresh(live, refresh), "invalid_grant")


def test_reboot_with_clock_unset_is_503_and_revokes_nothing(live, clocks):
    tokens = _login(live)
    clocks["boot_id"] = "boot-b"
    clocks["boottime"] = 5.0
    clocks["wall"] -= 3600

    resp = _refresh(live, tokens["refresh_token"])

    assert resp.status_code == 503
    assert resp.json()["error"] == "AUTH_CLOCK_NOT_SET"
    assert not _grant_revoked(live)
    (row, *_) = _rows(live, OAuthRefreshToken)
    assert row.rotated_at is None
    clocks["wall"] += 3600 + 60
    assert _refresh(live, tokens["refresh_token"]).status_code == 200


# --- account changes ------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        # Removed from sudo, or locked/expired: _account_status reports inactive.
        PAMAccountResponse(active=False, password_fingerprint="fp1"),
        PAMAccountResponse(active=False, password_fingerprint=None),
        # Password changed over SSH.
        PAMAccountResponse(active=True, password_fingerprint="fp2"),
    ],
    ids=["sudo-removed-or-locked", "missing", "password-changed"],
)
def test_account_change_revokes_on_next_refresh(live, account, status):
    tokens = _login(live)
    account["status"] = status

    _error(_refresh(live, tokens["refresh_token"]), "invalid_grant")

    assert _grant_revoked(live)
    assert _api(live, tokens["access_token"]) == 401
    account["status"] = PAMAccountResponse(active=True, password_fingerprint="fp1")
    _error(_refresh(live, tokens["refresh_token"]), "invalid_grant")


@pytest.mark.parametrize(
    "status",
    [
        PAMAccountResponse(active=False, password_fingerprint="fp1"),
        PAMAccountResponse(active=False, password_fingerprint=None),
        PAMAccountResponse(active=True, password_fingerprint="fp2"),
    ],
    ids=["sudo-removed-or-locked", "missing", "password-changed"],
)
def test_account_change_ends_the_access_token_without_a_refresh(
    live, account, status, monkeypatch
):
    tokens = _login(live)
    assert _api(live, tokens["access_token"]) == 200
    account["status"] = status

    # Within the cache lifetime the last account check still stands.
    assert _api(live, tokens["access_token"]) == 200
    monkeypatch.setattr(oauth_module, "ACCOUNT_CHECK_TTL_S", 0)

    assert _api(live, tokens["access_token"]) == 401
    assert _grant_revoked(live)
    _error(_refresh(live, tokens["refresh_token"]), "invalid_grant")


def test_sign_in_right_after_a_password_change_keeps_its_new_grant(live, account):
    old = _login(live)
    assert _api(live, old["access_token"]) == 200  # caches the fp1 account check
    account["status"] = PAMAccountResponse(active=True, password_fingerprint="fp2")

    new = _login(live)

    assert _api(live, new["access_token"]) == 200
    assert _refresh(live, new["refresh_token"]).status_code == 200
    # That check re-read the account, so the old grant now fails too.
    assert _api(live, old["access_token"]) == 401


def test_webui_password_change_revokes_grants_immediately(live):
    mine = _login(live)
    with (
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._pam_authenticate",
            side_effect=[12, 0],
        ),
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._pam_change_password",
            return_value=0,
        ),
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._is_administrator",
            return_value=True,
        ),
    ):
        resp = live.client.post(
            "/api/v1/auth/pam/change",
            json={
                "username": "wlanpi",
                "current_password": "old-password",
                "new_password": "new-password",
            },
            headers=live.webui,
        )

    assert resp.json()["status"] == "success"
    assert _grant_revoked(live)
    assert _api(live, mine["access_token"]) == 401
    _error(_refresh(live, mine["refresh_token"]), "invalid_grant")


def test_password_change_leaves_other_users_grants(live):
    _login(live)

    async def _revoke_other():
        return await oauth_module.revoke_user_grants(live.db, "someone-else")

    assert live.client.portal.call(_revoke_other) == 0
    assert not _grant_revoked(live)


# --- /oauth/revoke --------------------------------------------------------------


def test_revoking_a_refresh_token_kills_its_access_token(live):
    tokens = _login(live)
    assert _api(live, tokens["access_token"]) == 200

    resp = _revoke(live, tokens["refresh_token"], token_type_hint="refresh_token")

    assert resp.status_code == 200
    assert resp.content == b""
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Pragma"] == "no-cache"
    assert _api(live, tokens["access_token"]) == 401
    _error(_refresh(live, tokens["refresh_token"]), "invalid_grant")


def test_revoking_an_access_token_kills_only_that_token(live):
    first = _login(live)
    second = _refresh(live, first["refresh_token"]).json()

    assert _revoke(live, first["access_token"]).status_code == 200

    assert _api(live, first["access_token"]) == 401
    assert _api(live, second["access_token"]) == 200
    assert not _grant_revoked(live)
    assert _refresh(live, second["refresh_token"]).status_code == 200


def test_revoke_with_another_client_id_changes_nothing(live):
    tokens = _login(live)

    assert _revoke(live, tokens["refresh_token"], client_id="dcr-2").status_code == 200
    assert _revoke(live, tokens["access_token"], client_id="dcr-2").status_code == 200

    assert not _grant_revoked(live)
    assert _api(live, tokens["access_token"]) == 200


def test_revoke_unknown_or_legacy_token_is_200_and_harmless(live):
    assert _revoke(live, "not-a-token").status_code == 200

    assert _revoke(live, live.webui["Authorization"][7:]).status_code == 200
    assert _api(live, live.webui["Authorization"][7:]) == 200


def test_revoke_twice_is_still_200(live):
    tokens = _login(live)

    assert _revoke(live, tokens["refresh_token"]).status_code == 200
    assert _revoke(live, tokens["refresh_token"]).status_code == 200


@pytest.mark.parametrize(
    "body",
    ["token=a&token=b&client_id=dcr-1", "client_id=dcr-1", "token=a", ""],
    ids=["duplicate", "missing-token", "missing-client", "empty"],
)
def test_malformed_revoke_is_invalid_request(live, body):
    _error(_post(live, "/oauth/revoke", body), "invalid_request")


def test_revoke_without_client_id_leaves_the_grant(live):
    tokens = _login(live)

    _error(
        _post(live, "/oauth/revoke", {"token": tokens["refresh_token"]}),
        "invalid_request",
    )

    assert not _grant_revoked(live)
    assert _api(live, tokens["access_token"]) == 200


def test_revoke_by_an_unregistered_client_is_invalid_client(live):
    tokens = _login(live)

    resp = _revoke(live, tokens["refresh_token"], client_id="nobody")

    assert resp.status_code == 401
    assert resp.json()["error"] == "invalid_client"
    assert not _grant_revoked(live)


def test_revoke_json_body_is_400_not_422(live):
    resp = live.client.post("/oauth/revoke", json={"token": "x"})

    _error(resp, "invalid_request")


# --- cleanup --------------------------------------------------------------------


def _set_last_used(live, client_id, when):
    async def _run():
        async with live.db.session() as session:
            client = await session.get(OAuthClient, client_id)
            client.last_used_at = when
            await session.commit()

    live.client.portal.call(_run)


def test_cleanup_deletes_expired_rows_and_keeps_live_ones(live, clocks):
    # Expired: a pending request, a code and refresh tokens from long ago, on
    # dcr-2, so the lazy cleanup of dcr-1's writes below does not reach them.
    _authorize(live, "dcr-2")
    old_code = _code(live, "dcr-2")
    old = _login(live, "dcr-2")
    _refresh(live, old["refresh_token"], client_id="dcr-2")
    clocks["boottime"] += 31 * DAY
    # The WebUI's own 7-day token expired too; it would mint another.
    live.webui = {"Authorization": f"Bearer {live.mint()}"}
    # Live: made now.
    _authorize(live)
    _code(live)
    fresh = _login(live)

    counts = live.client.portal.call(cleanup_expired, live.db)

    assert counts["pending"] == 1
    assert counts["codes"] == 1
    assert counts["refresh"] == 2
    assert [row.client_id for row in _rows(live, OAuthPendingRequest)] == ["dcr-1"]
    hashes = {row.code_hash for row in _rows(live, OAuthAuthorizationCode)}
    assert oauth_secret_hash(old_code) not in hashes
    refresh = {row.token_hash for row in _rows(live, OAuthRefreshToken)}
    assert refresh == {oauth_secret_hash(fresh["refresh_token"])}
    assert _refresh(live, fresh["refresh_token"]).status_code == 200


def test_cleanup_keeps_rows_while_the_clock_is_unset(live, clocks):
    _authorize(live)
    clocks["boot_id"] = "boot-b"
    clocks["wall"] -= 3600

    counts = live.client.portal.call(cleanup_expired, live.db)

    assert counts["pending"] == 0
    assert len(_rows(live, OAuthPendingRequest)) == 1


def test_cleanup_deletes_dcr_clients_idle_thirty_days_without_live_grants(live):
    long_ago = datetime.now(UTC) - timedelta(days=31)
    _login(live, "dcr-2")
    _set_last_used(live, "dcr-1", long_ago)  # idle, no grant
    _set_last_used(live, "dcr-2", long_ago)  # idle, but a live grant

    async def _add_old_first_party():
        async with live.db.session() as session:
            repo = OAuthRepository(session)
            client = await repo.add_client("wlanpi-mcp-cli", [CALLBACK], dynamic=False)
            client.last_used_at = long_ago
            await session.commit()

    live.client.portal.call(_add_old_first_party)

    counts = live.client.portal.call(cleanup_expired, live.db)

    assert counts["clients"] == 1
    remaining = {client.client_id for client in _rows(live, OAuthClient)}
    assert remaining == {"dcr-2", "wlanpi-mcp-cli"}


def test_cleanup_deletes_idle_client_with_only_revoked_grants(live):
    tokens = _login(live)
    _revoke(live, tokens["refresh_token"])
    _set_last_used(live, "dcr-1", datetime.now(UTC) - timedelta(days=31))

    live.client.portal.call(cleanup_expired, live.db)

    assert "dcr-1" not in {client.client_id for client in _rows(live, OAuthClient)}
    assert _rows(live, OAuthGrant) == []
    assert _rows(live, OAuthRefreshToken) == []


def test_new_authorize_lazily_deletes_the_clients_expired_rows(live, clocks):
    _authorize(live)
    _authorize(live, "dcr-2")
    _code(live)
    clocks["boottime"] += 601

    _authorize(live)

    pending = _rows(live, OAuthPendingRequest)
    assert sorted(row.client_id for row in pending) == ["dcr-1", "dcr-2"]
    assert _rows(live, OAuthAuthorizationCode) == []


def test_decision_lazily_deletes_the_clients_expired_codes(live, clocks):
    _code(live)
    request_id = _authorize(live)
    clocks["boottime"] += 61

    live.client.post(
        f"{INTERNAL}/requests/{request_id}/decision",
        json={"username": "wlanpi", "approve": True},
        headers=live.webui,
    )

    assert len(_rows(live, OAuthAuthorizationCode)) == 1
