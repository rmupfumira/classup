"""Authentication API endpoints."""

import logging
import uuid

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.exceptions import UnauthorizedException
from app.schemas.auth import (
    ChangePasswordRequest,
    Disable2FARequest,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    LoginMfaRequest,
    LoginRequest,
    LoginResponse,
    RefreshTokenRequest,
    RegisterRequest,
    RegisterResponse,
    ResetPasswordRequest,
    Setup2FAResponse,
    TrialSignupRequest,
    UpdateProfileRequest,
    UserProfile,
    Verify2FARequest,
    Verify2FAResponse,
    VerifyInvitationRequest,
    VerifyInvitationResponse,
)
from app.schemas.common import APIResponse
from app.services.auth_service import MultipleTenantsException, get_auth_service
from app.services.email_service import get_email_service
from app.services.user_service import get_user_service
from app.utils.auth_cookies import (
    REFRESH_COOKIE,
    clear_auth_cookies,
    set_auth_cookies,
)
from app.utils.security import (
    create_password_reset_token,
    decode_password_reset_token,
    hash_password,
    reset_token_matches,
    verify_password,
)
from app.rate_limit import (
    FORGOT_PASSWORD_LIMIT,
    INVITATION_VERIFY_LIMIT,
    LOGIN_LIMIT,
    MFA_LIMIT,
    REFRESH_LIMIT,
    RESET_PASSWORD_LIMIT,
    TWO_FA_DISABLE_LIMIT,
    limiter,
)
from app.utils.tenant_context import get_current_user_id_or_none

logger = logging.getLogger(__name__)

router = APIRouter()


async def _app_binding(db: AsyncSession, request: Request):
    """The signed Android/iOS installation behind this request, or None
    for a browser. A request carrying the installation header must be
    correctly signed (and the app feature on), or it is refused."""
    from app.services import mobile_session_service as mobile

    inst = await mobile.binding_for(db, request)
    if inst is None:
        return None
    return mobile.AppBinding(installation=inst, capabilities=mobile.capabilities_from(request))


def _bearer_payload(request: Request) -> dict:
    from app.utils.security import decode_access_token

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return {}
    return decode_access_token(auth.removeprefix("Bearer ").strip()) or {}


@router.post("/login", response_model=APIResponse[LoginResponse])
@limiter.limit(LOGIN_LIMIT)
async def login(
    request: Request,
    response: Response,
    body: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate user and return tokens.

    Sets HttpOnly ``access_token`` + ``refresh_token`` cookies for web
    clients in addition to returning tokens in the response body for API
    clients. Same code path as the web form (``auth_service.login``).

    Multi-tenant resolution (owner directive 2026-10-06): if the email
    is registered at multiple schools and no ``tenant_slug`` was
    provided, returns a 300-level status payload listing the tenants
    the API client should offer the user. The client re-POSTs with
    ``tenant_slug`` set.

    2FA: a user with TOTP enabled gets ``{"status": "mfa_required",
    "mfa_token": ...}`` and no tokens; finish at ``/auth/login/mfa``.
    """
    auth_service = get_auth_service()
    binding = await _app_binding(db, request)
    try:
        result = await auth_service.login(db, body, app_binding=binding)
    except MultipleTenantsException as e:
        # Return 300 Multiple Choices with the tenant list. API callers
        # should present a chooser and re-POST with tenant_slug.
        return JSONResponse(
            status_code=300,
            content={
                "status": "choose_tenant",
                "message": str(e),
                "tenants": [{"slug": slug, "name": name} for slug, name in e.tenants],
            },
        )

    # 2FA challenge — if the user has it enabled, don't issue the
    # access cookie yet. Return a short-lived challenge token the
    # client submits to /auth/login/mfa with the 6-digit code.
    if result.mfa_required:
        return JSONResponse(
            status_code=200,
            content={
                "status": "mfa_required",
                "message": "Enter the 6-digit code from your authenticator.",
                "mfa_token": result.mfa_token,
            },
        )

    if binding is None:
        # The app keeps its tokens natively; only browsers get cookies.
        set_auth_cookies(response, result.tokens, remember=body.remember_me)

    return APIResponse(
        data=result.tokens,
        message=f"Welcome back, {result.user.first_name}!",
    )


@router.post("/login/mfa", response_model=APIResponse[LoginResponse])
@limiter.limit(MFA_LIMIT)
async def login_mfa(
    request: Request,
    response: Response,
    body: LoginMfaRequest,
    db: AsyncSession = Depends(get_db),
):
    """Complete login after /auth/login returned mfa_required.

    Accepts either a 6-digit TOTP token or a backup code. Backup codes
    are one-use — consumed on success. Limited per IP and per account
    (10 wrong codes in 15 minutes lock the account for 15 minutes).
    """
    binding = await _app_binding(db, request)
    result = await get_auth_service().complete_mfa(
        db, body.mfa_token, body.code, app_binding=binding,
    )
    if result.switched_from is not None:
        # A school switch finished: the session being left ends now.
        await get_auth_service().revoke_refresh_token(request.cookies.get(REFRESH_COOKIE))
        old = _bearer_payload(request)
        if binding is not None and old.get("sid") and old.get("sub") == str(result.switched_from):
            from app.services import mobile_session_service as mobile

            await mobile.revoke_session(db, old["sid"], "switched_school")
    if binding is None:
        set_auth_cookies(response, result.tokens, remember=result.remember)

    return APIResponse(
        data=result.tokens,
        message=f"Welcome back, {result.user.first_name}!",
    )


@router.post("/register", response_model=APIResponse[RegisterResponse])
@limiter.limit("5/minute")
async def register(
    request: Request,
    body: RegisterRequest,
    db: AsyncSession = Depends(get_db),
):
    """Register a new parent user via invitation code."""
    auth_service = get_auth_service()
    result = await auth_service.register_parent(db, body)

    return APIResponse(
        data=result,
        message="Registration successful! You can now log in.",
    )


@router.post("/refresh", response_model=APIResponse[LoginResponse])
@limiter.limit(REFRESH_LIMIT)
async def refresh_token(
    request: Request,
    response: Response,
    body: RefreshTokenRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Rotate a refresh token (body, or the HttpOnly cookie for web).

    Each refresh token works once; the response carries a new one.
    Re-using an old one revokes every session of the user.
    """
    from app.utils.security import decode_refresh_token

    binding = await _app_binding(db, request)
    if binding is not None:
        # The app sends its refresh token in the body, signed.
        raw = body.refresh_token if body else None
    else:
        raw = (body.refresh_token if body else None) or request.cookies.get(REFRESH_COOKIE)
    if not raw:
        raise UnauthorizedException("Invalid or expired refresh token")
    auth_service = get_auth_service()
    try:
        login_response = await auth_service.refresh_token(
            db, raw, installation=binding.installation if binding else None,
        )
    except UnauthorizedException:
        if binding is None:
            clear_auth_cookies(response)
        raise

    if binding is None:
        payload = decode_refresh_token(login_response.refresh_token) or {}
        set_auth_cookies(response, login_response, remember=bool(payload.get("rm", True)))

    return APIResponse(data=login_response)


@router.post("/logout", response_model=APIResponse[None])
async def logout(
    request: Request,
    response: Response,
    body: RefreshTokenRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Clear the session cookies and burn this session's refresh token.

    The (≤60 min) browser access token itself stays valid until it expires;
    use ``/auth/logout-all`` to revoke every session immediately. An app
    session (``sid`` in the access or refresh token) ends at once, on the
    app and in its web view.
    """
    from app.utils.auth_cookies import ACCESS_COOKIE, clear_app_cookie
    from app.utils.security import decode_access_token, decode_refresh_token

    refresh = (body.refresh_token if body else None) or request.cookies.get(REFRESH_COOKIE)
    await get_auth_service().revoke_refresh_token(refresh)

    access = _bearer_payload(request) or decode_access_token(
        request.cookies.get(ACCESS_COOKIE) or ""
    ) or {}
    sid = access.get("sid") or (decode_refresh_token(refresh or "") or {}).get("sid")
    if sid:
        from app.services import mobile_session_service as mobile

        await mobile.revoke_session(db, sid, "signed_out")
    clear_auth_cookies(response)
    clear_app_cookie(response)

    return APIResponse(message="Logged out successfully")


@router.post("/logout-all", response_model=APIResponse[None])
async def logout_all(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Sign out everywhere: revoke every access and refresh token the
    current user holds (all devices, this one included)."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")
    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)
    await auth_service.sign_out_everywhere(db, user)
    clear_auth_cookies(response)
    return APIResponse(message="Signed out on every device.")


@router.post("/forgot-password", response_model=APIResponse[ForgotPasswordResponse])
@limiter.limit(FORGOT_PASSWORD_LIMIT)
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Request a password reset email.

    Always returns the same success response, whether or not the email
    exists, to prevent enumeration. An email registered at several
    schools gets one reset link per account, each naming its school.
    """
    from sqlalchemy import select
    from app.models import Tenant, User

    # Look up users by email (don't reveal if not found)
    stmt = (
        select(User, Tenant.name)
        .outerjoin(Tenant, User.tenant_id == Tenant.id)
        .where(
            User.email == body.email,
            User.deleted_at.is_(None),
            User.is_active == True,  # noqa: E712
        )
    )
    from app.utils.rls import rls_bypass

    with rls_bypass("auth: forgot password by email"):
        rows = (await db.execute(stmt)).all()
    # Rows of one person (linked by person_id) share a password: one link
    # resets it everywhere, so they get one email, naming no school.
    seen_people: set = set()
    unique_rows = []
    for user, school_name in rows:
        if user.person_id is not None:
            if user.person_id in seen_people:
                continue
            seen_people.add(user.person_id)
            school_name = None
        unique_rows.append((user, school_name))
    rows = unique_rows
    several = len(rows) > 1

    from urllib.parse import quote

    from app.web._parent_context import safe_next_path

    back_to = safe_next_path(body.next, default="") if body.next else ""
    email_service = get_email_service()
    for user, school_name in rows:
        reset_token = create_password_reset_token(user.id, password_hash=user.password_hash)
        reset_url = f"{settings.app_base_url}/reset-password?token={reset_token}"
        if back_to:
            reset_url += f"&next={quote(back_to, safe='')}"
        try:
            await email_service.send_password_reset(
                to=user.email,
                user_name=user.first_name,
                reset_url=reset_url,
                expires_in_hours=24,
                school_name=school_name if several else None,
            )
        except Exception:
            logger.exception("Failed to send password reset email")

    return APIResponse(
        data=ForgotPasswordResponse(),
        message="If your email is registered, you will receive password reset instructions",
    )


@router.post("/reset-password", response_model=APIResponse[None])
@limiter.limit(RESET_PASSWORD_LIMIT)
async def reset_password(
    request: Request,
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Reset password using a valid reset token.

    Reset links are single use: the token is bound to the password hash
    it was issued for, so it dies once the password changes. Inactive
    accounts can't reset. The new password revokes every existing session.
    """
    import uuid as uuid_mod
    from sqlalchemy import select
    from app.models import User

    payload = decode_password_reset_token(body.token)
    if not payload:
        raise UnauthorizedException("Invalid or expired reset token")

    try:
        user_id = uuid_mod.UUID(payload["sub"])
    except (KeyError, TypeError, ValueError):
        raise UnauthorizedException("Invalid or expired reset token")

    from app.utils.rls import account_scope, rls_bypass

    stmt = select(User).where(User.id == user_id, User.deleted_at.is_(None))
    with rls_bypass("auth: load user for password reset"):
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()

    if not user or not user.is_active or not reset_token_matches(payload, user.password_hash):
        raise UnauthorizedException("Invalid or expired reset token")

    # token_version is bumped by the ORM hook (password_hash changed).
    from app.services import school_join_service

    with account_scope(user.tenant_id, "auth: super admin password reset"):
        user.password_hash = hash_password(body.password)
        await db.flush()
    # One person, several schools: one password (rows linked by person_id).
    await school_join_service.propagate_credentials(db, user, password=True)
    with account_scope(user.tenant_id, "auth: super admin password reset"):
        await db.commit()

    return APIResponse(message="Password reset successfully. You can now log in.")


@router.get("/me", response_model=APIResponse[UserProfile])
async def get_current_user(db: AsyncSession = Depends(get_db)):
    """Get the current authenticated user's profile."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    return APIResponse(data=UserProfile.model_validate(user))


@router.put("/me", response_model=APIResponse[UserProfile])
async def update_profile(
    request: UpdateProfileRequest,
    db: AsyncSession = Depends(get_db),
):
    """Update the current user's profile."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    # Update fields
    update_data = request.model_dump(exclude_unset=True)
    if "whatsapp_phone" in update_data:
        # A new number isn't proven until the user connects it again
        # (Profile → WhatsApp, F-02); the same number keeps the proof.
        from app.services.whatsapp_verification import self_set_whatsapp_phone
        self_set_whatsapp_phone(user, update_data.pop("whatsapp_phone"))
    if update_data.get("language") and user.tenant_id:
        # Afrikaans only for South African schools; others get English.
        from app.models.tenant import Tenant
        from app.services.jurisdiction_service import restrict_language, tenant_languages
        tenant = await db.get(Tenant, user.tenant_id)
        update_data["language"] = restrict_language(
            update_data["language"], await tenant_languages(db, tenant))
    for field, value in update_data.items():
        setattr(user, field, value)

    await db.commit()
    await db.refresh(user)

    return APIResponse(
        data=UserProfile.model_validate(user),
        message="Profile updated successfully",
    )


@router.post("/2fa/setup", response_model=APIResponse[Setup2FAResponse])
async def two_factor_setup(
    db: AsyncSession = Depends(get_db),
):
    """Start 2FA enrolment — generate a new secret + provisioning URI
    + QR PNG. The secret is saved immediately but `totp_enabled` stays
    False until the user successfully verifies a token via /2fa/verify.
    Calling setup again overwrites the pending secret so a user who
    cancelled mid-enrolment can simply restart.
    """
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    from app.services import totp_service
    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    # If already enabled, require disable first — simpler than
    # supporting rotation, and much safer.
    if user.totp_enabled:
        raise UnauthorizedException(
            "Two-factor is already enabled. Disable it first if you want to re-enrol."
        )

    secret = totp_service.generate_secret()
    issuer = settings.app_name
    uri = totp_service.provisioning_uri(user, secret, issuer)
    qr = totp_service.qr_png_base64(uri)

    user.totp_secret = secret
    await db.commit()

    return APIResponse(
        data=Setup2FAResponse(secret=secret, provisioning_uri=uri, qr_png=qr),
        message="Scan the QR with your authenticator app, then verify a token.",
    )


@router.post("/2fa/verify", response_model=APIResponse[Verify2FAResponse])
async def two_factor_verify(
    body: Verify2FARequest,
    db: AsyncSession = Depends(get_db),
):
    """Activate 2FA: user submits a token from the authenticator, we
    verify it, flip `totp_enabled=True`, generate one-shot backup
    codes, and return them in plaintext (shown once)."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    from app.services import totp_service
    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    if not user.totp_secret:
        raise UnauthorizedException("Start 2FA setup first.")
    if not totp_service.verify_token(user.totp_secret, body.code):
        raise UnauthorizedException("Invalid code. Try again.")

    # Generate backup codes BEFORE flipping enabled so a failed save
    # doesn't leave a half-configured 2FA.
    plain, hashed = totp_service.generate_backup_codes()
    user.totp_backup_codes = hashed
    user.totp_enabled = True
    await db.flush()
    from app.services import school_join_service
    await school_join_service.propagate_credentials(db, user, mfa=True)
    await db.commit()

    return APIResponse(
        data=Verify2FAResponse(backup_codes=plain),
        message="Two-factor enabled. Save these backup codes somewhere safe.",
    )


@router.post("/2fa/disable", response_model=APIResponse[None])
@limiter.limit(TWO_FA_DISABLE_LIMIT)
async def two_factor_disable(
    request: Request,
    body: Disable2FARequest,
    db: AsyncSession = Depends(get_db),
):
    """Turn 2FA off. Requires both the current password AND a live
    token (or backup code) so a stolen password alone can't disable.
    Wrong attempts count towards the account's MFA lockout."""
    from app.services import login_throttle

    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    from app.services import totp_service
    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    if not user.totp_enabled:
        return APIResponse(message="Two-factor is already off.")

    keys = login_throttle.mfa_keys(user.id)
    await login_throttle.check(keys)

    if not verify_password(body.current_password, user.password_hash):
        await login_throttle.record_failure(keys)
        raise UnauthorizedException("Current password is incorrect.")

    ok = False
    code = body.code.strip()
    if len(code) == 6 and code.isdigit():
        ok = totp_service.verify_token(user.totp_secret or "", code)
    if not ok:
        idx = totp_service.verify_backup_code(user, code)
        ok = idx is not None

    if not ok:
        await login_throttle.record_failure(keys)
        raise UnauthorizedException("Invalid 2FA code.")

    await login_throttle.record_success(keys)
    user.totp_secret = None
    user.totp_enabled = False
    user.totp_backup_codes = []
    await db.flush()
    from app.services import school_join_service
    await school_join_service.propagate_credentials(db, user, mfa=True)
    await db.commit()
    return APIResponse(message="Two-factor disabled.")


@router.put("/me/password", response_model=APIResponse[None])
@limiter.limit("10/hour")
async def change_password(
    request: Request,
    response: Response,
    body: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Change the current user's password (requires current password).

    Every other session is signed out (token_version bump via the ORM
    hook); this browser gets fresh cookies so it stays signed in.
    """
    from app.utils.security import decode_refresh_token

    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    if not verify_password(body.current_password, user.password_hash):
        raise UnauthorizedException("Current password is incorrect")

    user.password_hash = hash_password(body.new_password)
    await db.flush()
    from app.services import school_join_service
    await school_join_service.propagate_credentials(db, user, password=True)
    await db.commit()
    await db.refresh(user)

    old_refresh = decode_refresh_token(request.cookies.get(REFRESH_COOKIE) or "") or {}
    remember = bool(old_refresh.get("rm", False))
    tokens = await auth_service.issue_tokens(db, user, remember=remember)
    if request.cookies.get("access_token"):
        set_auth_cookies(response, tokens, remember=remember)
    return APIResponse(message="Password changed successfully")


@router.post("/invitations/verify", response_model=APIResponse[VerifyInvitationResponse])
@limiter.limit(INVITATION_VERIFY_LIMIT)
async def verify_invitation(
    request: Request,
    body: VerifyInvitationRequest,
    db: AsyncSession = Depends(get_db),
):
    """Verify an invitation code and email combination.

    This endpoint is public (no auth required) and is used during
    the parent registration flow. Rate limited per IP (8-char codes).
    """
    auth_service = get_auth_service()
    is_valid, invitation = await auth_service.verify_invitation(
        db, body.code, body.email
    )

    if not is_valid or not invitation:
        return APIResponse(
            data=VerifyInvitationResponse(
                valid=False,
                message="Invalid invitation code or email",
            )
        )

    # Get student and school names
    student_name = None
    school_name = None

    if invitation.student:
        student_name = invitation.student.full_name
    if invitation.tenant:
        school_name = invitation.tenant.name

    return APIResponse(
        data=VerifyInvitationResponse(
            valid=True,
            student_name=student_name,
            school_name=school_name,
            first_name=invitation.first_name if invitation.first_name else None,
            last_name=invitation.last_name if invitation.last_name else None,
        )
    )


@router.post("/trial-signup", response_model=APIResponse[None])
@limiter.limit("3/hour")
async def trial_signup(
    request: Request,
    body: TrialSignupRequest,
    db: AsyncSession = Depends(get_db),
):
    """Handle free trial signup from the marketing site.

    This is a public endpoint (no auth required). It sends a notification
    email to the SUPER_ADMIN with the school details, and a confirmation
    email to the applicant.
    """
    import html
    from sqlalchemy import select
    from app.models import User
    from app.models.user import Role

    def _e(value) -> str:
        """Escape public input before it goes into HTML email (F-24)."""
        return html.escape(str(value if value is not None else ""), quote=True)

    def _plain(value) -> str:
        """Single-line plain text for an email subject."""
        return " ".join(str(value or "").split())[:150]

    school_type_labels = {
        "daycare": "Daycare / Creche",
        "primary_school": "Primary School",
        "high_school": "High School",
        "combined": "Combined",
        "other": "Other",
    }
    school_type_label = school_type_labels.get(body.school_type, body.school_type)
    if body.school_type == "other" and body.school_type_other:
        school_type_label = f"Other — {body.school_type_other}"

    location_parts = [body.country or "South Africa"]
    if body.province:
        location_parts.append(body.province)
    location_label = ", ".join(location_parts)

    # Look up SUPER_ADMIN email
    stmt = select(User).where(
        User.role == Role.SUPER_ADMIN.value,
        User.is_active == True,
        User.deleted_at.is_(None),
    )
    from app.utils.rls import rls_bypass

    with rls_bypass("trial signup: find super admin emails"):
        result = await db.execute(stmt)
    # Several super admins (or one email at several rows) must not 500.
    super_admins = list(result.scalars().all())

    email_service = get_email_service()

    # Build admin notification email
    admin_html = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: linear-gradient(135deg, #1B3A6B 0%, #0f2544 100%); padding: 32px; border-radius: 12px 12px 0 0;">
            <h1 style="color: #C9962A; margin: 0; font-size: 24px;">New Trial Signup Request</h1>
        </div>
        <div style="background: #ffffff; padding: 32px; border: 1px solid #e5e7eb; border-top: none; border-radius: 0 0 12px 12px;">
            <table style="width: 100%; border-collapse: collapse;">
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px; width: 140px;">School Name</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px; font-weight: 600;">{_e(body.school_name)}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Contact Person</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px; font-weight: 600;">{_e(body.contact_name)}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Email</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;"><a href="mailto:{_e(body.email)}" style="color: #1B3A6B;">{_e(body.email)}</a></td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Phone</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{_e(body.phone)}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Location</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{_e(location_label)}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">School Type</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{_e(school_type_label)}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Students</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{_e(body.student_count or 'Not specified')}</td>
                </tr>
                {"<tr><td style='padding: 12px 0; color: #6b7280; font-size: 14px; vertical-align: top;'>Message</td><td style='padding: 12px 0; color: #111827; font-size: 14px;'>" + _e(body.message) + "</td></tr>" if body.message else ""}
            </table>
        </div>
    </div>
    """

    # Send notification to super admin
    for super_admin in super_admins:
        try:
            await email_service.send_raw_email(
                to=super_admin.email,
                subject=f"New Trial Signup: {_plain(body.school_name)}",
                html_body=admin_html,
                from_name="ClassUp Signups",
            )
        except Exception:
            logger.exception("Failed to send trial signup notification to admin")
    # In-app (and so push) for the platform admins too.
    try:
        from app.services.notification_service import get_notification_service

        if super_admins:
            with rls_bypass("trial signup: notify super admins in-app"):
                await get_notification_service().create_bulk_notifications(
                    db, [sa.id for sa in super_admins],
                    f"New trial signup: {_plain(body.school_name)}"[:255],
                    f"{_plain(body.school_name)} asked for a trial.",
                    "TRIAL_SIGNUP", tenant_id=None,
                )
    except Exception:
        logger.exception("Failed to add in-app trial signup notification")

    # Send confirmation to applicant
    confirmation_html = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: linear-gradient(135deg, #1B3A6B 0%, #0f2544 100%); padding: 32px; border-radius: 12px 12px 0 0; text-align: center;">
            <h1 style="color: #C9962A; margin: 0; font-size: 24px;">Welcome to ClassUp!</h1>
        </div>
        <div style="background: #ffffff; padding: 32px; border: 1px solid #e5e7eb; border-top: none; border-radius: 0 0 12px 12px;">
            <p style="color: #374151; font-size: 16px; line-height: 1.6; margin: 0 0 16px;">
                Hi {_e(body.contact_name)},
            </p>
            <p style="color: #374151; font-size: 16px; line-height: 1.6; margin: 0 0 16px;">
                Thank you for your interest in ClassUp! We've received your free trial request for <strong>{_e(body.school_name)}</strong>.
            </p>
            <p style="color: #374151; font-size: 16px; line-height: 1.6; margin: 0 0 16px;">
                Our team will review your details and get in touch within <strong>24 hours</strong> to set up your account and walk you through the platform.
            </p>
            <p style="color: #374151; font-size: 16px; line-height: 1.6; margin: 0 0 24px;">
                In the meantime, if you have any questions, feel free to reply to this email.
            </p>
            <div style="background: #f9fafb; border-radius: 8px; padding: 20px; margin-bottom: 24px;">
                <p style="color: #6b7280; font-size: 13px; margin: 0 0 8px;">What happens next:</p>
                <ol style="color: #374151; font-size: 14px; line-height: 1.8; margin: 0; padding-left: 20px;">
                    <li>We'll create your ClassUp account</li>
                    <li>You'll receive login credentials via email</li>
                    <li>Enjoy 1 month of full access — no credit card required</li>
                </ol>
            </div>
            <p style="color: #6b7280; font-size: 14px; line-height: 1.6; margin: 0;">
                Best regards,<br>
                <strong style="color: #1B3A6B;">The ClassUp Team</strong>
            </p>
        </div>
    </div>
    """

    try:
        await email_service.send_raw_email(
            to=body.email,
            subject="Welcome to ClassUp — Your Free Trial Request",
            html_body=confirmation_html,
            from_name="ClassUp",
        )
    except Exception:
        logger.exception("Failed to send trial confirmation email")

    return APIResponse(message="Thank you! We'll be in touch within 24 hours to set up your free trial.")


class SwitchSchoolRequest(BaseModel):
    tenant_id: uuid.UUID


@router.post("/switch-school", response_model=APIResponse[LoginResponse])
async def switch_school(
    request: Request,
    response: Response,
    body: SwitchSchoolRequest,
    db: AsyncSession = Depends(get_db),
):
    """Sign in at another school of the same person (rows linked by
    ``person_id`` through the verified join flow only).

    Sets the session cookies the same way login does. Refuses rows that
    aren't linked, inactive or deleted rows, other people and super
    admins (403). If the target school's account needs two-factor the
    current session hasn't done, returns ``mfa_required`` like login."""
    from app.utils.security import decode_refresh_token

    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")
    auth_service = get_auth_service()
    current = await auth_service.get_current_user(db, user_id)
    old_refresh = decode_refresh_token(request.cookies.get(REFRESH_COOKIE) or "") or {}
    remember = bool(old_refresh.get("rm", False))

    # From the app: the current session's installation must sign the switch.
    old_access = _bearer_payload(request)
    binding = await _app_binding(db, request)
    if old_access.get("sid") and (
        binding is None or str(binding.installation.id) != str(old_access.get("iid"))
    ):
        raise UnauthorizedException("This app couldn't be verified. Please sign in again.")

    result = await auth_service.switch_school(
        db, current, body.tenant_id, remember, app_binding=binding,
    )
    if result.mfa_required:
        return JSONResponse(
            status_code=200,
            content={
                "status": "mfa_required",
                "message": "Enter the 6-digit code from your authenticator.",
                "mfa_token": result.mfa_token,
            },
        )
    # The session being left can't mint new tokens any more.
    await auth_service.revoke_refresh_token(request.cookies.get(REFRESH_COOKIE))
    if binding is not None:
        if old_access.get("sid"):
            from app.services import mobile_session_service as mobile

            await mobile.revoke_session(db, old_access["sid"], "switched_school")
        return APIResponse(data=result.tokens, message="Switched school.")
    set_auth_cookies(response, result.tokens, remember=remember)
    return APIResponse(data=result.tokens, message="Switched school.")
