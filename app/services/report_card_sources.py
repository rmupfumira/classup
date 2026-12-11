"""What a report card reads from the rest of ClassUp (design §6.1):
attendance for the term, fees owing / next term fees (D4), and the parent
notices on publication (in-app, email with the PDF, WhatsApp, webhook).

Every function here is best-effort for the card: callers never let a
failure here block a card or a publication.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assessment import AssessmentSeries
from app.models.report_card import ReportCard
from app.models.tenant import Tenant

logger = logging.getLogger(__name__)


async def _term(db, tenant: Tenant, year: int, number: int):
    from app.services.academic_calendar import year_calendar
    cal = await year_calendar(db, tenant, year)
    for t in (cal.terms if cal else ()):
        if t.number == number:
            return t
    return None


async def term_attendance(db: AsyncSession, tenant_id, student_id, series: AssessmentSeries) -> dict | None:
    """Present / late / absent / excused between the term's start and its
    end (or the card's term ending date, or today — whichever is first)."""
    from app.services.academic_terms import get_attendance_summary
    from app.utils.tenant_dates import tenant_today

    if not str(series.academic_year).isdigit():
        return None
    tenant = await db.get(Tenant, tenant_id)
    term = await _term(db, tenant, int(series.academic_year), int(series.term))
    if term is None:
        return None
    end = min(d for d in (term.end, series.term_ends_on, tenant_today(tenant)) if d)
    if end < term.start:
        return None
    summary = await get_attendance_summary(db, tenant_id, student_id, start=term.start, end=end)
    out = summary.to_dict()
    out.update({"from": term.start.isoformat(), "to": end.isoformat()})
    return out


async def _next_term_start(db, tenant: Tenant, series: AssessmentSeries) -> date | None:
    if not str(series.academic_year).isdigit():
        return None
    year, number = int(series.academic_year), int(series.term)
    nxt = await _term(db, tenant, year, number + 1)
    if nxt is None:
        nxt = await _term(db, tenant, year + 1, 1)
    return nxt.start if nxt else None


async def fees_for_card(db: AsyncSession, tenant_id, student_id, series: AssessmentSeries, *,
                        owing: bool, next_term: bool) -> dict | None:
    """D4 — parents only. Fees owing = the one balance rule
    (``billing_service._balances_for``) at publication; next term fees =
    the fee engine's charges for a period starting on the next term's first
    day. None when the school doesn't use billing."""
    from app.services.billing_service import BillingService
    from app.web._parent_context import balance_money, money

    tenant = await db.get(Tenant, tenant_id)
    settings = (tenant.settings if tenant else None) or {}
    if not (settings.get("features") or {}).get("billing"):
        return None
    currency = settings.get("billing_currency") or "USD"
    svc = BillingService()
    out: dict = {"currency": currency, "owing": None, "next_term": None}
    if owing:
        bal = (await svc._balances_for(db, [student_id], hide_drafts=True, tenant_id=tenant_id)).get(student_id)
        amount = Decimal(bal.balance) if bal is not None else Decimal(0)
        out["owing"] = float(amount)
        out["owing_label"] = balance_money(amount, currency)
    if next_term:
        start = await _next_term_start(db, tenant, series)
        if start is not None:
            charges = await svc.preview_charges(db, student_id, start)
            total = sum((Decimal(c.amount) + sum((Decimal(a.amount) for a in (c.adjustments or [])), Decimal(0))
                         for c in charges), Decimal(0))
            out["next_term"] = float(total)
            out["next_term_label"] = money(total, currency)
            out["next_term_starts"] = start.isoformat()
    if out["owing"] is None and out["next_term"] is None:
        return None
    return out


# ---------------------------------------------------------------------------
# Parent notices on publication
# ---------------------------------------------------------------------------

def _card_label(series: AssessmentSeries) -> str:
    return f"Term {series.term} {series.academic_year} report"


async def notify_parents_published(db: AsyncSession, card: ReportCard, series: AssessmentSeries) -> list:
    """In-app notices, written in the publishing transaction (push follows
    the committed row). Email / WhatsApp go out after commit
    (``send_published_notices``, background job ``report_card_published``)."""
    from app.models.parent_access import live_parent_ids
    from app.models.student import Student
    from app.services.notification_service import get_notification_service

    parents = await live_parent_ids(db, card.student_id)
    if not parents:
        return []
    stu = await db.get(Student, card.student_id)
    name = f"{stu.first_name} {stu.last_name}".strip() if stu else "your child"
    updated = (card.version or 1) > 1
    await get_notification_service().create_bulk_notifications(
        db, user_ids=parents,
        title=f"{'Updated report' if updated else 'New report'}: {name}",
        body=f"{name}'s {_card_label(series)} {'has been updated' if updated else 'is ready'}.",
        notification_type="REPORT_FINALIZED", reference_type="report_card", reference_id=card.id,
        student_id=card.student_id, commit=False,
    )
    return parents


async def send_published_notices(card_id: str, tenant_id: str, version: int) -> dict:
    """Email (with the PDF) + WhatsApp to each parent, and the
    ``report.finalized`` webhook, for one published card version. Runs
    after commit (job). Skips if the card moved on (another version)."""
    from app.database import async_session_factory
    from app.models.parent_access import live_parent_ids
    from app.models.student import Student
    from app.models.user import User
    from app.services import parent_notifier, report_card_pdf
    from app.services.email_service import get_email_service
    from app.services.pdf_share import audit_emailed_pdf
    from app.utils.rls import tenant_scope
    from app.config import get_settings

    tid = uuid.UUID(str(tenant_id))
    sent = {"emails": 0, "whatsapp": 0}
    with tenant_scope(tid):
        async with async_session_factory() as db:
            card = (await db.execute(select(ReportCard).where(
                ReportCard.id == uuid.UUID(str(card_id)), ReportCard.tenant_id == tid))).scalar_one_or_none()
            if card is None or card.status != "PUBLISHED" or card.version != int(version):
                return {"skipped": True}
            series = await db.get(AssessmentSeries, card.series_id)
            tenant = await db.get(Tenant, tid)
            stu = await db.get(Student, card.student_id)
            name = f"{stu.first_name} {stu.last_name}".strip() if stu else ""
            settings = get_settings()
            url = f"{settings.app_base_url}/report-cards/{card.id}"
            label = _card_label(series)
            attachments = None
            try:
                snap = card.published_snapshot or {}
                attachments = [{"filename": report_card_pdf.filename(snap),
                                "content": await report_card_pdf.render(snap, include_fees=True)}]
            except Exception:
                logger.exception("report card PDF failed for %s", card.id)
            emailed = []
            for pid in await live_parent_ids(db, card.student_id):
                parent = await db.get(User, pid)
                if parent is None or not parent.is_active:
                    continue
                try:
                    mid = await get_email_service().send_report_ready(
                        to=parent.email, parent_name=parent.first_name, student_name=name,
                        report_type=label, report_date=(card.published_at or date.today()).strftime("%d %B %Y"),
                        view_url=url, tenant_name=tenant.name if tenant else settings.app_name,
                        attachments=attachments)
                    if mid is not None:
                        sent["emails"] += 1
                        if attachments:
                            emailed.append(parent.id)
                except Exception:
                    logger.exception("report card email failed (card %s)", card.id)
                try:
                    if await parent_notifier.notify_report_ready(db, parent, report_type=label,
                                                                 student_name=name, url=url):
                        sent["whatsapp"] += 1
                except Exception:
                    logger.exception("report card WhatsApp failed (card %s)", card.id)
            if attachments:
                await audit_emailed_pdf(db, document_type="report_card", document_id=card.id,
                                        student_id=card.student_id, recipient_ids=emailed,
                                        filename=attachments[0]["filename"])
            try:
                from app.services.webhook_service import WebhookService
                await WebhookService().dispatch_event(db, tid, "report.finalized", {
                    "report_card_id": str(card.id), "student_id": str(card.student_id),
                    "series_id": str(card.series_id), "version": card.version,
                })
            except Exception:
                logger.exception("report.finalized webhook failed (card %s)", card.id)
            await db.commit()
    return sent
