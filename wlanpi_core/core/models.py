"""SQLAlchemy ORM models for the core database."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from wlanpi_core.core.database import Base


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
