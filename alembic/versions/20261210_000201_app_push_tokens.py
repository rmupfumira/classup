"""App push tokens (Firebase / APNs), one per phone.

Owned by the user last signed in on that phone; tenant-scoped with
row-level security. Nothing is sent to them unless FCM_SERVICE_ACCOUNT_JSON
is set. Downgrade drops the table (app pushes stop; nothing else changes).

Revision ID: 20261210_000201
Revises: 20261210_000101
Create Date: 2026-12-10
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261210_000201"
down_revision = "20261210_000101"
branch_labels = None
depends_on = None


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ts(name: str, nullable: bool = True, default: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable,
                     server_default=sa.text("now()") if default else None)


def upgrade() -> None:
    op.create_table(
        "app_push_tokens",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("platform", sa.String(10), nullable=False),
        sa.Column("provider", sa.String(10), nullable=False, server_default="FCM"),
        sa.Column("token", sa.String(4096), nullable=False, unique=True),
        _ts("last_seen_at", nullable=False, default=True),
        _ts("last_failed_at"),
        sa.Column("last_error", sa.String(500), nullable=True),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        _ts("deleted_at"),
        sa.CheckConstraint("platform IN ('ANDROID', 'IOS')", name="ck_app_push_tokens_platform"),
    )
    op.create_index("ix_app_push_tokens_user", "app_push_tokens", ["tenant_id", "user_id"])
    _rls().enable_tenant_rls("app_push_tokens")


def downgrade() -> None:
    _rls().disable_tenant_rls("app_push_tokens")
    op.drop_index("ix_app_push_tokens_user", table_name="app_push_tokens")
    op.drop_table("app_push_tokens")
