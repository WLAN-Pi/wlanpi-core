"""OAuth claims on core tokens, audience enforcement, and the OAuth settings."""

import logging
import os
import sqlite3
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError
from starlette.websockets import WebSocketDisconnect

import wlanpi_core.core.config as config_module
import wlanpi_core.core.database as database_module
import wlanpi_core.core.token as token_module
from tests.conftest import store_oauth_grant
from wlanpi_core.api.api_v1.endpoints.streaming_api import WS_AUTH_CLOSE_CODE
from wlanpi_core.asgi import app
from wlanpi_core.core.config import Settings
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.models import OAuthGrant, SigningKey, Token
from wlanpi_core.core.repositories import hash_token
from wlanpi_core.core.token import AUTH_CLOCK_NOT_SET, BootDeadline, TokenManager

CORE = "https://wlanpi-abc.local:31415"
MCP = "https://wlanpi-abc.local:8767/mcp"
LEGACY_CLAIMS = {"sub", "iss", "did", "exp", "iat", "kid", "jti", "bid", "bexp"}
USB = "/api/v1/utils/usb"
WS_PATH = "/api/v1/streaming/capture"


@pytest.fixture(autouse=True)
def _clocks_and_audience(monkeypatch):
    monkeypatch.setattr(token_module, "current_boot_id", lambda: "boot-a")
    monkeypatch.setattr(token_module, "current_boottime", lambda: 1_000.0)
    monkeypatch.setattr(token_module, "current_wall_time", lambda: 1_000_000.0)
    monkeypatch.setattr(token_module.system_service, "get_hostname", lambda: "wlanpi")
    monkeypatch.setattr(token_module.settings, "OAUTH_CORE_AUDIENCE", CORE)


def _oauth_token_kwargs(audience=(CORE, MCP), client_id="client-1"):
    return {
        "audience": list(audience),
        "scope": "wlanpi",
        "user": "wlanpi",
        "client_id": client_id,
        "grant_id": 7,
    }


@pytest_asyncio.fixture
async def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(database_module, "DATABASE_PATH", str(tmp_path))
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    await db.initialize_models()
    await store_oauth_grant(db, 7)
    yield TokenManager(SimpleNamespace(db_manager=db))
    await db.cleanup()


async def _claims(manager, token):
    return (await manager.verify_token(token)).payload


@pytest.mark.asyncio
async def test_legacy_token_carries_exactly_the_legacy_claims(manager):
    """getjwt and every existing caller mint the same tokens as before OAuth."""
    token = await manager.create_token("legacy")
    result = await manager.verify_token(token)

    assert result.is_valid
    assert set(result.payload) == LEGACY_CLAIMS
    assert result.audience is None
    assert result.client_id is None
    assert result.user is None


@pytest.mark.asyncio
async def test_oauth_claims_are_issued_and_exposed(manager):
    token = await manager.create_token("oauth:client-1", **_oauth_token_kwargs())
    result = await manager.verify_token(token)

    assert result.is_valid
    assert result.audience == [CORE, MCP]
    assert result.scope == "wlanpi"
    assert result.user == "wlanpi"
    assert result.client_id == "client-1"
    assert result.grant_id == 7
    assert result.device_id == "oauth:client-1"


@pytest.mark.asyncio
async def test_access_token_stops_verifying_when_its_grant_expires(manager):
    token = await manager.create_token("oauth:client-1", **_oauth_token_kwargs())
    assert (await manager.verify_token(token)).is_valid

    async with manager.app_state.db_manager.session() as session:
        grant = await session.get(OAuthGrant, 7)
        grant.set_deadline(BootDeadline("boot-a", 0.0, 0.0, 1.0))
        await session.commit()

    assert not (await manager.verify_token(token)).is_valid


@pytest.mark.asyncio
async def test_verifying_an_oauth_token_only_reads_the_database(manager):
    """The per-use account check must not add a write to every request."""
    token = await manager.create_token("oauth:client-1", **_oauth_token_kwargs())
    statements = []
    engine = manager.app_state.db_manager._engine.sync_engine
    event.listen(
        engine,
        "before_cursor_execute",
        lambda conn, cursor, statement, *rest: statements.append(statement),
    )

    for _ in range(3):
        assert (await manager.verify_token(token)).is_valid

    assert statements
    assert all(statement.lstrip().startswith("SELECT") for statement in statements)


@pytest.mark.asyncio
async def test_token_without_core_audience_is_refused_permanently(manager):
    token = await manager.create_token(
        "oauth:client-1", **_oauth_token_kwargs(audience=[MCP])
    )
    result = await manager.verify_token(token)

    assert not result.is_valid
    assert result.error == "Invalid audience"
    assert result.error != AUTH_CLOCK_NOT_SET


async def _with_aud(manager, aud):
    """Re-sign the only stored token with aud replaced, as a malformed issuer would."""
    token = await manager.create_token("oauth:client-1")
    async with manager.app_state.db_manager.session() as session:
        row = (await session.execute(select(Token))).scalar_one()
        key = (await session.get(SigningKey, row.key_id)).key
        payload = dict(token_module.jwt.decode(token, key))
        payload["aud"] = aud
        replacement = token_module.jwt.encode(
            {"alg": "HS256", "kid": str(row.key_id)}, payload, key
        ).decode()
        # tokens stores only the hash.
        row.token_hash = hash_token(replacement)
        await session.commit()
        return replacement


@pytest.mark.asyncio
async def test_single_string_audience_is_accepted(manager):
    token = await _with_aud(manager, CORE)

    assert (await manager.verify_token(token)).audience == [CORE]


@pytest.mark.asyncio
@pytest.mark.parametrize("aud", [7, [CORE, 7], {"a": CORE}])
async def test_malformed_audience_is_refused(manager, aud):
    result = await manager.verify_token(await _with_aud(manager, aud))

    assert not result.is_valid
    assert result.error == "Invalid aud claim"


@pytest.fixture
def live(tmp_path, monkeypatch):
    """Run the asgi app with a real TokenManager on the TestClient's event loop."""
    monkeypatch.setattr(database_module, "DATABASE_PATH", str(tmp_path))

    async def _open_db():
        db = DatabaseManager(
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"
        )
        await db.initialize_models()
        await store_oauth_grant(db, 7)
        return db

    with (
        patch(
            "wlanpi_core.api.api_v1.endpoints.utils_api.utils_service.show_usb",
            AsyncMock(return_value={"interfaces": []}),
        ),
        TestClient(app, client=("127.0.0.1", 50000)) as client,
    ):
        db = client.portal.call(_open_db)
        manager = TokenManager(SimpleNamespace(db_manager=db))
        monkeypatch.setattr(app.state, "token_manager", manager, raising=False)

        def mint(device_id, **kwargs):
            return client.portal.call(
                partial(manager.create_token, device_id, **kwargs)
            )

        async def _count_tokens():
            async with db.session() as session:
                return (
                    await session.execute(select(func.count(Token.id)))
                ).scalar_one()

        yield SimpleNamespace(
            client=client, mint=mint, count=lambda: client.portal.call(_count_tokens)
        )
        client.portal.call(db.cleanup)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({}, 200),
        (_oauth_token_kwargs(), 200),
        (_oauth_token_kwargs(audience=[CORE]), 200),
        (_oauth_token_kwargs(audience=[MCP]), 401),
    ],
)
def test_rest_api_enforces_audience(live, kwargs, status):
    token = live.mint("device-a", **kwargs)

    assert live.client.get(USB, headers=_bearer(token)).status_code == status


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [({}, "AUTH_OK"), (_oauth_token_kwargs(audience=[MCP]), "AUTH_FAILED")],
)
def test_capture_websocket_enforces_audience(live, kwargs, code):
    token = live.mint("device-a", **kwargs)

    with live.client.websocket_connect(WS_PATH) as websocket:
        websocket.send_json({"command": "auth", "token": token})
        assert websocket.receive_json()["code"] == code
        if code == "AUTH_FAILED":
            with pytest.raises(WebSocketDisconnect) as exc:
                websocket.receive_json()
            assert exc.value.code == WS_AUTH_CLOSE_CODE


def test_api_call_during_a_database_lock_timeout_is_503(live, monkeypatch):
    token = live.mint("device-a")

    async def _busy(*args, **kwargs):
        raise OperationalError(
            "SELECT", {}, sqlite3.OperationalError("database is locked")
        )

    monkeypatch.setattr(app.state.token_manager, "verify_token", _busy)

    resp = live.client.get(USB, headers=_bearer(token))

    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "1"


def test_oauth_token_cannot_mint_a_legacy_token(live):
    token = live.mint("oauth:client-1", **_oauth_token_kwargs())
    before = live.count()

    resp = live.client.post(
        "/api/v1/auth/token",
        json={"device_id": "oauth:client-1"},
        headers=_bearer(token),
    )

    assert resp.status_code == 403
    assert live.count() == before


def test_legacy_bearer_can_still_rotate_its_token(live):
    token = live.mint("device-a")

    resp = live.client.post(
        "/api/v1/auth/token", json={"device_id": "device-a"}, headers=_bearer(token)
    )

    assert resp.status_code == 200


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v1/auth/pam", {"username": "wlanpi", "password": "x"}),
        (
            "/api/v1/auth/pam/change",
            {"username": "wlanpi", "current_password": "a", "new_password": "b"},
        ),
        ("/api/v1/auth/pam/account", {"username": "wlanpi"}),
    ],
)
def test_oauth_token_is_refused_on_pam_routes(live, path, body):
    """Even with the reserved device id, a token carrying cid is refused."""
    token = live.mint("wlanpi-webui", **_oauth_token_kwargs())

    assert live.client.post(path, json=body, headers=_bearer(token)).status_code == 403


def _settings(**env):
    return Settings(_env_file=None, **env)


def test_oauth_urls_derive_from_the_eth0_mac(tmp_path, monkeypatch):
    monkeypatch.delenv("WLANPI_ETH0_MAC", raising=False)
    address = tmp_path / "address"
    address.write_text("DC:A6:32:AB:C9:BE\n")
    monkeypatch.setattr(config_module, "ETH0_ADDRESS", address)
    monkeypatch.setattr(config_module.socket, "gethostname", lambda: "renamed")

    settings = _settings()

    assert settings.OAUTH_ISSUER == "https://wlanpi-9be.local"
    assert settings.OAUTH_CORE_AUDIENCE == "https://wlanpi-9be.local:31415"
    assert settings.OAUTH_MCP_RESOURCE == "https://wlanpi-9be.local:8767/mcp"


def test_oauth_urls_fall_back_to_the_hostname_without_eth0(tmp_path, monkeypatch):
    monkeypatch.delenv("WLANPI_ETH0_MAC", raising=False)
    monkeypatch.setattr(config_module, "ETH0_ADDRESS", tmp_path / "missing")
    monkeypatch.setattr(config_module.socket, "gethostname", lambda: "WLANPI-Lab")

    settings = _settings()

    assert settings.OAUTH_ISSUER == "https://wlanpi-lab.local"
    assert settings.OAUTH_CORE_AUDIENCE == "https://wlanpi-lab.local:31415"


def test_eth0_mac_test_hook_matches_the_cert_script(tmp_path, monkeypatch):
    """WLANPI_ETH0_MAC overrides the file, as in wlanpi-generate-certs.sh."""
    monkeypatch.setattr(config_module, "ETH0_ADDRESS", tmp_path / "missing")
    monkeypatch.setenv("WLANPI_ETH0_MAC", "aa:bb:cc:dd:ee:12")

    assert config_module.expected_hostname() == "wlanpi-e12"
    assert _settings().OAUTH_ISSUER == "https://wlanpi-e12.local"


def test_oauth_urls_can_be_overridden_in_the_config_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "ETH0_ADDRESS", tmp_path / "missing")
    monkeypatch.setattr(config_module.socket, "gethostname", lambda: "wlanpi-abc")
    env_file = tmp_path / "config.env"
    env_file.write_text("OAUTH_ISSUER=https://pi.example\nUNRELATED=1\n")

    settings = Settings(_env_file=str(env_file))

    assert settings.OAUTH_ISSUER == "https://pi.example"
    assert settings.OAUTH_CORE_AUDIENCE == "https://pi.example:31415"
    assert settings.OAUTH_MCP_RESOURCE == "https://pi.example:8767/mcp"


def test_audiences_follow_an_ipv6_issuer(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "ETH0_ADDRESS", tmp_path / "missing")

    settings = _settings(OAUTH_ISSUER="https://[fd00::1]")

    assert settings.OAUTH_CORE_AUDIENCE == "https://[fd00::1]:31415"


def test_environment_overrides_the_derived_audience(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "ETH0_ADDRESS", tmp_path / "missing")
    monkeypatch.setenv("OAUTH_CORE_AUDIENCE", "https://core.example:31415")

    assert _settings().OAUTH_CORE_AUDIENCE == "https://core.example:31415"


def test_unreadable_config_env_warns_once_and_continues(tmp_path, monkeypatch, caplog):
    """A root-owned config.env must not stop a process that cannot read it."""
    if os.geteuid() == 0:
        pytest.skip("root reads any file; PermissionError cannot be provoked")
    monkeypatch.delenv("WLANPI_ETH0_MAC", raising=False)
    monkeypatch.setattr(config_module, "ETH0_ADDRESS", tmp_path / "missing")
    monkeypatch.setattr(config_module.socket, "gethostname", lambda: "wlanpi-lab")
    monkeypatch.setattr(config_module, "_warned_unreadable_config_env", False)
    env_file = tmp_path / "config.env"
    env_file.write_text("OAUTH_ISSUER=https://from-file.example\n")
    env_file.chmod(0)
    monkeypatch.setitem(Settings.model_config, "env_file", str(env_file))

    with caplog.at_level(logging.WARNING, logger="wlanpi_core.core.config"):
        first = config_module.load_settings()
        second = config_module.load_settings()

    assert first.OAUTH_ISSUER.startswith("https://wlanpi-")
    assert second.WLAN_MANAGEMENT == first.WLAN_MANAGEMENT
    warnings = [r for r in caplog.records if "config.env" in r.getMessage()]
    assert len(warnings) == 1
