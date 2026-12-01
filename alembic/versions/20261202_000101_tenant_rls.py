"""Row-level security on every tenant-scoped table (F-08).

Defence in depth: the app keeps filtering by ``tenant_id`` by hand. Each
table with a ``tenant_id`` column (and ``tenants``, keyed on ``id``) gets
one ``tenant_isolation`` policy:

    current_setting('app.bypass_rls', true) = 'on'
    OR tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid

and ``ENABLE ROW LEVEL SECURITY`` (not FORCE). Policies bind neither the
table owner (migrations, scripts, psql as the owner) nor a superuser, so
this migration changes nothing until the app connects as the restricted
``classup_app`` role with ``DB_RLS_ENFORCE=true`` (app/utils/rls.py sets
the two settings per transaction). See docs/deploy-checklist.md.

Rows with a NULL tenant_id (super admins, platform audit rows, unknown
WhatsApp senders) are only visible with the bypass.

The table list is frozen here; tests/test_rls.py fails when a model gains
a tenant_id table without a policy, so the next migration adds it with
``enable_tenant_rls()`` below.

Revision ID: 20261202_000101
Revises: 20261201_000003
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "20261202_000101"
down_revision = "20261201_000003"
branch_labels = None
depends_on = None

POLICY = "tenant_isolation"

TENANT_TABLES = (
    "absence_reports", "accounting_transactions", "ai_tool_calls",
    "announcements", "attendance_records", "audit_logs", "bank_accounts",
    "billing_fee_items", "billing_invoice_counters", "billing_invoices",
    "billing_payments", "bulk_import_jobs", "chart_accounts", "daily_reports",
    "document_shares", "exam_results", "exam_subjects", "exams",
    "file_entities", "grade_levels", "grading_systems", "messages",
    "notifications", "parent_invitations", "payment_events", "photo_shares",
    "platform_eft_payments", "platform_invoices", "push_subscriptions",
    "report_templates", "school_classes", "school_events",
    "student_enrollments", "students", "subjects", "teacher_invitations",
    "tenant_subscriptions", "timetable_configs", "timetable_entries",
    "timetables", "users", "vendors", "webhook_endpoints",
    "whatsapp_inbound_messages", "whatsapp_link_codes",
    "whatsapp_outbound_messages", "year_rollover_items", "year_rollovers",
)


def policy_predicate(column: str) -> str:
    return (
        "current_setting('app.bypass_rls', true) = 'on' OR "
        f"{column} = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    )


def enable_tenant_rls(table: str, column: str = "tenant_id") -> None:
    """Policy + ENABLE ROW LEVEL SECURITY on one table (reusable by later
    migrations that add tenant tables)."""
    pred = policy_predicate(column)
    op.execute(f'DROP POLICY IF EXISTS {POLICY} ON "{table}"')
    op.execute(
        f'CREATE POLICY {POLICY} ON "{table}" AS PERMISSIVE FOR ALL '
        f"USING ({pred}) WITH CHECK ({pred})"
    )
    op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')


def disable_tenant_rls(table: str) -> None:
    op.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY')
    op.execute(f'DROP POLICY IF EXISTS {POLICY} ON "{table}"')


def upgrade() -> None:
    enable_tenant_rls("tenants", "id")
    for table in TENANT_TABLES:
        enable_tenant_rls(table)


def downgrade() -> None:
    for table in TENANT_TABLES:
        disable_tenant_rls(table)
    disable_tenant_rls("tenants")
