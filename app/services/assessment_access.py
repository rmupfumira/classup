"""Who may do what with marks and term reports — the one place.

Responsibilities (docs/assessment-reporting-design.md §3, owner decisions
2026-12-11):

- **Subject teacher** of (class, subject) — enters and submits that
  subject's marks and comments for that class.
- **Class teacher** (``teacher_classes``) — oversees the whole class's
  results and writes the class remark; does NOT mark subjects other
  teachers own.
- **Head / deputy head** (``staff_responsibilities``) — school-wide review,
  head comment, approval and publication. School admins may always act
  as head (D2).

Who marks (class, subject):

- School with **subject teachers off** (Settings → General; the primary
  school pattern): the class teacher marks every subject of the class.
- **Subject teachers on**: the teachers assigned to that subject in that
  class (``class_subject_teachers``). A subject nobody (active) is assigned
  to stays with the class teacher, so switching the setting on never
  leaves a subject that no one can mark (D3: same as assigning the class
  teacher every subject that has no other teacher).
- School admins mark everything (they configure the school and correct
  mistakes); the later phases lock submitted marks for everyone.

Every write path calls :func:`require_can_mark` (services, not just the
UI). Tenant isolation stays the caller's job (``tenant_id`` filters).
"""

from __future__ import annotations

import uuid

from sqlalchemy import and_, exists, false, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ForbiddenException
from app.models.academic import ClassSubject, ClassSubjectTeacher
from app.models.school_class import SchoolClass, TeacherClass
from app.models.staff_responsibility import Responsibility, StaffResponsibility
from app.models.tenant import Tenant
from app.models.user import Role, User
from app.utils.tenant_context import get_tenant_id

ADMIN_ROLES = {Role.SUPER_ADMIN.value, Role.SCHOOL_ADMIN.value}


async def subject_mode(db: AsyncSession, tenant_id: uuid.UUID | None = None) -> bool:
    """Is the school's "subject teachers" setting on?"""
    tid = tenant_id or get_tenant_id()
    settings = (await db.execute(
        select(Tenant.settings).where(Tenant.id == tid)
    )).scalar_one_or_none() or {}
    return bool(settings.get("subject_teacher_enabled", False))


def _live_subject_teacher(class_col, subject_col):
    """Some active, non-deleted teacher is assigned this subject here."""
    return (
        exists()
        .where(
            ClassSubjectTeacher.class_id == class_col,
            ClassSubjectTeacher.subject_id == subject_col,
            ClassSubjectTeacher.teacher_id == User.id,
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
    )


def marking_condition(teacher_id: uuid.UUID, class_col, subject_col, *, mode_on: bool):
    """SQL condition: ``teacher_id`` marks ``subject_col`` in ``class_col``."""
    is_class_teacher = class_col.in_(
        select(TeacherClass.class_id).where(TeacherClass.teacher_id == teacher_id)
    )
    if not mode_on:
        return is_class_teacher
    assigned = exists().where(
        ClassSubjectTeacher.class_id == class_col,
        ClassSubjectTeacher.subject_id == subject_col,
        ClassSubjectTeacher.teacher_id == teacher_id,
    )
    return or_(assigned, and_(is_class_teacher, ~_live_subject_teacher(class_col, subject_col)))


async def marking_filter(db: AsyncSession, user_id: uuid.UUID, role: str, class_col, subject_col):
    """Condition for "rows this user may mark" (admins: everything)."""
    if role in ADMIN_ROLES:
        return true()
    if role != Role.TEACHER.value:
        return false()
    return marking_condition(user_id, class_col, subject_col, mode_on=await subject_mode(db))


async def can_mark(
    db: AsyncSession, *, user_id: uuid.UUID, role: str,
    class_id: uuid.UUID, subject_id: uuid.UUID,
) -> bool:
    if role not in ADMIN_ROLES and role != Role.TEACHER.value:
        return False
    tenant_id = get_tenant_id()
    # Admins mark everything — at their own school: the class is always
    # checked against the current tenant.
    cond = true() if role in ADMIN_ROLES else marking_condition(
        user_id, SchoolClass.id, subject_id_literal(subject_id),
        mode_on=await subject_mode(db, tenant_id),
    )
    row = (await db.execute(
        select(SchoolClass.id).where(
            SchoolClass.id == class_id,
            SchoolClass.tenant_id == tenant_id,
            SchoolClass.deleted_at.is_(None),
            cond,
        )
    )).scalar_one_or_none()
    return row is not None


def subject_id_literal(subject_id: uuid.UUID):
    """A bound subject id usable where the condition expects a column."""
    from sqlalchemy import literal
    from sqlalchemy.dialects.postgresql import UUID

    return literal(subject_id, UUID(as_uuid=True))


async def require_can_mark(
    db: AsyncSession, *, user_id: uuid.UUID, role: str,
    class_id: uuid.UUID, subject_id: uuid.UUID,
) -> None:
    if not await can_mark(db, user_id=user_id, role=role, class_id=class_id, subject_id=subject_id):
        raise ForbiddenException("You don't teach this subject in this class.")


async def marking_assignments(db: AsyncSession, teacher_id: uuid.UUID) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Every (class, subject) of the school's live classes the teacher marks."""
    tenant_id = get_tenant_id()
    cond = marking_condition(
        teacher_id, ClassSubject.class_id, ClassSubject.subject_id,
        mode_on=await subject_mode(db, tenant_id),
    )
    rows = (await db.execute(
        select(ClassSubject.class_id, ClassSubject.subject_id)
        .join(SchoolClass, SchoolClass.id == ClassSubject.class_id)
        .where(
            SchoolClass.tenant_id == tenant_id,
            SchoolClass.deleted_at.is_(None),
            cond,
        )
        .order_by(SchoolClass.name)
    )).all()
    return [(r[0], r[1]) for r in rows]


async def is_class_teacher(db: AsyncSession, *, user_id: uuid.UUID, class_id: uuid.UUID) -> bool:
    row = (await db.execute(
        select(TeacherClass.id)
        .join(SchoolClass, SchoolClass.id == TeacherClass.class_id)
        .where(
            TeacherClass.teacher_id == user_id,
            TeacherClass.class_id == class_id,
            SchoolClass.tenant_id == get_tenant_id(),
        )
    )).first()
    return row is not None


async def is_head(db: AsyncSession, *, user_id: uuid.UUID, role: str) -> bool:
    """Head or deputy head of the current school (admins always are, D2)."""
    if role in ADMIN_ROLES:
        return True
    if role != Role.TEACHER.value:
        return False
    row = (await db.execute(
        select(StaffResponsibility.id)
        .join(User, User.id == StaffResponsibility.user_id)
        .where(
            StaffResponsibility.tenant_id == get_tenant_id(),
            StaffResponsibility.user_id == user_id,
            StaffResponsibility.deleted_at.is_(None),
            StaffResponsibility.responsibility.in_([r.value for r in Responsibility]),
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
    )).first()
    return row is not None


async def require_head(db: AsyncSession, *, user_id: uuid.UUID, role: str) -> None:
    if not await is_head(db, user_id=user_id, role=role):
        raise ForbiddenException("Only the head, deputy head or a school admin can do this.")
