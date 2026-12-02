"""OAuth tables

Revision ID: f9e9a52db97b
Revises: 6b98c9fd8477
Create Date: 2026-12-02 00:00:00.000000

New tables only, for the OAuth authorization server. Startup still creates
them with create_all; runtime Alembic is a separate change (CORE-0a).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f9e9a52db97b'
down_revision: Union[str, None] = '6b98c9fd8477'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('oauth_clients',
    sa.Column('client_id', sa.String(), nullable=False),
    sa.Column('client_name', sa.String(), nullable=True),
    sa.Column('redirect_uris', sa.JSON(), nullable=False),
    sa.Column('dynamic', sa.Boolean(), nullable=False),
    sa.Column('last_used_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('client_id', name=op.f('pk_oauth_clients'))
    )
    op.create_table('oauth_grants',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('username', sa.String(), nullable=False),
    sa.Column('client_id', sa.String(), nullable=False),
    sa.Column('scope', sa.String(), nullable=False),
    sa.Column('resources', sa.JSON(), nullable=False),
    sa.Column('password_fingerprint', sa.String(), nullable=False),
    sa.Column('revoked', sa.Boolean(), nullable=False),
    sa.Column('boot_id', sa.String(), nullable=False),
    sa.Column('boottime_deadline', sa.Float(), nullable=False),
    sa.Column('wall_start', sa.Float(), nullable=False),
    sa.Column('wall_deadline', sa.Float(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['client_id'], ['oauth_clients.client_id'], name=op.f('fk_oauth_grants_client_id_oauth_clients')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_oauth_grants'))
    )
    op.create_index(op.f('ix_oauth_grants_username'), 'oauth_grants', ['username'], unique=False)
    op.create_table('oauth_pending_requests',
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('client_id', sa.String(), nullable=False),
    sa.Column('redirect_uri', sa.Text(), nullable=False),
    sa.Column('state', sa.Text(), nullable=True),
    sa.Column('code_challenge', sa.String(), nullable=False),
    sa.Column('scope', sa.String(), nullable=False),
    sa.Column('resources', sa.JSON(), nullable=False),
    sa.Column('boot_id', sa.String(), nullable=False),
    sa.Column('boottime_deadline', sa.Float(), nullable=False),
    sa.Column('wall_start', sa.Float(), nullable=False),
    sa.Column('wall_deadline', sa.Float(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['client_id'], ['oauth_clients.client_id'], name=op.f('fk_oauth_pending_requests_client_id_oauth_clients')),
    sa.PrimaryKeyConstraint('request_hash', name=op.f('pk_oauth_pending_requests'))
    )
    op.create_table('oauth_access_tokens',
    sa.Column('token_id', sa.Integer(), nullable=False),
    sa.Column('grant_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['grant_id'], ['oauth_grants.id'], name=op.f('fk_oauth_access_tokens_grant_id_oauth_grants')),
    sa.ForeignKeyConstraint(['token_id'], ['tokens.id'], name=op.f('fk_oauth_access_tokens_token_id_tokens')),
    sa.PrimaryKeyConstraint('token_id', name=op.f('pk_oauth_access_tokens'))
    )
    op.create_index(op.f('ix_oauth_access_tokens_grant_id'), 'oauth_access_tokens', ['grant_id'], unique=False)
    op.create_table('oauth_authorization_codes',
    sa.Column('code_hash', sa.String(length=64), nullable=False),
    sa.Column('client_id', sa.String(), nullable=False),
    sa.Column('redirect_uri', sa.Text(), nullable=False),
    sa.Column('code_challenge', sa.String(), nullable=False),
    sa.Column('scope', sa.String(), nullable=False),
    sa.Column('resources', sa.JSON(), nullable=False),
    sa.Column('username', sa.String(), nullable=False),
    sa.Column('password_fingerprint', sa.String(), nullable=False),
    sa.Column('used_at', sa.DateTime(), nullable=True),
    sa.Column('grant_id', sa.Integer(), nullable=True),
    sa.Column('boot_id', sa.String(), nullable=False),
    sa.Column('boottime_deadline', sa.Float(), nullable=False),
    sa.Column('wall_start', sa.Float(), nullable=False),
    sa.Column('wall_deadline', sa.Float(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['client_id'], ['oauth_clients.client_id'], name=op.f('fk_oauth_authorization_codes_client_id_oauth_clients')),
    sa.ForeignKeyConstraint(['grant_id'], ['oauth_grants.id'], name=op.f('fk_oauth_authorization_codes_grant_id_oauth_grants')),
    sa.PrimaryKeyConstraint('code_hash', name=op.f('pk_oauth_authorization_codes'))
    )
    op.create_table('oauth_refresh_tokens',
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('grant_id', sa.Integer(), nullable=False),
    sa.Column('rotated_at', sa.DateTime(), nullable=True),
    sa.Column('boot_id', sa.String(), nullable=False),
    sa.Column('boottime_deadline', sa.Float(), nullable=False),
    sa.Column('wall_start', sa.Float(), nullable=False),
    sa.Column('wall_deadline', sa.Float(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['grant_id'], ['oauth_grants.id'], name=op.f('fk_oauth_refresh_tokens_grant_id_oauth_grants')),
    sa.PrimaryKeyConstraint('token_hash', name=op.f('pk_oauth_refresh_tokens'))
    )
    op.create_index(op.f('ix_oauth_refresh_tokens_grant_id'), 'oauth_refresh_tokens', ['grant_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_oauth_refresh_tokens_grant_id'), table_name='oauth_refresh_tokens')
    op.drop_table('oauth_refresh_tokens')
    op.drop_table('oauth_authorization_codes')
    op.drop_index(op.f('ix_oauth_access_tokens_grant_id'), table_name='oauth_access_tokens')
    op.drop_table('oauth_access_tokens')
    op.drop_table('oauth_pending_requests')
    op.drop_index(op.f('ix_oauth_grants_username'), table_name='oauth_grants')
    op.drop_table('oauth_grants')
    op.drop_table('oauth_clients')
