"""WhatsApp orchestrator, phase 4: durable conversation state.

* ``UNIQUE (tenant_id, id)`` on ``users`` and ``students`` (cheap: ``id`` is
  already the primary key) so other tables can reference a user or student
  *together with its school*.
* ``whatsapp_conversations``: active child, pending clarification and
  contact-flow state per ``(tenant_id, user_id)``. Composite foreign keys
  make a cross-school user or child impossible to store;
  ``ON DELETE SET NULL (active_child_id)`` (Postgres 15+) nulls only the
  child, never ``tenant_id``. tenant_isolation RLS policy.

Revision ID: 20261203_000103
Revises: 20261203_000102
Create Date: 2026-12-03
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import op

revision = "20261203_000103"
down_revision = "20261203_000102"
branch_labels = None
depends_on = None


def _rls():
    path = Path(__file__).with_name("20261202_000101_tenant_rls.py")
    spec = importlib.util.spec_from_file_location("m000101_rls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def upgrade() -> None:
    op.create_unique_constraint("uq_users_tenant_id", "users", ["tenant_id", "id"])
    op.create_unique_constraint("uq_students_tenant_id", "students", ["tenant_id", "id"])

    # Raw DDL: SQLAlchemy can't render the SET NULL column list.
    op.execute(
        """
        CREATE TABLE whatsapp_conversations (
            id                 uuid PRIMARY KEY,
            tenant_id          uuid NOT NULL REFERENCES tenants (id) ON DELETE CASCADE,
            user_id            uuid NOT NULL,
            active_child_id    uuid NULL,
            pending            jsonb NULL,
            pending_expires_at timestamptz NULL,
            flow               jsonb NULL,
            flow_expires_at    timestamptz NULL,
            version            integer NOT NULL DEFAULT 0,
            created_at         timestamptz NOT NULL DEFAULT now(),
            updated_at         timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_wa_conv_tenant_user UNIQUE (tenant_id, user_id),
            CONSTRAINT fk_wa_conv_user FOREIGN KEY (tenant_id, user_id)
                REFERENCES users (tenant_id, id) ON DELETE CASCADE,
            CONSTRAINT fk_wa_conv_child FOREIGN KEY (tenant_id, active_child_id)
                REFERENCES students (tenant_id, id) ON DELETE SET NULL (active_child_id)
        )
        """
    )
    # Purge of rows untouched for 30 days.
    op.create_index("ix_wa_conv_updated", "whatsapp_conversations", ["updated_at"])
    # Student deletes look up referencing rows.
    op.execute(
        "CREATE INDEX ix_wa_conv_child ON whatsapp_conversations (tenant_id, active_child_id) "
        "WHERE active_child_id IS NOT NULL"
    )
    _rls().enable_tenant_rls("whatsapp_conversations")


def downgrade() -> None:
    _rls().disable_tenant_rls("whatsapp_conversations")
    op.drop_table("whatsapp_conversations")
    op.drop_constraint("uq_students_tenant_id", "students", type_="unique")
    op.drop_constraint("uq_users_tenant_id", "users", type_="unique")

