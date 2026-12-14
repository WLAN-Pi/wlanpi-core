"""Alembic environment for wlanpi-core.

Both entry points share run_migrations(connection):

- The app (wlanpi_core.core.migrations.upgrade_database) passes a sync
  connection from core's engine in config.attributes["connection"], from
  inside its running event loop, and sets configure_logger to False so
  fileConfig() does not replace core's logging.
- The CLI (`alembic upgrade head`) builds its own engine and runs it with
  asyncio.run(), which is only allowed when no event loop is running.
  `-x url=sqlite+aiosqlite:///path` overrides the default database.
"""

import asyncio
import os
import sys
from logging.config import fileConfig

sys.path.append(os.getcwd())

from alembic import context  # noqa: E402
from sqlalchemy import pool  # noqa: E402
from sqlalchemy.engine import Connection  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from wlanpi_core.constants import DATABASE_PATH  # noqa: E402
from wlanpi_core.core.database import Base  # noqa: E402

config = context.config

if config.attributes.get("configure_logger", True) and config.config_file_name:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _url() -> str:
    return context.get_x_argument(as_dictionary=True).get(
        "url", f"sqlite+aiosqlite:///{DATABASE_PATH}"
    )


def run_migrations(connection: Connection) -> None:
    """Run the migrations on a sync connection (the body both paths share)."""
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Emit SQL without a database (`alembic upgrade head --sql`)."""
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_cli() -> None:
    """Open the database with its own engine for the CLI."""
    engine = create_async_engine(_url(), poolclass=pool.NullPool)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(run_migrations)
    finally:
        await engine.dispose()


def main() -> None:
    """Pick the entry point."""
    if context.is_offline_mode():
        run_migrations_offline()
        return
    connection = config.attributes.get("connection")
    if connection is not None:
        run_migrations(connection)
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(run_migrations_cli())
        return
    raise RuntimeError(
        "Alembic was started inside a running event loop without a connection; "
        "use wlanpi_core.core.migrations.upgrade_database"
    )


main()
