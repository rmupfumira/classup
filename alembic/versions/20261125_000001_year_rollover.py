"""Student enrolment history + year-end rollover tables.

Backfills one open enrolment per active student for the current year.

Revision ID: 20261125_000001
Revises: 20261119_000003
Create Date: 2026-11-25
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261125_000001"
down_revision = "20261119_000003"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)


def _fk(name, target, ondelete, nullable=True):
    return sa.Column(name, UUID, sa.ForeignKey(target, ondelete=ondelete), nullable=nullable)


def _stamps():
    return [
        sa.Column(n, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()"))
        for n in ("created_at", "updated_at")
    ]


def upgrade() -> None:
    op.create_table(
        "year_rollovers",
        sa.Column("id", UUID, primary_key=True),
        _fk("tenant_id", "tenants.id", "CASCADE", False),
        sa.Column("from_year", sa.Integer(), nullable=False),
        sa.Column("to_year", sa.Integer(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        _fk("created_by", "users.id", "SET NULL"),
        _fk("applied_by", "users.id", "SET NULL"),
        sa.Column("applied_at", sa.DateTime(timezone=True)),
        sa.Column("undone_at", sa.DateTime(timezone=True)),
        *_stamps(),
    )
    op.create_index("uq_year_rollovers_draft", "year_rollovers", ["tenant_id"],
                    unique=True, postgresql_where=sa.text("status = 'DRAFT'"))
    op.create_index("uq_year_rollovers_applied", "year_rollovers", ["tenant_id", "to_year"],
                    unique=True, postgresql_where=sa.text("status = 'APPLIED'"))

    op.create_table(
        "student_enrollments",
        sa.Column("id", UUID, primary_key=True),
        _fk("tenant_id", "tenants.id", "CASCADE", False),
        _fk("student_id", "students.id", "CASCADE", False),
        sa.Column("academic_year", sa.Integer(), nullable=False),
        _fk("class_id", "school_classes.id", "SET NULL"),
        sa.Column("class_name", sa.String(100)),
        sa.Column("grade_name", sa.String(100)),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date()),
        sa.Column("outcome", sa.String(20)),
        _fk("closed_by_rollover_id", "year_rollovers.id", "SET NULL"),
        *_stamps(),
    )
    op.create_index("uq_student_enrollments_open", "student_enrollments", ["student_id"],
                    unique=True, postgresql_where=sa.text("end_date IS NULL"))
    op.create_index("idx_student_enrollments_class_year", "student_enrollments",
                    ["tenant_id", "class_id", "academic_year"])
    op.create_index("idx_student_enrollments_student", "student_enrollments", ["student_id"])

    op.create_table(
        "year_rollover_items",
        sa.Column("id", UUID, primary_key=True),
        _fk("tenant_id", "tenants.id", "CASCADE", False),
        _fk("rollover_id", "year_rollovers.id", "CASCADE", False),
        _fk("student_id", "students.id", "CASCADE", False),
        _fk("from_class_id", "school_classes.id", "SET NULL"),
        _fk("to_class_id", "school_classes.id", "SET NULL"),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("is_override", sa.Boolean(), nullable=False, server_default=sa.false()),
        _fk("prior_enrollment_id", "student_enrollments.id", "SET NULL"),
        _fk("new_enrollment_id", "student_enrollments.id", "SET NULL"),
        *_stamps(),
        sa.UniqueConstraint("rollover_id", "student_id", name="uq_year_rollover_items_student"),
    )

    op.execute("""
        INSERT INTO student_enrollments
            (id, tenant_id, student_id, academic_year, class_id, class_name, grade_name, start_date)
        SELECT gen_random_uuid(), s.tenant_id, s.id, EXTRACT(YEAR FROM now())::int,
               s.class_id, c.name, g.name, COALESCE(s.enrollment_date, CURRENT_DATE)
        FROM students s
        LEFT JOIN school_classes c ON c.id = s.class_id
        LEFT JOIN grade_levels g ON g.id = c.grade_level_id
        WHERE s.deleted_at IS NULL AND s.is_active
    """)


def downgrade() -> None:
    op.drop_table("year_rollover_items")
    op.drop_table("student_enrollments")
    op.drop_table("year_rollovers")
