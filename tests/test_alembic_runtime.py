"""Alembic runs at startup, inside the app's event loop.

Covers the refactor of alembic/env.py around a shared sync
run_migrations(connection) and core/migrations.upgrade_database: no
asyncio.run() inside a running loop, baseline stamping for legacy databases,
idempotency, and that the programmatic path never reconfigures logging.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import create_async_engine

from wlanpi_core.core import migrations
from wlanpi_core.core.models import Base

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_PY = REPO_ROOT / "wlanpi_core" / "alembic" / "env.py"


def _load_baseline():
    path = ENV_PY.parent / "versions" / "6b98c9fd8477_initial_migration.py"
    spec = importlib.util.spec_from_file_location("baseline_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _db_url(tmp_path: Path, name: str = "tokens.db") -> str:
    return f"sqlite+aiosqlite:///{tmp_path / name}"


def _db_path(url: str) -> Path:
    return Path(url.removeprefix("sqlite+aiosqlite:///"))


def _head_revision() -> str:
    script = ScriptDirectory.from_config(migrations.alembic_config())
    head = script.get_current_head()
    assert head is not None
    return head


def _alembic_version(db_path: Path) -> str | None:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        if "alembic_version" not in sa.inspect(engine).get_table_names():
            return None
        with engine.connect() as conn:
            return conn.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar()
    finally:
        engine.dispose()


def _table_names(db_path: Path) -> set[str]:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        return set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


async def test_upgrade_database_runs_inside_a_running_loop(tmp_path):
    """The app path must work from the lifespan's loop, never asyncio.run()."""
    url = _db_url(tmp_path)
    engine = create_async_engine(url)
    try:
        assert asyncio.get_running_loop() is not None
        await migrations.upgrade_database(engine)
        assert _alembic_version(_db_path(url)) == _head_revision()
    finally:
        await engine.dispose()


async def test_fresh_database_upgrades_to_head_with_all_tables(tmp_path):
    """An empty database reaches head through the migrations, not create_all."""
    url = _db_url(tmp_path)
    engine = create_async_engine(url)
    try:
        await migrations.upgrade_database(engine)
    finally:
        await engine.dispose()

    db_path = _db_path(url)
    assert _alembic_version(db_path) == _head_revision()
    assert _table_names(db_path) == set(Base.metadata.tables) | {"alembic_version"}


async def test_legacy_database_is_stamped_at_baseline_then_upgraded(tmp_path):
    """A tokens.db built by create_all gets stamped, and its rows survive."""
    db_path = tmp_path / "tokens.db"
    sync_engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        # create_all on a pre-migration release made exactly the baseline schema.
        with sync_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                _load_baseline().upgrade()
        with sync_engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO devices (device_id) VALUES ('legacy')"))
    finally:
        sync_engine.dispose()
    assert _alembic_version(db_path) is None

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        await migrations.upgrade_database(engine)
    finally:
        await engine.dispose()

    assert _alembic_version(db_path) == _head_revision()
    check = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with check.connect() as conn:
            rows = (
                conn.execute(sa.text("SELECT device_id FROM devices")).scalars().all()
            )
    finally:
        check.dispose()
    assert rows == ["legacy"]


async def test_downgrade_to_baseline_restores_the_schema_old_builds_read(tmp_path):
    url = _db_url(tmp_path)
    engine = create_async_engine(url)
    try:
        await migrations.upgrade_database(engine)
    finally:
        await engine.dispose()
    db_path = _db_path(url)

    migrations.downgrade_to_baseline(str(db_path))

    assert _alembic_version(db_path) == migrations.BASELINE_REVISION
    assert not {name for name in _table_names(db_path) if name.startswith("oauth_")}
    check = sa.create_engine(f"sqlite:///{db_path}")
    try:
        columns = {column["name"] for column in sa.inspect(check).get_columns("tokens")}
    finally:
        check.dispose()
    assert "token" in columns
    assert "token_hash" not in columns


def test_downgrade_to_baseline_leaves_a_database_without_a_revision(tmp_path):
    db_path = tmp_path / "tokens.db"
    sync_engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with sync_engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE tokens (token TEXT)"))
    finally:
        sync_engine.dispose()

    migrations.downgrade_to_baseline(str(db_path))

    assert _table_names(db_path) == {"tokens"}


@pytest.mark.parametrize(
    "missing",
    [
        ["signing_keys", "tokens"],
        ["tokens"],
    ],
)
async def test_database_cut_short_during_first_creation_still_upgrades(
    tmp_path, missing
):
    """Baseline tables without tokens, and no revision, must not stop startup."""
    db_path = tmp_path / "tokens.db"
    sync_engine = sa.create_engine(f"sqlite:///{db_path}")
    later = ["device_activity_recent", "device_activity", "device_stats"]
    try:
        with sync_engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                _load_baseline().upgrade()
            for table in later + missing:
                conn.execute(sa.text(f"DROP TABLE {table}"))
            conn.execute(
                sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32))")
            )
    finally:
        sync_engine.dispose()

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        await migrations.upgrade_database(engine)
    finally:
        await engine.dispose()

    assert _alembic_version(db_path) == _head_revision()
    assert set(Base.metadata.tables) <= _table_names(db_path)


async def test_upgrade_database_is_idempotent(tmp_path):
    """A second (and third) run at startup changes nothing and does not raise."""
    url = _db_url(tmp_path)
    engine = create_async_engine(url)
    try:
        await migrations.upgrade_database(engine)
        first_version = _alembic_version(_db_path(url))
        first_tables = _table_names(_db_path(url))
        await migrations.upgrade_database(engine)
        await migrations.upgrade_database(engine)
    finally:
        await engine.dispose()

    assert _alembic_version(_db_path(url)) == first_version == _head_revision()
    assert _table_names(_db_path(url)) == first_tables


async def test_migration_does_not_touch_core_logger_handlers(tmp_path):
    """The programmatic path skips fileConfig(): handlers and levels stay."""
    config = migrations.alembic_config()
    assert config.attributes["configure_logger"] is False

    root = logging.getLogger()
    core = logging.getLogger("wlanpi_core")
    before = (list(root.handlers), root.level, list(core.handlers), core.level)

    engine = create_async_engine(_db_url(tmp_path))
    try:
        await migrations.upgrade_database(engine)
    finally:
        await engine.dispose()

    after = (list(root.handlers), root.level, list(core.handlers), core.level)
    assert after == before


def test_alembic_cli_upgrade_head_still_works(tmp_path):
    """The CLI path (no running loop) still migrates a database to head."""
    db_path = tmp_path / "tokens.db"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-x",
            f"url=sqlite+aiosqlite:///{db_path}",
            "upgrade",
            "head",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert _alembic_version(db_path) == _head_revision()


async def test_env_cli_path_refuses_a_running_loop_without_connection():
    """Importing env.py inside a loop with no connection must fail loudly."""
    config = Config()
    config.set_main_option("script_location", str(migrations.ALEMBIC_DIR))
    config.attributes["configure_logger"] = False

    spec = importlib.util.spec_from_file_location("alembic_env_guard", ENV_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with (
        EnvironmentContext(config, ScriptDirectory.from_config(config)),
        pytest.raises(RuntimeError, match="running event loop"),
    ):
        spec.loader.exec_module(module)
