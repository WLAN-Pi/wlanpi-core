"""Run Alembic migrations at startup, inside the app's event loop.

alembic/env.py used to call asyncio.run(), which raises inside the running
loop, and fileConfig(), which replaces core's logging. Here the migrations
run on a sync connection from core's own engine (conn.run_sync), and env.py
is told not to configure logging.
"""

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from wlanpi_core.core.logging import get_logger

log = get_logger(__name__)

ALEMBIC_DIR = Path(__file__).resolve().parent.parent / "alembic"
# The schema every tokens.db had before migrations ran on devices.
BASELINE_REVISION = "6b98c9fd8477"


def alembic_config(connection: Connection | None = None) -> Config:
    """Return a config for programmatic use: no ini file, no logging setup."""
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    config.attributes["configure_logger"] = False
    config.attributes["connection"] = connection
    return config


def _has_revision(connection: Connection, tables: set[str]) -> bool:
    """Return whether alembic_version exists and records a revision."""
    if "alembic_version" not in tables:
        return False
    query = sa.text("SELECT version_num FROM alembic_version")
    return connection.execute(query).first() is not None


def _upgrade(connection: Connection) -> None:
    tables = set(sa.inspect(connection).get_table_names())
    config = alembic_config(connection)
    # A pre-Alembic tokens.db (made by create_all) holds the baseline. Its
    # version table can also exist but be empty: SQLite runs the stamp's
    # CREATE TABLE outside the transaction, so a failed first upgrade leaves
    # the table behind while the stamped row rolls back.
    if "tokens" in tables and not _has_revision(connection, tables):
        log.info("Stamping existing database at baseline %s", BASELINE_REVISION)
        command.stamp(config, BASELINE_REVISION)
    command.upgrade(config, "head")


def downgrade_to_baseline(database: str) -> None:
    """Take the database back to the schema a build without migrations reads.

    debian/prerm runs this before an older package replaces this one. Stored
    tokens stop validating (see revision c3a5e9f0b1d2), so clients sign in
    again. A database with no recorded revision is left alone.
    """
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        with engine.begin() as connection:
            tables = set(sa.inspect(connection).get_table_names())
            if _has_revision(connection, tables):
                command.downgrade(alembic_config(connection), BASELINE_REVISION)
    finally:
        engine.dispose()


async def upgrade_database(engine: AsyncEngine) -> None:
    """Bring the database to the head revision; raise if a migration fails."""
    async with engine.begin() as connection:
        await connection.run_sync(_upgrade)


if __name__ == "__main__":
    from wlanpi_core.constants import DATABASE_PATH

    if not Path(DATABASE_PATH).exists():
        raise SystemExit(0)
    downgrade_to_baseline(DATABASE_PATH)
