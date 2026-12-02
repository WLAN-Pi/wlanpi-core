"""Data access repositories for the core database."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from wlanpi_core.core.database import BaseRepository
from wlanpi_core.core.logging import get_logger
from wlanpi_core.core.models import (
    APIDevice,
    APIDeviceActivity,
    APIDeviceActivityRecent,
    APIDeviceStats,
    Token,
)

log = get_logger(__name__)


def hash_token(token_value: str) -> str:
    """Return the sha256 hex digest stored in place of a token."""
    return hashlib.sha256(token_value.encode("utf-8")).hexdigest()


class TokenRepository(BaseRepository):
    """Repository for managing authentication tokens."""

    def __init__(self, session: AsyncSession):
        super().__init__(session)

    async def get_token_by_value(self, token_value: str) -> Token | None:
        """Return the token row for token_value (looked up by hash), or None."""
        query = (
            select(Token)
            .options(selectinload(Token.signing_key))
            .where(Token.token_hash == hash_token(token_value))
        )
        result = await self._session.execute(query)
        return result.scalar_one_or_none()

    async def get_active_tokens_for_device(
        self, device_id: str, include_revoked: bool = False
    ) -> list[Token]:
        """Return the device's unrevoked, unexpired tokens; include_revoked returns all of them."""
        query = (
            select(Token)
            .options(selectinload(Token.signing_key))
            .where(Token.device_id == device_id)
        )

        if not include_revoked:
            query = query.where(
                Token.revoked.is_(False), Token.expires_at > datetime.now(UTC)
            )

        result = await self._session.execute(query)
        return list(result.scalars().all())


class DeviceRepository(BaseRepository):
    """Repository for managing device-related operations."""

    async def get_or_create_device(self, device_id: str) -> APIDevice:
        """Return the device row, creating it if needed, and stamp last_seen."""
        query = select(APIDevice).where(APIDevice.device_id == device_id)
        result = await self._session.execute(query)
        device = result.scalar_one_or_none()

        if not device:
            device = APIDevice(device_id=device_id)
            self._session.add(device)
            await self._session.flush()

        device.last_seen = datetime.now(UTC)

        return device

    async def get_device_stats(self, device_id: str) -> dict[str, Any] | None:
        """Return statistics for a device."""
        query = (
            select(APIDeviceStats)
            .join(APIDevice)
            .join(Token)
            .where(APIDevice.device_id == device_id)
        )
        result = await self._session.execute(query)
        stats = result.scalar_one_or_none()

        if not stats:
            return None

        token_query = (
            select(Token)
            .where(Token.device_id == device_id, Token.revoked.is_(False))
            .order_by(Token.created_at.desc())
        )
        token_result = await self._session.execute(token_query)
        token = token_result.scalar_one_or_none()

        return {
            "token_created": token.created_at if token else None,
            "token_expires": token.expires_at if token else None,
            "token_revoked": token.revoked if token else None,
            "total_requests": stats.request_count,
            "error_count": stats.error_count,
            "unique_endpoints": stats.endpoint_count,
            "last_activity": stats.last_activity,
        }

    async def update_device_stats(
        self, device_id: str, increment_requests: int = 1, increment_errors: int = 0
    ) -> APIDeviceStats:
        """Add request and error counts to the device's stats row, creating it if needed."""
        await self.get_or_create_device(device_id)

        query = select(APIDeviceStats).where(APIDeviceStats.device_id == device_id)
        result = await self._session.execute(query)
        stats = result.scalar_one_or_none()

        if not stats:
            stats = APIDeviceStats(
                device_id=device_id,
                request_count=increment_requests,
                error_count=increment_errors,
                last_activity=datetime.now(UTC),
            )
            await self.add(stats)
        else:
            stats.request_count += increment_requests
            stats.error_count += increment_errors
            stats.last_activity = datetime.now(UTC)

        return stats


class ActivityRepository(BaseRepository):
    """Repository for managing device activities."""

    async def create_activity(
        self,
        device_id: str,
        endpoint: str,
        status_code: int,
        activity_type: str = "recent",
    ) -> APIDeviceActivity | APIDeviceActivityRecent:
        """Add one activity row; activity_type "recent" picks the recent table."""
        ActivityModel = (
            APIDeviceActivityRecent if activity_type == "recent" else APIDeviceActivity
        )

        activity = ActivityModel(
            device_id=device_id, endpoint=endpoint, status_code=status_code
        )

        self._session.add(activity)
        await self._session.flush()

        log.debug(
            f"Created {activity_type} activity",
            extra={
                "component": "activity",
                "action": "create",
                "device_id": device_id,
                "endpoint": endpoint,
                "status_code": status_code,
            },
        )

        return activity

    async def get_activities(
        self, device_id: str | None = None, limit: int = 100, recent: bool = True
    ) -> list[APIDeviceActivity | APIDeviceActivityRecent]:
        """Return up to limit activity rows, newest first, from the recent or full table."""
        Model = APIDeviceActivityRecent if recent else APIDeviceActivity

        query = select(Model).order_by(Model.created_at.desc())
        if device_id:
            query = query.where(Model.device_id == device_id)
        query = query.limit(limit)

        result = await self._session.execute(query)
        return [
            row
            for row in result.scalars().all()
            if isinstance(row, (APIDeviceActivity, APIDeviceActivityRecent))
        ]

    async def bulk_create_activities(
        self, activities: list[dict[str, Any]], activity_type: str = "recent"
    ) -> list[APIDeviceActivity | APIDeviceActivityRecent]:
        """Add one activity row per dict; activity_type "recent" picks the recent table."""
        Model = (
            APIDeviceActivityRecent if activity_type == "recent" else APIDeviceActivity
        )

        activity_models = []
        for data in activities:
            model = Model(**data)
            self._session.add(model)
            activity_models.append(model)

        await self._session.flush()
        log.debug(
            f"Bulk created {len(activities)} {activity_type} activities",
            extra={
                "component": "activity",
                "action": "bulk_create",
                "count": len(activities),
            },
        )
        return activity_models


class StatsRepository(BaseRepository):
    """Repository for managing device statistics."""

    async def get_stats(self, device_id: str) -> APIDeviceStats | None:
        """Return the device's stats row, or None."""
        query = select(APIDeviceStats).where(APIDeviceStats.device_id == device_id)
        result = await self._session.execute(query)
        return result.scalar_one_or_none()

    async def update_stats(
        self,
        device_id: str,
        requests: int = 0,
        errors: int = 0,
        endpoints: set[str] | None = None,
    ) -> APIDeviceStats:
        """Add request and error counts, set the endpoint count, and stamp last_activity."""
        query = select(APIDeviceStats).where(APIDeviceStats.device_id == device_id)
        result = await self._session.execute(query)
        stats = result.scalar_one_or_none()

        now = datetime.now(UTC)

        if stats:
            stats.request_count += requests
            stats.error_count += errors
            if endpoints is not None:
                stats.endpoint_count = len(endpoints)
            stats.last_activity = now
        else:
            stats = APIDeviceStats(
                device_id=device_id,
                request_count=requests,
                error_count=errors,
                endpoint_count=len(endpoints) if endpoints else 0,
                last_activity=now,
            )
            self._session.add(stats)

        await self._session.flush()
        return stats

    async def get_device_stats(self, device_id: str) -> dict[str, Any] | None:
        """Return statistics for a device."""
        query = select(APIDeviceStats).where(APIDeviceStats.device_id == device_id)
        result = await self._session.execute(query)
        stats = result.scalar_one_or_none()

        if not stats:
            return None

        token_repo = TokenRepository(self._session)
        tokens = await token_repo.get_active_tokens_for_device(
            device_id, include_revoked=True
        )
        latest_token = tokens[0] if tokens else None

        return {
            "token_created": latest_token.created_at if latest_token else None,
            "token_expires": latest_token.expires_at if latest_token else None,
            "token_revoked": latest_token.revoked if latest_token else None,
            "total_requests": stats.request_count,
            "error_count": stats.error_count,
            "unique_endpoints": stats.endpoint_count,
            "last_activity": stats.last_activity,
        }

    async def get_active_devices(self) -> list[dict[str, Any]]:
        """Return one row per unrevoked, unexpired token with its device's stats."""
        now = datetime.now(UTC)
        query = (
            select(Token, APIDeviceStats)
            .join(APIDeviceStats, Token.device_id == APIDeviceStats.device_id)
            .where(Token.expires_at > now, Token.revoked.is_(False))
        )

        result = await self._session.execute(query)
        rows = result.all()

        return [
            {
                "device_id": token.device_id,
                "token_created": token.created_at,
                "token_expires": token.expires_at,
                "activity_count": stats.request_count if stats else 0,
                "last_activity": stats.last_activity if stats else None,
            }
            for token, stats in rows
        ]
