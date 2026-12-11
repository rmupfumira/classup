"""Assessment phase 3: exam_results.status (ENTERED / ABSENT / EXEMPT).

docs/assessment-reporting-design.md §4.2. Backfill: absent rows → ABSENT,
rows with a mark → ENTERED, the rest stay NULL (nothing entered yet).
``is_absent`` stays and mirrors ABSENT.

Revision ID: 20261211_000301
Revises: 20261211_000201
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261211_000301"
down_revision = "20261211_000201"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("exam_results", sa.Column("status", sa.String(10), nullable=True))
    op.execute("""
        UPDATE exam_results SET status = CASE
            WHEN is_absent THEN 'ABSENT'
            WHEN marks_obtained IS NOT NULL THEN 'ENTERED'
        END
    """)
    op.create_check_constraint(
        "ck_exam_results_status", "exam_results",
        "status IS NULL OR status IN ('ENTERED','ABSENT','EXEMPT')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_exam_results_status", "exam_results", type_="check")
    op.drop_column("exam_results", "status")
