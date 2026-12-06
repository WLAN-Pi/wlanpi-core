"""OAuth authorization server metadata (RFC 8414) and client registration (RFC 7591)."""

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import wlanpi_core.core.config as config_module
import wlanpi_core.core.database as database_module
from wlanpi_core.asgi import app
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.oauth import (
    MAX_DCR_CLIENTS,
    MCP_CLI_CLIENT_ID,
    OAuthError,
    ensure_first_party_clients,
    register_dynamic_client,
)
from wlanpi_core.core.repositories import OAuthRepository
from wlanpi_core.core.token import BootDeadline

ISSUER = "https://wlanpi-abc.local"
METADATA = "/.well-known/oauth-authorization-server"
REGISTER = "/oauth/register"
CALLBACK = "http://localhost:33418/oauth/callback"
FOREVER = BootDeadline("boot-a", 1e12, 0.0, 1e12)


@pytest.fixture
def server(tmp_path, monkeypatch):
    """Run the asgi app with a fresh database on the TestClient's event loop."""
    monkeypatch.setattr(database_module, "DATABASE_PATH", str(tmp_path))
    monkeypatch.setattr(config_module.settings, "OAUTH_ISSUER", ISSUER)
    monkeypatch.setattr(config_module.settings, "OAUTH_DCR_ENABLED", True)
    monkeypatch.setattr(
        config_module.settings, "OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST", []
    )

    async def _open_db():
        db = DatabaseManager(
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"
        )
        await db.initialize_models()
        return db

    with TestClient(app, client=("192.0.2.7", 50000)) as client:
        db = client.portal.call(_open_db)
        monkeypatch.setattr(app.state, "db_manager", db, raising=False)
        client.db = db
        yield client
        client.portal.call(db.cleanup)


def _register(client, body=None, **kwargs):
    if body is None:
        body = {"redirect_uris": [CALLBACK], "client_name": "opencode"}
    return client.post(REGISTER, json=body, **kwargs)


def _assert_oauth_error(resp, status, error):
    assert resp.status_code == status
    assert resp.json()["error"] == error
    assert "error_description" in resp.json()
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Pragma"] == "no-cache"


def _run(client, coroutine_function):
    async def _in_session():
        async with client.db.session() as session:
            result = await coroutine_function(OAuthRepository(session))
            await session.commit()
            return result

    return client.portal.call(_in_session)


def test_metadata_lists_the_issuer_endpoints(server):
    resp = server.get(METADATA, headers={"Host": "evil.example"})

    assert resp.status_code == 200
    assert resp.json() == {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/oauth/authorize",
        "token_endpoint": f"{ISSUER}/oauth/token",
        "revocation_endpoint": f"{ISSUER}/oauth/revoke",
        "registration_endpoint": f"{ISSUER}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["wlanpi"],
        "authorization_response_iss_parameter_supported": True,
    }
    assert "evil.example" not in resp.text


def test_localhost_callback_registers_a_public_client(server):
    resp = _register(server)

    assert resp.status_code == 201
    body = resp.json()
    assert body["client_id"].startswith("dcr-")
    assert body["redirect_uris"] == [CALLBACK]
    assert body["client_name"] == "opencode"
    assert body["token_endpoint_auth_method"] == "none"
    assert body["grant_types"] == ["authorization_code", "refresh_token"]
    assert resp.headers["Cache-Control"] == "no-store"
    stored = _run(server, lambda repo: repo.get_client(body["client_id"]))
    assert stored.redirect_uris == [CALLBACK]
    assert stored.dynamic is True


def test_requested_grant_types_are_replaced_by_what_the_server_issues(server):
    body = {"redirect_uris": [CALLBACK], "grant_types": ["authorization_code"]}

    resp = _register(server, body)

    assert resp.status_code == 201
    assert resp.json()["grant_types"] == ["authorization_code", "refresh_token"]


@pytest.mark.parametrize(
    "uri",
    ["http://127.0.0.1:51234/cb", "http://[::1]:8080/callback", "http://localhost/cb"],
)
def test_any_loopback_port_is_accepted(server, uri):
    assert _register(server, {"redirect_uris": [uri]}).status_code == 201


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/cb",
        "http://evil.example/cb",
        "http://192.0.2.1/cb",
        "http://user@localhost/cb",
        "http://localhost/cb#frag",
        "http://localhost/cb#",
        "javascript:alert(1)",
        "http://localhost:99999/cb",
    ],
)
def test_other_redirect_uris_are_rejected(server, uri):
    _assert_oauth_error(
        _register(server, {"redirect_uris": [uri]}), 400, "invalid_redirect_uri"
    )


def test_allowlisted_https_origin_is_accepted(server, monkeypatch):
    monkeypatch.setattr(
        config_module.settings,
        "OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST",
        ["https://claude.ai"],
    )

    ok = _register(server, {"redirect_uris": ["https://claude.ai/api/callback"]})
    other = _register(server, {"redirect_uris": ["https://claude.ai:8443/cb"]})

    assert ok.status_code == 201
    _assert_oauth_error(other, 400, "invalid_redirect_uri")


@pytest.mark.parametrize("raw", [b"{not json", b"[]", b'"text"', b"\xff\xfe"])
def test_malformed_body_is_400_not_422(server, raw):
    resp = server.post(
        REGISTER, content=raw, headers={"Content-Type": "application/json"}
    )

    _assert_oauth_error(resp, 400, "invalid_client_metadata")


@pytest.mark.parametrize(
    "body",
    [
        {
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "client_secret_basic",
        },
        {"redirect_uris": [CALLBACK], "grant_types": ["client_credentials"]},
        {"redirect_uris": [CALLBACK], "response_types": ["token"]},
        {"redirect_uris": [CALLBACK], "scope": "admin"},
        {"redirect_uris": [CALLBACK], "client_name": "x" * 65},
        {"redirect_uris": [CALLBACK], "client_name": "<script>"},
        {"redirect_uris": [CALLBACK], "client_name": "tab\there"},
        {"redirect_uris": [CALLBACK], "client_name": 5},
    ],
)
def test_unsupported_metadata_is_rejected(server, body):
    _assert_oauth_error(_register(server, body), 400, "invalid_client_metadata")


@pytest.mark.parametrize("uris", [None, [], "http://localhost/cb", [CALLBACK] * 9])
def test_redirect_uris_must_be_a_short_list(server, uris):
    body = {} if uris is None else {"redirect_uris": uris}
    _assert_oauth_error(_register(server, body), 400, "invalid_redirect_uri")


def test_registration_disabled_is_404_and_unadvertised(server, monkeypatch):
    monkeypatch.setattr(config_module.settings, "OAUTH_DCR_ENABLED", False)

    for _ in range(11):
        assert _register(server).status_code == 404
    assert "registration_endpoint" not in server.get(METADATA).json()


def test_eleventh_registration_in_an_hour_is_429(server):
    for _ in range(10):
        assert _register(server).status_code == 201

    resp = _register(server)

    _assert_oauth_error(resp, 429, "temporarily_unavailable")
    assert 1 <= int(resp.headers["Retry-After"]) <= 3600
    other = TestClient(app, client=("192.0.2.8", 50000))
    assert _register(other).status_code == 201


async def _fill_to_cap(repo, live_grants):
    """Register MAX_DCR_CLIENTS clients, oldest first; live_grants get a grant."""
    start = datetime(2026, 1, 1)
    for index in range(MAX_DCR_CLIENTS):
        client = await repo.add_client(f"old-{index}", [CALLBACK])
        client.last_used_at = start + timedelta(minutes=index)
        if index in live_grants:
            await repo.add_grant(
                "wlanpi", client.client_id, "wlanpi", [], "fp", FOREVER
            )


def test_257th_client_evicts_the_least_recently_used_idle_one(server):
    _run(server, lambda repo: _fill_to_cap(repo, live_grants={0}))

    resp = _register(server)

    assert resp.status_code == 201
    assert _run(server, lambda repo: repo.count_dynamic_clients()) == MAX_DCR_CLIENTS
    assert _run(server, lambda repo: repo.get_client("old-0")) is not None
    assert _run(server, lambda repo: repo.get_client("old-1")) is None
    assert _run(server, lambda repo: repo.get_client("old-2")) is not None


def test_a_client_waiting_for_consent_is_not_evicted(server):
    async def _fill_with_a_pending_request(repo):
        await _fill_to_cap(repo, live_grants=[])
        await repo.add_pending_request(
            "request-1", "old-0", CALLBACK, None, "challenge", "wlanpi", [], FOREVER
        )

    _run(server, _fill_with_a_pending_request)

    resp = _register(server)

    assert resp.status_code == 201
    assert _run(server, lambda repo: repo.get_client("old-0")) is not None
    assert _run(server, lambda repo: repo.get_client("old-1")) is None


def test_pending_requests_on_every_client_do_not_block_registration(server):
    async def _fill_with_pending_requests_everywhere(repo):
        await _fill_to_cap(repo, live_grants=[])
        for index in range(MAX_DCR_CLIENTS):
            await repo.add_pending_request(
                f"request-{index}",
                f"old-{index}",
                CALLBACK,
                None,
                "challenge",
                "wlanpi",
                [],
                FOREVER,
            )

    _run(server, _fill_with_pending_requests_everywhere)

    resp = _register(server)

    assert resp.status_code == 201
    assert _run(server, lambda repo: repo.get_client("old-0")) is None
    assert _run(server, lambda repo: repo.count_dynamic_clients()) == MAX_DCR_CLIENTS


def test_concurrent_registrations_at_the_cap_do_not_overshoot(server):
    _run(server, lambda repo: _fill_to_cap(repo, live_grants=[]))
    metadata = {"redirect_uris": [CALLBACK], "client_name": "burst"}

    async def _burst():
        await asyncio.gather(
            *(register_dynamic_client(server.db, metadata) for _ in range(24))
        )

    server.portal.call(_burst)

    assert _run(server, lambda repo: repo.count_dynamic_clients()) == MAX_DCR_CLIENTS


def test_full_cap_of_clients_with_live_grants_is_429(server):
    _run(server, lambda repo: _fill_to_cap(repo, live_grants=range(MAX_DCR_CLIENTS)))

    resp = _register(server)

    _assert_oauth_error(resp, 429, "temporarily_unavailable")
    assert resp.headers["Retry-After"] == "300"


def test_first_party_client_is_preseeded_once_and_not_counted(server):
    server.portal.call(ensure_first_party_clients, server.db)
    server.portal.call(ensure_first_party_clients, server.db)

    client = _run(server, lambda repo: repo.get_client(MCP_CLI_CLIENT_ID))
    assert client.dynamic is False
    assert client.redirect_uris == ["http://127.0.0.1/callback"]
    assert _run(server, lambda repo: repo.count_dynamic_clients()) == 0


def test_invalid_client_is_always_401():
    assert OAuthError("invalid_client", "unknown client").status_code == 401
    assert OAuthError("invalid_grant", "bad code").status_code == 400


def test_unknown_path_under_oauth_gets_rfc6749_404_with_no_store(server):
    resp = server.get("/oauth/introspect")

    assert resp.status_code == 404
    assert resp.json()["error"] == "not_found"
    assert "error_description" in resp.json()
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Pragma"] == "no-cache"


def test_arbitrary_path_under_oauth_gets_rfc6749_404(server):
    resp = server.get("/oauth/xyz")

    assert resp.status_code == 404
    assert resp.json()["error"] == "not_found"
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Pragma"] == "no-cache"


def test_unknown_path_outside_oauth_keeps_default_404(server):
    resp = server.get("/nowhere")

    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}
    assert "Cache-Control" not in resp.headers
