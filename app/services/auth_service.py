"""Authentication service for login, registration, and token management."""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.utils.auth_cookies import refresh_lifetime
from app.exceptions import (
    ConflictException,
    NotFoundException,
    UnauthorizedException,
    ValidationException,
)
from app.models import ParentInvitation, ParentStudent, User, Role, InvitationStatus, Tenant
from app.models.teacher_invitation import TeacherInvitation
from app.schemas.auth import (
    LoginRequest,
    LoginResponse,
    RegisterRequest,
    RegisterResponse,
    UserProfile,
)
from app.utils.rls import account_scope, rls_bypass, tenant_scope


class MultipleTenantsException(Exception):
    """Raised when a login email matches users in multiple tenants and
    the correct one must be chosen by the caller.

    ``tenants`` is a list of ``(slug, name)`` tuples for every tenant
    where the (email, password) pair verified. The UI renders a chooser
    and the next login attempt includes ``tenant_slug``.

    ``preauth_token`` is a 5-minute signed proof that the password already
    verified for those accounts; the web chooser posts it back instead of
    the password (F-24 — the plaintext password never goes into HTML).
    """

    def __init__(self, tenants: list[tuple[str, str]], preauth_token: str | None = None):
        self.tenants = tenants
        self.preauth_token = preauth_token
        super().__init__(
            f"This email is registered at {len(tenants)} schools. "
            "Pick which one you're signing in to."
        )


class MfaChallengeInvalid(UnauthorizedException):
    """The MFA challenge itself is missing, expired, used or stale — the
    user must redo the password step (as opposed to a wrong code)."""


@dataclass
class LoginResult:
    """Outcome of the password step (or of the MFA step).

    Exactly one of ``tokens`` / ``mfa_token`` is set. When ``mfa_token``
    is set the caller must NOT treat the user as signed in: it sends the
    challenge to the client (API JSON / web MFA page) and finishes with
    :meth:`AuthService.complete_mfa`.
    """

    user: User
    tokens: LoginResponse | None = None
    mfa_token: str | None = None
    remember: bool = False
    # Joining a school (school_join_service): set when the join ran.
    joined: object | None = None
    # School switch: the user id of the session being left.
    switched_from: uuid.UUID | None = None

    @property
    def mfa_required(self) -> bool:
        return self.mfa_token is not None


from app.services import login_throttle, token_version  # noqa: E402  (registers ORM hooks)
from app.services.security_store import store as _security_store  # noqa: E402
from app.utils.security import (  # noqa: E402
    create_access_token,
    create_mfa_challenge_token,
    create_preauth_token,
    create_refresh_token,
    decode_mfa_challenge_token,
    decode_preauth_token,
    decode_refresh_token,
    hash_password,
    verify_password,
)

logger = logging.getLogger(__name__)


class AuthService:
    """Service for handling authentication operations."""

    # ------------------------------------------------------------------
    # Login — the ONE code path used by the web form and the JSON API.
    # ------------------------------------------------------------------

    async def login(
        self, db: AsyncSession, request: LoginRequest, app_binding=None,
    ) -> LoginResult:
        """Password step of sign-in (web form and ``/api/v1/auth/login``).

        Owner directive 2026-10-06: the same email can be registered at
        multiple schools (a parent at two campuses, an admin running
        a group). Resolution:

        - If ``tenant_slug`` is supplied, scope the lookup to that
          tenant. Standard single-row flow.
        - Otherwise, find every User with this email and verify the
          password against each. 0 verified → UnauthorizedException.
          1 verified → that one. 2+ verified → raise
          :class:`MultipleTenantsException` so the UI can render a
          school chooser.

        Then: per-account lockout (F-10), active check, and 2FA (F-04) —
        a user with ``totp_enabled`` gets an MFA challenge, never tokens.

        Raises:
            UnauthorizedException: invalid credentials / inactive account
            AccountLockedException: too many failures for this account
            MultipleTenantsException: caller must pick a school
        """
        slug = (request.tenant_slug or "").strip() or None
        keys = login_throttle.login_keys(request.email, slug)
        await login_throttle.check(keys)

        # Find candidate users. With a tenant_slug, scope to that
        # tenant's row. Without, we might get several rows (same email
        # at multiple schools) and we fan the password-verify across them.
        stmt = (
            select(User)
            .where(
                User.email == request.email,
                User.deleted_at.is_(None),
            )
        )
        if slug:
            stmt = stmt.join(
                Tenant, User.tenant_id == Tenant.id
            ).where(
                Tenant.slug == slug,
                Tenant.deleted_at.is_(None),
            )
        with rls_bypass("auth: find sign-in accounts by email"):
            result = await db.execute(stmt)
            candidates = list(result.scalars().all())

        matches = [
            u for u in candidates
            if verify_password(request.password, u.password_hash)
        ]

        if not matches:
            await login_throttle.record_failure(keys)
            raise UnauthorizedException("Invalid email or password")

        if len(matches) > 1:
            # Multiple distinct tenants verified — ask the caller to
            # pick. Load tenant names for the chooser UI. Super admin
            # (no tenant) can't collide with tenant-scoped rows under
            # the UNIQUE(email, tenant_id) constraint, so this list is
            # purely tenant-scoped users.
            await login_throttle.record_success(keys)
            raise await self._choose_tenant(db, request.email, matches, request.remember_me)

        await login_throttle.record_success(keys)
        return await self._after_password(db, matches[0], request.remember_me, app_binding)

    async def login_with_preauth(
        self, db: AsyncSession, preauth_token: str, tenant_slug: str,
    ) -> LoginResult:
        """Finish a multi-school login from the chooser.

        ``preauth_token`` proves the password already verified for the
        listed accounts; the chosen school must be one of them. Single use.
        """
        payload = decode_preauth_token(preauth_token or "")
        if not payload:
            raise UnauthorizedException("Your sign-in expired. Please enter your password again.")
        slug = (tenant_slug or "").strip().lower()
        uids = []
        for raw in payload.get("uids") or []:
            try:
                uids.append(uuid.UUID(raw))
            except (TypeError, ValueError):
                continue
        if not slug or not uids:
            raise UnauthorizedException("Your sign-in expired. Please enter your password again.")
        with rls_bypass("auth: school chooser after verified password"):
            res = await db.execute(
                select(User)
                .join(Tenant, User.tenant_id == Tenant.id)
                .where(
                    User.id.in_(uids),
                    User.deleted_at.is_(None),
                    Tenant.slug == slug,
                    Tenant.deleted_at.is_(None),
                )
            )
            user = res.scalars().first()
        if user is None:
            raise UnauthorizedException("Pick one of the schools listed.")
        if not await _security_store.set(f"preauth:{payload['jti']}", "1", ttl=600, nx=True):
            raise UnauthorizedException("Your sign-in expired. Please enter your password again.")
        return await self._after_password(db, user, bool(payload.get("rm")))

    async def _choose_tenant(
        self, db: AsyncSession, email: str, matches: list[User], remember: bool,
    ) -> MultipleTenantsException:
        tenant_ids = [u.tenant_id for u in matches if u.tenant_id]
        tenant_rows = []
        if tenant_ids:
            with rls_bypass("auth: school chooser after verified password"):
                tres = await db.execute(
                    select(Tenant).where(Tenant.id.in_(tenant_ids))
                )
                tenant_rows = list(tres.scalars().all())
        by_id = {t.id: t for t in tenant_rows}
        choices = sorted(
            (
                (by_id[u.tenant_id].slug, by_id[u.tenant_id].name)
                for u in matches
                if u.tenant_id and u.tenant_id in by_id
            ),
            key=lambda x: x[1].lower(),
        )
        preauth = create_preauth_token(email, [u.id for u in matches], remember=remember)
        return MultipleTenantsException(choices, preauth_token=preauth)

    async def after_password(
        self, db: AsyncSession, user: User, remember: bool,
    ) -> LoginResult:
        """Public name of :meth:`_after_password` (joining a school signs in
        through the same active / two-factor rules as login)."""
        return await self._after_password(db, user, remember)

    async def _after_password(
        self, db: AsyncSession, user: User, remember: bool, app_binding=None,
    ) -> LoginResult:
        """Password verified for ``user`` — enforce active + MFA, or issue tokens."""
        if not user.is_active:
            raise UnauthorizedException("Your account is inactive")

        if getattr(user, "totp_enabled", False):
            challenge = create_mfa_challenge_token(
                user.id, user.tenant_id,
                token_version=user.token_version or 0, remember=remember,
            )
            return LoginResult(user=user, mfa_token=challenge, remember=remember)

        tokens = await self.issue_tokens(db, user, remember=remember, app_binding=app_binding)
        return LoginResult(user=user, tokens=tokens, remember=remember)

    async def complete_mfa(
        self, db: AsyncSession, mfa_token: str, code: str, app_binding=None,
    ) -> LoginResult:
        """Second step of a 2FA login (web ``/login/mfa`` and API
        ``/auth/login/mfa``). Accepts a 6-digit TOTP or a one-use backup
        code. Wrong codes count towards a per-user lockout."""
        from app.services import totp_service

        payload = decode_mfa_challenge_token(mfa_token or "")
        if not payload or not payload.get("sub"):
            raise MfaChallengeInvalid("MFA challenge expired. Please log in again.")
        try:
            user_id = uuid.UUID(payload["sub"])
        except (TypeError, ValueError):
            raise MfaChallengeInvalid("Invalid MFA challenge.")

        with rls_bypass("auth: load user for MFA challenge"):
            user = await db.get(User, user_id)
        if (
            user is None
            or not user.is_active
            or user.deleted_at is not None
            or not user.totp_enabled
            or ("tv" in payload and int(payload["tv"]) != int(user.token_version or 0))
        ):
            raise MfaChallengeInvalid("Invalid MFA challenge.")

        keys = login_throttle.mfa_keys(user.id)
        await login_throttle.check(keys)

        code = (code or "").strip()
        ok = False
        # TOTP path first — the common case.
        if len(code) == 6 and code.isdigit():
            ok = totp_service.verify_token(user.totp_secret or "", code)
        # Backup code fallback. Case-insensitive, consumed on success.
        if not ok:
            idx = totp_service.verify_backup_code(user, code)
            if idx is not None:
                remaining = list(user.totp_backup_codes or [])
                remaining.pop(idx)
                user.totp_backup_codes = remaining
                ok = True
                # A used backup code is used for every school of the person.
                from app.services import school_join_service
                await school_join_service.propagate_credentials(db, user, mfa=True)

        if not ok:
            await login_throttle.record_failure(keys)
            raise UnauthorizedException("Invalid or expired code.")

        # Single use: a challenge (and the code typed with it) can't be replayed.
        if not await _security_store.set(f"mfa_used:{payload['jti']}", "1", ttl=600, nx=True):
            raise MfaChallengeInvalid("MFA challenge expired. Please log in again.")

        await login_throttle.record_success(keys)
        remember = bool(payload.get("rm"))

        from app.services import school_join_service

        joined = None
        if payload.get("join"):
            # A password join waited for this code: only now is anything
            # written (school_join_service.finish_join_after_mfa).
            joined = await school_join_service.finish_join_after_mfa(db, user, payload["join"])
            if joined.linked:
                user = joined.user
        switched_from = None
        if payload.get("swf"):
            try:
                switched_from = uuid.UUID(payload["swf"])
            except (TypeError, ValueError):
                switched_from = None
            await school_join_service.record_switch(db, None, user)
        tokens = await self.issue_tokens(db, user, remember=remember, app_binding=app_binding)
        return LoginResult(user=user, tokens=tokens, remember=remember,
                           joined=joined, switched_from=switched_from)

    async def switch_school(
        self, db: AsyncSession, current: User, tenant_id: uuid.UUID, remember: bool,
        app_binding=None,
    ) -> LoginResult:
        """Sign the same person in at another of their schools (rows linked
        by ``person_id`` only). A target that needs two-factor the current
        session hasn't done gets an MFA challenge instead of tokens."""
        from app.services import school_join_service

        target = await school_join_service.switch_target(db, current, tenant_id)
        if getattr(target, "totp_enabled", False) and not getattr(current, "totp_enabled", False):
            # The current session stays until the code checks out; the
            # switch is audited (and the old session revoked) only then.
            challenge = create_mfa_challenge_token(
                target.id, target.tenant_id,
                token_version=target.token_version or 0, remember=remember,
                switch_from=current.id,
            )
            return LoginResult(user=target, mfa_token=challenge, remember=remember,
                               switched_from=current.id)
        tokens = await self.issue_tokens(db, target, remember=remember, app_binding=app_binding)
        await school_join_service.record_switch(db, current, target)
        return LoginResult(user=target, tokens=tokens, remember=remember,
                           switched_from=current.id)

    async def issue_tokens(
        self, db: AsyncSession, user: User, remember: bool = False, app_binding=None,
    ) -> LoginResponse:
        """Mint an access + refresh pair for a fully authenticated user.

        ``app_binding`` (a signed Android/iOS installation): also start a
        device session and put its ``sid`` and the installation ``iid`` in
        both tokens. The app always stays signed in ("remember"); its
        biometric lock covers the shared-device case.
        """
        with account_scope(user.tenant_id, "auth: record super admin sign-in"):
            user.last_login_at = datetime.utcnow()
            await db.commit()
        if app_binding is None:
            return self._token_pair(user, remember)

        from app.services import mobile_session_service as mobile

        lifetime = refresh_lifetime(user.role, True)
        sess = await mobile.create_session(
            db, user, app_binding, expires_at=datetime.utcnow() + lifetime,
        )
        return self._token_pair(
            user, True, extra={"sid": sess.id, "iid": app_binding.installation.id},
        )

    @staticmethod
    def _token_pair(user: User, remember: bool, extra: dict | None = None) -> LoginResponse:
        tv = int(user.token_version or 0)
        access_token = create_access_token(
            user_id=user.id,
            tenant_id=user.tenant_id,
            role=user.role,
            name=user.full_name,
            token_version=tv,
            extra_claims=extra,
        )
        lifetime = refresh_lifetime(user.role, remember)
        refresh_token = create_refresh_token(
            user_id=user.id, token_version=tv, remember=remember or user.role == "PARENT",
            expires_delta=lifetime, extra_claims=extra,
        )
        return LoginResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer",
            expires_in=settings.jwt_access_token_expire_minutes * 60,
            refresh_expires_in=int(lifetime.total_seconds()),
        )

    async def register_parent(
        self, db: AsyncSession, request: RegisterRequest
    ) -> RegisterResponse:
        """Register a new parent user via invitation code.

        Args:
            db: Database session
            request: Registration request

        Returns:
            RegisterResponse with user details

        Raises:
            ValidationException: If invitation is invalid or expired
            ConflictException: If email already exists
        """
        # Find and validate invitation
        stmt = select(ParentInvitation).where(
            ParentInvitation.invitation_code == request.invitation_code.upper(),
            ParentInvitation.email == request.email,
            ParentInvitation.status == InvitationStatus.PENDING.value,
        )
        with rls_bypass("auth: find parent invitation by code"):
            result = await db.execute(stmt)
            invitation = result.scalar_one_or_none()

        if not invitation:
            raise ValidationException("Invalid invitation code or email")

        # The invitation names the school: everything else is scoped to it.
        with tenant_scope(invitation.tenant_id):
            return await self._register_parent_for(db, request, invitation)

    async def _register_parent_for(
        self, db: AsyncSession, request: RegisterRequest, invitation: ParentInvitation,
    ) -> RegisterResponse:
        if invitation.is_expired:
            invitation.mark_expired()
            await db.commit()
            raise ValidationException("This invitation has expired")

        # Check if email already exists for this tenant
        existing_user = await self._get_user_by_email(db, request.email, invitation.tenant_id)
        if existing_user:
            raise ConflictException("An account with this email already exists")

        # The email already has a ClassUp account at another school: that is
        # "add this school to your account" (school_join_service, proven by
        # the existing password), never a second account with a new password.
        from app.services import school_join_service

        if await school_join_service.existing_accounts(db, request.email):
            raise ConflictException(school_join_service.USE_EXISTING_ACCOUNT)

        # Create user. ``phone`` is now required on the request (2026-
        # 10-09 redesign); if the parent ticks WhatsApp opt-in, mirror
        # the same number into ``whatsapp_phone`` so the bot can match
        # them from the first inbound. ``whatsapp_opted_in`` and
        # ``email_opted_in`` are the parent's own explicit decisions
        # — the admin's "Suggest WhatsApp opt-in" only pre-ticked the
        # form field.
        user = User(
            tenant_id=invitation.tenant_id,
            email=request.email,
            password_hash=hash_password(request.password),
            first_name=request.first_name,
            last_name=request.last_name,
            phone=request.phone,
            whatsapp_phone=request.phone if request.whatsapp_opt_in else None,
            whatsapp_opted_in=bool(request.whatsapp_opt_in),
            email_opted_in=bool(request.email_opt_in),
            role=Role.PARENT.value,
            is_active=True,
        )
        db.add(user)
        await db.flush()

        await self.accept_parent_invitation(db, invitation, user)

        return RegisterResponse(
            user_id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
        )

    async def accept_parent_invitation(
        self, db: AsyncSession, invitation: ParentInvitation, user: User,
    ) -> None:
        """Accept ``invitation`` for the (already flushed) parent ``user``
        at the invitation's school: link the child, mark the invitation
        ACCEPTED, commit, then tell the school's admins.

        The one acceptance path for a new sign-up and for a parent joining
        a second school (``school_join_service``). Run it inside
        ``tenant_scope(invitation.tenant_id)``.
        """
        if user.tenant_id != invitation.tenant_id:
            raise ValidationException("Invalid invitation code or email")
        already = await db.execute(
            select(ParentStudent.id).where(
                ParentStudent.parent_id == user.id,
                ParentStudent.student_id == invitation.student_id,
            )
        )
        if already.first() is None:
            db.add(ParentStudent(
                parent_id=user.id,
                student_id=invitation.student_id,
                relationship_type="PARENT",
                is_primary=True,  # First registered parent is primary
            ))

        invitation.mark_accepted()
        await db.commit()

        # Fire-and-forget admin notification — a parent completing
        # signup is a signal that outreach is converting. Each channel
        # is independent and failure never breaks registration.
        try:
            await self._notify_admins_parent_signed_up(db, user, invitation)
        except Exception:
            logger.exception(
                "Failed to notify admins of parent signup (user_id=%s)", user.id,
            )

    async def _notify_admins_parent_signed_up(
        self,
        db: AsyncSession,
        parent: User,
        invitation: ParentInvitation,
    ) -> None:
        """Tell every school admin that an invited parent just finished
        signing up. Fires in-app + email + (opted-in) WhatsApp.

        Each channel is independent — a WhatsApp failure never blocks
        the email, an email failure never blocks the in-app notification.
        All exceptions are logged, never raised, so a late crash can't
        undo a successful registration.
        """
        import logging

        from app.models import Student
        from app.models.user import Role
        from app.services.email_service import get_email_service
        from app.services.notification_service import get_notification_service

        logger = logging.getLogger(__name__)
        tenant_id = parent.tenant_id

        # Look up tenant + student for context strings. Any failure here
        # just means we fall back to generic text.
        tenant = await db.get(Tenant, tenant_id)
        tenant_name = tenant.name if tenant else "Your School"
        student_name = "a student"
        try:
            if invitation.student_id:
                student = await db.get(Student, invitation.student_id)
                if student:
                    student_name = f"{student.first_name} {student.last_name}"
        except Exception:
            pass

        parent_name = f"{parent.first_name} {parent.last_name}"
        title = f"Parent signed up: {parent_name}"
        body = (
            f"{parent_name} ({parent.email}) completed signup and is now "
            f"linked to {student_name}."
        )

        # Fetch admins once — used for all three channels.
        admin_result = await db.execute(
            select(User).where(
                User.tenant_id == tenant_id,
                User.role == Role.SCHOOL_ADMIN.value,
                User.is_active == True,
                User.deleted_at.is_(None),
            )
        )
        admins = list(admin_result.scalars().all())
        if not admins:
            return

        # 1) In-app notifications. Pass tenant_id explicitly — this
        # method runs on a public registration request so the tenant
        # contextvar isn't set; create_bulk_notifications would
        # otherwise crash with TenantContextError.
        try:
            notification_service = get_notification_service()
            await notification_service.create_bulk_notifications(
                db=db,
                user_ids=[a.id for a in admins],
                title=title,
                body=body,
                notification_type="NEW_PARENT_SIGNED_UP",
                reference_type="user",
                reference_id=parent.id,
                tenant_id=tenant_id,
            )
        except Exception:
            logger.exception("In-app notify failed for parent signup")

        # 2) Email broadcast — reuse the generic admin notification helper.
        try:
            email_service = get_email_service()
            await email_service.notify_admins(
                db=db,
                tenant_id=tenant_id,
                notification_type="NEW_PARENT_SIGNED_UP",
                title=title,
                body=body,
                action_url="/admin/parents",
            )
        except Exception:
            logger.exception("Email notify failed for parent signup")

        # 3) WhatsApp — only to opted-in admins. Best effort per admin.
        try:
            from app.services import parent_notifier
            for admin in admins:
                try:
                    if await parent_notifier._can_notify_whatsapp(db, admin):
                        from app.services.whatsapp_service import get_whatsapp_service
                        wa = get_whatsapp_service()
                        if wa and admin.whatsapp_phone:
                            await wa.send_text_message(
                                to=admin.whatsapp_phone,
                                text=f"{title}\n\n{body}",
                            )
                except Exception:
                    logger.exception(
                        "WhatsApp notify failed for admin %s", admin.id,
                    )
        except Exception:
            logger.exception("WhatsApp notify loop failed")

    async def register_teacher(
        self, db: AsyncSession, request
    ) -> RegisterResponse:
        """Register a new teacher user via invitation code.

        Accepts either RegisterRequest (parent/legacy shape with
        required phone) or TeacherRegisterRequest (phone optional) —
        both carry the same attributes this method reads, so duck-
        typing is safe. The split exists because the parent UI
        requires phone while the teacher UI leaves it optional.
        """
        # Find and validate teacher invitation
        stmt = select(TeacherInvitation).where(
            TeacherInvitation.invitation_code == request.invitation_code.upper(),
            TeacherInvitation.email == request.email,
            TeacherInvitation.status == "PENDING",
        )
        with rls_bypass("auth: find teacher invitation by code"):
            result = await db.execute(stmt)
            invitation = result.scalar_one_or_none()

        if not invitation:
            raise ValidationException("Invalid invitation code or email")

        with tenant_scope(invitation.tenant_id):
            return await self._register_teacher_for(db, request, invitation)

    async def _register_teacher_for(self, db: AsyncSession, request, invitation) -> RegisterResponse:
        if invitation.is_expired:
            invitation.mark_expired()
            await db.commit()
            raise ValidationException("This invitation has expired")

        # Check if email already exists for this tenant
        existing_user = await self._get_user_by_email(
            db, request.email, invitation.tenant_id
        )
        if existing_user:
            raise ConflictException("An account with this email already exists")

        # Create teacher user
        user = User(
            tenant_id=invitation.tenant_id,
            email=request.email,
            password_hash=hash_password(request.password),
            first_name=request.first_name,
            last_name=request.last_name,
            phone=request.phone,
            role=Role.TEACHER.value,
            is_active=True,
        )
        db.add(user)
        await db.flush()

        # Mark invitation as accepted + apply pre-planned class/subject
        # assignments (TeacherClass + ClassSubjectTeacher rows). The
        # service method handles idempotency and never raises — a bad
        # intended-assignment entry logs but doesn't block acceptance.
        invitation.mark_accepted()
        try:
            from app.services.teacher_invitation_service import (
                get_teacher_invitation_service,
            )
            svc = get_teacher_invitation_service()
            summary = await svc._apply_intended_assignments(
                db, invitation, user.id,
            )
            if summary["errors"]:
                import logging
                logging.getLogger(__name__).warning(
                    "register_teacher: %d assignment error(s) for %s: %s",
                    len(summary["errors"]), user.email, summary["errors"],
                )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "register_teacher: failed to apply intended_assignments",
            )

        await db.commit()

        # Send email notifications
        try:
            from app.services.email_service import get_email_service
            from app.models import Tenant

            email_service = get_email_service()
            teacher_name = f"{user.first_name} {user.last_name}"

            # Get tenant name for emails
            tenant = await db.get(Tenant, invitation.tenant_id)
            tenant_name = tenant.name if tenant else "Your School"

            # Welcome email to the teacher
            await email_service.send_welcome_email(
                to=user.email,
                user_name=user.first_name,
                tenant_name=tenant_name,
                login_url=f"{settings.app_base_url}/login",
            )

            # Notify admins about new teacher registration
            await email_service.notify_admins(
                db=db,
                tenant_id=invitation.tenant_id,
                notification_type="TEACHER_ADDED",
                title=f"New Teacher Registered: {teacher_name}",
                body=(
                    f"{teacher_name} ({user.email}) has accepted their invitation "
                    f"and registered as a teacher. You can now assign them to classes."
                ),
                action_url=f"{settings.app_base_url}/teachers",
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Failed to send email notifications for new teacher"
            )

        return RegisterResponse(
            user_id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
        )

    async def refresh_token(
        self, db: AsyncSession, refresh_token: str, installation=None,
    ) -> LoginResponse:
        """Rotate a refresh token: returns a new access + refresh pair.

        Each refresh token works once. Presenting it again:

        * within ``jwt_refresh_reuse_grace_seconds`` (parallel requests
          from one browser all refreshing at once) returns the same new
          pair the first request got;
        * after that, it is treated as theft — the user's token_version is
          bumped, which revokes every session ("family") they have.

        Raises:
            UnauthorizedException: invalid / expired / revoked / reused token
        """
        import asyncio
        import json
        import time

        payload = decode_refresh_token(refresh_token or "")
        if not payload or not payload.get("jti"):
            raise UnauthorizedException("Invalid or expired refresh token")

        try:
            user_id = uuid.UUID(payload["sub"])
        except (TypeError, ValueError):
            raise UnauthorizedException("Invalid or expired refresh token")

        stmt = select(User).where(User.id == user_id, User.deleted_at.is_(None))
        with rls_bypass("auth: load user for refresh token"):
            result = await db.execute(stmt)
            user = result.scalar_one_or_none()

        if not user:
            raise UnauthorizedException("User not found")
        if not user.is_active:
            raise UnauthorizedException("Your account is inactive")
        if "tv" in payload and int(payload["tv"]) != int(user.token_version or 0):
            raise UnauthorizedException("Your session has ended. Please sign in again.")

        # App refresh tokens work only with their installation's signature
        # (``installation`` is set by the API after checking it) and only
        # while their device session is live.
        app_session = None
        extra = None
        if payload.get("iid"):
            if installation is None or str(installation.id) != str(payload["iid"]):
                raise UnauthorizedException("Your session has ended. Please sign in again.")
            from app.services import mobile_session_service as mobile

            app_session = await mobile.get_active_session(
                db, payload.get("sid"), user_id=user.id, installation_id=installation.id,
            )
            extra = {"sid": app_session.id, "iid": installation.id}

        jti = payload["jti"]
        remaining = max(1, int(payload["exp"]) - int(time.time()))
        grace = settings.jwt_refresh_reuse_grace_seconds
        claimed = await _security_store.set(
            f"rt_used:{jti}", str(time.time()), ttl=remaining, nx=True,
        )
        if not claimed:
            used_at_raw = await _security_store.get(f"rt_used:{jti}")
            try:
                used_at = float(used_at_raw) if used_at_raw else 0.0
            except ValueError:
                used_at = 0.0
            if time.time() - used_at <= grace:
                # A sibling request rotated this token moments ago — hand
                # back the pair it minted (it may still be writing it).
                for _ in range(20):
                    cached = await _security_store.get(f"rt_grace:{jti}")
                    if cached:
                        return LoginResponse(**json.loads(cached))
                    await asyncio.sleep(0.05)
            logger.warning(
                "Refresh token reuse detected for user %s — revoking all sessions", user.id,
            )
            with account_scope(user.tenant_id, "auth: revoke super admin on refresh reuse"):
                await token_version.bump(db, user)
            raise UnauthorizedException(
                "This sign-in was ended for your security. Please sign in again."
            )

        tokens = self._token_pair(user, remember=bool(payload.get("rm", True)), extra=extra)
        await _security_store.set(f"rt_grace:{jti}", tokens.model_dump_json(), ttl=grace)
        if app_session is not None:
            from app.services import mobile_session_service as mobile

            await mobile.touch_session(
                db, app_session,
                expires_at=datetime.utcnow() + refresh_lifetime(user.role, True),
            )
        return tokens

    async def revoke_refresh_token(self, refresh_token: str | None) -> None:
        """Logout: burn this refresh token so it can't mint new access
        tokens (a later replay counts as reuse)."""
        import time

        payload = decode_refresh_token(refresh_token or "") if refresh_token else None
        if not payload or not payload.get("jti"):
            return
        remaining = max(1, int(payload["exp"]) - int(time.time()))
        # Timestamp 0 → outside the grace window, so a replay revokes.
        await _security_store.set(f"rt_used:{payload['jti']}", "0", ttl=remaining, nx=True)

    async def sign_out_everywhere(self, db: AsyncSession, user: User) -> int:
        """Revoke every access and refresh token the user holds."""
        return await token_version.bump(db, user)

    async def get_current_user(self, db: AsyncSession, user_id: uuid.UUID) -> User:
        """Get the current user by ID.

        Args:
            db: Database session
            user_id: User UUID

        Returns:
            User object

        Raises:
            NotFoundException: If user not found
        """
        stmt = select(User).where(User.id == user_id, User.deleted_at.is_(None))
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()

        if not user:
            raise NotFoundException("User")

        return user

    async def verify_invitation(
        self, db: AsyncSession, code: str, email: str
    ) -> tuple[bool, ParentInvitation | None]:
        """Verify an invitation code and email combination.

        Args:
            db: Database session
            code: Invitation code
            email: Email address

        Returns:
            Tuple of (is_valid, invitation or None)
        """
        stmt = select(ParentInvitation).where(
            ParentInvitation.invitation_code == code.upper(),
            ParentInvitation.email == email,
            ParentInvitation.status == InvitationStatus.PENDING.value,
        )
        with rls_bypass("auth: verify parent invitation code"):
            result = await db.execute(stmt)
            invitation = result.scalar_one_or_none()

        if not invitation:
            return False, None

        if invitation.is_expired:
            invitation.mark_expired()
            with tenant_scope(invitation.tenant_id):
                await db.commit()
            return False, None

        return True, invitation

    async def _get_user_by_email(
        self, db: AsyncSession, email: str, tenant_id: uuid.UUID | None = None
    ) -> User | None:
        """Get a user by email and optionally tenant ID.

        Args:
            db: Database session
            email: Email address
            tenant_id: Optional tenant ID

        Returns:
            User or None
        """
        stmt = select(User).where(User.email == email, User.deleted_at.is_(None))

        if tenant_id:
            stmt = stmt.where(User.tenant_id == tenant_id)

        result = await db.execute(stmt)
        return result.scalar_one_or_none()


# Singleton instance
_auth_service: AuthService | None = None


def get_auth_service() -> AuthService:
    """Get the auth service singleton."""
    global _auth_service
    if _auth_service is None:
        _auth_service = AuthService()
    return _auth_service
