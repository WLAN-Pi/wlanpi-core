"""Data access repositories for the core database."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from wlanpi_core.core.database import BaseRepository
from wlanpi_core.core.logging import get_logger
from wlanpi_core.core.models import (
    APIDevice,
    APIDeviceActivity,
    APIDeviceActivityRecent,
    APIDeviceStats,
    OAuthAccessToken,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthGrant,
    OAuthPendingRequest,
    OAuthRefreshToken,
    Token,
)

if TYPE_CHECKING:
    from wlanpi_core.core.token import BootDeadline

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


def oauth_secret_hash(secret: str) -> str:
    """Return the sha256 hex digest stored in place of an OAuth secret (see hash_token)."""
    return hash_token(secret)


class OAuthRepository(BaseRepository):
    """OAuth clients, pending requests, codes, grants and refresh tokens.

    Request ids, codes and refresh tokens are bearer secrets: methods take the
    plaintext and store and look up only its sha256. Rows carry a BootDeadline
    (``row.deadline``); callers decide what an expired row means.
    """

    async def get_client(self, client_id: str) -> OAuthClient | None:
        """Return the client with client_id, or None."""
        return await self._session.get(OAuthClient, client_id)

    async def add_client(
        self,
        client_id: str,
        redirect_uris: list[str],
        client_name: str | None = None,
        dynamic: bool = True,
    ) -> OAuthClient:
        """Store a new client."""
        return await self.add(
            OAuthClient(
                client_id=client_id,
                client_name=client_name,
                redirect_uris=redirect_uris,
                dynamic=dynamic,
            )
        )

    async def count_dynamic_clients(self) -> int:
        """Return how many clients were registered through DCR."""
        query = select(func.count()).where(OAuthClient.dynamic.is_(True))
        return int((await self._session.execute(query)).scalar_one())

    @staticmethod
    def _idle_dynamic_clients(spare_waiting: bool = True) -> Select[OAuthClient]:
        """DCR clients with no unrevoked grant, by default sparing a sign-in under way.

        An expired but unrevoked grant counts as live. A pending request or an
        unredeemed code means a user is at the consent screen or the client is
        about to redeem; spare_waiting leaves those clients out.
        """
        live = select(OAuthGrant.client_id).where(OAuthGrant.revoked.is_(False))
        query = select(OAuthClient).where(
            OAuthClient.dynamic.is_(True), OAuthClient.client_id.not_in(live)
        )
        if not spare_waiting:
            return query
        pending = select(OAuthPendingRequest.client_id)
        unredeemed = select(OAuthAuthorizationCode.client_id).where(
            OAuthAuthorizationCode.used_at.is_(None)
        )
        return query.where(
            OAuthClient.client_id.not_in(pending),
            OAuthClient.client_id.not_in(unredeemed),
        )

    async def idle_dynamic_clients(self, unused_since: datetime) -> list[OAuthClient]:
        """Return idle DCR clients last used (or created) before unused_since."""
        query = self._idle_dynamic_clients().where(
            func.coalesce(OAuthClient.last_used_at, OAuthClient.created_at)
            < unused_since
        )
        return list((await self._session.execute(query)).scalars())

    async def pending_requests_and_codes(
        self, client_id: str
    ) -> list[OAuthPendingRequest | OAuthAuthorizationCode]:
        """Return every pending request and code of client_id."""
        pending = select(OAuthPendingRequest).where(
            OAuthPendingRequest.client_id == client_id
        )
        codes = select(OAuthAuthorizationCode).where(
            OAuthAuthorizationCode.client_id == client_id
        )
        rows: list[OAuthPendingRequest | OAuthAuthorizationCode] = []
        rows.extend((await self._session.execute(pending)).scalars())
        rows.extend((await self._session.execute(codes)).scalars())
        return rows

    async def all_pending_requests(self) -> list[OAuthPendingRequest]:
        """Return every pending request."""
        return list(
            (await self._session.execute(select(OAuthPendingRequest))).scalars()
        )

    async def all_codes(self) -> list[OAuthAuthorizationCode]:
        """Return every authorization code."""
        query = select(OAuthAuthorizationCode)
        return list((await self._session.execute(query)).scalars())

    async def all_grants(self) -> list[OAuthGrant]:
        """Return every grant, revoked or not."""
        return list((await self._session.execute(select(OAuthGrant))).scalars())

    async def all_refresh_tokens(self) -> list[OAuthRefreshToken]:
        """Return every refresh token row."""
        return list((await self._session.execute(select(OAuthRefreshToken))).scalars())

    async def least_recently_used_idle_client(self) -> OAuthClient | None:
        """Return the DCR client used longest ago with no unrevoked grant.

        A client with a sign-in under way is passed over while another idle
        client exists. When every idle client has one, the oldest goes anyway:
        a pending request needs no sign-in to create, so sparing them all
        would let anyone hold registration at the cap. An expired but
        unrevoked grant still counts as live, so this never needs the clock.
        """
        for spare_waiting in (True, False):
            query = (
                self._idle_dynamic_clients(spare_waiting)
                .order_by(
                    func.coalesce(OAuthClient.last_used_at, OAuthClient.created_at),
                    OAuthClient.created_at,
                )
                .limit(1)
            )
            client = (await self._session.execute(query)).scalar_one_or_none()
            if client is not None:
                return client
        return None

    async def delete_client(self, client: OAuthClient) -> None:
        """Delete a client and every row that refers to it.

        SQLite does not enforce the foreign keys, so children go explicitly.
        """
        grants = select(OAuthGrant.id).where(OAuthGrant.client_id == client.client_id)
        for statement in (
            delete(OAuthRefreshToken).where(OAuthRefreshToken.grant_id.in_(grants)),
            delete(OAuthAccessToken).where(OAuthAccessToken.grant_id.in_(grants)),
            delete(OAuthAuthorizationCode).where(
                OAuthAuthorizationCode.client_id == client.client_id
            ),
            delete(OAuthPendingRequest).where(
                OAuthPendingRequest.client_id == client.client_id
            ),
            delete(OAuthGrant).where(OAuthGrant.client_id == client.client_id),
        ):
            await self._session.execute(statement)
        await self.delete(client)

    async def add_pending_request(
        self,
        request_id: str,
        client_id: str,
        redirect_uri: str,
        state: str | None,
        code_challenge: str,
        scope: str,
        resources: list[str],
        deadline: BootDeadline,
    ) -> OAuthPendingRequest:
        """Store a validated authorize request under the hash of request_id."""
        row = OAuthPendingRequest(
            request_hash=oauth_secret_hash(request_id),
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            scope=scope,
            resources=resources,
        )
        row.set_deadline(deadline)
        return await self.add(row)

    async def get_pending_request(self, request_id: str) -> OAuthPendingRequest | None:
        """Return the pending request for request_id, or None."""
        return await self._session.get(
            OAuthPendingRequest, oauth_secret_hash(request_id)
        )

    async def take_pending_request(self, request_id: str) -> OAuthPendingRequest | None:
        """Delete the pending request and return its row, so it works once.

        One DELETE ... RETURNING statement removes the row and returns it, so
        a request id is consumed by the first caller only.
        """
        result = await self._session.execute(
            delete(OAuthPendingRequest)
            .where(OAuthPendingRequest.request_hash == oauth_secret_hash(request_id))
            .returning(OAuthPendingRequest)
        )
        return result.scalars().first()

    async def add_code(
        self,
        code: str,
        request: OAuthPendingRequest,
        username: str,
        password_fingerprint: str,
        deadline: BootDeadline,
    ) -> OAuthAuthorizationCode:
        """Store an authorization code for an approved request, by hash only."""
        row = OAuthAuthorizationCode(
            code_hash=oauth_secret_hash(code),
            client_id=request.client_id,
            redirect_uri=request.redirect_uri,
            code_challenge=request.code_challenge,
            scope=request.scope,
            resources=list(request.resources),
            username=username,
            password_fingerprint=password_fingerprint,
        )
        row.set_deadline(deadline)
        return await self.add(row)

    async def get_code(self, code: str) -> OAuthAuthorizationCode | None:
        """Return the code row for code, used or not, or None."""
        return await self._session.get(OAuthAuthorizationCode, oauth_secret_hash(code))

    async def mark_code_used(
        self, code: OAuthAuthorizationCode, grant: OAuthGrant
    ) -> None:
        """Record that code was redeemed for grant; a later replay finds used_at set."""
        code.used_at = datetime.now(UTC)
        code.grant_id = grant.id
        await self._session.flush()

    async def add_grant(
        self,
        username: str,
        client_id: str,
        scope: str,
        resources: list[str],
        password_fingerprint: str,
        deadline: BootDeadline,
    ) -> OAuthGrant:
        """Store a grant; deadline is its absolute lifetime."""
        row = OAuthGrant(
            username=username,
            client_id=client_id,
            scope=scope,
            resources=resources,
            password_fingerprint=password_fingerprint,
        )
        row.set_deadline(deadline)
        return await self.add(row)

    async def get_grant(self, grant_id: int) -> OAuthGrant | None:
        """Return the grant with grant_id, or None."""
        return await self._session.get(OAuthGrant, grant_id)

    async def revoke_grant(self, grant_id: int) -> None:
        """Revoke a grant and every access token issued under it.

        Its refresh tokens stop working because their grant is revoked.
        """
        await self._session.execute(
            update(OAuthGrant).where(OAuthGrant.id == grant_id).values(revoked=True)
        )
        token_ids = select(OAuthAccessToken.token_id).where(
            OAuthAccessToken.grant_id == grant_id
        )
        await self._session.execute(
            update(Token).where(Token.id.in_(token_ids)).values(revoked=True)
        )
        # Retire the family's refresh tokens so a later use counts as reuse.
        await self._session.execute(
            update(OAuthRefreshToken)
            .where(
                OAuthRefreshToken.grant_id == grant_id,
                OAuthRefreshToken.rotated_at.is_(None),
            )
            .values(rotated_at=datetime.now(UTC))
        )
        await self._session.flush()

    async def revoke_user_grants(self, username: str) -> int:
        """Revoke every unrevoked grant of username; return how many."""
        query = select(OAuthGrant.id).where(
            OAuthGrant.username == username, OAuthGrant.revoked.is_(False)
        )
        grant_ids = list((await self._session.execute(query)).scalars())
        for grant_id in grant_ids:
            await self.revoke_grant(grant_id)
        return len(grant_ids)

    async def user_grants(
        self, username: str
    ) -> list[tuple[OAuthGrant, OAuthClient | None, datetime | None]]:
        """Return username's grants, newest first, with client and last token issue.

        The last issue time is the newest access token minted under the
        grant (login or refresh), which is when the client last used it.
        """
        last_issued = (
            select(
                OAuthAccessToken.grant_id,
                func.max(Token.created_at).label("last_used"),
            )
            .join(Token, Token.id == OAuthAccessToken.token_id)
            .group_by(OAuthAccessToken.grant_id)
            .subquery()
        )
        query = (
            select(OAuthGrant, OAuthClient, last_issued.c.last_used)
            .outerjoin(OAuthClient, OAuthClient.client_id == OAuthGrant.client_id)
            .outerjoin(last_issued, last_issued.c.grant_id == OAuthGrant.id)
            .where(OAuthGrant.username == username)
            .order_by(OAuthGrant.created_at.desc(), OAuthGrant.id.desc())
        )
        rows = (await self._session.execute(query)).all()
        return [(row[0], row[1], row[2]) for row in rows]

    async def get_access_token_link(
        self, token_value: str
    ) -> tuple[Token, OAuthGrant] | None:
        """Return the tokens row and grant of an OAuth access token, or None."""
        query = (
            select(Token, OAuthGrant)
            .join(OAuthAccessToken, OAuthAccessToken.token_id == Token.id)
            .join(OAuthGrant, OAuthGrant.id == OAuthAccessToken.grant_id)
            .where(Token.token_hash == hash_token(token_value))
        )
        row = (await self._session.execute(query)).first()
        return None if row is None else (row[0], row[1])

    async def link_access_token(self, grant: OAuthGrant, token: Token) -> None:
        """Record that token (a tokens row) was issued under grant."""
        await self.add(OAuthAccessToken(token_id=token.id, grant_id=grant.id))

    async def add_refresh_token(
        self, token: str, grant: OAuthGrant, deadline: BootDeadline
    ) -> OAuthRefreshToken:
        """Store a refresh token for grant, by hash only; deadline is sliding."""
        row = OAuthRefreshToken(token_hash=oauth_secret_hash(token), grant_id=grant.id)
        row.set_deadline(deadline)
        return await self.add(row)

    async def get_refresh_token(self, token: str) -> OAuthRefreshToken | None:
        """Return the refresh token row for token, rotated or not, or None."""
        return await self._session.get(OAuthRefreshToken, oauth_secret_hash(token))

    async def rotate_refresh_token(
        self, old: OAuthRefreshToken, new_token: str, deadline: BootDeadline
    ) -> OAuthRefreshToken:
        """Mark old as rotated and store new_token for the same grant.

        A later lookup of old finds rotated_at set, which is reuse.
        """
        old.rotated_at = datetime.now(UTC)
        row = OAuthRefreshToken(
            token_hash=oauth_secret_hash(new_token), grant_id=old.grant_id
        )
        row.set_deadline(deadline)
        return await self.add(row)
