"""Async database management with SQLAlchemy."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from sqlalchemy import DateTime, MetaData, func
from sqlalchemy.ext.asyncio import (
    AsyncAttrs,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column

from wlanpi_core.constants import DATABASE_PATH
from wlanpi_core.core.logging import get_logger
from wlanpi_core.core.migrations import upgrade_database

log = get_logger(__name__)


class DatabaseError(Exception):
    """Base class for database errors."""


# Naming convention for database constraints to support migrations
convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
metadata = MetaData(naming_convention=convention)


DATABASE_FILE_MODE = 0o600
_SQLITE_SIDE_FILES = ("", "-wal", "-shm", "-journal")


def secure_database_files(database: str | None) -> None:
    """Make the SQLite file and its side files 0600, and root-owned under root.

    A missing main file is created empty with mode 0600 first, so SQLite
    never creates it world-readable. In-memory databases are skipped.
    """
    if not database or database == ":memory:":
        return
    main = Path(database)
    if not main.exists():
        main.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(main, os.O_CREAT | os.O_WRONLY, DATABASE_FILE_MODE))
    for suffix in _SQLITE_SIDE_FILES:
        path = Path(f"{database}{suffix}")
        if not path.exists():
            continue
        path.chmod(DATABASE_FILE_MODE)
        if os.geteuid() == 0:
            os.chown(path, 0, 0)


class Base(AsyncAttrs, DeclarativeBase):
    """Declarative base: snake_case table names, constraint naming, and timestamps."""

    metadata = metadata

    @declared_attr.directive
    def __tablename__(cls) -> str:
        """Convert CamelCase class names to snake_case table names."""
        return "".join(
            ["_" + c.lower() if c.isupper() else c for c in cls.__name__]
        ).lstrip("_")

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, onupdate=func.now(), nullable=True
    )


ModelType = TypeVar("ModelType", bound=Base)


class DatabaseManager:
    """Own the async engine, session factory, and table creation."""

    def __init__(
        self,
        database_url: str | None = None,
        echo: bool = False,
    ):
        """Create the engine and session factory; database_url defaults to DATABASE_PATH."""
        if database_url is None:
            database_url = f"sqlite+aiosqlite:///{DATABASE_PATH}"

        try:
            self._engine = create_async_engine(database_url, echo=echo)

            self._async_session_factory = async_sessionmaker(
                bind=self._engine,
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )

            self._initialized = False
            self._lock = asyncio.Lock()

            log.debug(
                "Database engine initialized",
                extra={
                    "component": "database",
                    "action": "initialize",
                    "database_url": database_url,
                    "echo": echo,
                },
            )

        except Exception as e:
            log.error(
                "Database engine initialization failed",
                extra={
                    "component": "database",
                    "action": "init_error",
                    "error": str(e),
                },
            )
            raise

    async def initialize_with_retry(
        self, max_retries: int = 3, retry_delay: float = 2
    ) -> bool:
        """Initialize database with retry mechanism."""
        attempt = 0
        last_error = None

        while attempt < max_retries:
            try:
                await self.initialize_models()
                log.info(
                    "Database initialization successful on attempt %d", attempt + 1
                )
                return True
            except Exception as e:
                last_error = e
                attempt += 1
                log.warning(
                    "Database initialization failed (attempt %d/%d): %s",
                    attempt,
                    max_retries,
                    str(e),
                )
                if attempt < max_retries:
                    log.info("Retrying in %d seconds...", retry_delay)
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 5)

        log.error(
            "Database initialization failed after %d attempts: %s",
            max_retries,
            str(last_error),
        )
        return False

    @property
    def engine(self) -> AsyncEngine:
        """Return the async engine."""
        return self._engine

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession]:
        """Yield a session that commits on success and rolls back on error."""
        async with self._async_session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    async def initialize_models(self) -> None:
        """Create all database tables defined in models."""
        async with self._lock:
            if self._initialized:
                return

            log.info("Initializing database")
            try:
                db_path = Path(DATABASE_PATH).parent
                db_path.mkdir(parents=True, exist_ok=True)
                secure_database_files(self._engine.url.database)

                # Migrations first; create_all then adds any table that has
                # no revision yet and leaves migrated tables alone.
                await upgrade_database(self._engine)
                async with self._engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                secure_database_files(self._engine.url.database)

                self._initialized = True

                log.debug(
                    "Database tables initialized",
                    extra={"component": "database", "action": "initialize_models"},
                )
            except Exception as e:
                log.error(
                    "Database tables initialization failed",
                    extra={"component": "database", "action": "initialize_models"},
                    exc_info=e,
                )
                raise

    async def cleanup(self) -> None:
        """Cleanup database connections."""
        if self._engine:
            await self._engine.dispose()
            log.debug("Database connections cleaned up")


class BaseRepository:
    """Generic async repository with common CRUD operations."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, model: ModelType) -> ModelType:
        """Add a new model instance to the database."""
        self._session.add(model)
        await self._session.flush()
        return model

    async def add_all(self, models: list[ModelType]) -> list[ModelType]:
        """Add multiple model instances to the database."""
        self._session.add_all(models)
        await self._session.flush()
        return models

    async def delete(self, model: ModelType) -> None:
        """Delete a model instance from the database."""
        await self._session.delete(model)
        await self._session.flush()

    async def merge(self, model: ModelType) -> ModelType:
        """Update an existing model instance."""
        model = await self._session.merge(model)
        await self._session.flush()
        return model
