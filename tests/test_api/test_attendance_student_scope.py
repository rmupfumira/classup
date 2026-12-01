"""GET /api/v1/attendance/student/{id} is scoped to the viewer (audit F-29).

The route used to carry a "TODO: add parent permission check". The check
lives in the service (scope_to_viewer); these tests pin it so the TODO's
removal stays safe: a parent sees their own child's history and gets a
404 for any other child, a teacher only for students in their classes.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import attendance as attendance_api
from app.exceptions import NotFoundException
from app.models import ParentStudent, SchoolClass, Student, User
from app.models.user import Role
from app.utils.security import hash_password
from app.utils.tenant_context import _current_user_id, _current_user_role


async def _setup(db: AsyncSession, tenant_id):
    klass = SchoolClass(id=uuid.uuid4(), tenant_id=tenant_id, name="Grade 2B", is_active=True)
    db.add(klass)
    await db.flush()
    mine = Student(id=uuid.uuid4(), tenant_id=tenant_id, first_name="Own", last_name="Child",
                   class_id=klass.id, is_active=True)
    other = Student(id=uuid.uuid4(), tenant_id=tenant_id, first_name="Other", last_name="Child",
                    class_id=klass.id, is_active=True)
    parent = User(id=uuid.uuid4(), tenant_id=tenant_id, email=f"p-{uuid.uuid4().hex[:8]}@t.test",
                  password_hash=hash_password("x"), first_name="Pat", last_name="Parent",
                  role=Role.PARENT.value, is_active=True)
    db.add_all([mine, other, parent])
    await db.flush()
    db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=mine.id,
                         relationship_type="PARENT", is_primary=True))
    await db.commit()
    return parent, mine, other


async def _call(db, student_id):
    return await attendance_api.get_student_attendance(
        student_id=student_id, date_from=None, date_to=None, page=1, page_size=30, db=db,
    )


async def test_parent_sees_own_child_but_not_another(db: AsyncSession, test_tenant):
    parent, mine, other = await _setup(db, test_tenant.id)
    t_user = _current_user_id.set(parent.id)
    t_role = _current_user_role.set(Role.PARENT.value)
    try:
        resp = await _call(db, mine.id)
        assert resp.status == "success"
        with pytest.raises(NotFoundException):
            await _call(db, other.id)
    finally:
        _current_user_id.reset(t_user)
        _current_user_role.reset(t_role)


async def test_teacher_without_the_class_gets_404(db: AsyncSession, test_tenant, test_teacher):
    _, mine, _ = await _setup(db, test_tenant.id)
    t_user = _current_user_id.set(test_teacher.id)
    t_role = _current_user_role.set(Role.TEACHER.value)
    try:
        with pytest.raises(NotFoundException):
            await _call(db, mine.id)
    finally:
        _current_user_id.reset(t_user)
        _current_user_role.reset(t_role)
