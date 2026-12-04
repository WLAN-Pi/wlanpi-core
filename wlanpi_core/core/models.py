"""SQLAlchemy ORM models for the core database."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from wlanpi_core.core.database import Base

if TYPE_CHECKING:
    from wlanpi_core.core.token import BootDeadline


class SigningKey(Base):
    """Key used to sign and verify tokens, stored Fernet-encrypted (CORE-0b).

    `key` holds `fernet:<token>`; a value without that prefix is a key that
    has not been encrypted yet (only possible without a SecurityManager).
    """

    __tablename__ = "signing_keys"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), nullable=True
    )
    tokens: Mapped[list[Token]] = relationship(
        "Token", back_populates="signing_key", cascade="all, delete-orphan"
    )


class Token(Base):
    """Issued token with its device and signing key."""

    __tablename__ = "tokens"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # sha256 hex of the JWT; the token itself is never stored (CORE-0b).
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)

    key_id: Mapped[int] = mapped_column(ForeignKey("signing_keys.id"), nullable=False)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.device_id"), nullable=False
    )

    signing_key: Mapped[SigningKey] = relationship(
        "SigningKey", back_populates="tokens"
    )
    device: Mapped[APIDevice] = relationship("APIDevice", back_populates="tokens")


class APIDevice(Base):
    """API client device with first-seen and last-seen timestamps."""

    __tablename__ = "devices"

    device_id: Mapped[str] = mapped_column(String, primary_key=True)
    first_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    tokens: Mapped[list[Token]] = relationship(
        "Token", back_populates="device", cascade="all, delete-orphan"
    )
    stats: Mapped[APIDeviceStats | None] = relationship(
        "APIDeviceStats",
        back_populates="device",
        uselist=False,
        cascade="all, delete-orphan",
    )
    activities: Mapped[list[APIDeviceActivity]] = relationship(
        "APIDeviceActivity", back_populates="device", cascade="all, delete-orphan"
    )


class APIDeviceActivity(Base):
    """Model for tracking device activities and API interactions."""

    __tablename__ = "device_activity"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.device_id"), nullable=False
    )
    endpoint: Mapped[str] = mapped_column(String, nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)

    device: Mapped[APIDevice] = relationship("APIDevice", back_populates="activities")


class APIDeviceActivityRecent(Base):
    """Model for recent device activities."""

    __tablename__ = "device_activity_recent"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.device_id"), nullable=False
    )
    endpoint: Mapped[str] = mapped_column(String, nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)


class APIDeviceStats(Base):
    """Model for tracking device-level statistics."""

    __tablename__ = "device_stats"

    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.device_id"), primary_key=True
    )
    request_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    endpoint_count: Mapped[int] = mapped_column(Integer, default=0)
    last_activity: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    device: Mapped[APIDevice] = relationship("APIDevice", back_populates="stats")


class BootDeadlineColumns:
    """Columns that persist a BootDeadline; see core.token.BootDeadline."""

    boot_id: Mapped[str] = mapped_column(String, nullable=False)
    boottime_deadline: Mapped[float] = mapped_column(Float, nullable=False)
    wall_start: Mapped[float] = mapped_column(Float, nullable=False)
    wall_deadline: Mapped[float] = mapped_column(Float, nullable=False)

    @property
    def deadline(self) -> BootDeadline:
        """Return the stored deadline; call expired() on it to check it."""
        from wlanpi_core.core.token import BootDeadline  # token imports models

        return BootDeadline(
            self.boot_id, self.boottime_deadline, self.wall_start, self.wall_deadline
        )

    def set_deadline(self, deadline: BootDeadline) -> None:
        """Store deadline, which must be bound to a boot."""
        if deadline.boot_id is None:
            raise ValueError("OAuth deadlines must be boot-bound")
        self.boot_id = deadline.boot_id
        self.boottime_deadline = deadline.boottime_deadline
        self.wall_start = deadline.wall_start
        self.wall_deadline = deadline.wall_deadline


class OAuthClient(Base):
    """OAuth public client, registered through DCR or preseeded (first party)."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String, primary_key=True)
    client_name: Mapped[str | None] = mapped_column(String, nullable=True)
    redirect_uris: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    dynamic: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OAuthPendingRequest(BootDeadlineColumns, Base):
    """Validated authorize request waiting for login and consent."""

    __tablename__ = "oauth_pending_requests"

    request_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_clients.client_id"), nullable=False
    )
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str | None] = mapped_column(Text, nullable=True)
    code_challenge: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    resources: Mapped[list[str]] = mapped_column(JSON, nullable=False)


class OAuthAuthorizationCode(BootDeadlineColumns, Base):
    """Authorization code issued after consent; single use."""

    __tablename__ = "oauth_authorization_codes"

    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_clients.client_id"), nullable=False
    )
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    code_challenge: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    resources: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    username: Mapped[str] = mapped_column(String, nullable=False)
    password_fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Grant issued from this code, so a replayed code can revoke it.
    grant_id: Mapped[int | None] = mapped_column(
        ForeignKey("oauth_grants.id"), nullable=True
    )


class OAuthGrant(BootDeadlineColumns, Base):
    """A user's consent for a client; the deadline is the absolute grant lifetime."""

    __tablename__ = "oauth_grants"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String, nullable=False, index=True)
    client_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_clients.client_id"), nullable=False
    )
    scope: Mapped[str] = mapped_column(String, nullable=False)
    resources: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    password_fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class OAuthRefreshToken(BootDeadlineColumns, Base):
    """Refresh token of a grant; the deadline is its sliding lifetime."""

    __tablename__ = "oauth_refresh_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    grant_id: Mapped[int] = mapped_column(
        ForeignKey("oauth_grants.id"), nullable=False, index=True
    )
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OAuthAccessToken(Base):
    """Links an issued access token (a tokens row) to its grant."""

    __tablename__ = "oauth_access_tokens"

    token_id: Mapped[int] = mapped_column(ForeignKey("tokens.id"), primary_key=True)
    grant_id: Mapped[int] = mapped_column(
        ForeignKey("oauth_grants.id"), nullable=False, index=True
    )
