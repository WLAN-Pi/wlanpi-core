import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import text

import wlanpi_core.core.database as database_module
import wlanpi_core.core.token as token_module
from wlanpi_core.app import CRITICAL_TABLES, ApplicationHealthManager
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.models import (
    Base,
    OAuthAuthorizationCode,
    OAuthPendingRequest,
    OAuthRefreshToken,
)
from wlanpi_core.core.repositories import (
    OAuthRepository,
    TokenRepository,
    oauth_secret_hash,
)
from wlanpi_core.core.token import (
    AUTH_CLOCK_NOT_SET,
    BootDeadline,
    JWTError,
    TokenManager,
)

BOOT_ID = "boot-a"
BOOTTIME = 1_000.0
WALL_TIME = 1_000_000.0
CLIENT = "client-1"
REQUEST_ID = "request-secret-0123456789abcdef"
CODE = "code-secret-0123456789abcdef"
REFRESH = "refresh-secret-0123456789abcdef"
NEW_REFRESH = "refresh-secret-rotated-0123456789"
SECRETS = (REQUEST_ID, CODE, REFRESH, NEW_REFRESH)


@pytest.fixture
def clocks(monkeypatch):
    """Pin the clock sources; tests move them instead of sleeping."""
    state = {"boot_id": BOOT_ID, "boottime": BOOTTIME, "wall": WALL_TIME}
    monkeypatch.setattr(token_module, "current_boot_id", lambda: state["boot_id"])
    monkeypatch.setattr(token_module, "current_boottime", lambda: state["boottime"])
    monkeypatch.setattr(token_module, "current_wall_time", lambda: state["wall"])
    return state


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch, clocks):
    monkeypatch.setattr(database_module, "DATABASE_PATH", str(tmp_path))
    monkeypatch.setattr(token_module.system_service, "get_hostname", lambda: "wlanpi")
    manager = DatabaseManager(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"
    )
    await manager.initialize_models()
    yield manager
    await manager.cleanup()


async def _client(repo):
    return await repo.add_client(
        CLIENT, ["http://localhost:33418/oauth/callback"], client_name="opencode"
    )


async def _pending(repo, lifetime=600):
    return await repo.add_pending_request(
        REQUEST_ID,
        CLIENT,
        "http://localhost:33418/oauth/callback",
        "state-1",
        "challenge",
        "wlanpi",
        ["https://wlanpi-abc.local:31415"],
        BootDeadline.after(lifetime),
    )


async def _grant(repo):
    return await repo.add_grant(
        "wlanpi",
        CLIENT,
        "wlanpi",
        ["https://wlanpi-abc.local:31415"],
        "fp-1",
        BootDeadline.after(90 * 86400),
    )


def _hash_column_names(model):
    return {c.name for c in model.__table__.primary_key.columns}


@pytest.mark.parametrize(
    ("model", "column"),
    [
        (OAuthPendingRequest, "request_hash"),
        (OAuthAuthorizationCode, "code_hash"),
        (OAuthRefreshToken, "token_hash"),
    ],
)
def test_secret_tables_key_on_a_sha256_hex_column(model, column):
    """Schema: the secret is never a column, only its 64-character digest."""
    assert _hash_column_names(model) == {column}
    assert model.__table__.columns[column].type.length == 64
    names = set(model.__table__.columns.keys())
    assert not names & {"request_id", "code", "token", "refresh_token"}


def test_critical_tables_include_every_oauth_table():
    oauth = {name for name in Base.metadata.tables if name.startswith("oauth_")}
    assert len(oauth) == 6
    assert oauth <= set(CRITICAL_TABLES)


@pytest.mark.asyncio
async def test_pending_request_is_stored_by_hash_and_taken_once(db):
    async with db.session() as session:
        repo = OAuthRepository(session)
        await _client(repo)
        row = await _pending(repo)
        await session.commit()
    assert row.request_hash == hashlib.sha256(REQUEST_ID.encode()).hexdigest()

    async with db.session() as session:
        repo = OAuthRepository(session)
        assert (await repo.get_pending_request(REQUEST_ID)).state == "state-1"
        assert await repo.get_pending_request(row.request_hash) is None
        taken = await repo.take_pending_request(REQUEST_ID)
        await session.commit()
    assert taken.resources == ["https://wlanpi-abc.local:31415"]

    async with db.session() as session:
        repo = OAuthRepository(session)
        assert await repo.take_pending_request(REQUEST_ID) is None


@pytest.mark.asyncio
async def test_two_concurrent_takes_of_one_request_yield_one_winner(db):
    """A double-submitted consent cannot race two codes out of one request."""
    async with db.session() as session:
        await _client(OAuthRepository(session))
        await _pending(OAuthRepository(session))
        await session.commit()

    async def _take():
        async with db.session() as session:
            row = await OAuthRepository(session).take_pending_request(REQUEST_ID)
            await session.commit()
            return row is not None

    first, second = await asyncio.gather(_take(), _take())

    assert first is not second
    async with db.session() as session:
        assert await OAuthRepository(session).get_pending_request(REQUEST_ID) is None


@pytest.mark.asyncio
async def test_code_records_redemption_for_replay_detection(db):
    async with db.session() as session:
        repo = OAuthRepository(session)
        await _client(repo)
        request = await _pending(repo)
        await repo.add_code(CODE, request, "wlanpi", "fp-1", BootDeadline.after(60))
        await session.commit()

    async with db.session() as session:
        repo = OAuthRepository(session)
        code = await repo.get_code(CODE)
        assert code.used_at is None
        assert code.code_challenge == "challenge"
        grant = await _grant(repo)
        await repo.mark_code_used(code, grant)
        await session.commit()

    async with db.session() as session:
        code = await OAuthRepository(session).get_code(CODE)
    assert code.used_at is not None
    assert code.grant_id == grant.id


@pytest.mark.asyncio
async def test_refresh_rotation_keeps_the_old_row_marked_rotated(db, clocks):
    async with db.session() as session:
        repo = OAuthRepository(session)
        await _client(repo)
        grant = await _grant(repo)
        await repo.add_refresh_token(REFRESH, grant, BootDeadline.after(30 * 86400))
        await session.commit()

    clocks["boottime"] = BOOTTIME + 100
    async with db.session() as session:
        repo = OAuthRepository(session)
        old = await repo.get_refresh_token(REFRESH)
        new = await repo.rotate_refresh_token(
            old, NEW_REFRESH, BootDeadline.after(30 * 86400)
        )
        await session.commit()

    async with db.session() as session:
        repo = OAuthRepository(session)
        old = await repo.get_refresh_token(REFRESH)
        current = await repo.get_refresh_token(NEW_REFRESH)
    assert old.rotated_at is not None
    assert current.rotated_at is None
    assert current.grant_id == old.grant_id == grant.id
    assert new.deadline.boottime_deadline == BOOTTIME + 100 + 30 * 86400


@pytest.mark.asyncio
async def test_revoking_a_grant_revokes_only_its_access_tokens(db):
    token_manager = TokenManager(SimpleNamespace(db_manager=db))
    linked = await token_manager.create_token("oauth:client-1")
    unlinked = await token_manager.create_token("other-device")

    async with db.session() as session:
        repo = OAuthRepository(session)
        await _client(repo)
        grant = await _grant(repo)
        row = await TokenRepository(session).get_token_by_value(linked)
        await repo.link_access_token(grant, row)
        await session.commit()

    async with db.session() as session:
        await OAuthRepository(session).revoke_grant(grant.id)
        await session.commit()

    async with db.session() as session:
        assert (await OAuthRepository(session).get_grant(grant.id)).revoked
    assert (await token_manager.verify_token(linked)).error == "Token revoked"
    assert (await token_manager.verify_token(unlinked)).is_valid


@pytest.mark.asyncio
async def test_database_never_holds_a_plaintext_secret(db, tmp_path):
    """Inserted values: scan every stored value and the file itself."""
    async with db.session() as session:
        repo = OAuthRepository(session)
        await _client(repo)
        request = await _pending(repo)
        await repo.add_code(CODE, request, "wlanpi", "fp-1", BootDeadline.after(60))
        grant = await _grant(repo)
        old = await repo.add_refresh_token(REFRESH, grant, BootDeadline.after(60))
        await repo.rotate_refresh_token(old, NEW_REFRESH, BootDeadline.after(60))
        await session.commit()

    stored = []
    async with db.engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            rows = (await conn.execute(sa.select(table))).all()
            stored.extend(str(value) for row in rows for value in row)
    raw = (tmp_path / "tokens.db").read_bytes()
    for secret in SECRETS:
        assert secret not in stored
        assert secret.encode() not in raw
        assert oauth_secret_hash(secret) in stored


@pytest.mark.asyncio
async def test_stored_deadline_keeps_boot_deadline_semantics(db, clocks):
    async with db.session() as session:
        repo = OAuthRepository(session)
        await _client(repo)
        await _pending(repo, lifetime=60)
        await session.commit()

    async with db.session() as session:
        row = await OAuthRepository(session).get_pending_request(REQUEST_ID)
    deadline = row.deadline
    assert deadline == BootDeadline(BOOT_ID, BOOTTIME + 60, WALL_TIME, WALL_TIME + 60)

    clocks["boottime"] = BOOTTIME + 59.9
    assert deadline.expired() is False
    clocks["boottime"] = BOOTTIME + 60
    assert deadline.expired() is True

    clocks.update(
        boot_id="boot-b",
        boottime=5.0,
        wall=WALL_TIME - token_module.CLOCK_SKEW_TOLERANCE_SEC - 1,
    )
    with pytest.raises(JWTError, match=AUTH_CLOCK_NOT_SET):
        deadline.expired()


def test_oauth_rows_refuse_a_deadline_without_a_boot():
    with pytest.raises(ValueError, match="boot-bound"):
        OAuthRefreshToken().set_deadline(BootDeadline(None, 0, 0.0, 60.0))


async def _health_check(db):
    state = SimpleNamespace(
        db_manager=db, security_manager=object(), token_manager=object()
    )
    manager = ApplicationHealthManager(SimpleNamespace(state=state))
    manager.log = Mock()
    replacement = Mock(initialize_with_retry=AsyncMock(return_value=True))
    with (
        patch("wlanpi_core.app.DatabaseManager", return_value=replacement) as factory,
        patch("wlanpi_core.app.TokenManager"),
    ):
        await manager._check_application_health()
    return manager.log, factory


@pytest.mark.asyncio
async def test_health_check_accepts_the_full_schema(db):
    log, factory = await _health_check(db)

    factory.assert_not_called()
    assert not any(
        "Required tables missing" in str(call) for call in log.error.call_args_list
    )


@pytest.mark.asyncio
async def test_health_check_reports_a_missing_oauth_table(db):
    async with db.engine.begin() as conn:
        await conn.execute(text("DROP TABLE oauth_access_tokens"))

    log, factory = await _health_check(db)

    messages = [str(call) for call in log.error.call_args_list]
    assert any("Required tables missing: oauth_access_tokens" in m for m in messages)
    factory.assert_called_once_with()
