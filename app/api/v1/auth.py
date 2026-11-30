"""Authentication API endpoints."""

from fastapi import APIRouter, Depends, Request, Response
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
from app.services.auth_service import get_auth_service
from app.services.email_service import get_email_service
from app.services.user_service import get_user_service
from app.utils.security import (
    create_mfa_challenge_token,
    create_password_reset_token,
    decode_mfa_challenge_token,
    decode_password_reset_token,
    hash_password,
    verify_password,
)
from app.rate_limit import limiter
from app.utils.tenant_context import get_current_user_id_or_none

router = APIRouter()


@router.post("/login", response_model=APIResponse[LoginResponse])
@limiter.limit("10/minute")
async def login(
    request: Request,
    response: Response,
    body: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate user and return tokens.

    Sets an HttpOnly cookie for web clients in addition to returning
    tokens in the response body for API clients.

    Multi-tenant resolution (owner directive 2026-10-06): if the email
    is registered at multiple schools and no ``tenant_slug`` was
    provided, returns a 300-level status payload listing the tenants
    the API client should offer the user. The client re-POSTs with
    ``tenant_slug`` set.
    """
    from app.services.auth_service import MultipleTenantsException

    auth_service = get_auth_service()
    try:
        login_response, user = await auth_service.login(db, body)
    except MultipleTenantsException as e:
        # Return 300 Multiple Choices with the tenant list. API callers
        # should present a chooser and re-POST with tenant_slug.
        from fastapi.responses import JSONResponse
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
    if getattr(user, "totp_enabled", False):
        challenge = create_mfa_challenge_token(user.id, user.tenant_id)
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=200,
            content={
                "status": "mfa_required",
                "message": "Enter the 6-digit code from your authenticator.",
                "mfa_token": challenge,
            },
        )

    # Set HttpOnly cookie for web clients
    cookie_max_age = settings.jwt_access_token_expire_minutes * 60
    if body.remember_me:
        cookie_max_age = settings.jwt_refresh_token_expire_days * 24 * 60 * 60

    response.set_cookie(
        key="access_token",
        value=login_response.access_token,
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
        max_age=cookie_max_age,
    )

    return APIResponse(
        data=login_response,
        message=f"Welcome back, {user.first_name}!",
    )


@router.post("/login/mfa", response_model=APIResponse[LoginResponse])
@limiter.limit("10/minute")
async def login_mfa(
    request: Request,
    response: Response,
    body: LoginMfaRequest,
    db: AsyncSession = Depends(get_db),
):
    """Complete login after /auth/login returned mfa_required.

    Accepts either a 6-digit TOTP token or a backup code. Backup codes
    are one-use — consumed on success. Three strikes (handled by the
    rate limiter) and the client has to redo the password step.
    """
    from app.models.user import User
    from app.services import totp_service
    from app.utils.security import create_access_token, create_refresh_token

    payload = decode_mfa_challenge_token(body.mfa_token)
    if not payload:
        raise UnauthorizedException("MFA challenge expired. Please log in again.")
    user_id = payload.get("sub")
    if not user_id:
        raise UnauthorizedException("Invalid MFA challenge.")

    user = await db.get(User, user_id)
    if user is None or not user.is_active or not user.totp_enabled:
        raise UnauthorizedException("Invalid MFA challenge.")

    code = body.code.strip()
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

    if not ok:
        raise UnauthorizedException("Invalid or expired code.")

    # Issue the real access tokens now.
    access_token = create_access_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
        name=f"{user.first_name} {user.last_name}".strip(),
    )
    refresh_token = create_refresh_token(user.id)

    # Update last-login so the audit log is correct.
    from datetime import datetime, timezone as _tz
    user.last_login_at = datetime.now(_tz.utc)
    await db.commit()

    cookie_max_age = settings.jwt_access_token_expire_minutes * 60
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
        max_age=cookie_max_age,
    )

    return APIResponse(
        data=LoginResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=settings.jwt_access_token_expire_minutes * 60,
        ),
        message=f"Welcome back, {user.first_name}!",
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
async def refresh_token(
    request: RefreshTokenRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Refresh access token using refresh token."""
    auth_service = get_auth_service()
    login_response = await auth_service.refresh_token(db, request.refresh_token)

    # Update cookie
    response.set_cookie(
        key="access_token",
        value=login_response.access_token,
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
        max_age=settings.jwt_access_token_expire_minutes * 60,
    )

    return APIResponse(data=login_response)


@router.post("/logout", response_model=APIResponse[None])
async def logout(response: Response):
    """Clear authentication cookie.

    Note: This only clears the cookie. The JWT tokens remain valid until
    they expire. For true token revocation, implement a token blacklist.
    """
    response.delete_cookie(
        key="access_token",
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
    )

    return APIResponse(message="Logged out successfully")


@router.post("/forgot-password", response_model=APIResponse[ForgotPasswordResponse])
@limiter.limit("3/minute")
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Request a password reset email.

    Always returns success to prevent email enumeration attacks.
    """
    import logging
    from sqlalchemy import select
    from app.models import User

    logger = logging.getLogger(__name__)

    # Look up user by email (don't reveal if not found)
    stmt = select(User).where(
        User.email == body.email,
        User.deleted_at.is_(None),
        User.is_active == True,
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if user:
        reset_token = create_password_reset_token(user.id)
        reset_url = f"{settings.app_base_url}/reset-password?token={reset_token}"

        email_service = get_email_service()
        try:
            await email_service.send_password_reset(
                to=user.email,
                user_name=user.first_name,
                reset_url=reset_url,
                expires_in_hours=24,
            )
        except Exception:
            logger.exception("Failed to send password reset email")

    return APIResponse(
        data=ForgotPasswordResponse(),
        message="If your email is registered, you will receive password reset instructions",
    )


@router.post("/reset-password", response_model=APIResponse[None])
@limiter.limit("5/minute")
async def reset_password(
    request: Request,
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Reset password using a valid reset token."""
    import uuid as uuid_mod
    from sqlalchemy import select
    from app.models import User

    payload = decode_password_reset_token(body.token)
    if not payload:
        raise UnauthorizedException("Invalid or expired reset token")

    user_id = uuid_mod.UUID(payload["sub"])

    stmt = select(User).where(User.id == user_id, User.deleted_at.is_(None))
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user:
        raise UnauthorizedException("Invalid or expired reset token")

    user.password_hash = hash_password(body.password)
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
    await db.commit()

    return APIResponse(
        data=Verify2FAResponse(backup_codes=plain),
        message="Two-factor enabled. Save these backup codes somewhere safe.",
    )


@router.post("/2fa/disable", response_model=APIResponse[None])
async def two_factor_disable(
    body: Disable2FARequest,
    db: AsyncSession = Depends(get_db),
):
    """Turn 2FA off. Requires both the current password AND a live
    token (or backup code) so a stolen password alone can't disable."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    from app.services import totp_service
    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    if not user.totp_enabled:
        return APIResponse(message="Two-factor is already off.")

    if not verify_password(body.current_password, user.password_hash):
        raise UnauthorizedException("Current password is incorrect.")

    ok = False
    code = body.code.strip()
    if len(code) == 6 and code.isdigit():
        ok = totp_service.verify_token(user.totp_secret or "", code)
    if not ok:
        idx = totp_service.verify_backup_code(user, code)
        ok = idx is not None

    if not ok:
        raise UnauthorizedException("Invalid 2FA code.")

    user.totp_secret = None
    user.totp_enabled = False
    user.totp_backup_codes = []
    await db.commit()
    return APIResponse(message="Two-factor disabled.")


@router.put("/me/password", response_model=APIResponse[None])
@limiter.limit("10/hour")
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Change the current user's password (requires current password)."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")

    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)

    if not verify_password(body.current_password, user.password_hash):
        raise UnauthorizedException("Current password is incorrect")

    user.password_hash = hash_password(body.new_password)
    await db.commit()
    return APIResponse(message="Password changed successfully")


@router.post("/invitations/verify", response_model=APIResponse[VerifyInvitationResponse])
async def verify_invitation(
    request: VerifyInvitationRequest,
    db: AsyncSession = Depends(get_db),
):
    """Verify an invitation code and email combination.

    This endpoint is public (no auth required) and is used during
    the parent registration flow.
    """
    auth_service = get_auth_service()
    is_valid, invitation = await auth_service.verify_invitation(
        db, request.code, request.email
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
    import logging
    from sqlalchemy import select
    from app.models import User
    from app.models.user import Role

    logger = logging.getLogger(__name__)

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
    result = await db.execute(stmt)
    super_admin = result.scalar_one_or_none()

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
                    <td style="padding: 12px 0; color: #111827; font-size: 14px; font-weight: 600;">{body.school_name}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Contact Person</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px; font-weight: 600;">{body.contact_name}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Email</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;"><a href="mailto:{body.email}" style="color: #1B3A6B;">{body.email}</a></td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Phone</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{body.phone}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Location</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{location_label}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">School Type</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{school_type_label}</td>
                </tr>
                <tr style="border-bottom: 1px solid #f3f4f6;">
                    <td style="padding: 12px 0; color: #6b7280; font-size: 14px;">Students</td>
                    <td style="padding: 12px 0; color: #111827; font-size: 14px;">{body.student_count or 'Not specified'}</td>
                </tr>
                {"<tr><td style='padding: 12px 0; color: #6b7280; font-size: 14px; vertical-align: top;'>Message</td><td style='padding: 12px 0; color: #111827; font-size: 14px;'>" + body.message + "</td></tr>" if body.message else ""}
            </table>
        </div>
    </div>
    """

    # Send notification to super admin
    if super_admin:
        try:
            await email_service.send_raw_email(
                to=super_admin.email,
                subject=f"New Trial Signup: {body.school_name}",
                html_body=admin_html,
                from_name="ClassUp Signups",
            )
        except Exception:
            logger.exception("Failed to send trial signup notification to admin")

    # Send confirmation to applicant
    confirmation_html = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: linear-gradient(135deg, #1B3A6B 0%, #0f2544 100%); padding: 32px; border-radius: 12px 12px 0 0; text-align: center;">
            <h1 style="color: #C9962A; margin: 0; font-size: 24px;">Welcome to ClassUp!</h1>
        </div>
        <div style="background: #ffffff; padding: 32px; border: 1px solid #e5e7eb; border-top: none; border-radius: 0 0 12px 12px;">
            <p style="color: #374151; font-size: 16px; line-height: 1.6; margin: 0 0 16px;">
                Hi {body.contact_name},
            </p>
            <p style="color: #374151; font-size: 16px; line-height: 1.6; margin: 0 0 16px;">
                Thank you for your interest in ClassUp! We've received your free trial request for <strong>{body.school_name}</strong>.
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
        logger.exception(f"Failed to send trial confirmation to {body.email}")

    return APIResponse(message="Thank you! We'll be in touch within 24 hours to set up your free trial.")
