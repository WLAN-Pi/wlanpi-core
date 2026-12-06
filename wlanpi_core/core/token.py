"""JWT token issuance, validation, and signing key management."""

import base64
import binascii
import json
import math
import secrets
import time
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from authlib.deprecate import AuthlibDeprecationWarning
from cryptography.fernet import Fernet
from sqlalchemy import Integer, func, select, text, update
from sqlalchemy import exc as sqlalchemy_exc
from sqlalchemy.ext.asyncio import AsyncSession

from wlanpi_core.core.config import settings
from wlanpi_core.core.logging import get_logger
from wlanpi_core.core.models import SigningKey, Token
from wlanpi_core.core.repositories import (
    DeviceRepository,
    TokenRepository,
    hash_token,
)
from wlanpi_core.core.security import (
    SecurityInitError,
    open_signing_key,
    seal_signing_key,
)
from wlanpi_core.services import system_service

# ponytail: authlib.jose warns on import; drop with the joserfc migration (#168).
with warnings.catch_warnings():
    warnings.simplefilter("ignore", AuthlibDeprecationWarning)
    from authlib.jose import JoseError, jwt

log = get_logger(__name__)

AUTH_CLOCK_NOT_SET = "AUTH_CLOCK_NOT_SET"
CLOCK_SKEW_TOLERANCE_SEC = 30


def current_boot_id() -> str:
    """Kernel boot id; changes on every reboot."""
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not boot_id:
        raise RuntimeError("Kernel boot ID is empty")
    return boot_id


def current_boottime() -> float:
    """Seconds since boot, including suspend time."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def current_wall_time() -> float:
    """Return the current Unix timestamp in UTC."""
    return datetime.now(UTC).timestamp()


class SKeyError(Exception):
    """Raised on signing key errors."""


class JWTError(Exception):
    """Raised on JWT errors."""


@dataclass(frozen=True)
class BootDeadline:
    """A deadline on the boot clock that falls back to the wall clock after a reboot.

    On the boot that set it, only CLOCK_BOOTTIME counts, so a wall-clock jump
    neither expires nor extends it. After a reboot the wall clock decides; a
    wall clock behind the start time (NTP not synced yet) raises
    ``JWTError(AUTH_CLOCK_NOT_SET)`` rather than extending the deadline, and a
    clock that jumped forward can only expire it early. ``boot_id`` is None for
    a deadline with no boot binding (legacy tokens without ``bid``/``bexp``),
    which always uses the wall clock.
    """

    boot_id: str | None
    boottime_deadline: float
    wall_start: float
    wall_deadline: float

    @classmethod
    def after(cls, lifetime_seconds: float) -> "BootDeadline":
        """Return a deadline lifetime_seconds from now on this boot."""
        wall_now = current_wall_time()
        return cls(
            boot_id=current_boot_id(),
            boottime_deadline=current_boottime() + lifetime_seconds,
            wall_start=wall_now,
            wall_deadline=wall_now + lifetime_seconds,
        )

    def expired(self) -> bool:
        """Return whether the deadline has passed.

        Raises:
            JWTError: ``AUTH_CLOCK_NOT_SET`` after a reboot while the wall
                clock is more than CLOCK_SKEW_TOLERANCE_SEC behind the start.
        """
        if self.boot_id is not None and self.boot_id == current_boot_id():
            return current_boottime() >= self.boottime_deadline
        now = current_wall_time()
        if now + CLOCK_SKEW_TOLERANCE_SEC < self.wall_start:
            raise JWTError(AUTH_CLOCK_NOT_SET)
        return now >= self.wall_deadline


@dataclass
class TokenValidationResult:
    """Result of token validation containing validation status and metadata."""

    is_valid: bool
    payload: dict[str, Any] | None = None
    error: str | None = None
    token: str | None = None
    device_id: str | None = None
    key_id: int | None = None

    def __post_init__(self) -> None:
        """Validate required fields based on validation status."""
        if self.is_valid:
            if not self.token:
                raise ValueError("Valid tokens must have a token value")
            if not self.payload:
                raise ValueError("Valid tokens must have a payload")
            if "did" in self.payload and not self.device_id:
                self.device_id = self.payload["did"]
            if "kid" in self.payload and not self.key_id:
                self.key_id = int(self.payload["kid"])
        else:
            if not self.error:
                raise ValueError("Invalid tokens must have an error message")

    def _claim(self, name: str) -> Any:
        return (self.payload or {}).get(name)

    @property
    def audience(self) -> list[str] | None:
        """Return the aud claim as a list; None for legacy tokens without one."""
        aud = self._claim("aud")
        if aud is None:
            return None
        return [aud] if isinstance(aud, str) else list(aud)

    @property
    def scope(self) -> str | None:
        """Return the OAuth scope claim, if any."""
        return self._claim("scope")

    @property
    def user(self) -> str | None:
        """Return the local account (usr) an OAuth token acts for, if any."""
        return self._claim("usr")

    @property
    def client_id(self) -> str | None:
        """Return the OAuth client id (cid); set only on OAuth tokens."""
        return self._claim("cid")

    @property
    def grant_id(self) -> int | None:
        """Return the OAuth grant id (gid), if any."""
        return self._claim("gid")

    @property
    def exp(self) -> datetime | None:
        """Get expiration time if payload exists."""
        if not self.payload or "exp" not in self.payload:
            return None
        try:
            return datetime.fromtimestamp(self.payload["exp"], tz=UTC)
        except (TypeError, ValueError):
            return None

    @property
    def iat(self) -> datetime | None:
        """Get issued-at time if payload exists."""
        if not self.payload or "iat" not in self.payload:
            return None
        try:
            return datetime.fromtimestamp(self.payload["iat"], tz=UTC)
        except (TypeError, ValueError):
            return None

    def __str__(self) -> str:
        """Human readable representation."""
        if self.is_valid:
            return f"Valid token for device {self.device_id} (expires {self.exp})"
        return f"Invalid token: {self.error}"

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for API responses."""
        return {
            "valid": self.is_valid,
            "error": self.error if not self.is_valid else None,
            "device_id": self.device_id,
            "expires_at": self.exp.isoformat() if self.exp else None,
            "issued_at": self.iat.isoformat() if self.iat else None,
        }


def _new_key_material() -> str:
    """Return a new random HS256 signing key."""
    return base64.b64encode(secrets.token_bytes(32)).decode("utf-8")


class TokenManager:
    """Manage token issuance, validation, and signing key rotation."""

    def __init__(self, app_state: Any) -> None:
        """Keep the application state that holds db_manager."""
        self.app_state = app_state

    def _fernet(self) -> Fernet | None:
        """Return the SecurityManager's Fernet, or None when app_state has none.

        The app always initializes a SecurityManager before the TokenManager,
        so keys are encrypted on devices. Only an app_state without a
        security_manager (unit tests) stores keys unencrypted. A
        SecurityManager whose key is not loaded raises SecurityInitError
        rather than falling back to plaintext.
        """
        security_manager = getattr(self.app_state, "security_manager", None)
        if security_manager is None:
            return None
        return cast(Fernet, security_manager.fernet)

    def _seal(self, raw_key: str) -> str:
        return seal_signing_key(raw_key, self._fernet())

    def _open(self, signing_key: SigningKey) -> str:
        return open_signing_key(signing_key.key, self._fernet())

    def _normalize_token(self, token: str | bytes) -> str:
        """Normalize and validate JWT token format."""
        if isinstance(token, bytes):
            try:
                token = token.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise JWTError("Invalid token encoding") from exc
        token = token.strip()
        if token.startswith(("b'", 'b"')) and token.endswith(token[1]):
            token = token[2:-1]

        parts = token.split(".")
        if len(parts) != 3:
            raise JWTError(f"Invalid JWT format - expected 3 parts, got {len(parts)}")

        header_b64 = parts[0].rstrip("=")
        header_b64 += "=" * ((4 - len(header_b64) % 4) % 4)
        try:
            header = json.loads(base64.urlsafe_b64decode(header_b64).decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise JWTError("Header validation failed") from exc

        token_type = header.get("typ", "JWT") if isinstance(header, dict) else None
        if (
            not isinstance(token_type, str)
            or token_type.upper() != "JWT"
            or header.get("alg") != "HS256"
        ):
            raise JWTError("Invalid token header")

        return token

    async def _get_or_create_signing_key(self, session: AsyncSession) -> SigningKey:
        """Return the active signing key; creating one revokes tokens of every other key."""
        query = select(SigningKey).where(SigningKey.active.is_(True))
        result = await session.execute(query)
        skey = result.scalar_one_or_none()

        if skey:
            try:
                self._open(skey)
            except SecurityInitError:
                log.warning(
                    "Active signing key %s does not decrypt with the encryption "
                    "key file; issuing a new signing key and revoking its tokens",
                    skey.id,
                )
            else:
                log.debug(
                    "Got active signing key from database", extra={"key_id": skey.id}
                )
                return skey

        deactivate_keys = (
            update(SigningKey).where(SigningKey.active.is_(True)).values(active=False)
        )
        await session.execute(deactivate_keys)

        new_key = SigningKey(key=self._seal(_new_key_material()), active=True)
        session.add(new_key)
        await session.flush()

        revoke_tokens = (
            update(Token)
            .where(
                Token.key_id != new_key.id,
                Token.revoked.is_(False),
            )
            .values(revoked=True)
        )
        await session.execute(revoke_tokens)

        log.debug(
            "Created new signing key",
            extra={
                "component": "auth",
                "action": "create_signing_key",
                "key_id": new_key.id,
            },
        )

        return new_key

    async def create_token(
        self,
        device_id: str,
        expires_delta: timedelta | None = None,
        *,
        audience: list[str] | None = None,
        scope: str | None = None,
        user: str | None = None,
        client_id: str | None = None,
        grant_id: int | None = None,
    ) -> str:
        """Create and store a JWT for device_id; lifetime defaults to ACCESS_TOKEN_EXPIRE_DAYS.

        The OAuth arguments add the aud, scope, usr, cid and gid claims. Left
        unset, the token carries none of them, exactly as before OAuth.
        """
        max_retries = 3
        retry_count = 0

        while retry_count < max_retries:
            async with self.app_state.db_manager.session() as session:
                try:
                    async with session.begin():
                        # Serialize active-key selection with key rotation.
                        await session.execute(text("BEGIN IMMEDIATE"))
                        jwt_token, _ = await self.mint_token(
                            session,
                            device_id,
                            expires_delta,
                            audience=audience,
                            scope=scope,
                            user=user,
                            client_id=client_id,
                            grant_id=grant_id,
                        )
                    return jwt_token

                except sqlalchemy_exc.IntegrityError as e:
                    retry_count += 1
                    if retry_count >= max_retries:
                        log.exception(
                            "Token creation failed after retries",
                            extra={
                                "component": "auth",
                                "action": "create_token_error",
                                "device_id": device_id,
                                "error": str(e),
                                "retries": retry_count,
                            },
                        )
                        raise
                    continue
                except Exception as e:
                    log.exception(
                        "Token creation failed",
                        extra={
                            "component": "auth",
                            "action": "create_token_error",
                            "device_id": device_id,
                            "error": str(e),
                        },
                    )
                    raise

        raise RuntimeError("Token creation retry loop exited unexpectedly")

    async def mint_token(
        self,
        session: AsyncSession,
        device_id: str,
        expires_delta: timedelta | None = None,
        *,
        audience: list[str] | None = None,
        scope: str | None = None,
        user: str | None = None,
        client_id: str | None = None,
        grant_id: int | None = None,
    ) -> tuple[str, Token]:
        """Sign a JWT and add its tokens row inside the caller's write transaction.

        The caller must already hold the write lock (BEGIN IMMEDIATE), which
        serializes signing-key selection with key rotation. OAuth uses this
        to store a token together with the grant rows it belongs to.
        """
        oauth_claims = {
            name: value
            for name, value in (
                ("aud", audience),
                ("scope", scope),
                ("usr", user),
                ("cid", client_id),
                ("gid", grant_id),
            )
            if value is not None
        }
        lifetime = expires_delta or timedelta(days=settings.ACCESS_TOKEN_EXPIRE_DAYS)
        deadline = BootDeadline.after(lifetime.total_seconds())
        expires = datetime.fromtimestamp(deadline.wall_deadline, UTC)

        await DeviceRepository(session).get_or_create_device(device_id)
        signing_key = await self._get_or_create_signing_key(session)
        claims = {
            "sub": system_service.get_hostname(),
            "iss": "wlanpi-core",
            "did": device_id,
            "exp": int(expires.timestamp()),
            "iat": int(deadline.wall_start),
            "kid": str(signing_key.id),
            "jti": secrets.token_hex(16),
            "bid": deadline.boot_id,
            "bexp": deadline.boottime_deadline,
            **oauth_claims,
        }
        jwt_token = jwt.encode(
            header={"alg": "HS256", "kid": str(signing_key.id)},
            payload=claims,
            key=self._open(signing_key),
        ).decode("utf-8")
        token_model = Token(
            token_hash=hash_token(jwt_token),
            device_id=device_id,
            key_id=signing_key.id,
            expires_at=expires,
        )
        session.add(token_model)
        await session.flush()
        return jwt_token, token_model

    @staticmethod
    def _numeric_claim(payload: dict[str, Any], name: str) -> int | float:
        value = payload.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise JWTError(f"Invalid {name} claim")
        try:
            if not math.isfinite(value):
                raise JWTError(f"Invalid {name} claim")
        except OverflowError as exc:
            raise JWTError(f"Invalid {name} claim") from exc
        return value

    @staticmethod
    def _validate_audience(payload: dict[str, Any]) -> None:
        """Require the core audience in aud when a token has one.

        Legacy tokens carry no aud and are accepted. Every token path calls
        verify_token, so the REST API and the capture WebSocket both enforce it.
        """
        if "aud" not in payload:
            return
        aud = payload["aud"]
        audiences = [aud] if isinstance(aud, str) else aud
        if not isinstance(audiences, list) or not all(
            isinstance(item, str) for item in audiences
        ):
            raise JWTError("Invalid aud claim")
        if settings.OAUTH_CORE_AUDIENCE not in audiences:
            raise JWTError("Invalid audience")

    @classmethod
    def _validate_lifetime(cls, payload: Any) -> None:
        iat = cls._numeric_claim(payload, "iat")
        exp = cls._numeric_claim(payload, "exp")
        if exp <= iat:
            raise JWTError("Invalid token lifetime")

        has_bid = "bid" in payload
        has_bexp = "bexp" in payload
        if has_bid != has_bexp:
            raise JWTError("Invalid boot lifetime claims")

        bid = None
        bexp: int | float = 0
        if has_bid:
            bid = payload["bid"]
            if not isinstance(bid, str) or not bid:
                raise JWTError("Invalid bid claim")
            bexp = cls._numeric_claim(payload, "bexp")
            if bexp < 0:
                raise JWTError("Invalid bexp claim")

        if BootDeadline(bid, bexp, iat, exp).expired():
            raise JWTError("Token expired")

    async def verify_token(self, token: str) -> TokenValidationResult:
        """Verify JWT token and return validation result."""
        try:
            normalized_token = self._normalize_token(token)
        except JWTError as exc:
            return TokenValidationResult(is_valid=False, error=str(exc))

        # ponytail: verify local SQLite on every request; add a token cache only
        # if profiling shows this path is a bottleneck.
        async with self.app_state.db_manager.session() as session:
            token_model = await TokenRepository(session).get_token_by_value(
                normalized_token
            )
            if not token_model:
                return TokenValidationResult(is_valid=False, error="Token not found")
            if token_model.revoked:
                return TokenValidationResult(is_valid=False, error="Token revoked")

            signing_key = token_model.signing_key
            if not signing_key or not signing_key.active:
                return TokenValidationResult(
                    is_valid=False, error="Invalid signing key"
                )

            try:
                payload = jwt.decode(normalized_token, self._open(signing_key))
                for claim in ("sub", "iss", "did", "kid", "jti", "iat", "exp"):
                    if claim not in payload:
                        raise JWTError(f"Missing required claim: {claim}")
                if payload["iss"] != "wlanpi-core":
                    raise JWTError("Invalid issuer")
                if not payload["did"]:
                    raise JWTError("Invalid device ID")
                if str(payload["kid"]) != str(token_model.key_id):
                    raise JWTError("Invalid signing key claim")
                if "cid" in payload and not settings.OAUTH_ENABLED:
                    raise JWTError("OAuth is disabled")
                self._validate_audience(payload)
                self._validate_lifetime(payload)
            except (JoseError, JWTError, SecurityInitError) as exc:
                return TokenValidationResult(is_valid=False, error=str(exc))

            if payload.get("gid") is not None:
                from wlanpi_core.core.oauth import (  # oauth imports token
                    grant_still_allowed,
                )

                if not await grant_still_allowed(session, payload["gid"]):
                    return TokenValidationResult(
                        is_valid=False, error="Account can no longer authorize"
                    )

            return TokenValidationResult(
                is_valid=True,
                payload=payload,
                token=normalized_token,
                device_id=token_model.device_id,
                key_id=token_model.key_id,
            )

    async def revoke_token(self, token: str) -> dict[str, Any]:
        """Revoke one token and return a status dict."""
        token = self._normalize_token(token)

        async with self.app_state.db_manager.session() as session:
            try:
                token_repo = TokenRepository(session)
                token_model = await token_repo.get_token_by_value(token)

                if not token_model:
                    return {"status": "warning", "message": "Token not found"}

                if token_model.revoked:
                    return {
                        "status": "info",
                        "message": "Token already revoked",
                        "device_id": token_model.device_id,
                    }

                token_model.revoked = True
                await session.commit()

                return {
                    "status": "success",
                    "message": "Token revoked",
                    "device_id": token_model.device_id,
                }

            except Exception as e:
                log.exception(
                    "Token revocation failed",
                    extra={
                        "component": "auth",
                        "action": "token_revocation_error",
                        "error": str(e),
                    },
                )
                raise

    async def revoke_device_tokens(self, device_id: str) -> int:
        """Revoke every token issued for ``device_id``; returns how many changed.

        Expiry is not consulted: the wall clock may be wrong this early in boot.
        """
        async with self.app_state.db_manager.session() as session:
            tokens = await TokenRepository(session).get_active_tokens_for_device(
                device_id, include_revoked=True
            )
            live = [token_model for token_model in tokens if not token_model.revoked]
            for token_model in live:
                token_model.revoked = True
            await session.commit()
            return len(live)

    async def rotate_key(self) -> tuple[int, str]:
        """Replace the active signing key and revoke older keys' tokens; return (id, key)."""
        async with self.app_state.db_manager.session() as session:
            try:
                await session.begin()

                deactivate_keys = (
                    update(SigningKey)
                    .where(SigningKey.active.is_(True))
                    .values(active=False)
                )
                await session.execute(deactivate_keys)

                raw_key = _new_key_material()
                new_key = SigningKey(key=self._seal(raw_key), active=True)

                session.add(new_key)
                await session.flush()

                revoke_tokens = (
                    update(Token)
                    .where(
                        Token.key_id != new_key.id,
                        Token.revoked.is_(False),
                    )
                    .values(revoked=True)
                )
                await session.execute(revoke_tokens)

                await session.commit()

                log.debug(
                    "Rotated signing key",
                    extra={
                        "component": "auth",
                        "action": "rotate_key",
                        "new_key_id": new_key.id,
                    },
                )
                return new_key.id, raw_key
            except Exception as e:
                await session.rollback()
                log.exception(
                    "Failed to rotate signing key",
                    extra={
                        "component": "auth",
                        "action": "key_rotation_error",
                        "error": str(e),
                    },
                )
                raise

    async def get_all_keys(self) -> list[dict[str, Any]]:
        """Return every signing key, newest first, with its unrevoked token count."""
        async with self.app_state.db_manager.session() as session:
            try:
                query = select(SigningKey).order_by(SigningKey.created_at.desc())
                result = await session.execute(query)
                keys = result.scalars().all()

                key_list = []
                for key in keys:
                    token_count = await self._count_tokens_for_key(session, key.id)
                    key_list.append(
                        {
                            "id": key.id,
                            "active": key.active,
                            "created_at": key.created_at.isoformat(),
                            "token_count": token_count,
                        }
                    )

                return key_list

            except Exception as e:
                log.exception(
                    "Failed to retrieve signing keys",
                    extra={
                        "component": "auth",
                        "action": "get_keys_error",
                        "error": str(e),
                    },
                )
                raise

    async def _count_tokens_for_key(self, session: AsyncSession, key_id: int) -> int:
        """Count unrevoked tokens signed with key_id."""
        query = (
            select(func.count())
            .select_from(Token)
            .where(
                Token.key_id == key_id,
                Token.revoked.is_(False),
            )
        )
        result = await session.execute(query)
        return result.scalar_one()

    async def verify_db_state(self) -> dict[str, Any]:
        """Return token statistics and the unrevoked tokens."""
        try:
            async with self.app_state.db_manager.session() as session:
                now = datetime.now(UTC)

                stats_query = select(
                    func.count().label("total"),
                    func.sum(func.cast(Token.revoked, Integer)).label("revoked"),
                    func.sum(func.cast(Token.expires_at < now, Integer)).label(
                        "expired"
                    ),
                    func.min(Token.expires_at).label("earliest_expiry"),
                    func.max(Token.expires_at).label("latest_expiry"),
                )
                stats_result = await session.execute(stats_query)
                stats = stats_result.mappings().one()

                active_tokens_query = (
                    select(
                        Token.device_id,
                        Token.expires_at,
                        Token.revoked,
                    )
                    .where(
                        Token.revoked.is_(False),
                    )
                    .order_by(Token.expires_at.desc())
                )
                active_tokens_result = await session.execute(active_tokens_query)
                active_tokens = active_tokens_result.mappings().all()

                return {
                    "statistics": {
                        "total_tokens": stats["total"],
                        "revoked_tokens": stats["revoked"] or 0,
                        "expired_tokens": stats["expired"] or 0,
                        "earliest_expiry": (
                            stats["earliest_expiry"].isoformat()
                            if stats["earliest_expiry"]
                            else None
                        ),
                        "latest_expiry": (
                            stats["latest_expiry"].isoformat()
                            if stats["latest_expiry"]
                            else None
                        ),
                    },
                    "active_tokens": [
                        {
                            "device_id": token["device_id"],
                            "expires_at": token["expires_at"].isoformat(),
                            "revoked": token["revoked"],
                        }
                        for token in active_tokens
                    ],
                }

        except Exception as e:
            log.exception(
                "Failed to verify database state",
                extra={
                    "component": "auth",
                    "action": "db_state_verification_error",
                    "error": str(e),
                },
            )
            return {"error": str(e)}
