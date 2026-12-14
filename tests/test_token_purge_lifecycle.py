import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from wlanpi_core import app as app_module


@pytest.mark.asyncio
async def test_token_manager_starts_without_purge_worker(monkeypatch):
    token_manager = object()
    monkeypatch.setattr(app_module, "TokenManager", lambda _state: token_manager)
    app = SimpleNamespace(state=SimpleNamespace())

    assert await app_module.InitializationManager(app)._initialize_token_manager()
    assert app.state.token_manager is token_manager
    assert not hasattr(app.state, "token_purge_task")


@pytest.mark.asyncio
async def test_health_loop_runs_the_oauth_cleanup_step(monkeypatch):
    """The OAuth cleanup rides the existing 300 s health loop, not a new task."""
    calls = []
    sleeps = iter([None, None, asyncio.CancelledError()])

    async def fake_sleep(_seconds):
        result = next(sleeps)
        if isinstance(result, BaseException):
            raise result

    async def fake_cleanup(db_manager):
        calls.append(db_manager)
        return {"pending": 0, "codes": 0, "refresh": 0, "clients": 0}

    monkeypatch.setattr(app_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(app_module, "cleanup_expired", fake_cleanup)
    db_manager = object()
    manager = app_module.ApplicationHealthManager(
        SimpleNamespace(state=SimpleNamespace(db_manager=db_manager))
    )
    monkeypatch.setattr(manager, "_check_application_health", AsyncMock())

    await manager._health_check_loop()

    assert calls == [db_manager, db_manager]
    assert manager.health_check_interval == 300


@pytest.mark.asyncio
async def test_oauth_cleanup_failure_does_not_stop_the_health_loop(monkeypatch):
    async def failing_cleanup(_db_manager):
        raise OSError("database is locked")

    monkeypatch.setattr(app_module, "cleanup_expired", failing_cleanup)
    manager = app_module.ApplicationHealthManager(
        SimpleNamespace(state=SimpleNamespace(db_manager=object()))
    )

    await manager._cleanup_oauth()
