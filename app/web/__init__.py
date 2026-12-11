"""Web router aggregator for HTML pages."""

from fastapi import APIRouter, Depends

from app.utils.permissions import require_feature
from app.web import (
    academic,
    accounting,
    announcements,
    attendance,
    auth,
    automations,
    billing,
    billing_reports,
    classes,
    dashboard,
    documents,
    events,
    exams,
    help as help_web,
    imports,
    invitations,
    marking,
    report_cards,
    knowledge,
    messages,
    mis,
    mobile_app,
    notifications,
    onboarding,
    parents,
    photos,
    reports,
    school_calendar,
    search,
    settings,
    students,
    subscription,
    super_admin,
    teachers,
    tenant_slug,
    timetable,
    unsubscribe,
    year_end,
)

web_router = APIRouter(include_in_schema=False)

# Core pages (always available)
web_router.include_router(auth.router)
web_router.include_router(mobile_app.router)  # /app/renew (404 unless MOBILE_APP_ENABLED)
web_router.include_router(dashboard.router)
web_router.include_router(students.router)
web_router.include_router(classes.router)
web_router.include_router(year_end.router)
web_router.include_router(announcements.router)
web_router.include_router(attendance.router)
web_router.include_router(reports.router)
web_router.include_router(onboarding.router)
web_router.include_router(automations.router)  # /settings/automations (before /settings/*)
web_router.include_router(settings.router)
web_router.include_router(imports.router)
web_router.include_router(invitations.router)
web_router.include_router(messages.router)
web_router.include_router(notifications.router)  # Inbox page + mark-read redirect
web_router.include_router(teachers.router)
web_router.include_router(parents.router)
web_router.include_router(subscription.router)
web_router.include_router(super_admin.router)
web_router.include_router(help_web.router)
web_router.include_router(events.router)  # School events + parent RSVPs — always available
web_router.include_router(school_calendar.router)  # /school-calendar: terms + holidays
web_router.include_router(unsubscribe.router)  # Public List-Unsubscribe handler (no auth)
web_router.include_router(search.router)  # Global search results page — role-scoped

# Plan-gated pages — redirect to /subscription?locked=X when feature is off
web_router.include_router(
    billing_reports.router,
    dependencies=[Depends(require_feature("billing"))],
)
web_router.include_router(
    billing.router,
    dependencies=[Depends(require_feature("billing"))],
)
web_router.include_router(
    photos.router,
    dependencies=[Depends(require_feature("photo_sharing"))],
)
web_router.include_router(
    documents.router,
    dependencies=[Depends(require_feature("document_sharing"))],
)
web_router.include_router(
    academic.router,
    dependencies=[Depends(require_feature("subject_management"))],
)
web_router.include_router(
    timetable.router,
    dependencies=[Depends(require_feature("timetable_management"))],
)
web_router.include_router(
    accounting.router,
    dependencies=[Depends(require_feature("accounting"))],
)
web_router.include_router(
    knowledge.router,
    dependencies=[Depends(require_feature("whatsapp_ai_enabled"))],
)
# MIS / Analytics — the web route checks the feature flag internally
# so it can show a clean "upgrade to see this" state rather than a
# plain 402.
web_router.include_router(mis.router)
# Exams — the page's own guard redirects to /subscription?locked=…
# when the feature's off, so we register unconditionally rather than
# wrapping with require_feature here.
web_router.include_router(exams.router)
web_router.include_router(marking.router)  # My marking + assessment series (not exam-gated)
web_router.include_router(report_cards.router)  # term report cards: class teacher, head, parents

# Must be registered LAST — /{slug} is a catch-all that matches any
# top-level path not claimed by another route. Keep it at the bottom.
web_router.include_router(tenant_slug.router)
