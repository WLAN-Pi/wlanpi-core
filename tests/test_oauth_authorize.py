"""Internal authorize endpoints the WebUI calls.

The response shapes asserted here are the WebUI's contract
(wlanpi-webui feature/oauth).
"""

import sqlite3
from functools import partial
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from limits import parse
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

import wlanpi_core.api.oauth_internal_api as internal_api_module
import wlanpi_core.core.config as config_module
import wlanpi_core.core.database as database_module
import wlanpi_core.core.oauth as oauth_module
import wlanpi_core.core.token as token_module
from tests.conftest import store_oauth_grant
from wlanpi_core.api.oauth_internal_api import INTERNAL_LIMIT
from wlanpi_core.asgi import app
from wlanpi_core.core.auth import PAM_CLIENT_DEVICE_ID
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.models import (
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthPendingRequest,
)
from wlanpi_core.core.oauth import normalize_resource
from wlanpi_core.core.repositories import OAuthRepository, oauth_secret_hash
from wlanpi_core.core.token import TokenManager
from wlanpi_core.schemas.auth import PAMAccountResponse

ISSUER = "https://wlanpi-abc.local"
CORE = "https://wlanpi-abc.local:31415"
MCP = "https://wlanpi-abc.local:8767/mcp"
CALLBACK = "http://127.0.0.1:33418/callback"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
INTERNAL = "/api/v1/oauth/internal"
LOCAL = ("127.0.0.1", 50000)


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
            await repo.add_client(
                "wlanpi-mcp-cli", ["http://127.0.0.1/callback"], dynamic=False
            )
            await session.commit()
        return db

    with TestClient(app, client=LOCAL) as client:
        db = client.portal.call(_open_db)
        manager = TokenManager(SimpleNamespace(db_manager=db))
        monkeypatch.setattr(app.state, "db_manager", db, raising=False)
        monkeypatch.setattr(app.state, "token_manager", manager, raising=False)

        def mint(device_id, **kwargs):
            return client.portal.call(
                partial(manager.create_token, device_id, **kwargs)
            )

        webui = {"Authorization": f"Bearer {mint(PAM_CLIENT_DEVICE_ID)}"}
        yield SimpleNamespace(client=client, db=db, mint=mint, webui=webui)
        client.portal.call(db.cleanup)


def _params(**overrides):
    params = {
        "client_id": "dcr-1",
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "state": "xyz",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    params.update(overrides)
    return {key: value for key, value in params.items() if value is not None}


def _authorize(live, headers=None, **overrides):
    return live.client.post(
        f"{INTERNAL}/authorize",
        json=_params(**overrides),
        headers=live.webui if headers is None else headers,
    )


def _pending(live, request_id):
    return live.client.get(f"{INTERNAL}/requests/{request_id}", headers=live.webui)


def _decide(live, request_id, approve=True, username="wlanpi"):
    return live.client.post(
        f"{INTERNAL}/requests/{request_id}/decision",
        json={"username": username, "approve": approve},
        headers=live.webui,
    )


def _query(url):
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def _redirected_error(resp, error):
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == error
    assert body["redirectable"] is True
    assert body["redirect_url"].startswith(CALLBACK + "?")
    query = _query(body["redirect_url"])
    assert query["error"] == error
    assert query["state"] == "xyz"
    assert query["iss"] == ISSUER
    return body


def _page_error(resp, error="invalid_request"):
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == error
    # Contract item 2: the WebUI treats a missing redirectable as true.
    assert body["redirectable"] is False
    assert "redirect_url" not in body or body["redirect_url"] is None
    return body


def _rows(live, model):
    async def _count():
        async with live.db.session() as session:
            return (
                await session.execute(select(func.count()).select_from(model))
            ).scalar_one()

    return live.client.portal.call(_count)


# --- access ---------------------------------------------------------------


def test_non_localhost_caller_is_403(live):
    remote = TestClient(app, client=("192.0.2.7", 50000))

    resp = remote.post(f"{INTERNAL}/authorize", json=_params(), headers=live.webui)

    assert resp.status_code == 403


def test_bearer_for_another_device_is_403(live):
    other = {"Authorization": f"Bearer {live.mint('some-app')}"}

    assert _authorize(live, headers=other).status_code == 403


def test_oauth_token_with_cid_is_403_even_as_webui(live):
    live.client.portal.call(partial(store_oauth_grant, live.db, 1, "dcr-1"))
    token = live.mint(
        PAM_CLIENT_DEVICE_ID,
        audience=[CORE],
        scope="wlanpi",
        user="wlanpi",
        client_id="dcr-1",
        grant_id=1,
    )

    resp = _authorize(live, headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 403


def test_missing_credentials_are_refused(live):
    assert _authorize(live, headers={}).status_code in (401, 403)


@pytest.mark.parametrize(
    "path",
    ["/authorize", "/requests/abc", "/requests/abc/decision"],
)
def test_every_internal_route_requires_the_webui(live, path):
    other = {"Authorization": f"Bearer {live.mint('some-app')}"}
    url = f"{INTERNAL}{path}"
    if path == "/requests/abc":
        resp = live.client.get(url, headers=other)
    else:
        resp = live.client.post(url, json={}, headers=other)

    assert resp.status_code == 403


# --- contract shapes -------------------------------------------------------


def test_authorize_returns_request_id_and_is_dynamic(live):
    resp = _authorize(live)

    assert resp.status_code == 200
    body = resp.json()
    # Contract item 1: is_dynamic, not the column name dynamic.
    assert set(body) == {
        "request_id",
        "client_id",
        "client_name",
        "is_dynamic",
        "redirect_uri",
        "scope",
        "resources",
    }
    assert body["is_dynamic"] is True
    assert body["client_name"] == "opencode"
    assert body["redirect_uri"] == CALLBACK


def test_pending_request_echoes_is_dynamic_for_first_party(live):
    request_id = _authorize(
        live, client_id="wlanpi-mcp-cli", redirect_uri="http://127.0.0.1:5555/callback"
    ).json()["request_id"]

    body = _pending(live, request_id).json()

    assert body["is_dynamic"] is False
    assert "dynamic" not in body
    assert body["redirect_uri"] == "http://127.0.0.1:5555/callback"


def test_unknown_parameters_are_ignored(live):
    # Contract item 4: the WebUI posts every raw query parameter.
    resp = _authorize(live, prompt="consent", nonce="n", extra="x")

    assert resp.status_code == 200


@pytest.mark.parametrize("raw", [b"{broken", b"[]", b'"text"'])
def test_malformed_body_is_an_error_page_not_422(live, raw):
    resp = live.client.post(
        f"{INTERNAL}/authorize",
        content=raw,
        headers={**live.webui, "Content-Type": "application/json"},
    )

    _page_error(resp)


@pytest.mark.parametrize("override", [{"client_id": ["a", "b"]}, {"redirect_uri": 5}])
def test_wrong_typed_client_or_redirect_uri_is_an_error_page_not_422(live, override):
    _page_error(_authorize(live, **override))


@pytest.mark.parametrize(
    "override",
    [
        {"response_type": ["code", "code"]},
        {"code_challenge": 5},
        {"scope": ["wlanpi"]},
    ],
)
def test_wrong_typed_later_parameter_is_redirected(live, override):
    _redirected_error(_authorize(live, **override), "invalid_request")


@pytest.mark.parametrize("state", [5, ["a", "b"]])
def test_wrong_typed_state_is_redirected_without_state(live, state):
    body = _authorize(live, state=state).json()

    assert body["redirectable"] is True
    query = _query(body["redirect_url"])
    assert query["error"] == "invalid_request"
    assert "state" not in query


def test_approve_returns_redirect_url_with_code(live):
    request_id = _authorize(live).json()["request_id"]

    resp = _decide(live, request_id)

    assert resp.status_code == 200
    assert set(resp.json()) == {"redirect_url"}
    query = _query(resp.json()["redirect_url"])
    assert resp.json()["redirect_url"].startswith(CALLBACK + "?")
    assert set(query) == {"code", "state", "iss"}
    assert query["state"] == "xyz"
    assert query["iss"] == ISSUER


def test_an_empty_state_is_returned_unchanged(live):
    request_id = _authorize(live, state="").json()["request_id"]

    approved = _decide(live, request_id).json()["redirect_url"]
    refused = _authorize(live, state="", scope="other").json()["redirect_url"]

    for url in (approved, refused):
        query = parse_qs(urlsplit(url).query, keep_blank_values=True)
        assert query["state"] == [""]


def test_deny_returns_redirect_url_with_access_denied(live):
    # Contract item 3: deny is a 200 redirect_url, not an error body.
    request_id = _authorize(live).json()["request_id"]

    resp = _decide(live, request_id, approve=False)

    assert resp.status_code == 200
    assert set(resp.json()) == {"redirect_url"}
    query = _query(resp.json()["redirect_url"])
    assert query["error"] == "access_denied"
    assert query["state"] == "xyz"
    assert query["iss"] == ISSUER
    assert "code" not in query


def test_webui_api_calls_do_not_use_up_the_internal_routes(live):
    for _ in range(95):
        assert (
            live.client.get("/api/v1/auth/whoami", headers=live.webui).status_code
            == 200
        )

    assert _authorize(live).status_code == 200


def test_internal_routes_have_their_own_budget(live):
    limiter = app.state.rate_limiter
    item = parse(INTERNAL_LIMIT)
    for _ in range(item.amount):
        limiter.hit(item, "oauth_internal", "route:internal_authorize")

    assert _authorize(live).status_code == 429
    assert _pending(live, "nope").status_code == 400


def test_pending_requests_of_one_client_are_capped_oldest_first(live, monkeypatch):
    monkeypatch.setattr(oauth_module, "MAX_PENDING_PER_CLIENT", 3)
    request_ids = [_authorize(live).json()["request_id"] for _ in range(6)]

    assert _rows(live, OAuthPendingRequest) == 4
    assert _pending(live, request_ids[0]).status_code == 400
    assert _pending(live, request_ids[-1]).status_code == 200


# --- RFC 6749 4.1.2.1 validation order -------------------------------------


def test_lock_wait_timeout_is_503_not_500(live, monkeypatch):
    async def _busy(*args, **kwargs):
        raise OperationalError(
            "INSERT", {}, sqlite3.OperationalError("database is locked")
        )

    monkeypatch.setattr(internal_api_module, "create_pending_request", _busy)

    resp = _authorize(live)

    assert resp.status_code == 503
    assert resp.json()["error"] == "temporarily_unavailable"
    assert resp.json()["redirectable"] is False
    assert resp.headers["Retry-After"] == "1"


def test_unknown_client_is_not_redirected(live):
    _page_error(_authorize(live, client_id="nobody"))


@pytest.mark.parametrize(
    "uri",
    [
        "http://127.0.0.1:33418/other",
        "http://evil.example/callback",
        "http://localhost:33418/callback",
        None,
    ],
)
def test_bad_redirect_uri_is_not_redirected(live, uri):
    _page_error(_authorize(live, redirect_uri=uri))


def test_loopback_redirect_may_change_port(live):
    resp = _authorize(live, redirect_uri="http://127.0.0.1:61000/callback")

    assert resp.status_code == 200


@pytest.mark.parametrize(
    "uri",
    [
        "http://evil@127.0.0.1:5555/callback",
        "http://user:pass@127.0.0.1:5555/callback",
        "http://@127.0.0.1:5555/callback",
        "http://127.0.0.1:5555/callback#frag",
        "http://127.0.0.1:5555/callback#",
    ],
)
def test_loopback_redirect_rejects_userinfo_and_fragment(live, uri):
    _page_error(_authorize(live, redirect_uri=uri))


def test_missing_pkce_redirects_invalid_request(live):
    _redirected_error(_authorize(live, code_challenge=None), "invalid_request")


@pytest.mark.parametrize("method", ["plain", None, "s256"])
def test_only_s256_is_accepted(live, method):
    _redirected_error(_authorize(live, code_challenge_method=method), "invalid_request")


def test_malformed_challenge_redirects(live):
    _redirected_error(_authorize(live, code_challenge="short"), "invalid_request")


def test_wrong_response_type_redirects(live):
    _redirected_error(
        _authorize(live, response_type="token"), "unsupported_response_type"
    )


# --- resource and scope ------------------------------------------------------


@pytest.mark.parametrize(
    "resource",
    [
        "https://wlanpi-abc.local:8767/mcp/",
        "https://WLANPI-ABC.local:8767/mcp",
        "HTTPS://wlanpi-abc.local:8767/mcp",
    ],
)
def test_resource_variants_normalize_to_the_mcp_audience(live, resource):
    body = _authorize(live, resource=resource).json()

    # The MCP resource implies the core audience (with_implied_audiences).
    assert body["resources"] == [CORE, MCP]


@pytest.mark.parametrize(
    ("resource", "expected"),
    [
        (None, [CORE, MCP]),
        (CORE, [CORE]),
        (MCP, [CORE, MCP]),
        ([MCP, CORE], [CORE, MCP]),
    ],
    ids=["omitted", "core", "mcp", "both"],
)
def test_every_resource_shape_resolves_with_mcp_implying_core(live, resource, expected):
    params = {} if resource is None else {"resource": resource}

    assert _authorize(live, **params).json()["resources"] == expected


def test_default_port_is_dropped_when_normalizing():
    assert normalize_resource("https://Host.local:443/a/") == "https://host.local/a"
    assert normalize_resource("http://[::1]:80/") == "http://[::1]"
    assert normalize_resource("ftp://host/") is None


def test_several_resources_are_accepted(live):
    body = _authorize(live, resource=[CORE + "/", MCP]).json()

    assert body["resources"] == [CORE, MCP]


def test_omitted_resource_means_both_audiences(live):
    assert _authorize(live).json()["resources"] == [CORE, MCP]


@pytest.mark.parametrize(
    "resource", ["https://evil.example/mcp", "https://wlanpi-abc.local:8768/mcp"]
)
def test_unknown_resource_redirects_invalid_target(live, resource):
    _redirected_error(_authorize(live, resource=resource), "invalid_target")


def test_omitted_scope_is_wlanpi(live):
    assert _authorize(live).json()["scope"] == "wlanpi"
    assert _authorize(live, scope="wlanpi").json()["scope"] == "wlanpi"


@pytest.mark.parametrize("scope", ["admin", "wlanpi admin"])
def test_other_scopes_redirect_invalid_scope(live, scope):
    _redirected_error(_authorize(live, scope=scope), "invalid_scope")


# --- pending requests and codes ----------------------------------------------


def test_pending_request_is_stored_by_hash_only(live):
    request_id = _authorize(live).json()["request_id"]

    async def _get():
        async with live.db.session() as session:
            return await session.get(OAuthPendingRequest, oauth_secret_hash(request_id))

    assert live.client.portal.call(_get) is not None
    assert _rows(live, OAuthPendingRequest) == 1


def test_pending_request_expires_after_ten_minutes_on_this_boot(live, clocks):
    request_id = _authorize(live).json()["request_id"]
    clocks["wall"] -= 10_000  # a wall clock jump does not matter on this boot

    clocks["boottime"] += 599
    assert _pending(live, request_id).status_code == 200
    clocks["boottime"] += 1
    _page_error(_pending(live, request_id))
    _page_error(_decide(live, request_id))


def test_pending_request_after_reboot_uses_the_wall_clock(live, clocks):
    request_id = _authorize(live).json()["request_id"]
    clocks["boot_id"] = "boot-b"
    clocks["boottime"] = 5.0

    clocks["wall"] += 599
    assert _pending(live, request_id).status_code == 200
    clocks["wall"] += 1
    _page_error(_pending(live, request_id))


def test_pending_request_before_ntp_after_reboot_is_503(live, clocks):
    request_id = _authorize(live).json()["request_id"]
    clocks["boot_id"] = "boot-b"
    clocks["wall"] -= 3600

    resp = _pending(live, request_id)

    assert resp.status_code == 503
    assert resp.json()["error"] == "AUTH_CLOCK_NOT_SET"


def test_request_id_works_once(live):
    request_id = _authorize(live).json()["request_id"]

    assert _decide(live, request_id).status_code == 200
    _page_error(_decide(live, request_id))
    _page_error(_decide(live, request_id, approve=False))
    _page_error(_pending(live, request_id))


def test_unknown_request_id_is_an_error_page(live):
    _page_error(_pending(live, "does-not-exist"))
    _page_error(_decide(live, "does-not-exist"))


@pytest.mark.parametrize(
    "status",
    [
        PAMAccountResponse(active=False, password_fingerprint="fp1"),
        PAMAccountResponse(active=False, password_fingerprint=None),
    ],
)
def test_inactive_or_non_sudo_account_gets_access_denied(live, account, status):
    account["status"] = status
    request_id = _authorize(live).json()["request_id"]

    resp = _decide(live, request_id)

    assert resp.status_code == 200
    query = _query(resp.json()["redirect_url"])
    assert query["error"] == "access_denied"
    assert query["iss"] == ISSUER
    assert _rows(live, OAuthAuthorizationCode) == 0


def test_code_is_hashed_and_bound_to_the_request(live, clocks):
    request_id = _authorize(live, resource=MCP).json()["request_id"]
    code = _query(_decide(live, request_id).json()["redirect_url"])["code"]

    async def _load():
        async with live.db.session() as session:
            row = await session.get(OAuthAuthorizationCode, oauth_secret_hash(code))
            client = await session.get(OAuthClient, "dcr-1")
            return row, client

    row, client = live.client.portal.call(_load)
    assert row.code_hash != code
    assert row.client_id == "dcr-1"
    assert row.redirect_uri == CALLBACK
    assert row.code_challenge == CHALLENGE
    assert row.resources == [CORE, MCP]
    assert row.username == "wlanpi"
    assert row.password_fingerprint == "fp1"
    assert row.boot_id == "boot-a"
    assert row.boottime_deadline == clocks["boottime"] + 60
    assert client.last_used_at is not None


def test_every_redirected_response_carries_the_metadata_issuer(live):
    """RFC 9207 section 2.3: iss equals the metadata issuer, success or error."""
    metadata = live.client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["authorization_response_iss_parameter_supported"] is True

    approved = _decide(live, _authorize(live).json()["request_id"])
    denied = _decide(live, _authorize(live).json()["request_id"], approve=False)
    invalid = _authorize(live, response_type="token").json()

    for url in (
        approved.json()["redirect_url"],
        denied.json()["redirect_url"],
        invalid["redirect_url"],
    ):
        assert _query(url)["iss"] == metadata["issuer"]
