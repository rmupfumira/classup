"""API v1 router aggregator."""

from fastapi import APIRouter, Depends

from app.api.v1 import (
    academic,
    accounting,
    assessment,
    report_cards,
    admin,
    announcements,
    attendance,
    audit,
    auth,
    automations,
    billing,
    billing_reports,
    classes,
    documents,
    events,
    exams,
    files,
    grade_levels,
    imports,
    invitations,
    knowledge,
    messages,
    mis,
    mobile_app,
    notifications,
    payment_webhooks,
    photos,
    push,
    reports,
    school_calendar,
    search,
    staff_responsibilities,
    students,
    subscriptions,
    timetable,
    users,
    webhooks,
    websocket,
    whatsapp,
    whatsapp_link,
    year_end,
)
from app.utils.permissions import require_feature

api_router = APIRouter(tags=["API v1"])

# Core routers (always available)
api_router.include_router(announcements.router, prefix="/announcements", tags=["Announcements"])
api_router.include_router(auth.router, prefix="/auth", tags=["Authentication"])
api_router.include_router(year_end.router, prefix="/year-end", tags=["Year End"])
api_router.include_router(students.router, prefix="/students", tags=["Students"])
api_router.include_router(classes.router, prefix="/classes", tags=["Classes"])
api_router.include_router(attendance.router, prefix="/attendance", tags=["Attendance"])
api_router.include_router(files.router, prefix="/files", tags=["Files"])
api_router.include_router(reports.router, prefix="/reports", tags=["Reports"])
api_router.include_router(invitations.router, prefix="/invitations", tags=["Invitations"])
api_router.include_router(messages.router, prefix="/messages", tags=["Messages"])
api_router.include_router(notifications.router, prefix="/notifications", tags=["Notifications"])
api_router.include_router(webhooks.router, prefix="/webhooks", tags=["Webhooks"])
api_router.include_router(imports.router, prefix="/imports", tags=["Imports"])
api_router.include_router(grade_levels.router, prefix="/grade-levels", tags=["Grade Levels"])
api_router.include_router(users.router, prefix="/users", tags=["Users"])
api_router.include_router(subscriptions.router)
api_router.include_router(admin.router)
api_router.include_router(audit.router)
api_router.include_router(websocket.router)
api_router.include_router(whatsapp.router)  # Public webhook inside — individual /send endpoint gated below
api_router.include_router(whatsapp_link.router)  # Profile → WhatsApp → Connect (own user only)
api_router.include_router(push.router)  # Web Push — platform capability, not plan-gated
api_router.include_router(automations.router)  # calendar automations + runs (admins)
api_router.include_router(school_calendar.router)  # term dates + holidays (all roles)
api_router.include_router(staff_responsibilities.router)  # head / deputy head (admins)
api_router.include_router(assessment.router)  # assessment series + subject marking
api_router.include_router(report_cards.router)  # term report cards (class teacher, head, parents)
# Android/iOS app (404 unless MOBILE_APP_ENABLED).
api_router.include_router(mobile_app.router)
api_router.include_router(payment_webhooks.router)  # Public webhooks for payment providers
api_router.include_router(events.router)  # School events + parent RSVPs (email calendar invites work off-plan)
api_router.include_router(search.router, tags=["Search"])  # Global search — role-scoped

# Plan-gated routers — blocked (402) if the tenant's plan doesn't include the feature
api_router.include_router(
    billing_reports.router,
    prefix="/billing/reports",
    tags=["Billing"],
    dependencies=[Depends(require_feature("billing"))],
)
api_router.include_router(
    billing.router,
    prefix="/billing",
    tags=["Billing"],
    dependencies=[Depends(require_feature("billing"))],
)
api_router.include_router(
    documents.router,
    prefix="/documents",
    tags=["Documents"],
    dependencies=[Depends(require_feature("document_sharing"))],
)
api_router.include_router(
    photos.router,
    prefix="/photos",
    tags=["Photos"],
    dependencies=[Depends(require_feature("photo_sharing"))],
)
api_router.include_router(
    academic.router,
    prefix="/academic",
    tags=["Academic"],
    dependencies=[Depends(require_feature("subject_management"))],
)
api_router.include_router(
    timetable.router,
    prefix="/timetable",
    tags=["Timetable"],
    dependencies=[Depends(require_feature("timetable_management"))],
)
api_router.include_router(
    accounting.router,
    prefix="/accounting",
    tags=["Accounting"],
    dependencies=[Depends(require_feature("accounting"))],
)
# School knowledge articles for the WhatsApp AI assistant (prefix in module)
api_router.include_router(
    knowledge.router,
    dependencies=[Depends(require_feature("whatsapp_ai_enabled"))],
)
# MIS & Academic Analytics — Phase 1 Executive Dashboard. The
# endpoint uses its own require_feature("mis") so a tenant whose
# plan doesn't include analytics gets a 402 with a clear "MIS
# is on higher plans" message rather than a confusing 404.
api_router.include_router(mis.router)
# Exams — individual endpoints apply require_feature("exam_management")
# themselves so the clean 402 lands per-endpoint and the whole module
# doesn't 404 when the flag is off.
api_router.include_router(exams.router)
