"""Store token hashes only and encrypt signing keys (CORE-0b)

Revision ID: c3a5e9f0b1d2
Revises: 6b98c9fd8477
Create Date: 2026-12-02 08:00:00.000000

Backfills tokens.token_hash = sha256(token), drops the plaintext token
column, and encrypts every plaintext signing_keys.key with the device's
Fernet key (SecurityManager's key file). secure_delete is on for the
transaction, so the freed pages that held plaintext are zeroed.

Downgrade is not possible: the plaintext tokens are gone.
"""

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3a5e9f0b1d2"
down_revision: str | None = "6b98c9fd8477"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _hash_tokens(conn: sa.engine.Connection) -> None:
    columns = {column["name"] for column in sa.inspect(conn).get_columns("tokens")}
    if "token" not in columns:
        # Already hash-only (created by create_all from the current models).
        return
    with op.batch_alter_table("tokens") as batch:
        batch.add_column(sa.Column("token_hash", sa.String(length=64), nullable=True))
    rows = conn.execute(sa.text("SELECT id, token FROM tokens")).all()
    for token_id, token in rows:
        conn.execute(
            sa.text("UPDATE tokens SET token_hash = :hash WHERE id = :id"),
            {"hash": hashlib.sha256(token.encode("utf-8")).hexdigest(), "id": token_id},
        )
    with op.batch_alter_table("tokens", recreate="always") as batch:
        batch.drop_constraint("uq_tokens_token", type_="unique")
        batch.drop_column("token")
        batch.alter_column(
            "token_hash", existing_type=sa.String(length=64), nullable=False
        )
        batch.create_unique_constraint("uq_tokens_token_hash", ["token_hash"])


def _encrypt_signing_keys(conn: sa.engine.Connection) -> None:
    from wlanpi_core.core.security import (
        ENCRYPTED_KEY_PREFIX,
        load_fernet,
        seal_signing_key,
    )

    rows = conn.execute(sa.text("SELECT id, key FROM signing_keys")).all()
    plaintext = [(key_id, key) for key_id, key in rows if not key.startswith(ENCRYPTED_KEY_PREFIX)]
    if not plaintext:
        return
    # SecurityManager ran before the database, so the key file exists.
    fernet = load_fernet()
    for key_id, key in plaintext:
        conn.execute(
            sa.text("UPDATE signing_keys SET key = :key WHERE id = :id"),
            {"key": seal_signing_key(key, fernet), "id": key_id},
        )


def upgrade() -> None:
    conn = op.get_bind()
    conn.exec_driver_sql("PRAGMA secure_delete = ON")
    _hash_tokens(conn)
    _encrypt_signing_keys(conn)


def downgrade() -> None:
    raise NotImplementedError(
        "c3a5e9f0b1d2 is irreversible: plaintext tokens are no longer stored"
    )
