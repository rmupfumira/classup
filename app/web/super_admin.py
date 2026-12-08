"""Super Admin web routes for tenant management and platform settings."""

import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import ForbiddenException
from app.models.system_settings import SystemSettings
from app.models.user import Role
from app.services.auth_service import get_auth_service
from app.services.email_service import EMAIL_CONFIG_KEY
from app.services.tenant_service import get_tenant_service
from app.templates_config import templates
from app.utils.permissions import PermissionChecker
from app.utils.tenant_context import (
    get_current_language,
    get_current_user_id_or_none,
    get_current_user_role,
)

router = APIRouter(prefix="/admin")


async def _get_current_user(db: AsyncSession):
    """Get the current user from the database."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return None
    auth_service = get_auth_service()
    try:
        return await auth_service.get_current_user(db, user_id)
    except Exception:
        return None


def _require_super_admin():
    """Check if current user is super admin."""
    role = get_current_user_role()
    if role != Role.SUPER_ADMIN.value:
        raise ForbiddenException("Super admin access required")


@router.get("", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Render the super admin dashboard."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    tenant_service = get_tenant_service()
    stats = await tenant_service.get_platform_stats(db)

    # Calendar nudge: in the last ~3 months of the year, flag countries
    # with live tenants that don't have next year's academic calendar
    # set up yet. The helper only reports inside its own horizon window
    # so most of the year this list is empty and the banner stays off.
    missing_calendars: list[str] = []
    try:
        from app.services import calendar_service
        active_codes = await tenant_service.get_active_country_codes(db)
        missing_calendars = await calendar_service.countries_missing_upcoming_year(
            db, active_country_codes=active_codes,
        )
    except Exception:
        # Dashboard must never 500 because of a nudge — swallow + log.
        import logging
        logging.getLogger(__name__).exception(
            "Could not compute missing-calendar nudge; rendering dashboard without it"
        )

    return templates.TemplateResponse(
        "super_admin/index.html",
        {
            "request": request,
            "user": user,
            "stats": stats,
            "missing_calendars": missing_calendars,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/tenants", response_class=HTMLResponse)
async def tenants_list(
    request: Request,
    search: str | None = None,
    is_active: bool | None = None,
    education_type: str | None = None,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Render the tenants list page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    tenant_service = get_tenant_service()
    tenants, total = await tenant_service.get_tenants(
        db,
        is_active=is_active,
        education_type=education_type,
        search=search,
        page=page,
        page_size=20,
    )

    total_pages = (total + 19) // 20

    return templates.TemplateResponse(
        "super_admin/tenants/list.html",
        {
            "request": request,
            "user": user,
            "tenants": tenants,
            "search": search,
            "is_active": is_active,
            "education_type": education_type,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/tenants/create", response_class=HTMLResponse)
async def tenant_create_form(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Render the tenant creation form."""
    import json as _json

    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    # Country list + curriculum pack map — the template renders them
    # as select options and a JSON blob that the client-side filter
    # keys into on country change. No extra round-trip at run time.
    from app.services import jurisdiction_service
    from app.utils.curriculum_packs import CURRICULUM_PACKS

    curriculum_packs_by_country = {
        country: [
            {
                "code": p.code,
                "name": p.name,
                "subject_count": len(p.subjects),
            }
            for p in packs.values()
        ]
        for country, packs in CURRICULUM_PACKS.items()
    }

    return templates.TemplateResponse(
        "super_admin/tenants/create.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
            "countries": jurisdiction_service.list_countries(),
            "curriculum_packs_json": _json.dumps(curriculum_packs_by_country),
        },
    )


@router.get("/tenants/{tenant_id}", response_class=HTMLResponse)
async def tenant_detail(
    request: Request,
    tenant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Render the tenant detail page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    tenant_service = get_tenant_service()
    tenant = await tenant_service.get_tenant(db, tenant_id)
    stats = await tenant_service.get_tenant_stats(db, tenant_id)
    admins = await tenant_service.get_tenant_admins(db, tenant_id)

    return templates.TemplateResponse(
        "super_admin/tenants/detail.html",
        {
            "request": request,
            "user": user,
            "tenant": tenant,
            "stats": stats,
            "admins": admins,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/tenants/{tenant_id}/edit", response_class=HTMLResponse)
async def tenant_edit_form(
    request: Request,
    tenant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Render the tenant edit form."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    tenant_service = get_tenant_service()
    tenant = await tenant_service.get_tenant(db, tenant_id)

    # Load plan features so the WhatsApp toggles panel can show "Upgrade
    # your plan" vs. "Available" state per feature.
    plan_features: dict = {}
    try:
        from app.services.subscription_service import get_subscription_service
        sub = await get_subscription_service().get_tenant_subscription(db, tenant_id)
        if sub and sub.plan and sub.plan.features:
            plan_features = sub.plan.features
    except Exception:
        pass

    tenant_features = (tenant.settings or {}).get("features", {}) or {}

    # Jurisdiction context — the effective resolution (tenant override →
    # platform default → country registry), plus the raw settings so the
    # UI can distinguish "explicitly set" from "inherited".
    from app.services import jurisdiction_service, platform_service
    platform_defaults = (await platform_service.get_defaults(db)).to_dict()
    effective_jurisdiction = jurisdiction_service.resolve_jurisdiction(
        tenant, platform_defaults=platform_defaults,
    )
    tenant_country_raw = (tenant.settings or {}).get("country") or ""
    tenant_currency_raw = (tenant.settings or {}).get("billing_currency") or ""
    tenant_timezone_raw = (tenant.settings or {}).get("timezone") or ""

    return templates.TemplateResponse(
        "super_admin/tenants/edit.html",
        {
            "request": request,
            "user": user,
            "tenant": tenant,
            "tenant_features": tenant_features,
            "countries": jurisdiction_service.list_countries(),
            "currencies": jurisdiction_service.list_currencies(),
            "timezones": platform_service.COMMON_TIMEZONES,
            "effective_jurisdiction": effective_jurisdiction,
            "platform_defaults": platform_defaults,
            "tenant_country_raw": tenant_country_raw,
            "tenant_currency_raw": tenant_currency_raw,
            "tenant_timezone_raw": tenant_timezone_raw,
            "plan_features": plan_features,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/subscriptions", response_class=HTMLResponse)
async def subscriptions_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Render the subscriptions & revenue management page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    # Platform-level page → platform currency (super admin's own config,
    # not any single tenant's override). Feeds the fmtMoney JS helper.
    from app.services import platform_service, jurisdiction_service
    pd = await platform_service.get_defaults(db)
    currency_code = pd.default_currency or "USD"
    currency_symbol = jurisdiction_service.CURRENCY_SYMBOLS.get(currency_code, currency_code)

    return templates.TemplateResponse(
        "super_admin/subscriptions.html",
        {
            "request": request,
            "user": user,
            "platform_currency_code": currency_code,
            "platform_currency_symbol": currency_symbol,
            # Feeds the currency dropdown on the create/edit plan form
            # so admins can pick any ISO from the registry — not just
            # the platform default.
            "currencies": jurisdiction_service.list_currencies(),
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/audit", response_class=HTMLResponse)
async def audit_log_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: filterable audit log viewer + config."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()
    return templates.TemplateResponse(
        "super_admin/audit.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/jobs", response_class=HTMLResponse)
async def job_dead_letters_page(
    request: Request,
    show: str = "open",
    db: AsyncSession = Depends(get_db),
):
    """Super admin page: background jobs that failed after their retries."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/admin/jobs", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login?next=/admin/jobs", status_code=302)
    _require_super_admin()

    from app.services import job_dead_letter_service

    include_resolved = show == "all"
    rows = await job_dead_letter_service.list_dead_letters(
        db, include_resolved=include_resolved, limit=200,
    )
    return templates.TemplateResponse(
        "super_admin/jobs.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
            "dead_letters": rows,
            "show": "all" if include_resolved else "open",
        },
    )


@router.get("/activity", response_class=HTMLResponse)
async def live_activity_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: live view of who is online and recent events."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()
    return templates.TemplateResponse(
        "super_admin/activity.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/platform-banking", response_class=HTMLResponse)
async def platform_banking_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Super admin page to configure the platform's banking details
    (for tenants paying by EFT)."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    return templates.TemplateResponse(
        "super_admin/platform_banking.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/eft-payments", response_class=HTMLResponse)
async def eft_payments_queue(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Super admin page with the pending EFT payments queue."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    return templates.TemplateResponse(
        "super_admin/eft_payments.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/email-settings", response_class=HTMLResponse)
async def email_settings(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Render the email settings page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    _require_super_admin()

    result = await db.execute(
        select(SystemSettings).where(SystemSettings.key == EMAIL_CONFIG_KEY)
    )
    row = result.scalar_one_or_none()
    email_config = dict(row.value) if row else {}

    # Mask secrets for display
    if email_config.get("smtp_password"):
        email_config["smtp_password"] = "********"
    if email_config.get("resend_api_key"):
        email_config["resend_api_key"] = "********"

    return templates.TemplateResponse(
        "super_admin/email_settings.html",
        {
            "request": request,
            "user": user,
            "email_config": email_config,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/push-settings", response_class=HTMLResponse)
async def push_settings_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: generate / rotate VAPID keypair, view subscription stats."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()

    return templates.TemplateResponse(
        "super_admin/push_settings.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/school-calendars", response_class=HTMLResponse)
async def school_calendars_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: per-jurisdiction academic years, terms, holidays.

    Seeds Zimbabwe 2026 on first visit so the super admin doesn't stare
    at an empty list. The seed is editable like any other row.
    """
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()

    from app.services import calendar_service

    created = await calendar_service.seed_zimbabwe_2026_if_missing(db)
    if created:
        await db.commit()

    calendars = await calendar_service.list_calendars(db)

    return templates.TemplateResponse(
        "super_admin/school_calendars.html",
        {
            "request": request,
            "user": user,
            "calendars": calendars,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/payment-gateways", response_class=HTMLResponse)
async def payment_gateways_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: configure the payment gateway for this instance."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()

    return templates.TemplateResponse(
        "super_admin/payment_gateways.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/whatsapp-settings", response_class=HTMLResponse)
async def whatsapp_settings_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: configure the WhatsApp bot for this instance +
    watch inbound messages arrive live."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()

    return templates.TemplateResponse(
        "super_admin/whatsapp_settings.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


async def _conversation_schools(db: AsyncSession) -> list[dict]:
    """Schools for the conversation picker, A-Z (deleted schools left out)."""
    from app.models import Tenant

    rows = (await db.execute(
        select(Tenant.id, Tenant.name, Tenant.slug)
        .where(Tenant.deleted_at.is_(None))
        .order_by(Tenant.name)
    )).all()
    # Labels must be unique for the type-to-find box: two schools with the
    # same name are told apart by their slug.
    seen: dict[str, int] = {}
    for r in rows:
        seen[r.name] = seen.get(r.name, 0) + 1
    return [
        {"id": str(r.id), "name": r.name,
         "label": f"{r.name} ({r.slug})" if seen[r.name] > 1 else r.name}
        for r in rows
    ]


async def _busiest_recent_school(db: AsyncSession) -> str | None:
    """The school with the latest WhatsApp message, so the page opens on
    something useful. Reads one row off each table's created_at order."""
    from app.models import WhatsAppInboundMessage as In, WhatsAppOutboundMessage as Out

    best = None
    for model in (In, Out):
        row = (await db.execute(
            select(model.tenant_id, model.created_at)
            .where(model.tenant_id.is_not(None))
            .order_by(model.created_at.desc())
            .limit(1)
        )).first()
        if row and (best is None or row.created_at > best.created_at):
            best = row
    return str(best.tenant_id) if best else None


@router.get("/whatsapp-conversations", response_class=HTMLResponse)
async def whatsapp_conversations_page(
    request: Request, tenant: str | None = None, db: AsyncSession = Depends(get_db),
):
    """Super admin: one school's WhatsApp conversations, grouped by phone.
    Always filtered by school so the page scales with the platform."""
    next_url = "/admin/whatsapp-conversations"
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url=f"/login?next={next_url}", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url=f"/login?next={next_url}", status_code=302)
    _require_super_admin()

    schools = await _conversation_schools(db)
    known = {s["id"] for s in schools} | {"none"}
    selected = tenant if tenant in known else None
    return templates.TemplateResponse(
        "super_admin/whatsapp_conversations.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
            "schools": schools,
            "selected_tenant": selected,
            # No school has WhatsApp traffic yet: open on unknown numbers.
            "default_tenant": selected or await _busiest_recent_school(db) or "none",
        },
    )


@router.get("/whatsapp-health", response_class=HTMLResponse)
async def whatsapp_health_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin: WhatsApp orchestrator health (design §13.3), read from
    the queue, part, attempt, receipt and turn tables."""
    from app.config import settings
    from app.services.wa_bot import health

    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/admin/whatsapp-health", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login?next=/admin/whatsapp-health", status_code=302)
    _require_super_admin()

    # Cross-school by design: the super admin's own RLS context sees every
    # school, so no bypass is needed here.
    snap = await health.snapshot(db)
    return templates.TemplateResponse(
        "super_admin/whatsapp_health.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
            "snap": snap,
            "alerts": health.evaluate(snap) if settings.wa_pipeline_v2 else [],
            "pipeline_on": settings.wa_pipeline_v2,
            "fmt_age": health.fmt_age,
            "reply_target_s": health.REPLY_TARGET_S,
        },
    )


@router.get("/whatsapp-conversations/{phone}", response_class=HTMLResponse)
async def whatsapp_conversation_thread_page(
    phone: str, request: Request, tenant: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Super admin: one phone's thread with one school."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()

    # No school picked (an old bookmark): back to the list, which asks.
    if not tenant:
        return RedirectResponse(url="/admin/whatsapp-conversations", status_code=302)

    return templates.TemplateResponse(
        "super_admin/whatsapp_conversation_thread.html",
        {
            "request": request,
            "user": user,
            "phone": phone,
            "tenant": tenant,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/ai-settings", response_class=HTMLResponse)
async def ai_settings_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: Anthropic API key + model for the AI-mode bot."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()

    return templates.TemplateResponse(
        "super_admin/ai_settings.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )


@router.get("/platform-settings", response_class=HTMLResponse)
async def platform_settings_page(request: Request, db: AsyncSession = Depends(get_db)):
    """Super admin page: platform-wide defaults inherited by new tenants."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = await _get_current_user(db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    _require_super_admin()

    return templates.TemplateResponse(
        "super_admin/platform_settings.html",
        {
            "request": request,
            "user": user,
            "current_language": get_current_language(),
            "permissions": PermissionChecker(user.role),
        },
    )
