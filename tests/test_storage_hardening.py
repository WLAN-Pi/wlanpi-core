"""Token and signing-key storage hardening."""

import base64
import importlib.util
import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet

import wlanpi_core.core.database as database_module
import wlanpi_core.core.security as security_module
import wlanpi_core.core.token as token_module
from wlanpi_core.constants import ENCRYPTION_KEY_FILE
from wlanpi_core.core.database import DatabaseManager, secure_database_files
from wlanpi_core.core.security import (
    ENCRYPTED_KEY_PREFIX,
    SecurityInitError,
    open_signing_key,
)
from wlanpi_core.core.token import TokenManager

BASELINE = (
    Path(__file__).resolve().parent.parent
    / "wlanpi_core"
    / "alembic"
    / "versions"
    / "6b98c9fd8477_initial_migration.py"
)
RAW_KEY = base64.b64encode(b"k" * 32).decode()
WALL = 1_000_000.0


@pytest.fixture(autouse=True)
def _database_dir(tmp_path, monkeypatch):
    """Keep initialize_models' directory creation inside tmp_path."""
    monkeypatch.setattr(database_module, "DATABASE_PATH", str(tmp_path / "tokens.db"))


@pytest.fixture
def clocks(monkeypatch):
    """Pin the clock sources; tests move them instead of sleeping."""
    monkeypatch.setattr(token_module, "current_boot_id", lambda: "boot-a")
    monkeypatch.setattr(token_module, "current_boottime", lambda: 1_000.0)
    monkeypatch.setattr(token_module, "current_wall_time", lambda: WALL)
    monkeypatch.setattr(token_module.system_service, "get_hostname", lambda: "wlanpi")


@pytest.fixture
def fernet(tmp_path, monkeypatch):
    """Write a device Fernet key where load_fernet reads it."""
    key = Fernet.generate_key()
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / ENCRYPTION_KEY_FILE).write_bytes(key)
    monkeypatch.setattr(security_module, "SECRETS_DIR", str(secrets_dir))
    return Fernet(key)


def _load_baseline():
    spec = importlib.util.spec_from_file_location("baseline_migration", BASELINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _legacy_token():
    claims = {
        "sub": "wlanpi",
        "iss": "wlanpi-core",
        "did": "legacy-app",
        "exp": int(WALL) + 3600,
        "iat": int(WALL),
        "kid": "1",
        "jti": "0" * 32,
        "bid": "boot-a",
        "bexp": 1_000.0 + 3600,
    }
    return token_module.jwt.encode(
        {"alg": "HS256", "kid": "1"}, claims, RAW_KEY
    ).decode()


def _legacy_database(db_path, token):
    """Build a baseline-schema tokens.db with a plaintext token and key."""
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                _load_baseline().upgrade()
            conn.execute(
                sa.text("INSERT INTO devices (device_id) VALUES ('legacy-app')")
            )
            conn.execute(
                sa.text("INSERT INTO signing_keys (id, key, active) VALUES (1, :k, 1)"),
                {"k": RAW_KEY},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO tokens (token, expires_at, revoked, key_id, device_id)"
                    " VALUES (:t, '2099-01-01 00:00:00', 0, 1, 'legacy-app')"
                ),
                {"t": token},
            )
    finally:
        engine.dispose()


def _manager(db, fernet):
    security_manager = SimpleNamespace(fernet=fernet)
    return TokenManager(
        SimpleNamespace(db_manager=db, security_manager=security_manager)
    )


def _raw(db_path):
    return b"".join(
        Path(f"{db_path}{suffix}").read_bytes()
        for suffix in ("", "-wal", "-journal")
        if Path(f"{db_path}{suffix}").exists()
    )


async def test_legacy_token_validates_after_upgrade_and_no_plaintext_remains(
    tmp_path, clocks, fernet
):
    db_path = tmp_path / "tokens.db"
    token = _legacy_token()
    _legacy_database(db_path, token)
    assert token.encode() in _raw(db_path)

    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
        result = await _manager(db, fernet).verify_token(token)
    finally:
        await db.cleanup()

    assert result.is_valid, result.error
    assert result.device_id == "legacy-app"
    raw = _raw(db_path)
    assert token.encode() not in raw
    assert token.split(".")[2].encode() not in raw
    assert RAW_KEY.encode() not in raw
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            (stored_key,) = conn.execute(sa.text("SELECT key FROM signing_keys")).one()
            columns = {c["name"] for c in sa.inspect(conn).get_columns("tokens")}
    finally:
        engine.dispose()
    assert stored_key.startswith(ENCRYPTED_KEY_PREFIX)
    assert open_signing_key(stored_key, fernet) == RAW_KEY
    assert "token" not in columns
    assert "token_hash" in columns


async def test_new_tokens_and_keys_are_never_stored_in_plaintext(
    tmp_path, clocks, fernet
):
    db_path = tmp_path / "tokens.db"
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
        manager = _manager(db, fernet)
        token = await manager.create_token("new-app")
        assert (await manager.verify_token(token)).is_valid
        _, raw_key = await manager.rotate_key()
        assert not (await manager.verify_token(token)).is_valid
        fresh = await manager.create_token("new-app")
        assert (await manager.verify_token(fresh)).is_valid
    finally:
        await db.cleanup()

    raw = _raw(db_path)
    for secret in (token, fresh, raw_key):
        assert secret.encode() not in raw
    assert ENCRYPTED_KEY_PREFIX.encode() in raw


async def test_a_replaced_encryption_key_gets_a_new_signing_key(
    tmp_path, clocks, fernet
):
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    try:
        await db.initialize_models()
        old = await _manager(db, fernet).create_token("app")
        manager = _manager(db, Fernet(Fernet.generate_key()))
        assert not (await manager.verify_token(old)).is_valid

        fresh = await manager.create_token("app")

        assert (await manager.verify_token(fresh)).is_valid
        assert not (await manager.verify_token(old)).is_valid
    finally:
        await db.cleanup()


async def test_migration_without_the_key_file_fails_loudly(
    tmp_path, clocks, monkeypatch
):
    monkeypatch.setattr(security_module, "SECRETS_DIR", str(tmp_path / "absent"))
    db_path = tmp_path / "tokens.db"
    _legacy_database(db_path, _legacy_token())
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        with pytest.raises(SecurityInitError, match="Cannot load encryption key"):
            await db.initialize_models()
    finally:
        await db.cleanup()
    # Nothing was half-applied: the plaintext schema is still there.
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            columns = {c["name"] for c in sa.inspect(conn).get_columns("tokens")}
    finally:
        engine.dispose()
    assert "token" in columns


async def test_encrypted_key_without_a_cipher_is_an_invalid_token(
    tmp_path, clocks, fernet
):
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    try:
        await db.initialize_models()
        token = await _manager(db, fernet).create_token("app")
        result = await TokenManager(SimpleNamespace(db_manager=db)).verify_token(token)
    finally:
        await db.cleanup()

    assert not result.is_valid
    assert "encrypted" in result.error


async def test_database_files_are_mode_0600(tmp_path):
    db_path = tmp_path / "tokens.db"
    db_path.touch(mode=0o644)
    db_path.chmod(0o644)
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
        async with db.session() as session:
            await session.execute(sa.text("PRAGMA journal_mode=WAL"))
        secure_database_files(str(db_path))
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{db_path}{suffix}")
            if path.exists():
                assert stat.S_IMODE(path.stat().st_mode) == 0o600, suffix
    finally:
        await db.cleanup()


def test_missing_database_file_is_created_0600(tmp_path):
    db_path = tmp_path / "sub" / "tokens.db"
    old_umask = os.umask(0o022)
    try:
        secure_database_files(str(db_path))
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


def test_in_memory_database_is_skipped():
    secure_database_files(":memory:")
    secure_database_files(None)


async def test_verify_token_logs_no_token_fragment(tmp_path, clocks, fernet, caplog):
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    try:
        await db.initialize_models()
        manager = _manager(db, fernet)
        token = await manager.create_token("app")
        with caplog.at_level(logging.DEBUG):
            assert (await manager.verify_token(token)).is_valid
            await manager.verify_token(token[:-4] + "AAAA")
    finally:
        await db.cleanup()

    for fragment in (token[:20], token[-20:], token.split(".")[2][:12]):
        assert fragment not in caplog.text


async def test_downgrade_restores_the_baseline_schema_and_plain_keys(
    tmp_path, clocks, fernet
):
    """Downgrading is lossy: keys decrypt, but tokens no longer validate."""
    from alembic import command

    from wlanpi_core.core.migrations import alembic_config

    db_path = tmp_path / "tokens.db"
    _legacy_database(db_path, _legacy_token())
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
    finally:
        await db.cleanup()

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "6b98c9fd8477")
        with engine.connect() as conn:
            (key,) = conn.execute(sa.text("SELECT key FROM signing_keys")).one()
            columns = {c["name"] for c in sa.inspect(conn).get_columns("tokens")}
    finally:
        engine.dispose()
    assert key == RAW_KEY
    assert "token" in columns
    assert "token_hash" not in columns


@pytest.mark.parametrize("key_file", ["replaced", "missing"])
async def test_downgrade_works_when_a_signing_key_no_longer_decrypts(
    tmp_path, clocks, fernet, key_file
):
    from alembic import command

    from wlanpi_core.core.migrations import alembic_config

    db_path = tmp_path / "tokens.db"
    _legacy_database(db_path, _legacy_token())
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
    finally:
        await db.cleanup()
    key_path = tmp_path / "secrets" / ENCRYPTION_KEY_FILE
    if key_file == "replaced":
        key_path.write_bytes(Fernet.generate_key())
    else:
        key_path.unlink()

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "6b98c9fd8477")
        with engine.connect() as conn:
            (key,) = conn.execute(sa.text("SELECT key FROM signing_keys")).one()
    finally:
        engine.dispose()
    assert key != RAW_KEY
    assert len(base64.b64decode(key)) == 32


async def test_upgrade_downgrade_upgrade_round_trip(tmp_path, clocks, fernet):
    """A downgraded database must upgrade again (the rollback, then re-release)."""
    from alembic import command

    from wlanpi_core.core.migrations import alembic_config

    db_path = tmp_path / "tokens.db"
    token = _legacy_token()
    _legacy_database(db_path, token)
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
    finally:
        await db.cleanup()

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "6b98c9fd8477")
        with engine.connect() as conn:
            unique = sa.inspect(conn).get_unique_constraints("tokens")
    finally:
        engine.dispose()
    # The baseline's constraint is back, so the next upgrade can drop it.
    assert {"name": "uq_tokens_token", "column_names": ["token"]} in [
        {"name": u["name"], "column_names": u["column_names"]} for u in unique
    ]

    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
        manager = _manager(db, fernet)
        fresh = await manager.create_token("app")
        assert (await manager.verify_token(fresh)).is_valid
        # Lossy by design: the token from before the downgrade stays invalid.
        assert not (await manager.verify_token(token)).is_valid
    finally:
        await db.cleanup()

    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            version = conn.execute(sa.text("SELECT version_num FROM alembic_version"))
            assert version.scalar_one() == _head_revision()
            columns = {c["name"] for c in sa.inspect(conn).get_columns("tokens")}
    finally:
        engine.dispose()
    assert "token" not in columns
    assert "token_hash" in columns


def _head_revision() -> str:
    from alembic.script import ScriptDirectory

    from wlanpi_core.core.migrations import alembic_config

    return ScriptDirectory.from_config(alembic_config()).get_current_head()


async def test_failed_first_upgrade_can_be_retried_once_the_key_is_back(
    tmp_path, clocks, monkeypatch
):
    """A failed first upgrade leaves an empty alembic_version table; the next start recovers."""
    db_path = tmp_path / "tokens.db"
    token = _legacy_token()
    _legacy_database(db_path, token)
    secrets_dir = tmp_path / "secrets"
    monkeypatch.setattr(security_module, "SECRETS_DIR", str(secrets_dir))

    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        with pytest.raises(SecurityInitError):
            await db.initialize_models()
    finally:
        await db.cleanup()

    secrets_dir.mkdir()
    key = Fernet.generate_key()
    (secrets_dir / ENCRYPTION_KEY_FILE).write_bytes(key)
    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{db_path}")
    try:
        await db.initialize_models()
        result = await _manager(db, Fernet(key)).verify_token(token)
    finally:
        await db.cleanup()

    assert result.is_valid, result.error
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            version = conn.execute(sa.text("SELECT version_num FROM alembic_version"))
            assert version.scalar_one() == _head_revision()
    finally:
        engine.dispose()


async def test_a_security_manager_without_a_key_fails_loudly(tmp_path, clocks):
    """Never fall back to plaintext keys behind a SecurityManager."""

    class BrokenSecurityManager:
        @property
        def fernet(self):
            raise SecurityInitError("Fernet not initialized")

    db = DatabaseManager(database_url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    try:
        await db.initialize_models()
        manager = TokenManager(
            SimpleNamespace(db_manager=db, security_manager=BrokenSecurityManager())
        )
        with pytest.raises(SecurityInitError):
            await manager.create_token("app")
        async with db.session() as session:
            keys = (
                await session.execute(sa.text("SELECT key FROM signing_keys"))
            ).all()
    finally:
        await db.cleanup()

    assert keys == []
