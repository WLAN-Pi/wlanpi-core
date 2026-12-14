"""GET /api/v1/auth/whoami: the presented token's claims, never the token."""

from functools import partial
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import wlanpi_core.core.database as database_module
import wlanpi_core.core.token as token_module
from tests.conftest import store_oauth_grant
from wlanpi_core.asgi import app
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.token import TokenManager

CORE = "https://wlanpi-abc.local:31415"
MCP = "https://wlanpi-abc.local:8767/mcp"
WALL_TIME = 1_000_000.0
WHOAMI = "/api/v1/auth/whoami"


@pytest.fixture
def clocks(monkeypatch):
    """Pin the clock sources; tests move them instead of sleeping."""
    state = {"boot_id": "boot-a", "boottime": 1_000.0, "wall": WALL_TIME}
    monkeypatch.setattr(token_module, "current_boot_id", lambda: state["boot_id"])
    monkeypatch.setattr(token_module, "current_boottime", lambda: state["boottime"])
    monkeypatch.setattr(token_module, "current_wall_time", lambda: state["wall"])
    monkeypatch.setattr(token_module.system_service, "get_hostname", lambda: "wlanpi")
    monkeypatch.setattr(token_module.settings, "OAUTH_CORE_AUDIENCE", CORE)
    return state


@pytest.fixture
def live(tmp_path, monkeypatch, clocks):
    """Run the asgi app with a real TokenManager on the TestClient's event loop."""
    monkeypatch.setattr(database_module, "DATABASE_PATH", str(tmp_path))

    async def _open_db():
        db = DatabaseManager(
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"
        )
        await db.initialize_models()
        await store_oauth_grant(db, 7)
        return db

    with TestClient(app) as client:
        db = client.portal.call(_open_db)
        manager = TokenManager(SimpleNamespace(db_manager=db))
        monkeypatch.setattr(app.state, "token_manager", manager, raising=False)
        yield SimpleNamespace(
            client=client,
            mint=lambda did, **kw: client.portal.call(
                partial(manager.create_token, did, **kw)
            ),
            revoke=lambda token: client.portal.call(manager.revoke_token, token),
        )
        client.portal.call(db.cleanup)


def _whoami(live, token):
    return live.client.get(WHOAMI, headers={"Authorization": f"Bearer {token}"})


def test_legacy_token_reports_its_device_and_no_oauth_claims(live):
    token = live.mint("device-a")

    resp = _whoami(live, token)

    assert resp.status_code == 200
    body = resp.json()
    assert body["did"] == "device-a"
    assert body["usr"] is body["cid"] is body["aud"] is body["scope"] is None
    assert body["exp"] == int(WALL_TIME) + 7 * 86400
    assert token not in resp.text


def test_oauth_token_reports_its_claims(live):
    token = live.mint(
        "oauth:client-1",
        audience=[CORE, MCP],
        scope="wlanpi",
        user="wlanpi",
        client_id="client-1",
        grant_id=7,
    )

    resp = _whoami(live, token)

    assert resp.status_code == 200
    assert resp.json() == {
        "did": "oauth:client-1",
        "usr": "wlanpi",
        "cid": "client-1",
        "aud": [CORE, MCP],
        "scope": "wlanpi",
        "exp": int(WALL_TIME) + 7 * 86400,
    }
    assert token not in resp.text


def test_revoked_token_is_401(live):
    token = live.mint("device-a")
    live.revoke(token)

    assert _whoami(live, token).status_code == 401


def test_expired_token_is_401(live, clocks):
    token = live.mint("device-a")
    clocks["boottime"] += 7 * 86400

    assert _whoami(live, token).status_code == 401


def test_missing_or_mcp_only_token_is_401(live):
    assert live.client.get(WHOAMI).status_code == 401
    mcp_only = live.mint("oauth:client-1", audience=[MCP], client_id="client-1")

    assert _whoami(live, mcp_only).status_code == 401
