"""One parent, several schools: "add this school to your account".

Owner-approved design: an invitation from school B to an email ClassUp
already knows adds school B to that person's account (no second sign-up).
Covers every row of the design table, the school switcher, shared
password / two-factor, the per-school contact choice, audit and isolation.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pyotp
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import AuditLog, ParentInvitation, Student, Tenant, User
from app.models.notification import Notification
from app.models.student import ParentStudent
from app.models.user import Role
from app.utils.security import create_access_token, hash_password, verify_password

PASSWORD = "Parent-Pass-123"
ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# helpers / fixtures
# ---------------------------------------------------------------------------


def client(user: User | None = None) -> httpx.AsyncClient:
    cookies = {}
    if user is not None:
        cookies["access_token"] = session_token(user)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies,
    )


def session_token(user: User) -> str:
    return create_access_token(
        user_id=user.id, tenant_id=user.tenant_id, role=user.role,
        name=user.full_name, token_version=int(user.token_version or 0),
    )


def cookie_payload(resp: httpx.Response) -> dict:
    from app.utils.security import decode_access_token

    for raw in resp.headers.get_list("set-cookie"):
        if raw.startswith("access_token=") and not raw.startswith('access_token="";'):
            return decode_access_token(raw.split("=", 1)[1].split(";", 1)[0]) or {}
    return {}


async def make_school(db: AsyncSession, label: str) -> Tenant:
    tid = uuid.uuid4()
    tenant = Tenant(
        id=tid, name=f"{label} {tid.hex[:6]}", slug=f"msj-{label.lower()}-{tid.hex[:8]}",
        email=f"admin@{tid.hex[:8]}.test", education_type="PRIMARY_SCHOOL",
        settings={}, is_active=True, onboarding_completed=True,
    )
    db.add(tenant)
    await db.commit()
    return tenant


async def make_user(db: AsyncSession, tenant: Tenant, email: str, *, role=Role.PARENT.value,
                    password=PASSWORD, **kw) -> User:
    user = User(
        id=uuid.uuid4(), tenant_id=tenant.id, email=email,
        password_hash=hash_password(password), first_name=kw.pop("first_name", "Thandi"),
        last_name=kw.pop("last_name", "Moyo"), role=role, is_active=True, language="en", **kw,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def make_student(db: AsyncSession, tenant: Tenant, first="Lebo") -> Student:
    student = Student(id=uuid.uuid4(), tenant_id=tenant.id, first_name=first,
                      last_name="Moyo", is_active=True)
    db.add(student)
    await db.commit()
    return student


async def make_invite(db: AsyncSession, tenant: Tenant, student: Student, email: str,
                      *, created_by, status="PENDING", expires_in_days=7) -> ParentInvitation:
    inv = ParentInvitation(
        tenant_id=tenant.id, student_id=student.id, email=email.lower(),
        first_name="Thandi", last_name="Moyo", invitation_code=uuid.uuid4().hex[:8].upper(),
        status=status, created_by=created_by,
        expires_at=datetime.now(timezone.utc) + timedelta(days=expires_in_days),
    )
    db.add(inv)
    await db.commit()
    return inv


async def rows_for(db: AsyncSession, email: str) -> list[User]:
    return list((await db.execute(
        select(User).where(User.email == email, User.deleted_at.is_(None))
        .execution_options(populate_existing=True)
        .order_by(User.created_at)
    )).scalars().all())


@pytest_asyncio.fixture
async def world(db: AsyncSession):
    """School A with a registered parent (WhatsApp proven, opted in),
    school B inviting the same email for another child, and school C
    unrelated (its name must never leak)."""
    a = await make_school(db, "Alpha")
    b = await make_school(db, "Beta")
    c = await make_school(db, "Gamma")
    email = f"thandi-{uuid.uuid4().hex[:8]}@example.com"
    verified_at = datetime.now(timezone.utc) - timedelta(days=3)
    parent_a = await make_user(
        db, a, email, phone="+27821234567", whatsapp_phone="+27821234567",
        whatsapp_opted_in=True, whatsapp_verified_at=verified_at, email_opted_in=False,
    )
    child_a = await make_student(db, a, "Sipho")
    db.add(ParentStudent(parent_id=parent_a.id, student_id=child_a.id,
                         relationship_type="PARENT", is_primary=True))
    admin_b = await make_user(db, b, f"admin-{uuid.uuid4().hex[:6]}@b.test",
                              role=Role.SCHOOL_ADMIN.value)
    child_b = await make_student(db, b, "Lebo")
    invite = await make_invite(db, b, child_b, email, created_by=admin_b.id)
    await db.commit()
    data = dict(a=a, b=b, c=c, email=email, parent_a=parent_a, child_b=child_b,
                invite=invite, admin_b=admin_b, verified_at=verified_at)
    ids = [a.id, b.id, c.id]
    try:
        yield data
    finally:
        await db.rollback()
        await db.execute(delete(AuditLog).where(AuditLog.tenant_id.in_(ids)))
        await db.execute(delete(Tenant).where(Tenant.id.in_(ids)))
        await db.commit()


def assert_no_leak(html: str, *schools: Tenant):
    for school in schools:
        assert school.name not in html
        assert school.slug not in html


# ---------------------------------------------------------------------------
# Row 1 — signed in as the same email: one tap
# ---------------------------------------------------------------------------


async def test_same_email_session_sees_one_tap_screen(db, world):
    async with client(world["parent_a"]) as c:
        resp = await c.get(f"/register?code={world['invite'].invitation_code}&email={world['email']}")
    assert resp.status_code == 200
    assert f"Add {world['b'].name} to my account" in resp.text
    assert "Lebo Moyo" in resp.text
    assert 'action="/register/join"' in resp.text
    assert_no_leak(resp.text, world["a"], world["c"])


async def test_same_email_session_one_tap_join(db, world):
    async with client(world["parent_a"]) as c:
        resp = await c.post("/register/join", data={"code": world["invite"].invitation_code})
    assert resp.status_code == 302
    assert resp.headers["location"] == "/dashboard"

    rows = await rows_for(db, world["email"])
    assert len(rows) == 2
    old, new = rows
    assert old.id == world["parent_a"].id
    assert new.tenant_id == world["b"].id and new.role == Role.PARENT.value
    # person_id set on both rows
    assert old.person_id is not None and new.person_id == old.person_id
    # same password, profile copied
    assert new.password_hash == old.password_hash
    assert (new.first_name, new.last_name, new.phone) == ("Thandi", "Moyo", "+27821234567")
    assert new.whatsapp_phone == "+27821234567"
    assert new.whatsapp_verified_at == world["verified_at"]
    # consent NOT copied; asked on the dashboard
    assert new.whatsapp_opted_in is False
    assert new.contact_choice_pending is True
    # child linked + invitation accepted
    link = (await db.execute(select(ParentStudent).where(
        ParentStudent.parent_id == new.id, ParentStudent.student_id == world["child_b"].id,
    ))).scalar_one_or_none()
    assert link is not None
    await db.refresh(world["invite"])
    assert world["invite"].status == "ACCEPTED"
    # signed in at school B now
    payload = cookie_payload(resp)
    assert payload["sub"] == str(new.id)
    assert payload["tenant_id"] == str(world["b"].id)
    # school B admins told (same path as a new sign-up)
    note = (await db.execute(select(Notification).where(
        Notification.user_id == world["admin_b"].id,
        Notification.notification_type == "NEW_PARENT_SIGNED_UP",
    ))).scalars().first()
    assert note is not None
    # audited as a write, at school B
    audit = (await db.execute(select(AuditLog).where(
        AuditLog.action == "auth.join_school", AuditLog.user_id == new.id,
    ))).scalar_one_or_none()
    assert audit is not None and audit.tenant_id == world["b"].id


async def test_join_with_existing_row_at_same_school_links_child(db, world):
    """Already a parent at school B (another child): the invitation just
    links the new child to that row — no second row."""
    parent_b = await make_user(db, world["b"], world["email"])
    async with client(parent_b) as c:
        resp = await c.post("/register/join", data={"code": world["invite"].invitation_code})
    assert resp.status_code == 302
    rows = [r for r in await rows_for(db, world["email"]) if r.tenant_id == world["b"].id]
    assert [r.id for r in rows] == [parent_b.id]
    link = (await db.execute(select(ParentStudent).where(
        ParentStudent.parent_id == parent_b.id, ParentStudent.student_id == world["child_b"].id,
    ))).scalar_one_or_none()
    assert link is not None


async def test_staff_row_at_inviting_school_is_refused(db, world):
    await make_user(db, world["b"], world["email"], role=Role.TEACHER.value)
    async with client(world["parent_a"]) as c:
        resp = await c.post("/register/join", data={"code": world["invite"].invitation_code})
    assert resp.status_code == 409
    assert "staff account" in resp.text
    await db.refresh(world["invite"])
    assert world["invite"].status == "PENDING"
    assert (await db.get(User, world["parent_a"].id, populate_existing=True)).person_id is None


# ---------------------------------------------------------------------------
# Row 2 — signed in as a different email
# ---------------------------------------------------------------------------


async def test_different_email_session_gets_sign_out_screen(db, world):
    other = await make_user(db, world["a"], f"other-{uuid.uuid4().hex[:6]}@example.com")
    async with client(other) as c:
        page = await c.get(f"/register?code={world['invite'].invitation_code}")
        assert page.status_code == 200
        assert "Sign out and continue" in page.text
        assert "This invitation was sent to a different email" in page.text
        masked = world["email"][0] + "…@example.com"
        assert masked in page.text
        assert world["email"] not in page.text
        assert "/logout?next=" in page.text
        assert_no_leak(page.text, world["a"], world["c"])

        # Posting the one-tap form anyway links nothing.
        resp = await c.post("/register/join", data={"code": world["invite"].invitation_code})
    assert resp.status_code == 403
    assert len(await rows_for(db, world["email"])) == 1
    await db.refresh(world["invite"])
    assert world["invite"].status == "PENDING"
    assert (await db.get(User, other.id, populate_existing=True)).person_id is None


async def test_logout_next_returns_to_invitation(db, world):
    async with client(world["parent_a"]) as c:
        resp = await c.get("/logout", params={"next": f"/register?code={world['invite'].invitation_code}"})
        assert resp.status_code == 302
        assert resp.headers["location"] == f"/register?code={world['invite'].invitation_code}"
        offsite = await c.get("/logout", params={"next": "https://evil.example"})
    assert offsite.headers["location"] == "/login"


# ---------------------------------------------------------------------------
# Row 3 — not signed in, the email already has an account
# ---------------------------------------------------------------------------


async def test_not_signed_in_gets_neutral_choice_screen(db, world):
    async with client() as c:
        resp = await c.get(f"/register?code={world['invite'].invitation_code}&email={world['email']}")
    assert resp.status_code == 200
    assert "Sign in with your ClassUp password" in resp.text
    assert "New to ClassUp?" in resp.text and "new=1" in resp.text
    assert 'action="/register/join/password"' in resp.text
    assert "/forgot-password?next=" in resp.text
    assert "Not your account? Ask the school to use a different email address." in resp.text
    assert f"Your name and phone number will be shared with {world['b'].name}" in resp.text
    assert "already have" not in resp.text  # never says whether the email is known
    assert 'name="confirm_password"' not in resp.text  # no second password here
    assert_no_leak(resp.text, world["a"], world["c"])


async def test_choice_screen_is_the_same_for_known_and_new_emails(db, world):
    """Whoever holds a code can't tell whether the email has an account."""
    import re

    student = await make_student(db, world["b"], "Lebo")
    new_inv = await make_invite(db, world["b"], student, f"new-{uuid.uuid4().hex[:6]}@example.com",
                                created_by=world["admin_b"].id)
    async with client() as c:
        known = await c.get(f"/register?code={world['invite'].invitation_code}")
        fresh = await c.get(f"/register?code={new_inv.invitation_code}")

    def shape(html, code, email):
        html = html.replace(code, "CODE").replace(email[0] + "…@example.com", "MASKED")
        html = re.sub(r'nonce="[^"]+"', "", html)
        return re.sub(r"\?v=[0-9a-f]+", "", html)

    assert shape(known.text, world["invite"].invitation_code, world["email"]) == \
        shape(fresh.text, new_inv.invitation_code, new_inv.email)


async def test_right_password_joins_and_signs_in(db, world):
    async with client() as c:
        resp = await c.post("/register/join/password", data={
            "code": world["invite"].invitation_code, "password": PASSWORD,
            "next": "/billing/statement",
        })
    assert resp.status_code == 302
    assert resp.headers["location"] == "/billing/statement"  # ?next= kept
    rows = await rows_for(db, world["email"])
    assert len(rows) == 2
    assert rows[0].person_id and rows[0].person_id == rows[1].person_id
    assert rows[1].password_hash == rows[0].password_hash  # no new password
    assert cookie_payload(resp)["tenant_id"] == str(world["b"].id)


async def test_wrong_password_refuses_and_links_nothing(db, world):
    async with client() as c:
        resp = await c.post("/register/join/password", data={
            "code": world["invite"].invitation_code, "password": "not-the-password",
        })
    assert resp.status_code == 401
    assert "That password didn&#39;t work" in resp.text
    assert 'aria-invalid="true"' in resp.text and 'aria-describedby="join-password-error"' in resp.text
    assert not cookie_payload(resp)
    assert len(await rows_for(db, world["email"])) == 1
    await db.refresh(world["invite"])
    assert world["invite"].status == "PENDING"
    assert_no_leak(resp.text, world["a"], world["c"])


async def test_wrong_password_is_rate_limited_like_login(db, world, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "login_lockout_threshold", 3)
    async with client() as c:
        for _ in range(3):
            await c.post("/register/join/password", data={
                "code": world["invite"].invitation_code, "password": "wrong-wrong"})
        locked = await c.post("/register/join/password", data={
            "code": world["invite"].invitation_code, "password": PASSWORD})
        assert locked.status_code == 429
        # Same per-account lock as sign-in.
        login = await c.post("/api/v1/auth/login", json={"email": world["email"], "password": PASSWORD})
    assert login.status_code == 429
    assert len(await rows_for(db, world["email"])) == 1


async def test_password_join_with_two_factor_goes_through_mfa(db, world):
    secret = pyotp.random_base32()
    pa = await db.get(User, world["parent_a"].id, populate_existing=True)
    pa.totp_secret, pa.totp_enabled, pa.totp_backup_codes = secret, True, []
    await db.commit()
    async with client() as c:
        resp = await c.post("/register/join/password", data={
            "code": world["invite"].invitation_code, "password": PASSWORD, "remember_me": "true"})
        assert resp.status_code == 302
        assert resp.headers["location"].startswith("/login/mfa")
        assert not cookie_payload(resp)
        # Nothing is written before the code checks out.
        assert len(await rows_for(db, world["email"])) == 1
        assert (await db.get(User, world["parent_a"].id, populate_existing=True)).person_id is None
        await db.refresh(world["invite"])
        assert world["invite"].status == "PENDING"
        # "Keep me signed in" travels with the challenge.
        from app.utils.security import decode_mfa_challenge_token
        challenge = decode_mfa_challenge_token(c.cookies.get("mfa_challenge"))
        assert challenge["rm"] is True and challenge["join"]["inv"] == str(world["invite"].id)
        wrong = await c.post("/login/mfa", data={"code": "000000", "next": "/dashboard"})
        assert wrong.status_code == 401
        assert len(await rows_for(db, world["email"])) == 1
        done = await c.post("/login/mfa", data={"code": pyotp.TOTP(secret).now(), "next": "/dashboard"})
    assert done.status_code == 302
    assert cookie_payload(done)["tenant_id"] == str(world["b"].id)
    rows = await rows_for(db, world["email"])
    assert rows[1].totp_enabled and rows[1].totp_secret == secret


# ---------------------------------------------------------------------------
# Row 4 — new email: registration unchanged; WhatsApp code-only links
# ---------------------------------------------------------------------------


async def test_new_email_gets_normal_registration(db, world):
    student = await make_student(db, world["b"], "Nomsa")
    inv = await make_invite(db, world["b"], student, f"new-{uuid.uuid4().hex[:6]}@example.com",
                            created_by=world["admin_b"].id)
    async with client() as c:
        choose = await c.get(f"/register?code={inv.invitation_code}")
        resp = await c.get(f"/register?code={inv.invitation_code}&new=1")
    assert "New to ClassUp?" in choose.text
    assert resp.status_code == 200
    assert 'name="confirm_password"' in resp.text
    assert 'action="/register"' in resp.text
    assert inv.email in resp.text


async def test_whatsapp_code_only_link_finds_the_email(db, world):
    """The parent_signup WhatsApp button carries only the code."""
    async with client() as c:
        resp = await c.get(f"/register?code={world['invite'].invitation_code}")
    assert resp.status_code == 200
    assert 'action="/register/join/password"' in resp.text
    async with client(world["parent_a"]) as c:
        signed_in = await c.get(f"/register?code={world['invite'].invitation_code}")
    assert 'action="/register/join"' in signed_in.text


# ---------------------------------------------------------------------------
# Dead links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["expired", "accepted", "unknown"])
async def test_expired_or_used_codes_refused(db, world, state):
    code = world["invite"].invitation_code
    if state == "expired":
        world["invite"].expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    elif state == "accepted":
        world["invite"].status = "ACCEPTED"
    else:
        code = "ZZZZZZZZ"
    await db.commit()
    async with client(world["parent_a"]) as c:
        page = await c.get(f"/register?code={code}")
        assert page.status_code == 410
        tap = await c.post("/register/join", data={"code": code})
        assert tap.status_code == 410
    async with client() as c:
        pw = await c.post("/register/join/password", data={"code": code, "password": PASSWORD})
        assert pw.status_code == 410
    assert len(await rows_for(db, world["email"])) == 1


# ---------------------------------------------------------------------------
# Switching school
# ---------------------------------------------------------------------------


async def _joined(db, world) -> tuple[User, User]:
    async with client(world["parent_a"]) as c:
        resp = await c.post("/register/join", data={"code": world["invite"].invitation_code})
    assert resp.status_code == 302
    by_school = {r.tenant_id: r for r in await rows_for(db, world["email"])}
    return by_school[world["a"].id], by_school[world["b"].id]


async def test_switch_school_between_linked_rows(db, world):
    old, new = await _joined(db, world)
    async with client(new) as c:
        page = await c.get("/switch-school")
        assert page.status_code == 200
        assert world["a"].name in page.text  # the person's own other school
        assert world["c"].name not in page.text
        resp = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
    assert resp.status_code == 200
    assert cookie_payload(resp)["sub"] == str(old.id)
    audit = (await db.execute(select(AuditLog).where(
        AuditLog.action == "auth.switch_school", AuditLog.user_id == old.id,
    ))).scalar_one_or_none()
    assert audit is not None

    async with client(old) as c:
        web = await c.post("/switch-school", data={"tenant_id": str(world["b"].id), "next": "/dashboard"})
    assert web.status_code == 302
    assert cookie_payload(web)["sub"] == str(new.id)


async def test_menu_shows_switch_school_only_when_linked(db, world):
    async with client(world["parent_a"]) as c:
        before = await c.get("/profile")
    assert 'href="/switch-school"' not in before.text
    old, new = await _joined(db, world)
    async with client(old) as c:
        after = await c.get("/profile")
    assert 'href="/switch-school"' in after.text


async def test_switch_refuses_unlinked_same_email_row(db, world):
    """Same email at school C, never joined: no switch (email alone is
    never proof)."""
    await make_user(db, world["c"], world["email"])
    old, new = await _joined(db, world)
    async with client(new) as c:
        resp = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["c"].id)})
    assert resp.status_code == 403
    assert not cookie_payload(resp)


async def test_switch_refuses_inactive_deleted_and_other_people(db, world):
    old, new = await _joined(db, world)
    stranger_school = await make_school(db, "Delta")
    stranger = await make_user(db, stranger_school, f"x-{uuid.uuid4().hex[:6]}@example.com",
                               person_id=uuid.uuid4())
    try:
        async with client(new) as c:
            other = await c.post("/api/v1/auth/switch-school",
                                 json={"tenant_id": str(stranger_school.id)})
            assert other.status_code == 403

            row = await db.get(User, old.id, populate_existing=True)
            row.is_active = False
            await db.commit()
            inactive = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
            assert inactive.status_code == 403

            row.is_active = True
            row.deleted_at = datetime.now(timezone.utc)
            await db.commit()
            deleted = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
            assert deleted.status_code == 403
        # A row without person_id can't switch at all.
        async with client(stranger) as c:
            resp = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["b"].id)})
        assert resp.status_code == 403
    finally:
        await db.execute(delete(Tenant).where(Tenant.id == stranger_school.id))
        await db.commit()


async def test_switch_requires_session(db, world):
    async with client() as c:
        resp = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
    assert resp.status_code == 401


async def test_switch_to_row_needing_mfa_routes_through_mfa(db, world):
    old, new = await _joined(db, world)
    row = await db.get(User, old.id, populate_existing=True)
    row.totp_secret, row.totp_enabled, row.totp_backup_codes = pyotp.random_base32(), True, []
    await db.commit()
    async with client(new) as c:
        resp = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
        web = await c.post("/switch-school", data={"tenant_id": str(world["a"].id)})
    assert resp.json()["status"] == "mfa_required"
    assert not cookie_payload(resp)
    assert web.headers["location"].startswith("/login/mfa")


async def test_super_admin_can_never_switch(db, world):
    from app.exceptions import ForbiddenException
    from app.services import school_join_service

    sa = User(id=uuid.uuid4(), tenant_id=None, email=f"sa-{uuid.uuid4().hex[:6]}@x.test",
              password_hash="x", first_name="S", last_name="A", role=Role.SUPER_ADMIN.value,
              is_active=True, person_id=uuid.uuid4())
    with pytest.raises(ForbiddenException):
        await school_join_service.switch_target(db, sa, world["a"].id)


# ---------------------------------------------------------------------------
# Shared password / reset / two-factor; login chooser
# ---------------------------------------------------------------------------


async def test_password_change_propagates_to_linked_rows(db, world):
    old, new = await _joined(db, world)
    async with client(new) as c:
        resp = await c.put("/api/v1/auth/me/password", json={
            "current_password": PASSWORD, "new_password": "Brand-New-Pass-9",
            "confirm_password": "Brand-New-Pass-9",
        })
    assert resp.status_code == 200, resp.text
    rows = await rows_for(db, world["email"])
    assert all(verify_password("Brand-New-Pass-9", r.password_hash) for r in rows)


async def test_password_reset_propagates_and_sends_one_email(db, world, monkeypatch):
    from app.api.v1 import auth as api_auth
    from app.utils.security import create_password_reset_token

    old, new = await _joined(db, world)
    sent = []

    class FakeEmail:
        async def send_password_reset(self, **kw):
            sent.append(kw)

    monkeypatch.setattr(api_auth, "get_email_service", lambda: FakeEmail())
    async with client() as c:
        await c.post("/api/v1/auth/forgot-password", json={"email": world["email"]})
        assert len(sent) == 1 and sent[0]["school_name"] is None
        token = create_password_reset_token(new.id, password_hash=new.password_hash)
        resp = await c.post("/api/v1/auth/reset-password", json={
            "token": token, "password": "Reset-Pass-77", "confirm_password": "Reset-Pass-77"})
    assert resp.status_code == 200, resp.text
    rows = await rows_for(db, world["email"])
    assert all(verify_password("Reset-Pass-77", r.password_hash) for r in rows)


async def test_unlinked_same_email_row_is_not_touched(db, world):
    """An unlinked row with the same email (school C) keeps its password."""
    c_row = await make_user(db, world["c"], world["email"])
    old, new = await _joined(db, world)
    async with client(new) as c:
        await c.put("/api/v1/auth/me/password", json={
            "current_password": PASSWORD, "new_password": "Brand-New-Pass-9",
            "confirm_password": "Brand-New-Pass-9"})
    c_row = await db.get(User, c_row.id, populate_existing=True)
    assert verify_password(PASSWORD, c_row.password_hash)


async def test_two_factor_enable_and_disable_propagate(db, world):
    old, new = await _joined(db, world)
    async with client(new) as c:
        setup = await c.post("/api/v1/auth/2fa/setup")
        secret = setup.json()["data"]["secret"]
        on = await c.post("/api/v1/auth/2fa/verify", json={"code": pyotp.TOTP(secret).now()})
        assert on.status_code == 200
    rows = await rows_for(db, world["email"])
    assert all(r.totp_enabled and r.totp_secret == secret for r in rows)
    assert rows[0].totp_backup_codes == rows[1].totp_backup_codes != []

    new = rows[1]
    async with client(new) as c:
        off = await c.post("/api/v1/auth/2fa/disable", json={
            "current_password": PASSWORD, "code": pyotp.TOTP(secret).now()})
        assert off.status_code == 200, off.text
    rows = await rows_for(db, world["email"])
    assert not any(r.totp_enabled for r in rows)


async def test_login_chooser_still_lists_both_schools(db, world):
    await _joined(db, world)
    async with client() as c:
        resp = await c.post("/api/v1/auth/login", json={"email": world["email"], "password": PASSWORD})
    assert resp.status_code == 300
    slugs = {t["slug"] for t in resp.json()["tenants"]}
    assert slugs == {world["a"].slug, world["b"].slug}


# ---------------------------------------------------------------------------
# Consent per school
# ---------------------------------------------------------------------------


async def test_contact_choice_card_until_answered(db, world):
    old, new = await _joined(db, world)
    async with client(new) as c:
        dash = await c.get("/dashboard")
        assert dash.status_code == 200
        assert f"Choose how {world['b'].name} can reach you" in dash.text
        assert_no_leak(dash.text, world["a"], world["c"])
        saved = await c.post("/profile/contact-choice", data={"whatsapp_opt_in": "1"})
        assert saved.status_code == 302
        again = await c.get("/dashboard")
    assert "can reach you" not in again.text
    row = await db.get(User, new.id, populate_existing=True)
    assert row.contact_choice_pending is False
    assert row.whatsapp_opted_in is True and row.email_opted_in is False
    assert row.whatsapp_consent_at is not None
    # School A's choices untouched.
    a_row = await db.get(User, old.id, populate_existing=True)
    assert a_row.whatsapp_opted_in is True and a_row.email_opted_in is False


async def test_school_a_dashboard_has_no_card(db, world):
    old, _new = await _joined(db, world)
    async with client(old) as c:
        dash = await c.get("/dashboard")
    assert "can reach you" not in dash.text


# ---------------------------------------------------------------------------
# Isolation, service units, migration
# ---------------------------------------------------------------------------


async def test_join_never_links_by_email_alone(db, world):
    """Another school's row with the same email but no proof stays unlinked."""
    c_row = await make_user(db, world["c"], world["email"], password="different-pass-1")
    async with client() as c:
        await c.post("/register/join/password", data={
            "code": world["invite"].invitation_code, "password": PASSWORD})
    assert (await db.get(User, c_row.id, populate_existing=True)).person_id is None
    rows = [r for r in await rows_for(db, world["email"]) if r.tenant_id != world["c"].id]
    assert len(rows) == 2 and rows[0].person_id == rows[1].person_id


async def test_joined_row_is_only_in_inviting_school(db, world):
    old, new = await _joined(db, world)
    assert new.tenant_id == world["b"].id
    links = (await db.execute(select(ParentStudent).where(ParentStudent.parent_id == new.id))).scalars().all()
    assert [l.student_id for l in links] == [world["child_b"].id]
    # School A's row did not get school B's child.
    a_links = (await db.execute(select(ParentStudent).where(ParentStudent.parent_id == old.id))).scalars().all()
    assert world["child_b"].id not in {l.student_id for l in a_links}


def test_mask_email():
    from app.services.school_join_service import mask_email

    assert mask_email("thandi@gmail.com") == "t…@gmail.com"
    assert mask_email("") == "…"


async def test_save_contact_choice_without_whatsapp_number():
    from app.services.school_join_service import save_contact_choice

    u = User(email="x@y.z", whatsapp_phone=None, whatsapp_opted_in=False,
             contact_choice_pending=True)
    save_contact_choice(u, email=True, whatsapp=True)
    assert u.whatsapp_opted_in is False and u.email_opted_in is True
    assert u.contact_choice_pending is False


def _alembic(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                          capture_output=True, text=True, timeout=300)


async def test_migration_up_and_down(db):
    async def columns() -> set[str]:
        rows = await db.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'users'"))
        await db.commit()
        return {r[0] for r in rows}

    assert {"person_id", "contact_choice_pending"} <= await columns()
    down = _alembic("downgrade", "20261205_000301")
    assert down.returncode == 0, down.stderr
    try:
        assert not ({"person_id", "contact_choice_pending"} & await columns())
    finally:
        up = _alembic("upgrade", "head")
        assert up.returncode == 0, up.stderr
    assert {"person_id", "contact_choice_pending"} <= await columns()


# ---------------------------------------------------------------------------
# Review fixes (five-persona review)
# ---------------------------------------------------------------------------


async def _planted_row(db, world) -> tuple[User, ParentInvitation]:
    """The takeover set-up: an admin at school B owns a PARENT row with the
    victim's email and a password the admin chose (via register_parent
    with a code they can read, or the users API), then sends a second
    invitation to the victim."""
    planted = await make_user(db, world["b"], world["email"], password="Admin-Chose-This-1")
    other_child = await make_student(db, world["b"], "Zola")
    second = await make_invite(db, world["b"], other_child, world["email"],
                               created_by=world["admin_b"].id)
    return planted, second


@pytest.mark.parametrize("path", ["session", "password"])
async def test_takeover_via_planted_row_is_blocked(db, world, path):
    planted, second = await _planted_row(db, world)
    if path == "session":
        async with client(world["parent_a"]) as c:
            resp = await c.post("/register/join", data={"code": second.invitation_code})
        assert resp.status_code == 200
        assert not cookie_payload(resp)  # not signed in to the planted account
    else:
        async with client() as c:
            resp = await c.post("/register/join/password", data={
                "code": second.invitation_code, "password": PASSWORD})
        assert resp.status_code == 200
        # Signed in at the school whose password they used, never at B.
        assert cookie_payload(resp)["tenant_id"] == str(world["a"].id)
    assert "separate account" in resp.text
    assert_no_leak(resp.text, world["a"], world["c"])

    victim = await db.get(User, world["parent_a"].id, populate_existing=True)
    planted = await db.get(User, planted.id, populate_existing=True)
    # Not linked: the planted row never gets a person_id shared with A.
    assert planted.person_id is None or planted.person_id != victim.person_id
    assert victim.person_id is None
    # The child is still connected (that school's own account).
    link = (await db.execute(select(ParentStudent).where(
        ParentStudent.parent_id == planted.id, ParentStudent.student_id == second.student_id,
    ))).scalar_one_or_none()
    assert link is not None

    # The admin, signed in as the planted row, can't switch into school A ...
    async with client(planted) as c:
        sw = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
        assert sw.status_code == 403
        # ... and a password change at B doesn't reach A.
        ch = await c.put("/api/v1/auth/me/password", json={
            "current_password": "Admin-Chose-This-1", "new_password": "Admin-New-Pass-2",
            "confirm_password": "Admin-New-Pass-2"})
        assert ch.status_code == 200
    victim = await db.get(User, world["parent_a"].id, populate_existing=True)
    assert verify_password(PASSWORD, victim.password_hash)


async def test_register_refuses_email_with_account_elsewhere(db, world):
    """POST /register (and the API) can't plant a second password for an
    email that already has a ClassUp account; the person is sent to the
    join screen instead."""
    form = {
        "invitation_code": world["invite"].invitation_code, "email": world["email"],
        "password": "Another-Pass-77", "confirm_password": "Another-Pass-77",
        "first_name": "Thandi", "last_name": "Moyo", "phone": "+27821234567",
    }
    async with client() as c:
        web = await c.post("/register", data=form)
        api = await c.post("/api/v1/auth/register", json={
            "invitation_code": form["invitation_code"], "email": form["email"],
            "password": form["password"], "confirm_password": form["confirm_password"],
            "first_name": "Thandi", "last_name": "Moyo", "phone": "+27821234567"})
    assert web.status_code == 409
    assert "Sign in with your ClassUp password" in web.text
    assert api.status_code == 409
    assert len(await rows_for(db, world["email"])) == 1
    await db.refresh(world["invite"])
    assert world["invite"].status == "PENDING"


async def test_new_email_registration_still_works(db, world):
    student = await make_student(db, world["b"], "Nomsa")
    email = f"fresh-{uuid.uuid4().hex[:6]}@example.com"
    inv = await make_invite(db, world["b"], student, email, created_by=world["admin_b"].id)
    async with client() as c:
        resp = await c.post("/register", data={
            "invitation_code": inv.invitation_code, "email": email,
            "password": "Fresh-Pass-123", "confirm_password": "Fresh-Pass-123",
            "first_name": "N", "last_name": "M", "phone": "+27820000000"})
    assert resp.status_code == 302
    assert len(await rows_for(db, email)) == 1


async def test_audit_rows_carry_no_other_school_ids(db, world):
    old, new = await _joined(db, world)
    async with client(new) as c:
        await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
    rows = (await db.execute(select(AuditLog).where(
        AuditLog.action.in_(["auth.join_school", "auth.switch_school"]),
        AuditLog.user_id.in_([old.id, new.id]),
    ))).scalars().all()
    assert {r.action for r in rows} == {"auth.join_school", "auth.switch_school"}
    for row in rows:
        text_ = str(row.details or {})
        other = world["a"].id if row.tenant_id == world["b"].id else world["b"].id
        assert "from_" not in text_
        assert str(other) not in text_
        assert str(old.id if row.user_id == new.id else new.id) not in text_


async def test_one_tap_screen_says_what_is_shared(db, world):
    async with client(world["parent_a"]) as c:
        resp = await c.get(f"/register?code={world['invite'].invitation_code}")
    assert f"Your name and phone number will be shared with {world['b'].name}" in resp.text


async def test_forgot_password_returns_to_the_invitation(db, world, monkeypatch):
    from urllib.parse import parse_qs, urlparse

    from app.api.v1 import auth as api_auth

    sent = []

    class FakeEmail:
        async def send_password_reset(self, **kw):
            sent.append(kw)

    monkeypatch.setattr(api_auth, "get_email_service", lambda: FakeEmail())
    back = f"/register?code={world['invite'].invitation_code}"
    async with client() as c:
        page = await c.get("/forgot-password", params={"next": back})
        assert f'value="{back}"' in page.text.replace("&amp;", "&")
        await c.post("/api/v1/auth/forgot-password", json={"email": world["email"], "next": back})
        await c.post("/api/v1/auth/forgot-password",
                     json={"email": world["email"], "next": "https://evil.example/x"})
        url = sent[0]["reset_url"]
        assert parse_qs(urlparse(url).query)["next"] == [back]
        assert "next=" not in sent[1]["reset_url"]
        reset_page = await c.get(urlparse(url).path + "?" + urlparse(url).query)
        assert f'id="reset-next" value="{back}"' in reset_page.text.replace("&amp;", "&")
        evil = await c.get("/reset-password", params={"token": "x", "next": "//evil.example"})
        assert 'id="reset-next" value="/login"' in evil.text


async def test_switch_with_mfa_keeps_session_and_audits_after_success(db, world):
    from app.utils.security import create_refresh_token, decode_mfa_challenge_token

    old, new = await _joined(db, world)
    secret = pyotp.random_base32()
    row = await db.get(User, old.id, populate_existing=True)
    row.totp_secret, row.totp_enabled, row.totp_backup_codes = secret, True, []
    await db.commit()
    refresh = create_refresh_token(user_id=new.id, token_version=int(new.token_version or 0))
    async with client(new) as c:
        c.cookies.set("refresh_token", refresh)
        resp = await c.post("/switch-school", data={"tenant_id": str(world["a"].id)})
        assert resp.headers["location"].startswith("/login/mfa")
        # The current session is NOT cleared before the code.
        assert not any(h.startswith(("access_token=", "refresh_token="))
                       for h in resp.headers.get_list("set-cookie"))
        assert (await db.execute(select(AuditLog).where(
            AuditLog.action == "auth.switch_school", AuditLog.user_id == old.id,
        ))).first() is None
        assert decode_mfa_challenge_token(c.cookies.get("mfa_challenge"))["swf"] == str(new.id)
        done = await c.post("/login/mfa", data={"code": pyotp.TOTP(secret).now(), "next": "/dashboard"})
        assert done.status_code == 302
        assert cookie_payload(done)["sub"] == str(old.id)
    assert (await db.execute(select(AuditLog).where(
        AuditLog.action == "auth.switch_school", AuditLog.user_id == old.id,
    ))).first() is not None
    # The session left behind can't refresh any more.
    from app.services.auth_service import get_auth_service
    from app.exceptions import UnauthorizedException
    with pytest.raises(UnauthorizedException):
        await get_auth_service().refresh_token(db, refresh)


async def test_switch_without_mfa_revokes_old_refresh(db, world):
    from app.exceptions import UnauthorizedException
    from app.services.auth_service import get_auth_service
    from app.utils.security import create_refresh_token

    old, new = await _joined(db, world)
    refresh = create_refresh_token(user_id=new.id, token_version=int(new.token_version or 0))
    async with client(new) as c:
        c.cookies.set("refresh_token", refresh)
        resp = await c.post("/api/v1/auth/switch-school", json={"tenant_id": str(world["a"].id)})
    assert resp.status_code == 200
    with pytest.raises(UnauthorizedException):
        await get_auth_service().refresh_token(db, refresh)


async def test_navbar_shows_current_school_and_switch_labels(db, world):
    old, new = await _joined(db, world)
    async with client(new) as c:
        profile = await c.get("/profile")
        page = await c.get("/switch-school")
    assert f"Now: {world['b'].name}" in profile.text
    assert f'aria-label="Switch to {world["a"].name}"' in page.text


async def test_contact_card_email_unticked_and_close_needs_js(db, world):
    old, new = await _joined(db, world)
    async with client(new) as c:
        dash = await c.get("/dashboard")
    import re
    card = dash.text[dash.text.index('id="contact-choice-card"'):]
    card = card[:card.index("</section>")]
    email_box = re.search(r'<input type="checkbox" name="email_opt_in"[^>]*>', card).group(0)
    assert "checked" not in email_box
    close = re.search(r'<button type="button" id="contact-choice-close"[^>]*>', card, re.S).group(0)
    assert "hidden" in close and "focus-visible:ring-2" in close


async def test_whatsapp_consent_source_when_number_not_proven():
    from app.services.school_join_service import save_contact_choice

    u = User(email="x@y.z", whatsapp_phone="+27820000001", whatsapp_verified_at=None,
             whatsapp_opted_in=False, contact_choice_pending=True)
    save_contact_choice(u, email=False, whatsapp=True)
    assert u.whatsapp_opted_in is True
    assert u.whatsapp_consent_source == "PARENT_OPTED_IN"
    assert u.whatsapp_consent_at is not None and u.whatsapp_consent_version
    assert u.email_opted_in is False


def _school_banner(html: str) -> str:
    start = html.index("data-current-school")
    return html[start:html.index("</div>", start)]


async def test_dashboard_shows_current_school_above_the_child(db, world):
    """The parent dashboard names the school this login belongs to, above
    the child's name; a parent at several schools also gets a switch link
    there, and the banner never names the other school."""
    async with client(world["parent_a"]) as c:
        single = await c.get("/dashboard")
    assert single.status_code == 200
    banner = _school_banner(single.text)
    assert world["a"].name in banner
    assert 'href="/switch-school"' not in banner
    assert single.text.index("data-current-school") < single.text.index("Sipho")

    old, new = await _joined(db, world)
    async with client(new) as c:
        page = await c.get("/dashboard")
    assert page.status_code == 200
    banner = _school_banner(page.text)
    assert world["b"].name in banner
    assert world["a"].name not in banner
    assert 'href="/switch-school"' in banner
    assert page.text.index("data-current-school") < page.text.index("Lebo")
