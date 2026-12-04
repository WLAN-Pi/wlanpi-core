"""OAuth tables

Revision ID: f9e9a52db97b
Revises: c3a5e9f0b1d2
Create Date: 2026-12-02 00:00:00.000000

New tables only, for the OAuth authorization server. Startup still creates
them with create_all; runtime Alembic is a separate change (CORE-0a).

Every create is guarded on the table (or index) not existing yet: a device
that ran the OAuth stack before CORE-0a already has these tables from
create_all, and its database has no alembic_version, so the startup stamp
puts it at the baseline and this revision then runs against live tables.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f9e9a52db97b"
down_revision: Union[str, None] = "c3a5e9f0b1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_tables() -> set[str]:
    """Return the table names already present in the database."""
    return set(sa.inspect(op.get_bind()).get_table_names())


def _create_table_if_missing(name: str, *args: sa.Column, **kwargs: object) -> None:
    """Create the table only when startup's create_all has not made it."""
    if name not in _existing_tables():
        op.create_table(name, *args, **kwargs)


def _create_index_if_missing(
    name: str, table: str, columns: list[str], **kwargs: object
) -> None:
    """Create the index only when it is not on the table yet."""
    existing = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}
    if name not in existing:
        op.create_index(op.f(name), table, columns, **kwargs)


def upgrade() -> None:
    _create_table_if_missing(
        "oauth_clients",
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("client_name", sa.String(), nullable=True),
        sa.Column("redirect_uris", sa.JSON(), nullable=False),
        sa.Column("dynamic", sa.Boolean(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("client_id", name=op.f("pk_oauth_clients")),
    )
    _create_table_if_missing(
        "oauth_grants",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("resources", sa.JSON(), nullable=False),
        sa.Column("password_fingerprint", sa.String(), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("boot_id", sa.String(), nullable=False),
        sa.Column("boottime_deadline", sa.Float(), nullable=False),
        sa.Column("wall_start", sa.Float(), nullable=False),
        sa.Column("wall_deadline", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["oauth_clients.client_id"],
            name=op.f("fk_oauth_grants_client_id_oauth_clients"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_oauth_grants")),
    )
    _create_index_if_missing(
        op.f("ix_oauth_grants_username"), "oauth_grants", ["username"], unique=False
    )
    _create_table_if_missing(
        "oauth_pending_requests",
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("code_challenge", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("resources", sa.JSON(), nullable=False),
        sa.Column("boot_id", sa.String(), nullable=False),
        sa.Column("boottime_deadline", sa.Float(), nullable=False),
        sa.Column("wall_start", sa.Float(), nullable=False),
        sa.Column("wall_deadline", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["oauth_clients.client_id"],
            name=op.f("fk_oauth_pending_requests_client_id_oauth_clients"),
        ),
        sa.PrimaryKeyConstraint("request_hash", name=op.f("pk_oauth_pending_requests")),
    )
    _create_table_if_missing(
        "oauth_access_tokens",
        sa.Column("token_id", sa.Integer(), nullable=False),
        sa.Column("grant_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["grant_id"],
            ["oauth_grants.id"],
            name=op.f("fk_oauth_access_tokens_grant_id_oauth_grants"),
        ),
        sa.ForeignKeyConstraint(
            ["token_id"],
            ["tokens.id"],
            name=op.f("fk_oauth_access_tokens_token_id_tokens"),
        ),
        sa.PrimaryKeyConstraint("token_id", name=op.f("pk_oauth_access_tokens")),
    )
    _create_index_if_missing(
        op.f("ix_oauth_access_tokens_grant_id"),
        "oauth_access_tokens",
        ["grant_id"],
        unique=False,
    )
    _create_table_if_missing(
        "oauth_authorization_codes",
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("code_challenge", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("resources", sa.JSON(), nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("password_fingerprint", sa.String(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("grant_id", sa.Integer(), nullable=True),
        sa.Column("boot_id", sa.String(), nullable=False),
        sa.Column("boottime_deadline", sa.Float(), nullable=False),
        sa.Column("wall_start", sa.Float(), nullable=False),
        sa.Column("wall_deadline", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["oauth_clients.client_id"],
            name=op.f("fk_oauth_authorization_codes_client_id_oauth_clients"),
        ),
        sa.ForeignKeyConstraint(
            ["grant_id"],
            ["oauth_grants.id"],
            name=op.f("fk_oauth_authorization_codes_grant_id_oauth_grants"),
        ),
        sa.PrimaryKeyConstraint("code_hash", name=op.f("pk_oauth_authorization_codes")),
    )
    _create_table_if_missing(
        "oauth_refresh_tokens",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("grant_id", sa.Integer(), nullable=False),
        sa.Column("rotated_at", sa.DateTime(), nullable=True),
        sa.Column("boot_id", sa.String(), nullable=False),
        sa.Column("boottime_deadline", sa.Float(), nullable=False),
        sa.Column("wall_start", sa.Float(), nullable=False),
        sa.Column("wall_deadline", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["grant_id"],
            ["oauth_grants.id"],
            name=op.f("fk_oauth_refresh_tokens_grant_id_oauth_grants"),
        ),
        sa.PrimaryKeyConstraint("token_hash", name=op.f("pk_oauth_refresh_tokens")),
    )
    _create_index_if_missing(
        op.f("ix_oauth_refresh_tokens_grant_id"),
        "oauth_refresh_tokens",
        ["grant_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_oauth_refresh_tokens_grant_id"),
        table_name="oauth_refresh_tokens",
        if_exists=True,
    )
    op.drop_table("oauth_refresh_tokens", if_exists=True)
    op.drop_table("oauth_authorization_codes", if_exists=True)
    op.drop_index(
        op.f("ix_oauth_access_tokens_grant_id"),
        table_name="oauth_access_tokens",
        if_exists=True,
    )
    op.drop_table("oauth_access_tokens", if_exists=True)
    op.drop_table("oauth_pending_requests", if_exists=True)
    op.drop_index(
        op.f("ix_oauth_grants_username"), table_name="oauth_grants", if_exists=True
    )
    op.drop_table("oauth_grants", if_exists=True)
    op.drop_table("oauth_clients", if_exists=True)
