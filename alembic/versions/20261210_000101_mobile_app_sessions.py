"""Android / iOS app: installations and device sessions.

- app_installations: platform-wide (no tenant_id, no personal data): the
  public key an app install signs its requests with, plus app/OS version
  and (later) its push token;
- device_sessions: one sign-in of a school user on an installation; its id
  is the ``sid`` token claim. Tenant-scoped with row-level security.

Nothing reads these tables unless MOBILE_APP_ENABLED is on.

Downgrade drops both tables (every app session ends; the browser app is
unaffected).

Revision ID: 20261210_000101
Revises: 20261208_000101
Create Date: 2026-12-10
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261210_000101"
down_revision = "20261208_000101"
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
        "app_installations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("platform", sa.String(10), nullable=False),
        sa.Column("public_key", sa.Text, nullable=False),
        sa.Column("app_version", sa.String(40), nullable=True),
        sa.Column("os_version", sa.String(40), nullable=True),
        sa.Column("push_provider", sa.String(10), nullable=True),
        sa.Column("push_token", sa.String(4096), nullable=True, unique=True),
        _ts("push_token_updated_at"),
        _ts("last_seen_at", nullable=False, default=True),
        _ts("revoked_at"),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        sa.CheckConstraint("platform IN ('ANDROID', 'IOS')", name="ck_app_installations_platform"),
    )

    op.create_table(
        "device_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True),
                  sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("user_id", UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("installation_id", UUID(as_uuid=True),
                  sa.ForeignKey("app_installations.id", ondelete="CASCADE"), nullable=False),
        _ts("last_refreshed_at"),
        _ts("expires_at"),
        _ts("revoked_at"),
        sa.Column("revoked_reason", sa.String(40), nullable=True),
        sa.Column("capabilities", JSONB, nullable=True),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        _ts("deleted_at"),
    )
    op.create_index("ix_device_sessions_user", "device_sessions", ["tenant_id", "user_id"])
    op.create_index("ix_device_sessions_installation", "device_sessions", ["installation_id"])

    _rls().enable_tenant_rls("device_sessions")


def downgrade() -> None:
    _rls().disable_tenant_rls("device_sessions")
    op.drop_index("ix_device_sessions_installation", table_name="device_sessions")
    op.drop_index("ix_device_sessions_user", table_name="device_sessions")
    op.drop_table("device_sessions")
    op.drop_table("app_installations")
