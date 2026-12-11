"""Settings web routes."""

import uuid
from datetime import date, datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.terminology import DEFAULT_TERMS, EDITABLE_TERMS, clean_terms
from app.database import get_db
from app.models import Tenant
from app.services.auth_service import get_auth_service
from app.services.grade_level_service import get_grade_level_service
from app.templates_config import templates
from app.utils.tenant_context import (
    get_current_user_id_or_none,
    get_current_user_role,
    get_tenant_id,
)
from app.utils.current_tenant import current_tenant

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("", response_class=HTMLResponse)
async def settings_index(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Settings overview - redirects to general settings."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    return RedirectResponse(url="/settings/general", status_code=302)


@router.get("/general", response_class=HTMLResponse)
async def settings_general(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """General settings page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    tenant = await current_tenant(request, db)

    from sqlalchemy import select as _select

    from app.models.user import User as _User
    from app.services import staff_responsibility_service as _resp

    leadership = [_resp.to_dict(r) for r in await _resp.list_live(db)]
    staff = (await db.execute(
        _select(_User).where(
            _User.tenant_id == get_tenant_id(),
            _User.role.in_(_resp.STAFF_ROLES),
            _User.is_active.is_(True),
            _User.deleted_at.is_(None),
        ).order_by(_User.last_name, _User.first_name)
    )).scalars().all()

    return templates.TemplateResponse(
        "settings/general.html",
        {
            "request": request,
            "user": current_user,
            "tenant": tenant,
            "active_tab": "general",
            "leadership": leadership,
            "staff": staff,
        },
    )


@router.post("/general", response_class=HTMLResponse)
async def settings_general_save(
    request: Request,
    name: str = Form(...),
    email: str = Form(""),
    phone: str = Form(""),
    address: str = Form(""),
    timezone: str = Form("Africa/Johannesburg"),
    language: str = Form("en"),
    school_type: str = Form("DAY"),
    # Checkboxes don't post when unticked, so the default `False`
    # means "admin unticked it" which is what we want.
    subject_teacher_enabled: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Save general settings."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    tenant_id = get_tenant_id()
    tenant = await db.get(Tenant, tenant_id)

    if tenant:
        tenant.name = name
        tenant.email = email
        tenant.phone = phone
        tenant.address = address

        settings = tenant.settings or {}
        settings["timezone"] = timezone
        # Afrikaans only for South African schools; others get English.
        from app.services.jurisdiction_service import restrict_language, tenant_languages
        settings["language"] = restrict_language(language, await tenant_languages(db, tenant))
        # Normalise school_type to the valid enum values; anything
        # else falls back to DAY (the safe default).
        if school_type.upper() in ("DAY", "BOARDING", "WEEKLY_BOARDING", "MIXED"):
            settings["school_type"] = school_type.upper()
        else:
            settings["school_type"] = "DAY"
        settings["subject_teacher_enabled"] = bool(subject_teacher_enabled)
        tenant.settings = settings

        await db.commit()

    return RedirectResponse(url="/settings/general?saved=1", status_code=302)


@router.get("/features", response_class=HTMLResponse)
async def settings_features(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Features settings page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    tenant_id = get_tenant_id()
    tenant = await current_tenant(request, db)

    features = (tenant.settings or {}).get("features", {})

    # Check if tenant has a subscription with plan-defined features
    plan_features = {}
    try:
        from app.services.subscription_service import get_subscription_service
        sub_service = get_subscription_service()
        sub = await sub_service.get_tenant_subscription(db, tenant_id)
        if sub and sub.plan and sub.plan.features:
            plan_features = sub.plan.features
    except Exception:
        pass

    return templates.TemplateResponse(
        "settings/features.html",
        {
            "request": request,
            "user": current_user,
            "tenant": tenant,
            "features": features,
            "plan_features": plan_features,
            "active_tab": "features",
        },
    )


@router.post("/features", response_class=HTMLResponse)
async def settings_features_save(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Save features settings."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    tenant_id = get_tenant_id()
    tenant = await db.get(Tenant, tenant_id)

    if tenant:
        form_data = await request.form()

        settings = tenant.settings or {}
        features = settings.get("features", {})

        # List of all toggleable features
        all_features = [
            "attendance_tracking",
            "messaging",
            "photo_sharing",
            "document_sharing",
            "daily_reports",
            "parent_communication",
            "nap_tracking",
            "bathroom_tracking",
            "fluid_tracking",
            "meal_tracking",
            "diaper_tracking",
            "homework_tracking",
            "grade_tracking",
            "behavior_tracking",
            "timetable_management",
            "subject_management",
            "exam_management",
            "disciplinary_records",
            "whatsapp_enabled",
            "whatsapp_ai_enabled",
            "billing",
            "accounting",
        ]

        # Opt-in features: plan gates availability (must be True to allow the
        # tenant to turn it on), but the tenant chooses whether to actually
        # enable — plan True does NOT auto-enable them. Shared with the
        # super admin tenant-features endpoint via whatsapp_bot.OPTIN_FEATURES.
        from app.services.whatsapp_bot import OPTIN_FEATURES as optin_features

        # Check plan-locked features
        plan_features = {}
        try:
            from app.services.subscription_service import get_subscription_service
            sub_service = get_subscription_service()
            sub = await sub_service.get_tenant_subscription(db, tenant_id)
            if sub and sub.plan and sub.plan.features:
                plan_features = sub.plan.features
        except Exception:
            pass

        for feature in all_features:
            form_checked = f"feature_{feature}" in form_data
            if feature in optin_features:
                # Plan-gated opt-in: allowed only if the plan permits it,
                # and only then does the tenant's form choice take effect.
                if plan_features.get(feature, False):
                    features[feature] = form_checked
                else:
                    features[feature] = False
            elif feature in plan_features:
                # Plan controls this feature — enforce plan value.
                features[feature] = plan_features[feature]
            else:
                features[feature] = form_checked

        settings["features"] = features
        tenant.settings = settings
        await db.commit()

    return RedirectResponse(url="/settings/features?saved=1", status_code=302)


@router.get("/terminology", response_class=HTMLResponse)
async def settings_terminology(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Terminology settings page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    tenant = await current_tenant(request, db)

    terminology = (tenant.settings or {}).get("terminology", {})

    return templates.TemplateResponse(
        "settings/terminology.html",
        {
            "request": request,
            "user": current_user,
            "tenant": tenant,
            "terminology": terminology,
            "editable_terms": EDITABLE_TERMS,
            "defaults": DEFAULT_TERMS,
            "active_tab": "terminology",
        },
    )


@router.post("/terminology", response_class=HTMLResponse)
async def settings_terminology_save(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Save the school's own words (blank = the default)."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    form = await request.form()
    # Old forms posted the class word as "class_term".
    data = {k: str(v) for k, v in form.items()}
    if "class_term" in data and "class" not in data:
        data["class"] = data.pop("class_term")

    tenant = await db.get(Tenant, get_tenant_id())
    if tenant:
        settings = dict(tenant.settings or {})
        settings["terminology"] = clean_terms(data)
        tenant.settings = settings
        await db.commit()

    return RedirectResponse(url="/settings/terminology?saved=1", status_code=302)


@router.get("/audit", response_class=HTMLResponse)
async def settings_audit(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Tenant-scoped audit log viewer.

    Shows every recorded action on this school's data — who signed in,
    who created invoices, who recorded or deleted payments, who changed
    settings. Useful for the admin to answer "did someone touch X?".
    Scoping is enforced server-side in /api/v1/audit/events.
    """
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/settings/audit", status_code=302)
    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    user = await auth_service.get_current_user(db, user_id)
    tenant_id = get_tenant_id()
    tenant = await current_tenant(request, db) if tenant_id else None

    from app.services.finance_audit import page_words as finance_audit_words
    from app.utils.tenant_context import get_current_language
    return templates.TemplateResponse(
        "settings/audit.html",
        {
            "request": request,
            "user": user,
            "tenant": tenant,
            "current_language": get_current_language(),
            # School-language labels for the before / after of money changes.
            "audit_words": finance_audit_words(),
        },
    )


@router.get("/webhooks", response_class=HTMLResponse)
async def settings_webhooks(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Webhooks settings page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    from app.services.webhook_service import get_webhook_service

    service = get_webhook_service()
    endpoints = await service.list_endpoints(db)

    return templates.TemplateResponse(
        "settings/webhooks.html",
        {
            "request": request,
            "user": current_user,
            "endpoints": endpoints,
            "active_tab": "webhooks",
        },
    )


# === Billing ===


def _reminders_on(tenant) -> bool:
    from app.services.billing_reminder_service import get_policy

    return bool(get_policy(tenant)["enabled"])


@router.get("/billing", response_class=HTMLResponse)
async def settings_billing(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Billing settings page."""
    return await _billing_page(request, db)


async def _billing_page(request: Request, db: AsyncSession,
                        schedule_error: str | None = None,
                        schedule_form: dict | None = None):
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    tenant = await current_tenant(request, db)

    # Pull the full currency list from jurisdiction_service — same source
    # as super admin's tenant edit page — so a tenant on a KE/NG/GH
    # instance can pick their real local currency, not just the seven
    # that used to be hardcoded here.
    from app.services import jurisdiction_service
    currencies = jurisdiction_service.list_currencies()

    return templates.TemplateResponse(
        "settings/billing.html",
        {
            "request": request,
            "user": current_user,
            "tenant": tenant,
            "currencies": currencies,
            "billing_currency": await jurisdiction_service.billing_currency_code(db, tenant),
            "reminders_on": _reminders_on(tenant),
            "allocation_policy": _allocation_policy(tenant),
            "plan_broken_after_days": _plan_broken_after_days(tenant),
            "active_tab": "billing",
            **_schedule_context(tenant, schedule_error, schedule_form),
        },
        status_code=422 if schedule_error else 200,
    )


def _allocation_policy(tenant) -> str:
    from app.services.billing_credit_service import allocation_policy

    return allocation_policy(tenant)


def _schedule_context(tenant, error: str | None = None, form: dict | None = None) -> dict:
    """The "Send invoices automatically" card (billing_schedule)."""
    from app.services import billing_schedule

    last = billing_schedule.get_last_run(tenant)
    # "March 2027", or "March 2027 and April 2027" when one run billed two.
    last_months = None
    if last and last.get("period"):
        labels = []
        for period in last.get("months") or [last["period"]]:
            ym = billing_schedule._parse_period(period)
            if ym:
                labels.append(date(ym[0], ym[1], 1).strftime("%B %Y"))
        last_months = " and ".join(labels) or None
    last_ran = None
    if last and last.get("ran_at"):
        try:
            last_ran = datetime.fromisoformat(last["ran_at"]).astimezone(
                billing_schedule.school_tz(tenant))
        except ValueError:
            last_ran = None
    return {
        "schedule": {**billing_schedule.get_schedule(tenant), **(form or {})},
        "schedule_last_run": last,
        "schedule_last_months": last_months,
        "schedule_last_ran": last_ran,
        "schedule_error": error,
    }


@router.post("/billing/schedule", response_class=HTMLResponse)
async def settings_billing_schedule_save(
    request: Request,
    schedule_enabled: str | None = Form(None),
    schedule_day_of_month: str = Form("1"),
    schedule_send_hour: str = Form("7"),
    schedule_action: str = Form("draft"),
    schedule_due_in_days: str = Form("7"),
    schedule_bill_for: str = Form("this_month"),
    db: AsyncSession = Depends(get_db),
):
    """Save the automatic invoicing schedule (its own form and card)."""
    from app.exceptions import ValidationException
    from app.services import billing_schedule

    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    if get_current_user_role() not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    tenant = await db.get(Tenant, get_tenant_id())
    if tenant is None:
        return RedirectResponse(url="/settings/billing", status_code=302)
    try:
        cleaned = billing_schedule.clean_schedule(
            enabled=schedule_enabled is not None, day_of_month=schedule_day_of_month,
            send_hour=schedule_send_hour, action=schedule_action,
            due_in_days=schedule_due_in_days, bill_for=schedule_bill_for,
        )
    except ValidationException as exc:
        form = {"enabled": schedule_enabled is not None, "day_of_month": schedule_day_of_month,
                "send_hour": schedule_send_hour, "action": schedule_action,
                "due_in_days": schedule_due_in_days, "bill_for": schedule_bill_for}
        return await _billing_page(request, db, schedule_error=exc.errors[0]["message"],
                                   schedule_form=form)
    from app.services import finance_audit

    audit_keys = ("enabled", "day_of_month", "send_hour", "action", "due_in_days", "bill_for")
    before = {k: billing_schedule.get_schedule(tenant).get(k) for k in audit_keys}
    billing_schedule.save_schedule(tenant, cleaned, user_id)
    await finance_audit.record(
        db, "billing.settings.schedule", resource_type="tenant_settings", resource_id=tenant.id,
        summary="Automatic invoicing " + ("changed" if cleaned.get("enabled") else "switched off"),
        before=before, after={k: cleaned.get(k) for k in audit_keys},
    )
    await db.commit()
    return RedirectResponse(url="/settings/billing?saved=1#invoice-schedule", status_code=302)


def _plan_broken_after_days(tenant) -> int:
    """Days an instalment may be overdue before a payment arrangement is broken."""
    from app.services import billing_plan_service
    return billing_plan_service.broken_after_days(tenant)


@router.post("/billing", response_class=HTMLResponse)
async def settings_billing_save(
    request: Request,
    billing_currency: str = Form("USD"),
    billing_banking_details: str = Form(""),
    billing_payment_instructions: str = Form(""),
    billing_teacher_fee_status: str | None = Form(None),
    billing_prorate_new_enrolments: str | None = Form(None),
    billing_allocation_policy: str = Form("oldest_first"),
    billing_plan_broken_after_days: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Save billing settings."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    tenant_id = get_tenant_id()
    tenant = await db.get(Tenant, tenant_id)

    if tenant:
        from app.services import billing_credit_service, billing_plan_service, finance_audit

        def _billing_words(t) -> dict:
            s = t.settings or {}
            b = s.get("billing") if isinstance(s.get("billing"), dict) else {}
            return {
                "billing_currency": s.get("billing_currency"),
                "billing_banking_details": s.get("billing_banking_details"),
                "billing_payment_instructions": s.get("billing_payment_instructions"),
                "teacher_fee_status": bool(b.get("teacher_fee_status")),
                "prorate_new_enrolments": bool(b.get("prorate_new_enrolments")),
                "allocation_policy": billing_credit_service.allocation_policy(t),
                "broken_after_days": billing_plan_service.broken_after_days(t),
            }

        before = _billing_words(tenant)
        settings = dict(tenant.settings or {})
        settings["billing_currency"] = billing_currency
        settings["billing_banking_details"] = billing_banking_details
        settings["billing_payment_instructions"] = billing_payment_instructions
        # Payment reminders are saved on their own page (/settings/payment-reminders).
        # Teachers see a three-word fee status on a learner's page (never
        # amounts). Off unless the school switches it on.
        billing_opts = dict(settings.get("billing") or {})
        billing_opts["teacher_fee_status"] = billing_teacher_fee_status is not None
        # New learners joining mid-month/term pay only from their start date.
        billing_opts["prorate_new_enrolments"] = billing_prorate_new_enrolments is not None
        # How a payment is matched to invoices (billing_credit_service).
        billing_opts["allocation_policy"] = (
            billing_allocation_policy if billing_allocation_policy in ("oldest_first", "manual")
            else "oldest_first")
        # Payment arrangements: days an instalment may be overdue before the
        # arrangement counts as broken (1-60). Out of range keeps the old value.
        if billing_plan_broken_after_days not in (None, ""):
            from app.exceptions import ValidationException
            from app.services import billing_plan_service
            try:
                days = billing_plan_service.validate_broken_after_days(
                    billing_plan_broken_after_days)
            except ValidationException:
                days = None
            if days is not None:
                plans = dict(billing_opts.get("payment_plans") or {})
                plans["broken_after_days"] = days
                billing_opts["payment_plans"] = plans
        settings["billing"] = billing_opts
        tenant.settings = settings
        await finance_audit.record(
            db, "billing.settings.general", resource_type="tenant_settings",
            resource_id=tenant.id, summary="Billing settings saved",
            before=before, after=_billing_words(tenant),
        )

        await db.commit()

    return RedirectResponse(url="/settings/billing?saved=1", status_code=302)


# === Messages to parents (school-editable fee emails) ===


def _one_newline(value) -> str:
    """Form text, trimmed, with browser CRLF line ends made plain LF."""
    return "\n".join(str(value or "").splitlines()).strip()


def _fee_messages_context(tenant, values: dict[str, dict[str, str]] | None = None) -> dict:
    """What the page shows: each message's current text (or what was just
    posted), its default, and a preview with sample values."""
    from app.services import fee_messages

    sample = dict(fee_messages.SAMPLE_VALUES)
    if tenant is not None and getattr(tenant, "name", None):
        sample["school_name"] = tenant.name
    items = []
    for key, title, when in fee_messages.TEMPLATE_KEYS:
        current = fee_messages.template_for(tenant, key)
        if values and key in values:
            current = {**current, **values[key]}
        subject = fee_messages.fill(current["subject"], sample)
        body = fee_messages.fill(current["body"], sample)
        items.append({
            "key": key, "title": title, "when": when,
            "subject": current["subject"], "body": current["body"],
            "default": fee_messages.DEFAULT_TEMPLATES[key],
            "preview_subject": " ".join(subject.split()),
            "preview_body": body,
            "unknown": fee_messages.unknown_placeholders(current["subject"] + " " + current["body"]),
        })
    return {
        "messages": items,
        "variables": fee_messages.VARIABLES,
        "sample_values": sample,
        "max_subject": fee_messages.MAX_SUBJECT_LENGTH,
        "max_body": fee_messages.MAX_BODY_LENGTH,
        "active_tab": "fee_messages",
    }


@router.get("/fee-messages", response_class=HTMLResponse)
async def settings_fee_messages(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Messages to parents: the school's wording for fee emails."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/settings/fee-messages", status_code=302)
    if get_current_user_role() not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    current_user = await get_auth_service().get_current_user(db, user_id)
    tenant = await current_tenant(request, db)
    return templates.TemplateResponse(
        "settings/fee_messages.html",
        {"request": request, "user": current_user, "tenant": tenant, "errors": {},
         **_fee_messages_context(tenant)},
    )


@router.post("/fee-messages", response_class=HTMLResponse)
async def settings_fee_messages_save(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Save the school's wording. Text equal to the default (or blank) is
    not stored, so later improvements to the defaults reach the school."""
    from app.services import fee_messages

    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/settings/fee-messages", status_code=302)
    if get_current_user_role() not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    form = await request.form()
    posted: dict[str, dict[str, str]] = {}
    errors: dict[str, list[str]] = {}
    for key, _title, _when in fee_messages.TEMPLATE_KEYS:
        default = fee_messages.DEFAULT_TEMPLATES[key]
        subject = _one_newline(form.get(f"subject_{key}"))
        body = _one_newline(form.get(f"body_{key}"))
        subject = subject or default["subject"]
        body = body or default["body"]
        posted[key] = {"subject": subject, "body": body}
        problems = fee_messages.validate(subject, body)
        if problems:
            errors[key] = problems

    tenant = await db.get(Tenant, get_tenant_id())
    if errors or tenant is None:
        current_user = await get_auth_service().get_current_user(db, user_id)
        return templates.TemplateResponse(
            "settings/fee_messages.html",
            {"request": request, "user": current_user, "tenant": tenant, "errors": errors,
             **_fee_messages_context(tenant, posted)},
            status_code=422,
        )

    saved: dict[str, dict[str, str]] = {}
    for key, text in posted.items():
        default = fee_messages.DEFAULT_TEMPLATES[key]
        changed = {f: text[f] for f in ("subject", "body") if text[f] != default[f]}
        if changed:
            saved[key] = changed
    from app.services import finance_audit

    def _words(templates_: dict) -> dict:
        out = {}
        for key, _title, _when in fee_messages.TEMPLATE_KEYS:
            text = {**fee_messages.DEFAULT_TEMPLATES[key], **(templates_.get(key) or {})}
            out[f"{key}.subject"] = text["subject"]
            out[f"{key}.body"] = text["body"]
        return out

    old_templates = ((tenant.settings or {}).get("billing") or {}).get("message_templates") or {}
    settings = dict(tenant.settings or {})
    billing = dict(settings.get("billing") or {})
    billing["message_templates"] = saved
    settings["billing"] = billing
    tenant.settings = settings
    await finance_audit.record(
        db, "billing.settings.fee_messages", resource_type="tenant_settings",
        resource_id=tenant.id, summary="Fee messages to parents saved",
        before=_words(old_templates if isinstance(old_templates, dict) else {}),
        after=_words(saved),
    )
    await db.commit()
    return RedirectResponse(url="/settings/fee-messages?saved=1", status_code=302)


# === Payment reminders (schedule; saved through PUT /api/v1/billing/reminder-policy) ===


@router.get("/payment-reminders", response_class=HTMLResponse)
async def settings_payment_reminders(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """When parents are reminded about unpaid fees, and how."""
    from app.services import billing_reminder_service as reminders

    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/settings/payment-reminders", status_code=302)
    if get_current_user_role() not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    current_user = await get_auth_service().get_current_user(db, user_id)
    tenant = await current_tenant(request, db)
    policy = reminders.get_policy(tenant)
    return templates.TemplateResponse(
        "settings/payment_reminders.html",
        {
            "request": request, "user": current_user, "tenant": tenant,
            "policy": policy,
            "steps": [{**s, "label": reminders.describe_step(s["offset_days"])} for s in policy["steps"]],
            "send_hours": reminders.SEND_HOURS,
            "channel_labels": reminders.CHANNEL_LABELS,
            "min_offset": reminders.MIN_OFFSET, "max_offset": reminders.MAX_OFFSET,
            "max_steps": reminders.MAX_STEPS,
            "school_timezone": (tenant.settings or {}).get("timezone") if tenant else None,
            "active_tab": "payment_reminders",
        },
    )


# === Grade Levels ===


@router.get("/academic/terms", response_class=HTMLResponse)
async def settings_academic_terms(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Academic terms settings page.

    Lets admins add / edit / delete academic terms. Terms live in
    ``tenant.settings.academic_terms`` and feed the report-card
    autopopulate flow (owner directive 2026-10-06).
    """
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/settings/academic/terms", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    return templates.TemplateResponse(
        "settings/academic/terms.html",
        {
            "request": request,
            "user": current_user,
            "active_tab": "academic_terms",
        },
    )


@router.get("/grade-levels", response_class=HTMLResponse)
async def settings_grade_levels(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Grade levels settings page."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    grade_level_service = get_grade_level_service()
    grade_levels, _ = await grade_level_service.get_grade_levels(db, is_active=None)

    return templates.TemplateResponse(
        "settings/grade_levels/list.html",
        {
            "request": request,
            "user": current_user,
            "grade_levels": grade_levels,
            "active_tab": "grade_levels",
        },
    )


@router.get("/grade-levels/create", response_class=HTMLResponse)
async def settings_grade_level_create(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Grade level create form."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    return templates.TemplateResponse(
        "settings/grade_levels/form.html",
        {
            "request": request,
            "user": current_user,
            "grade_level": None,
        },
    )


@router.get("/grade-levels/{grade_level_id}/edit", response_class=HTMLResponse)
async def settings_grade_level_edit(
    request: Request,
    grade_level_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Grade level edit form."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    role = get_current_user_role()
    if role not in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return RedirectResponse(url="/dashboard", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    grade_level_service = get_grade_level_service()
    grade_level = await grade_level_service.get_grade_level(db, grade_level_id)

    if not grade_level:
        return RedirectResponse(url="/settings/grade-levels", status_code=302)

    return templates.TemplateResponse(
        "settings/grade_levels/form.html",
        {
            "request": request,
            "user": current_user,
            "grade_level": grade_level,
        },
    )


# ============================================================================
# Notifications (per-user push preferences)
# ============================================================================

@router.get("/notifications", response_class=HTMLResponse)
async def settings_notifications(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Push notification settings page — open to any authenticated user.

    All roles (admin, teacher, parent) have devices and may want push, so
    this isn't restricted to admins. The state-machine UI handles the
    per-device subscription flow client-side.
    """
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)

    auth_service = get_auth_service()
    current_user = await auth_service.get_current_user(db, user_id)

    return templates.TemplateResponse(
        "settings/notifications.html",
        {
            "request": request,
            "user": current_user,
            "active_tab": "notifications",
        },
    )


# ============================================================================
# Year end (what happens to students and teachers when the year ends)
# ============================================================================

@router.get("/year-end", response_class=HTMLResponse)
async def settings_year_end(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Year-end settings. Saved through PUT /api/v1/year-end/settings."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/settings/year-end", status_code=302)

    if get_current_user_role() != "SCHOOL_ADMIN":
        return RedirectResponse(url="/dashboard", status_code=302)

    from app.services.year_end_service import get_year_end_service

    svc = get_year_end_service()
    current_user = await get_auth_service().get_current_user(db, user_id)
    return templates.TemplateResponse(
        "settings/year_end.html",
        {
            "request": request,
            "user": current_user,
            "settings": await svc.get_settings(db),
            "next_run": await svc.next_run(db),
            "active_tab": "year_end",
        },
    )


# ============================================================================
# Messaging (Contact the school). Saved through PUT /api/v1/messages/contact-settings
# ============================================================================

@router.get("/messaging", response_class=HTMLResponse)
async def settings_messaging(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Office team, office hours, what parents are told, link-only replies."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        return RedirectResponse(url="/login?next=/settings/messaging", status_code=302)
    if get_current_user_role() != "SCHOOL_ADMIN":
        return RedirectResponse(url="/dashboard", status_code=302)

    from sqlalchemy import select

    from app.api.v1.messages import _settings_payload
    from app.models import User

    tenant = await current_tenant(request, db)
    staff = (await db.execute(
        select(User).where(
            User.tenant_id == tenant.id,
            User.is_active.is_(True),
            User.deleted_at.is_(None),
            User.role.in_(("SCHOOL_ADMIN", "TEACHER")),
        ).order_by(User.role.asc(), User.first_name, User.last_name)
    )).scalars().all()
    current_user = await get_auth_service().get_current_user(db, user_id)
    return templates.TemplateResponse(
        "settings/messaging.html",
        {
            "request": request,
            "user": current_user,
            "tenant": tenant,
            "staff": staff,
            "cfg": _settings_payload(tenant),
            "active_tab": "messaging",
        },
    )
