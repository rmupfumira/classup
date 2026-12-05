"""school_join_service units: who counts as an existing account, linked
rows, refusals and credential propagation (no HTTP)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.exceptions import ForbiddenException, UnauthorizedException
from app.models import ParentInvitation, Student, Tenant, User
from app.models.user import Role
from app.services import school_join_service as join
from app.utils.security import hash_password

PASSWORD = "Svc-Pass-123"


async def _school(db, label, active=True) -> Tenant:
    tid = uuid.uuid4()
    t = Tenant(id=tid, name=f"{label} {tid.hex[:6]}", slug=f"sjs-{tid.hex[:10]}",
               email=f"a@{tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
               settings={}, is_active=active, onboarding_completed=True)
    db.add(t)
    await db.commit()
    return t


async def _user(db, tenant, email, role=Role.PARENT.value, **kw) -> User:
    u = User(id=uuid.uuid4(), tenant_id=tenant.id if tenant else None, email=email,
             password_hash=hash_password(kw.pop("password", PASSWORD)), first_name="Pat",
             last_name="Parent", role=role, is_active=kw.pop("is_active", True),
             language="en", **kw)
    db.add(u)
    await db.commit()
    return u


@pytest_asyncio.fixture
async def schools(db):
    made = [await _school(db, "One"), await _school(db, "Two"), await _school(db, "Off", active=False)]
    ids = [t.id for t in made]
    try:
        yield made
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id.in_(ids)))
        await db.commit()


async def _invite(db, tenant, email) -> join.InviteInfo:
    admin = await _user(db, tenant, f"adm-{uuid.uuid4().hex[:6]}@x.test", Role.SCHOOL_ADMIN.value)
    student = Student(id=uuid.uuid4(), tenant_id=tenant.id, first_name="Kid", last_name="K",
                      is_active=True)
    db.add(student)
    await db.flush()
    inv = ParentInvitation(tenant_id=tenant.id, student_id=student.id, email=email,
                           invitation_code=uuid.uuid4().hex[:8].upper(), status="PENDING",
                           created_by=admin.id,
                           expires_at=datetime.now(timezone.utc) + timedelta(days=3))
    db.add(inv)
    await db.commit()
    info = await join.load_invite(db, inv.invitation_code)
    assert info is not None
    return info


async def test_existing_accounts_ignores_inactive_schools_rows_and_super_admin(db, schools):
    one, two, off = schools
    email = f"e-{uuid.uuid4().hex[:8]}@x.test"
    await _user(db, off, email)
    await _user(db, two, email, is_active=False)
    sa = await _user(db, None, email, Role.SUPER_ADMIN.value)
    try:
        assert await join.existing_accounts(db, email) == []
        live = await _user(db, one, email.upper())
        assert [u.id for u in await join.existing_accounts(db, email)] == [live.id]
    finally:
        await db.execute(delete(User).where(User.id == sa.id))
        await db.commit()


async def test_load_invite_marks_expired(db, schools):
    one = schools[0]
    info = await _invite(db, one, f"x-{uuid.uuid4().hex[:6]}@x.test")
    info.invitation.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db.commit()
    assert await join.load_invite(db, info.invitation.invitation_code) is None
    await db.refresh(info.invitation)
    assert info.invitation.status == "EXPIRED"
    assert await join.load_invite(db, "") is None
    assert await join.load_invite(db, "X" * 64) is None


async def test_join_with_session_refuses_other_email_and_super_admin(db, schools):
    one, two, _ = schools
    info = await _invite(db, two, f"inv-{uuid.uuid4().hex[:6]}@x.test")
    other = await _user(db, one, f"o-{uuid.uuid4().hex[:6]}@x.test")
    with pytest.raises(ForbiddenException):
        await join.join_with_session(db, info, other)
    sa = User(id=uuid.uuid4(), tenant_id=None, email=info.email, password_hash="x",
              first_name="S", last_name="A", role=Role.SUPER_ADMIN.value, is_active=True)
    with pytest.raises(ForbiddenException):
        await join.join_with_session(db, info, sa)


async def test_join_with_password_wrong_password(db, schools):
    one, two, _ = schools
    email = f"p-{uuid.uuid4().hex[:6]}@x.test"
    await _user(db, one, email)
    info = await _invite(db, two, email)
    with pytest.raises(UnauthorizedException):
        await join.join_with_password(db, info, "nope-nope")


async def test_join_links_all_rows_the_password_verified(db, schools):
    """Same email + same password at two schools (pre-existing, unlinked):
    the password proves both, so both join the person."""
    one, two, _ = schools
    third = await _school(db, "Three")
    third_id = third.id
    try:
        email = f"m-{uuid.uuid4().hex[:6]}@x.test"
        r1 = await _user(db, one, email)
        r2 = await _user(db, two, email)
        info = await _invite(db, third, email)
        new = (await join.join_with_password(db, info, PASSWORD)).user
        rows = (await db.execute(select(User).where(User.id.in_([r1.id, r2.id, new.id]))
                                 .execution_options(populate_existing=True))).scalars().all()
        assert len({r.person_id for r in rows}) == 1 and rows[0].person_id
        assert {c.tenant_id for c in await join.school_choices(db, new)} == {one.id, two.id}
    finally:
        await db.rollback()
        await db.execute(delete(Tenant).where(Tenant.id == third_id))
        await db.commit()


async def test_linked_accounts_skip_inactive_school(db, schools):
    one, two, off = schools
    pid = uuid.uuid4()
    email = f"l-{uuid.uuid4().hex[:6]}@x.test"
    me = await _user(db, one, email, person_id=pid)
    await _user(db, off, email, person_id=pid)
    other = await _user(db, two, email, person_id=pid)
    assert [u.id for u, _t in await join.linked_accounts(db, me)] == [other.id]
    with pytest.raises(ForbiddenException):
        await join.switch_target(db, me, off.id)
    assert (await join.switch_target(db, me, two.id)).id == other.id


async def test_propagate_credentials_only_touches_same_person(db, schools):
    one, two, off = schools
    pid = uuid.uuid4()
    email = f"c-{uuid.uuid4().hex[:6]}@x.test"
    me = await _user(db, one, email, person_id=pid)
    mine = await _user(db, two, email, person_id=pid)
    stranger = await _user(db, off, email, person_id=uuid.uuid4())
    me.password_hash = hash_password("New-Pass-456")
    me.totp_enabled, me.totp_secret, me.totp_backup_codes = True, "SECRET", ["h1"]
    await db.flush()
    assert await join.propagate_credentials(db, me, password=True, mfa=True) == 1
    await db.commit()
    for row_id, expect in ((mine.id, True), (stranger.id, False)):
        row = await db.get(User, row_id, populate_existing=True)
        assert (row.password_hash == me.password_hash) is expect
        assert (row.totp_secret == "SECRET") is expect
