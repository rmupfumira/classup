"""One parent, several schools: "add this school to my account".

A user row belongs to one school (UNIQUE(email, tenant_id)). When school B
invites an email ClassUp already knows, the invitation adds school B to
that person's account instead of starting a second sign-up:

* signed in as the invited email (any school) — one tap; the proof is the
  valid session for that email plus the valid invitation code;
* signed in as someone else — sign out first, nothing is linked;
* not signed in, the email already has an account — the person's existing
  ClassUp password (no second password), rate-limited like sign-in;
* a new email — the normal registration, unchanged.

Joining creates the school-B PARENT row with the same password hash and
two-factor settings, copies the profile (name, phone, WhatsApp number and
its proof for the same digits, language) but NOT the consents (email /
WhatsApp opt-ins are per school: the school-B dashboard asks), links the
child through the normal invitation acceptance, and sets one ``person_id``
on the rows. ``person_id`` is the only thing the school switcher and the
shared password / two-factor changes trust — it is never set from email
equality alone (an admin can type any email on an invitation).

No screen here names the person's other schools.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import (
    ClassUpException,
    ForbiddenException,
    UnauthorizedException,
    ValidationException,
)
from app.models import InvitationStatus, ParentInvitation, Student, Tenant, User
from app.models.user import Role
from app.utils.rls import rls_bypass, tenant_scope

logger = logging.getLogger(__name__)

INVALID_INVITE = (
    "This invitation link is no longer valid. It may have expired or already "
    "been used. Ask the school to send a new one."
)

USE_EXISTING_ACCOUNT = (
    "We can't create a new password for this email. If you already use ClassUp, "
    "choose \"Sign in with your ClassUp password\" to add this school."
)


class JoinRefused(ClassUpException):
    """The join can't go ahead (staff account at that school, inactive
    account, ...). The message is safe to show."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message, status_code)


@dataclass
class InviteInfo:
    invitation: ParentInvitation
    school_name: str
    student_name: str
    # Plain copy: still readable after a rollback expired the row.
    email: str = ""


@dataclass
class SchoolChoice:
    """One school the signed-in person can switch to."""

    tenant_id: uuid.UUID
    school_name: str
    role: str


def mask_email(email: str | None) -> str:
    """``t…@gmail.com`` — enough for the owner to recognise it, not enough
    to read it off someone else's screen."""
    email = (email or "").strip()
    if "@" not in email:
        return "…"
    local, domain = email.split("@", 1)
    return f"{local[:1]}…@{domain}"


def same_email(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.strip().lower() == b.strip().lower()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Invitation
# ---------------------------------------------------------------------------


async def load_invite(db: AsyncSession, code: str | None) -> InviteInfo | None:
    """The PENDING, unexpired parent invitation for ``code`` with its
    school and child names, or None. An expired one is marked EXPIRED."""
    from app.services.invitation_service import get_invitation_service

    code = (code or "").strip()
    if not code or len(code) > 32:
        return None
    invitation = await get_invitation_service().get_invitation_by_code(db, code)
    if invitation is None or invitation.status != InvitationStatus.PENDING.value:
        return None
    with tenant_scope(invitation.tenant_id):
        if invitation.is_expired:
            invitation.mark_expired()
            await db.commit()
            return None
        student = await db.get(Student, invitation.student_id)
        tenant = await db.get(Tenant, invitation.tenant_id)
    if tenant is None or not tenant.is_active or tenant.deleted_at is not None:
        return None
    if student is None or student.deleted_at is not None:
        return None
    return InviteInfo(
        invitation=invitation,
        school_name=tenant.name,
        student_name=f"{student.first_name} {student.last_name}".strip(),
        email=invitation.email,
    )


# ---------------------------------------------------------------------------
# Who is this email already?
# ---------------------------------------------------------------------------


async def existing_accounts(db: AsyncSession, email: str) -> list[User]:
    """Active, non-deleted school accounts for ``email`` at any active
    school (super admin rows never count). Cross-school by necessity: the
    invitation is the only thing that says who to look for."""
    with rls_bypass("join school: existing accounts for the invited email"):
        rows = (await db.execute(
            select(User)
            .join(Tenant, User.tenant_id == Tenant.id)
            .where(
                func.lower(User.email) == (email or "").strip().lower(),
                User.deleted_at.is_(None),
                User.is_active.is_(True),
                User.tenant_id.is_not(None),
                User.role != Role.SUPER_ADMIN.value,
                Tenant.is_active.is_(True),
                Tenant.deleted_at.is_(None),
            )
        )).scalars().all()
    return list(rows)


async def has_existing_account(db: AsyncSession, email: str) -> bool:
    return bool(await existing_accounts(db, email))


async def linked_accounts(db: AsyncSession, user: User) -> list[tuple[User, Tenant]]:
    """The OTHER active rows of the same person (same ``person_id``) at
    active schools. Empty for an unlinked row or a super admin."""
    if user is None or not user.person_id or user.tenant_id is None:
        return []
    with rls_bypass("join school: linked accounts of the same person"):
        rows = (await db.execute(
            select(User, Tenant)
            .join(Tenant, User.tenant_id == Tenant.id)
            .where(
                User.person_id == user.person_id,
                User.id != user.id,
                User.deleted_at.is_(None),
                User.is_active.is_(True),
                User.tenant_id.is_not(None),
                User.role != Role.SUPER_ADMIN.value,
                Tenant.is_active.is_(True),
                Tenant.deleted_at.is_(None),
            )
            .order_by(Tenant.name)
        )).all()
    return [(u, t) for u, t in rows]


async def school_choices(db: AsyncSession, user: User) -> list[SchoolChoice]:
    return [
        SchoolChoice(tenant_id=t.id, school_name=t.name, role=u.role)
        for u, t in await linked_accounts(db, user)
    ]


async def _all_person_rows(db: AsyncSession, user: User) -> list[User]:
    """Every non-deleted row sharing ``user``'s person_id (inactive ones
    too: a password change must not leave an old password on a row that
    is re-activated later). ``user`` itself is not included."""
    if user is None or not user.person_id:
        return []
    with rls_bypass("join school: linked accounts of the same person"):
        rows = (await db.execute(
            select(User).where(
                User.person_id == user.person_id,
                User.id != user.id,
                User.deleted_at.is_(None),
                User.tenant_id.is_not(None),
            )
        )).scalars().all()
    return list(rows)


# ---------------------------------------------------------------------------
# Joining
# ---------------------------------------------------------------------------


@dataclass
class JoinResult:
    """Outcome of a join.

    ``linked`` is False when the parent already had an account at the
    inviting school that this proof does not cover (another password, or
    linked to someone else): the child is linked to that account, but it
    is NOT joined to the person — they sign in at that school separately.
    """

    user: User
    linked: bool = True
    school_name: str = ""
    student_name: str = ""


SEPARATE_ACCOUNT_MESSAGE = (
    "You already have a separate account at {school}, so we've connected {child} "
    "to that account. Sign in at {school} with that account's own password, or "
    "contact the school if you don't know it."
)


async def join_with_session(
    db: AsyncSession, invite: InviteInfo, session_user: User,
) -> JoinResult:
    """Signed in as the invited email: add the school with one tap."""
    if (
        session_user is None
        or session_user.tenant_id is None
        or session_user.role == Role.SUPER_ADMIN.value
        or not session_user.is_active
        or session_user.deleted_at is not None
        or not same_email(session_user.email, invite.email)
    ):
        raise ForbiddenException(
            "This invitation was sent to a different email address. Sign out and open the link again."
        )
    return await _join(db, invite, source=session_user, verified=[session_user])


async def verify_join_password(
    db: AsyncSession, invite: InviteInfo, password: str,
) -> list[User]:
    """Check the existing ClassUp password for the invited email. Returns
    the verified rows, best source first. Writes nothing (the join happens
    after any two-factor step). Same per-account lockout as sign-in."""
    from app.services import login_throttle
    from app.utils.security import verify_password

    email = invite.email
    keys = login_throttle.login_keys(email, None)
    await login_throttle.check(keys)

    candidates = await existing_accounts(db, email)
    verified = [u for u in candidates if verify_password(password or "", u.password_hash)]
    if not verified:
        await login_throttle.record_failure(keys)
        raise UnauthorizedException(
            "That password didn't work. Check it and try again, reset it, or "
            "create a password if you're new to ClassUp."
        )
    await login_throttle.record_success(keys)

    # Prefer a row already linked to a person, then the latest sign-in.
    verified.sort(key=lambda u: (
        u.person_id is None,
        -(u.last_login_at.timestamp() if u.last_login_at else 0),
    ))
    return verified


def needs_mfa(verified: list[User]) -> bool:
    return bool(verified) and bool(verified[0].totp_enabled)


def join_intent(invite: InviteInfo, verified: list[User]) -> dict:
    """What to join once two-factor succeeds (carried in the signed,
    single-use MFA challenge)."""
    return {"inv": str(invite.invitation.id), "uids": [str(u.id) for u in verified]}


async def join_with_password(
    db: AsyncSession, invite: InviteInfo, password: str,
) -> JoinResult:
    """Password join for an account without two-factor (callers with
    two-factor use verify_join_password + the MFA challenge)."""
    verified = await verify_join_password(db, invite, password)
    if needs_mfa(verified):
        raise UnauthorizedException("Enter your two-factor code to continue.")
    return await _join(db, invite, source=verified[0], verified=verified)


async def finish_join_after_mfa(db: AsyncSession, source: User, intent: dict) -> JoinResult:
    """Two-factor passed for ``source``: run the join the challenge carried.
    The invitation must still be pending and name the source's email."""
    try:
        inv_id = uuid.UUID(str(intent.get("inv")))
    except (TypeError, ValueError):
        raise ValidationException(INVALID_INVITE)
    with rls_bypass("join school: invitation named by a verified two-factor challenge"):
        invitation = await db.get(ParentInvitation, inv_id)
    if invitation is None:
        raise ValidationException(INVALID_INVITE)
    invite = await load_invite(db, invitation.invitation_code)
    if invite is None or not same_email(invite.email, source.email):
        raise ValidationException(INVALID_INVITE)
    wanted = {str(x) for x in intent.get("uids") or []}
    verified = [source] + [
        u for u in await existing_accounts(db, invite.email)
        if str(u.id) in wanted and u.id != source.id
        and u.password_hash == source.password_hash
    ]
    return await _join(db, invite, source=source, verified=verified)


async def _join(
    db: AsyncSession, invite: InviteInfo, *, source: User, verified: list[User],
) -> JoinResult:
    """Create (or reuse) the parent row at the invitation's school, link
    the rows by person_id and accept the invitation. Commits.

    An existing account at the inviting school is joined to the person only
    when this proof covers it (it is one of the proven rows, already
    carries this person_id, or shares the source's password hash — only
    this flow copies hashes). Anything else — e.g. an account someone else
    registered with this email — gets the child linked but stays separate.
    """
    from app.services.auth_service import get_auth_service

    invitation = invite.invitation
    school_id = invitation.tenant_id
    person_id = source.person_id or uuid.uuid4()
    proven_ids = {u.id for u in verified}

    with tenant_scope(school_id):
        existing = (await db.execute(
            select(User).where(
                User.tenant_id == school_id,
                func.lower(User.email) == invite.email.lower(),
                User.deleted_at.is_(None),
            )
        )).scalars().first()

    linked = True
    if existing is not None:
        if existing.role != Role.PARENT.value:
            raise JoinRefused(
                "This email already has a staff account at this school. "
                "Ask the school to link your child to it."
            )
        if not existing.is_active:
            raise JoinRefused(
                "Your account at this school is switched off. Please contact the school."
            )
        covered = (
            existing.id in proven_ids
            or (existing.person_id is not None and existing.person_id == person_id)
            or (existing.person_id is None and existing.password_hash == source.password_hash)
        )
        linked = covered

    # Link every row the proof covers that is not linked to someone yet.
    if linked:
        for row in verified:
            if row.person_id is None:
                with tenant_scope(row.tenant_id):
                    row.person_id = person_id
                    await db.flush()

    with tenant_scope(school_id):
        if existing is not None:
            if linked and existing.person_id is None:
                existing.person_id = person_id
            target = existing
            created = False
        else:
            target = User(
                tenant_id=school_id,
                email=invite.email,
                password_hash=source.password_hash,
                first_name=source.first_name or invitation.first_name or "",
                last_name=source.last_name or invitation.last_name or "",
                phone=source.phone or invitation.parent_phone,
                whatsapp_phone=source.whatsapp_phone,
                # Proof of holding the number travels with the number.
                whatsapp_verified_at=(
                    source.whatsapp_verified_at if source.whatsapp_phone else None
                ),
                # Consent is per school (POPIA): WhatsApp stays off until the
                # parent says yes on this school's dashboard. Email has no
                # "not answered" state; it keeps the registration default and
                # the dashboard card asks (unticked) until answered.
                whatsapp_opted_in=False,
                email_opted_in=True,
                contact_choice_pending=True,
                language=source.language or "en",
                role=Role.PARENT.value,
                is_active=True,
                person_id=person_id,
                # Two-factor is per person, like the password.
                totp_enabled=bool(source.totp_enabled),
                totp_secret=source.totp_secret if source.totp_enabled else None,
                totp_backup_codes=list(source.totp_backup_codes or []) if source.totp_enabled else [],
            )
            db.add(target)
            created = True
        await db.flush()

        # Only this school's own ids in the (school-readable) audit row.
        await _audit(
            db, "auth.join_school", target, school_id, invite.school_name,
            {"invitation_id": str(invitation.id), "student_id": str(invitation.student_id),
             "new_account": created, "linked": linked},
        )
        # Links the child, marks the invitation ACCEPTED, commits, and tells
        # the school's admins — the same path as a new sign-up.
        await get_auth_service().accept_parent_invitation(db, invitation, target)

    logger.info(
        "join school: user %s joined school %s from user %s (new row=%s, linked=%s, person %s)",
        target.id, school_id, source.id, created, linked, person_id if linked else None,
    )
    return JoinResult(user=target, linked=linked, school_name=invite.school_name,
                      student_name=invite.student_name)


# ---------------------------------------------------------------------------
# Switching school
# ---------------------------------------------------------------------------


async def switch_target(db: AsyncSession, current: User, tenant_id: uuid.UUID) -> User:
    """The current person's row at ``tenant_id``, or ForbiddenException.

    Only rows linked by person_id, active, not deleted, at an active
    school — never another person's, never a super admin's."""
    if current is None or current.role == Role.SUPER_ADMIN.value or not current.person_id:
        raise ForbiddenException("You can't switch to that school.")
    for user, _tenant in await linked_accounts(db, current):
        if user.tenant_id == tenant_id:
            return user
    raise ForbiddenException("You can't switch to that school.")


async def record_switch(db: AsyncSession, current: User, target: User) -> None:
    """Audit a school switch that succeeded (a write: a new session).

    The row is readable by the target school's admins, so it carries no
    ids from the school being left; those go to the app log only."""
    with tenant_scope(target.tenant_id):
        tenant = await db.get(Tenant, target.tenant_id)
        await _audit(
            db, "auth.switch_school", target, target.tenant_id,
            tenant.name if tenant else None, {},
        )
        await db.commit()
    logger.info("switch school: user %s -> user %s (school %s)",
                current.id if current else None, target.id, target.tenant_id)


# ---------------------------------------------------------------------------
# Shared password and two-factor
# ---------------------------------------------------------------------------


async def propagate_credentials(db: AsyncSession, user: User, *, password: bool = False,
                                mfa: bool = False) -> int:
    """Copy ``user``'s password hash and/or two-factor settings to every
    other row of the same person, so the login chooser keeps showing all
    of their schools. Flushes per school; the caller commits. Returns how
    many rows changed."""
    rows = await _all_person_rows(db, user)
    for row in rows:
        with tenant_scope(row.tenant_id):
            if password:
                row.password_hash = user.password_hash
            if mfa:
                row.totp_enabled = bool(user.totp_enabled)
                row.totp_secret = user.totp_secret
                row.totp_backup_codes = list(user.totp_backup_codes or [])
            await db.flush()
    return len(rows)


# ---------------------------------------------------------------------------
# Contact choice (consent per school)
# ---------------------------------------------------------------------------


def save_contact_choice(user: User, *, email: bool, whatsapp: bool) -> None:
    """The parent answered "how can this school reach you"."""
    from app.services.whatsapp_verification import CONSENT_VERSION, ConsentSource

    user.email_opted_in = bool(email)
    wants_wa = bool(whatsapp) and bool(user.whatsapp_phone)
    if wants_wa and not user.whatsapp_opted_in:
        user.whatsapp_consent_at = _now()
        user.whatsapp_consent_version = CONSENT_VERSION
        user.whatsapp_consent_source = (
            ConsentSource.PARENT_VERIFIED.value
            if user.whatsapp_verified_at is not None
            else ConsentSource.PARENT_OPTED_IN.value
        )
    user.whatsapp_opted_in = wants_wa
    user.contact_choice_pending = False


# ---------------------------------------------------------------------------


async def _audit(db: AsyncSession, action: str, user: User, tenant_id, tenant_name,
                 details: dict) -> None:
    from app.services.audit_service import get_audit_service

    try:
        async with db.begin_nested():
            await get_audit_service().log_event(
                db,
                action=action,
                user_id=user.id,
                user_email=user.email,
                user_name=f"{user.first_name} {user.last_name}".strip(),
                user_role=user.role,
                tenant_id=tenant_id,
                tenant_name=tenant_name,
                resource_type="user",
                resource_id=str(user.id),
                method="POST",
                details=details,
            )
    except Exception:  # noqa: BLE001 - the audit row never blocks the action
        logger.exception("join school: audit row for %s failed", action)
