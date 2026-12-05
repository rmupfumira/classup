"""Authentication web routes for HTML pages."""

import logging

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.exceptions import ClassUpException
from app.rate_limit import INVITATION_VERIFY_LIMIT, LOGIN_LIMIT, MFA_LIMIT, limiter
from app.schemas.auth import LoginRequest, RegisterRequest
from app.services.auth_service import MultipleTenantsException, get_auth_service
from app.templates_config import templates
from app.utils.auth_cookies import (
    MFA_COOKIE,
    REFRESH_COOKIE,
    clear_auth_cookies,
    clear_mfa_cookie,
    set_auth_cookies,
    set_mfa_cookie,
)
from app.utils.tenant_context import get_current_language
from app.web._parent_context import safe_next_path

logger = logging.getLogger(__name__)

router = APIRouter()


def _login_error(request: Request, message: str, email: str, next: str, status_code: int):
    return templates.TemplateResponse(
        "auth/login.html",
        {
            "request": request,
            "error": message,
            "email": email,
            "next": next,
            "current_language": get_current_language(),
        },
        status_code=status_code,
    )


def _finish_login(result, next: str):
    """Password (or preauth) step passed: either go to the MFA page or set
    the session cookies. The access cookie is NEVER set before MFA."""
    from urllib.parse import quote

    if result.mfa_required:
        redirect = RedirectResponse(
            url=f"/login/mfa?next={quote(next, safe='/?&=')}", status_code=302,
        )
        set_mfa_cookie(redirect, result.mfa_token)
        return redirect
    redirect = RedirectResponse(url=next, status_code=302)
    set_auth_cookies(redirect, result.tokens, remember=result.remember)
    return redirect


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str | None = None, next: str | None = None):
    """Render the login page."""
    from app.utils.security import decode_access_token
    from app.utils.tenant_context import get_current_user_id_or_none

    # Already authenticated? (AuthMiddleware has validated / refreshed the
    # cookie and removed a revoked one before we get here.)
    token = request.cookies.get("access_token")
    if token and decode_access_token(token) and get_current_user_id_or_none():
        return RedirectResponse(url=safe_next_path(next), status_code=302)

    return templates.TemplateResponse(
        "auth/login.html",
        {
            "request": request,
            "error": error,
            "next": safe_next_path(next),
            "current_language": get_current_language(),
        },
    )


@router.post("/login", response_class=HTMLResponse)
@limiter.limit(LOGIN_LIMIT)
async def login_submit(
    request: Request,
    response: Response,
    email: str = Form(...),
    password: str | None = Form(None),
    remember_me: bool = Form(False),
    next: str = Form("/dashboard"),
    tenant_slug: str | None = Form(None),
    preauth: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Handle login form submission.

    Same code path as ``POST /api/v1/auth/login`` (``auth_service.login``):
    per-account lockout, then 2FA — a user with TOTP enabled is sent to
    ``/login/mfa`` and gets no session cookie until the code checks out.

    Owner directive 2026-10-06: when the same email is registered at
    multiple schools, catch MultipleTenantsException and re-render
    with a school chooser instead of logging in blindly. The chooser
    carries a short-lived signed pre-auth token, never the password.
    """
    # Only same-site paths: a crafted ?next=https://evil.example must not
    # bounce a freshly logged-in user off-site.
    next = safe_next_path(next)
    auth_service = get_auth_service()
    try:
        if preauth and tenant_slug:
            result = await auth_service.login_with_preauth(db, preauth, tenant_slug)
        else:
            login_request = LoginRequest(
                email=email,
                password=password or "",
                remember_me=remember_me,
                tenant_slug=(tenant_slug or None),
            )
            result = await auth_service.login(db, login_request)
        return _finish_login(result, next)

    except MultipleTenantsException as e:
        return templates.TemplateResponse(
            "auth/login.html",
            {
                "request": request,
                "error": None,
                "email": email,
                "next": next,
                "tenant_choices": e.tenants,
                "preauth_token": e.preauth_token,
                "current_language": get_current_language(),
            },
            status_code=200,
        )

    except ClassUpException as e:
        return _login_error(request, e.message, email, next, e.status_code)

    except ValueError:
        # Pydantic validation (malformed email, over-long password …)
        return _login_error(request, "Invalid email or password", email, next, 400)


@router.get("/login/mfa", response_class=HTMLResponse)
async def login_mfa_page(request: Request, next: str | None = None, error: str | None = None):
    """Second step of a 2FA login: ask for the 6-digit code."""
    from app.utils.security import decode_mfa_challenge_token

    next = safe_next_path(next)
    if not decode_mfa_challenge_token(request.cookies.get(MFA_COOKIE) or ""):
        from urllib.parse import quote

        return RedirectResponse(url=f"/login?next={quote(next, safe='/?&=')}", status_code=302)
    return templates.TemplateResponse(
        "auth/login_mfa.html",
        {
            "request": request,
            "error": error,
            "next": next,
            "current_language": get_current_language(),
        },
    )


@router.post("/login/mfa", response_class=HTMLResponse)
@limiter.limit(MFA_LIMIT)
async def login_mfa_submit(
    request: Request,
    response: Response,
    code: str = Form(""),
    next: str = Form("/dashboard"),
    db: AsyncSession = Depends(get_db),
):
    """Check the TOTP / backup code against the MFA challenge cookie and
    only then set the session cookies."""
    next = safe_next_path(next)
    challenge = request.cookies.get(MFA_COOKIE) or ""
    try:
        result = await get_auth_service().complete_mfa(db, challenge, code)
    except ClassUpException as e:
        from app.services.auth_service import MfaChallengeInvalid

        if isinstance(e, MfaChallengeInvalid):
            from urllib.parse import quote

            redirect = RedirectResponse(
                url=f"/login?next={quote(next, safe='/?&=')}&error=Your+sign-in+expired.+Please+try+again.",
                status_code=302,
            )
            clear_mfa_cookie(redirect)
            return redirect
        return templates.TemplateResponse(
            "auth/login_mfa.html",
            {
                "request": request,
                "error": e.message,
                "next": next,
                "current_language": get_current_language(),
            },
            status_code=e.status_code,
        )

    redirect = RedirectResponse(url=next, status_code=302)
    set_auth_cookies(redirect, result.tokens, remember=result.remember)
    clear_mfa_cookie(redirect)
    return redirect


def _join_page(request: Request, mode: str, *, status_code: int = 200, **ctx):
    """The "add this school to your account" screens (auth/join_school.html).

    ``mode``: ``confirm`` (signed in as the invited email), ``other_account``
    (signed in as someone else), ``password`` (not signed in, the email
    already has an account) or ``invalid`` (dead link, signed in)."""
    return templates.TemplateResponse(
        "auth/join_school.html",
        {
            "request": request,
            "mode": mode,
            "current_language": get_current_language(),
            **ctx,
        },
        status_code=status_code,
    )


async def _session_user(db: AsyncSession):
    """The signed-in user for this request (AuthMiddleware has checked the
    token, its version and refreshed it), or None."""
    from app.utils.tenant_context import get_current_user_id_or_none

    user_id = get_current_user_id_or_none()
    if not user_id:
        return None
    try:
        return await get_auth_service().get_current_user(db, user_id)
    except ClassUpException:
        return None


def _invite_ctx(invite, code: str, next: str = "/dashboard") -> dict:
    from app.services.school_join_service import mask_email

    return {
        "code": code,
        "school_name": invite.school_name,
        "student_name": invite.student_name,
        "masked_email": mask_email(invite.email),
        "next": next,
    }


def _remembered(request: Request) -> bool:
    from app.utils.security import decode_refresh_token

    payload = decode_refresh_token(request.cookies.get(REFRESH_COOKIE) or "") or {}
    return bool(payload.get("rm"))


@router.get("/register", response_class=HTMLResponse)
@limiter.limit(INVITATION_VERIFY_LIMIT)
async def register_page(
    request: Request,
    code: str | None = None,
    email: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Open an invitation link (``/register?code=…&email=…`` from the email,
    or ``/register?code=…`` from the WhatsApp ``parent_signup`` button —
    the invitation row holds the email).

    * signed in as the invited email (any school): one tap to add the
      school to the account;
    * signed in as another email: sign out first (nothing is linked);
    * not signed in, the email already has a ClassUp account: enter the
      existing password to add the school;
    * a new email: the registration form, pre-filled from the invitation.

    None of these screens names the person's other schools.
    """
    from app.services import school_join_service as join

    session_user = await _session_user(db)

    # Registration requires an invitation code — block open registration
    if not code:
        return RedirectResponse(url="/dashboard" if session_user else "/login", status_code=302)

    invite = await join.load_invite(db, code)

    if session_user is not None:
        if invite is None:
            return _join_page(request, "invalid", error=join.INVALID_INVITE, status_code=410)
        ctx = _invite_ctx(invite, code)
        if session_user.role != "SUPER_ADMIN" and join.same_email(
            session_user.email, invite.email,
        ):
            return _join_page(request, "confirm", error=error, **ctx)
        return _join_page(request, "other_account", **ctx)

    if invite is not None and await join.has_existing_account(db, invite.email):
        return _join_page(request, "password", error=error, **_invite_ctx(invite, code))

    # 2026-10-09 redesign: pre-fill everything we know from the
    # invitation so the parent has as little to type as possible.
    # Mobile + WhatsApp suggestion also come from the invitation row.
    first_name = last_name = student_name = school_name = pre_phone = ""
    pre_email = email or ""
    suggest_whatsapp = False
    if invite is not None:
        invitation = invite.invitation
        first_name = invitation.first_name or ""
        last_name = invitation.last_name or ""
        pre_email = invitation.email
        pre_phone = invitation.parent_phone or ""
        suggest_whatsapp = bool(invitation.suggest_whatsapp_opt_in)
        student_name = invite.student_name
        school_name = invite.school_name
    elif not error:
        error = join.INVALID_INVITE

    return templates.TemplateResponse(
        "auth/register.html",
        {
            "request": request,
            "code": code or "",
            "email": pre_email,
            "first_name": first_name,
            "last_name": last_name,
            "phone": pre_phone,
            "suggest_whatsapp": suggest_whatsapp,
            "student_name": student_name,
            "school_name": school_name,
            "error": error,
            "current_language": get_current_language(),
        },
    )


@router.post("/register/join", response_class=HTMLResponse)
@limiter.limit(INVITATION_VERIFY_LIMIT)
async def register_join_with_session(
    request: Request,
    code: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """One tap: signed in as the invited email, add the school and switch
    to it. Proof = this valid session for that email + the invite code."""
    from urllib.parse import quote

    from app.services import school_join_service as join

    session_user = await _session_user(db)
    if session_user is None:
        return RedirectResponse(url=f"/register?code={quote(code)}", status_code=302)
    invite = await join.load_invite(db, code)
    if invite is None:
        return _join_page(request, "invalid", error=join.INVALID_INVITE, status_code=410)
    try:
        user = await join.join_with_session(db, invite, session_user)
    except ClassUpException as e:
        mode = "other_account" if e.status_code == 403 else "confirm"
        return _join_page(request, mode, error=e.message, status_code=e.status_code,
                          **_invite_ctx(invite, code))

    remember = _remembered(request)
    tokens = await get_auth_service().issue_tokens(db, user, remember=remember)
    redirect = RedirectResponse(url="/dashboard", status_code=302)
    set_auth_cookies(redirect, tokens, remember=remember)
    return redirect


@router.post("/register/join/password", response_class=HTMLResponse)
@limiter.limit(LOGIN_LIMIT)
async def register_join_with_password(
    request: Request,
    code: str = Form(...),
    password: str = Form(""),
    next: str = Form("/dashboard"),
    db: AsyncSession = Depends(get_db),
):
    """Not signed in, the invited email already has a ClassUp account: the
    existing password adds the school (no second password). Then signs in
    at the new school (through the 2FA step when the account uses it)."""
    from app.services import school_join_service as join

    next = safe_next_path(next)
    invite = await join.load_invite(db, code)
    if invite is None:
        return templates.TemplateResponse(
            "auth/register.html",
            {"request": request, "code": code, "error": join.INVALID_INVITE,
             "current_language": get_current_language()},
            status_code=410,
        )
    try:
        user = await join.join_with_password(db, invite, password)
        result = await get_auth_service().after_password(db, user, False)
    except ClassUpException as e:
        return _join_page(request, "password", error=e.message, status_code=e.status_code,
                          **_invite_ctx(invite, code, next))
    return _finish_login(result, next)


@router.post("/register", response_class=HTMLResponse)
async def register_submit(
    request: Request,
    invitation_code: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    first_name: str = Form(...),
    last_name: str = Form(...),
    phone: str = Form(...),
    whatsapp_opt_in: str | None = Form(None),
    email_opt_in: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Handle registration form submission.

    2026-10-09 redesign: mobile is required. ``whatsapp_opt_in`` /
    ``email_opt_in`` come from the two checkboxes on the form —
    unticked checkboxes don't post, so we coerce to bool via "is
    this value set".
    """
    wants_whatsapp = whatsapp_opt_in is not None
    wants_email = email_opt_in is not None if email_opt_in is not None else True
    try:
        auth_service = get_auth_service()
        register_request = RegisterRequest(
            invitation_code=invitation_code,
            email=email,
            password=password,
            confirm_password=confirm_password,
            first_name=first_name,
            last_name=last_name,
            phone=phone,
            whatsapp_opt_in=wants_whatsapp,
            email_opt_in=wants_email,
        )
        await auth_service.register_parent(db, register_request)

        # Redirect to login with success message
        return RedirectResponse(
            url="/login?registered=true",
            status_code=302,
        )

    except Exception as e:
        # Re-render registration page with error
        return templates.TemplateResponse(
            "auth/register.html",
            {
                "request": request,
                "error": str(e.message) if hasattr(e, "message") else "Registration failed",
                "code": invitation_code,
                "email": email,
                "first_name": first_name,
                "last_name": last_name,
                "phone": phone,
                "suggest_whatsapp": wants_whatsapp,
                "current_language": get_current_language(),
            },
            status_code=400,
        )


@router.get("/register/teacher", response_class=HTMLResponse)
@limiter.limit(INVITATION_VERIFY_LIMIT)
async def teacher_register_page(
    request: Request,
    code: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Render the teacher registration page."""
    # TODO(multi-school): teacher invitations to an email that already has
    # an account elsewhere still get a second sign-up (and a signed-in
    # person is sent to their dashboard). The parent join flow
    # (school_join_service) is parent-specific — it creates a PARENT row and
    # links a child; a teacher version needs a TEACHER row plus
    # teacher_invitation_service._apply_intended_assignments.
    from app.utils.security import decode_access_token

    token = request.cookies.get("access_token")
    if token:
        payload = decode_access_token(token)
        if payload:
            return RedirectResponse(url="/dashboard", status_code=302)
        response = RedirectResponse(url="/register/teacher", status_code=302)
        response.delete_cookie("access_token")
        return response

    # Pre-fill from the invitation: the admin already supplied email,
    # first and last name when they created the invite, so there's no
    # reason to ask the teacher to re-enter them. Email in particular
    # must match the invitation on the server side — making it
    # read-only here saves a confusing round-trip.
    prefill_email: str | None = None
    prefill_first_name: str | None = None
    prefill_last_name: str | None = None
    invitation_valid = False
    if code:
        from app.services.teacher_invitation_service import get_teacher_invitation_service
        inv_service = get_teacher_invitation_service()
        inv = await inv_service.get_invitation_by_code(db, code)
        if inv and inv.is_pending:
            prefill_email = inv.email
            prefill_first_name = inv.first_name
            prefill_last_name = inv.last_name
            invitation_valid = True

    return templates.TemplateResponse(
        "auth/register_teacher.html",
        {
            "request": request,
            "code": code,
            "error": error,
            "email": prefill_email,
            "first_name": prefill_first_name,
            "last_name": prefill_last_name,
            "invitation_valid": invitation_valid,
            "current_language": get_current_language(),
        },
    )


@router.post("/register/teacher", response_class=HTMLResponse)
async def teacher_register_submit(
    request: Request,
    invitation_code: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    first_name: str = Form(...),
    last_name: str = Form(...),
    phone: str = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Handle teacher registration form submission."""
    # Pydantic rejects phone=None on a required str — the teacher UI
    # labels phone (optional), so an empty submission is legitimate.
    # Use TeacherRegisterRequest which allows None.
    from app.schemas.auth import TeacherRegisterRequest

    try:
        auth_service = get_auth_service()
        register_request = TeacherRegisterRequest(
            invitation_code=invitation_code,
            email=email,
            password=password,
            confirm_password=confirm_password,
            first_name=first_name,
            last_name=last_name,
            phone=phone or None,
        )
        await auth_service.register_teacher(db, register_request)

        return RedirectResponse(
            url="/login?registered=true",
            status_code=302,
        )

    except Exception as e:
        # Surface the real reason — "Registration failed" alone is
        # unactionable. ValidationException exposes a list of
        # {field, message}; Pydantic ValidationError has .errors().
        from app.exceptions import ValidationException as _VE
        from pydantic import ValidationError as _PVE

        if isinstance(e, _VE):
            msg = "; ".join(f"{err.get('field', '')}: {err.get('message', '')}".strip(": ") for err in e.errors) or "Validation failed"
        elif isinstance(e, _PVE):
            msg = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors())
        elif hasattr(e, "message"):
            msg = str(e.message)
        else:
            logger.exception("Teacher registration failed")
            msg = "Registration failed. Please try again or contact your school."

        return templates.TemplateResponse(
            "auth/register_teacher.html",
            {
                "request": request,
                "error": msg,
                "code": invitation_code,
                "email": email,
                "first_name": first_name,
                "last_name": last_name,
                "phone": phone,
                "current_language": get_current_language(),
            },
            status_code=400,
        )


@router.get("/logout")
async def logout(request: Request, next: str | None = None):
    """Log out the current user: clear both session cookies and burn the
    refresh token so it can't mint new access tokens.

    ``next`` (same-site only) is where to go afterwards: "Sign out and
    continue" on an invitation for another email comes back to the link."""
    try:
        await get_auth_service().revoke_refresh_token(request.cookies.get(REFRESH_COOKIE))
    except Exception:  # noqa: BLE001 - logging out must always work
        logger.exception("Could not revoke refresh token on logout")
    redirect = RedirectResponse(url=safe_next_path(next, default="/login"), status_code=302)
    clear_auth_cookies(redirect)
    # Wipe the browser's HTTP cache for this site so the next person on a
    # shared phone can't go Back into the previous user's pages.
    redirect.headers["Clear-Site-Data"] = '"cache"'
    return redirect


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    """Render the forgot password page."""
    return templates.TemplateResponse(
        "auth/forgot_password.html",
        {
            "request": request,
            "current_language": get_current_language(),
        },
    )


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(request: Request, token: str | None = None):
    """Render the password reset page."""
    if not token:
        return RedirectResponse(url="/forgot-password", status_code=302)

    return templates.TemplateResponse(
        "auth/reset_password.html",
        {
            "request": request,
            "token": token,
            "current_language": get_current_language(),
        },
    )


@router.get("/t/{slug}", response_class=HTMLResponse)
async def tenant_landing_prefixed(
    request: Request, slug: str, db: AsyncSession = Depends(get_db)
):
    """Tenant landing page via the `/t/{slug}` prefix.

    This is the canonical form; /{slug} also works as a fallback.
    """
    return await _render_tenant_landing(request, slug, db)


async def _render_tenant_landing(
    request: Request, slug: str, db: AsyncSession
) -> HTMLResponse:
    """Resolve a tenant by slug and render the login page with its branding."""
    from fastapi import HTTPException

    from app.services.tenant_service import get_tenant_service
    from app.utils.reserved_slugs import is_reserved_slug
    from app.utils.security import decode_access_token

    # Already authenticated? Send them to the dashboard.
    token = request.cookies.get("access_token")
    if token and decode_access_token(token):
        return RedirectResponse(url="/dashboard", status_code=302)

    slug_clean = slug.strip().lower()
    if not slug_clean or is_reserved_slug(slug_clean):
        raise HTTPException(status_code=404, detail="Not Found")

    tenant_service = get_tenant_service()
    from app.utils.rls import rls_bypass

    with rls_bypass("public school landing page by slug"):
        tenant = await tenant_service.get_tenant_by_slug(db, slug_clean)
    if not tenant or not tenant.is_active or tenant.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Not Found")

    return templates.TemplateResponse(
        "auth/login.html",
        {
            "request": request,
            "error": None,
            "next": "/dashboard",
            "tenant": tenant,
            "current_language": get_current_language(),
        },
    )


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Render the current user's profile page (edit details, WhatsApp
    connect, password)."""
    from app.utils.tenant_context import get_current_user_id_or_none

    redirect = _require_auth(request)
    if redirect is not None:
        return redirect
    user_id = get_current_user_id_or_none()

    auth_service = get_auth_service()
    try:
        user = await auth_service.get_current_user(db, user_id)
    except Exception:
        return RedirectResponse(url="/login?next=/profile", status_code=302)

    from app.services import whatsapp_verification as wa_verify

    wa_status = wa_verify.verification_status(user)
    wa_available = (
        await wa_verify.whatsapp_available(db, user) if user.tenant_id else False
    )
    return templates.TemplateResponse(
        "auth/profile.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "wa_status": wa_status.value,
            "wa_available": wa_available,
            "wa_consent_wording": wa_verify.CONSENT_WORDING,
        },
    )


def _require_auth(request: Request):
    """Login redirect that keeps ``?next=`` so a deep link (e.g. "connect
    this number" from WhatsApp) lands back here after sign-in. Returns
    None when the request is authenticated."""
    from urllib.parse import quote

    from app.utils.security import decode_access_token
    from app.utils.tenant_context import get_current_user_id_or_none

    token = request.cookies.get("access_token")
    payload = decode_access_token(token) if token else None
    if payload and get_current_user_id_or_none():
        return None
    next_url = request.url.path
    if request.url.query:
        next_url += "?" + request.url.query
    response = RedirectResponse(url=f"/login?next={quote(next_url, safe='/?&=')}", status_code=302)
    if token and not payload:
        response.delete_cookie("access_token")
    return response


@router.get("/settings/two-factor", response_class=HTMLResponse)
async def two_factor_settings_page(
    request: Request, db: AsyncSession = Depends(get_db),
):
    """Render the 2FA setup / disable page. Available to every role —
    admins and teachers typically turn it on, but a parent can too."""
    from app.utils.security import decode_access_token
    from app.utils.tenant_context import get_current_user_id_or_none

    token = request.cookies.get("access_token")
    payload = decode_access_token(token) if token else None
    if not payload:
        return RedirectResponse(
            url="/login?next=/settings/two-factor", status_code=302,
        )
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    auth_service = get_auth_service()
    try:
        user = await auth_service.get_current_user(db, user_id)
    except Exception:
        return RedirectResponse(url="/login", status_code=302)
    return templates.TemplateResponse(
        "settings/two_factor.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
        },
    )


# ---------------------------------------------------------------------------
# One person, several schools: switch school + per-school contact choice
# ---------------------------------------------------------------------------


async def _switch_page(request: Request, db: AsyncSession, user, next: str,
                       error: str | None = None, status_code: int = 200):
    from app.services import school_join_service as join

    return templates.TemplateResponse(
        "auth/switch_school.html",
        {
            "request": request,
            "user": user,
            "schools": await join.school_choices(db, user),
            "next": next,
            "error": error,
            "current_language": get_current_language(),
        },
        status_code=status_code,
    )


@router.get("/switch-school", response_class=HTMLResponse)
async def switch_school_page(request: Request, next: str | None = None,
                             db: AsyncSession = Depends(get_db)):
    """List the signed-in person's other schools (rows linked by person_id)."""
    redirect = _require_auth(request)
    if redirect is not None:
        return redirect
    user = await _session_user(db)
    if user is None:
        return RedirectResponse(url="/login?next=/switch-school", status_code=302)
    return await _switch_page(request, db, user, safe_next_path(next))


@router.post("/switch-school", response_class=HTMLResponse)
async def switch_school_submit(
    request: Request,
    tenant_id: str = Form(...),
    next: str = Form("/dashboard"),
    db: AsyncSession = Depends(get_db),
):
    """Sign in at another of the person's schools (same cookies as login;
    through the 2FA step when that school's account needs it)."""
    import uuid as _uuid

    from app.exceptions import ForbiddenException

    next = safe_next_path(next)
    redirect = _require_auth(request)
    if redirect is not None:
        return redirect
    user = await _session_user(db)
    if user is None:
        return RedirectResponse(url="/login?next=/switch-school", status_code=302)
    try:
        try:
            target_id = _uuid.UUID(tenant_id)
        except (TypeError, ValueError):
            raise ForbiddenException("You can't switch to that school.")
        result = await get_auth_service().switch_school(db, user, target_id, _remembered(request))
    except ClassUpException as e:
        return await _switch_page(request, db, user, next, e.message, e.status_code)
    response = _finish_login(result, next)
    if result.mfa_required:
        # The 2FA step signs in at the new school; this session ends here.
        clear_auth_cookies(response)
    return response


@router.post("/profile/contact-choice", response_class=HTMLResponse)
async def contact_choice_submit(
    request: Request,
    email_opt_in: str | None = Form(None),
    whatsapp_opt_in: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Answer "how can this school reach you" (consent is per school)."""
    from app.services import school_join_service as join

    redirect = _require_auth(request)
    if redirect is not None:
        return redirect
    user = await _session_user(db)
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    join.save_contact_choice(
        user, email=email_opt_in is not None, whatsapp=whatsapp_opt_in is not None,
    )
    await db.commit()
    return RedirectResponse(url="/dashboard", status_code=302)
