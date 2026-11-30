"""Load a child's term report cards for the trend (P-ACAD-05).

The maths lives in :mod:`app.services.report_summary` (pure). This module
does the reads, in a fixed number of queries whatever the number of
reports:

1. the child's FINALIZED REPORT_CARD reports with their template sections
   and class grading id (one query, viewer-scoped like every report read);
2. class subjects for the classes whose cards carry no totals snapshot
   (one query, skipped when every card has a snapshot or the classes'
   subjects were already loaded by the caller);
3. the tenant's grading systems (one query, skipped when no card has an
   ACADEMIC_GRADES section);
4. term labels (one calendar read for all years; skipped when the caller
   already resolved them).

Parents only see their own children's published cards: the query goes
through ``report_service._scope_reports_to_viewer``.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import report_summary as rs

logger = logging.getLogger(__name__)


def term_short(label) -> tuple[str, str]:
    """Two-line chart tick: ("T2", "2026") / ("Aug", "2026")."""
    if label is None:
        return ("", "")
    name = str(getattr(label, "name", "") or "")
    year = str(getattr(label, "year", "") or "")
    if getattr(label, "is_term", False) and name.lower().startswith("term "):
        return ("T" + name[5:].strip(), year)
    return (name[:3], year)


def _has_academic(sections) -> bool:
    return any(isinstance(s, dict) and s.get("type") == "ACADEMIC_GRADES" for s in sections or [])


def _needs_class_subjects(report_data, sections) -> bool:
    snap = (report_data or {}).get(rs.SNAPSHOT_KEY) or {}
    snap_sections = snap.get("sections") if isinstance(snap, dict) else None
    for s in sections or []:
        if isinstance(s, dict) and s.get("type") == "ACADEMIC_GRADES":
            if not isinstance(snap_sections, dict) or not snap_sections.get(str(s.get("id"))):
                return True
    return False


async def load_card_rows(db: AsyncSession, student_id: uuid.UUID) -> list[dict]:
    """The child's finalised term report cards (viewer-scoped)."""
    from app.models.report import DailyReport, ReportStatus, ReportTemplate
    from app.models.school_class import SchoolClass
    from app.services.report_service import _scope_reports_to_viewer
    from app.utils.tenant_context import get_tenant_id

    tid = get_tenant_id()
    q = (
        select(
            DailyReport.id, DailyReport.student_id, DailyReport.report_date,
            DailyReport.finalized_at, DailyReport.created_at, DailyReport.class_id,
            DailyReport.template_id, DailyReport.report_data,
            ReportTemplate.sections, ReportTemplate.grading_system_id,
            ReportTemplate.frequency, SchoolClass.grading_system_id.label("class_gs"),
        )
        .join(ReportTemplate, and_(
            ReportTemplate.id == DailyReport.template_id, ReportTemplate.tenant_id == tid,
        ))
        .outerjoin(SchoolClass, and_(
            SchoolClass.id == DailyReport.class_id, SchoolClass.tenant_id == tid,
        ))
        .where(
            DailyReport.tenant_id == tid,
            DailyReport.student_id == student_id,
            DailyReport.deleted_at.is_(None),
            DailyReport.status == ReportStatus.FINALIZED.value,
            ReportTemplate.report_type == "REPORT_CARD",
        )
    )
    q = _scope_reports_to_viewer(q)
    rows = (await db.execute(q)).all()
    return [
        {
            "id": r.id, "student_id": r.student_id, "report_date": r.report_date,
            "finalized_at": r.finalized_at, "created_at": r.created_at,
            "class_id": r.class_id, "template_id": r.template_id,
            "report_data": r.report_data or {}, "sections": r.sections or [],
            "template_gs": r.grading_system_id, "class_gs": r.class_gs,
            "report_type": "REPORT_CARD", "template_frequency": r.frequency,
        }
        for r in rows
    ]


async def _class_subject_rows(db: AsyncSession, class_ids: set) -> dict:
    """{class_id: [subject dict]} for several classes in one query, in
    the card's order (display_order, subject_id)."""
    if not class_ids:
        return {}
    from app.models.academic import ClassSubject, Subject
    from app.utils.tenant_context import get_tenant_id

    rows = (await db.execute(
        select(ClassSubject.class_id, Subject.id, Subject.name,
               ClassSubject.total_marks, Subject.default_total_marks)
        .join(Subject, Subject.id == ClassSubject.subject_id)
        .where(ClassSubject.class_id.in_(list(class_ids)),
               Subject.tenant_id == get_tenant_id())
        .order_by(ClassSubject.class_id, ClassSubject.display_order, ClassSubject.subject_id)
    )).all()
    out: dict = {cid: [] for cid in class_ids}
    for cid, sid, name, total, default in rows:
        out[cid].append({
            "id": str(sid), "name": name or "",
            "total_marks": total if total is not None else default, "source": "class",
        })
    return out


async def _grading_lookup(db: AsyncSession):
    """(by_id, default) over the tenant's grading systems, one query."""
    from app.models.academic import GradingSystem
    from app.utils.tenant_context import get_tenant_id

    rows = (await db.execute(
        select(GradingSystem.id, GradingSystem.grades, GradingSystem.is_default,
               GradingSystem.is_active)
        .where(GradingSystem.tenant_id == get_tenant_id(), GradingSystem.deleted_at.is_(None))
    )).all()
    by_id = {r.id: (r.grades or []) for r in rows}
    default = next((r.grades or [] for r in rows if r.is_default and r.is_active), None)
    return by_id, default


async def load_card_points(
    db: AsyncSession,
    student_id: uuid.UUID,
    *,
    tenant=None,
    rows: list[dict] | None = None,
    known_class_subjects: dict | None = None,
    term_info: dict | None = None,
) -> tuple[list[rs.CardPoint], dict]:
    """(cards, term_info) for every finalised term report card of the
    child. ``known_class_subjects`` ({class_id: rows}) and ``term_info``
    ({report_id: TermLabel}) let a page reuse what it already loaded."""
    from app.services.report_terms import term_label_info

    if rows is None:
        rows = await load_card_rows(db, student_id)
    academic = [r for r in rows if _has_academic(r["sections"])]
    if not academic:
        return [], term_info or {}

    class_rows = dict(known_class_subjects or {})
    missing = {
        r["class_id"] for r in academic
        if r["class_id"] and r["class_id"] not in class_rows
        and _needs_class_subjects(r["report_data"], r["sections"])
    }
    class_rows.update(await _class_subject_rows(db, missing))
    by_id, default = await _grading_lookup(db)

    labels = dict(term_info or {})
    if any(r["id"] not in labels for r in academic):
        labels.update(await term_label_info(db, rows, tenant))

    cards: list[rs.CardPoint] = []
    for r in academic:
        grades = (
            by_id.get(r["template_gs"]) if r["template_gs"] in by_id
            else by_id.get(r["class_gs"]) if r["class_gs"] in by_id
            else default
        )
        summaries = rs.summarise_academic(
            r["report_data"], r["sections"], class_rows.get(r["class_id"]) or [], grades,
        )
        label = labels.get(r["id"])
        if label is not None:
            key, title = str(label), label.title
        else:
            d = r["report_date"]
            key = title = d.strftime("%B %Y") if d else str(r["id"])
        cards.append(rs.card_point(
            r["id"], r["report_date"], r["finalized_at"], summaries,
            key, title, term_short(label), r["created_at"],
        ))
    return cards, labels


async def load_trend(db: AsyncSession, student_id: uuid.UUID, **kw: Any) -> rs.Trend | None:
    """The reports-list Progress card; None on any failure (additive)."""
    try:
        cards, _ = await load_card_points(db, student_id, **kw)
        return rs.build_trend(cards)
    except Exception:
        logger.exception("report trend: failed for student %s", student_id)
        return None
