"""Assessment phase 7: amendments after publication (version n+1, positions
re-versioned, parents keep the published copy meanwhile), audit of mark
changes after submission, readiness on the head dashboard, MIS on published
term reports, no daily_reports copy for series exams.
docs/assessment-reporting-design.md §6.3 / §6.4."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.exceptions import ForbiddenException, ValidationException
from app.models.assessment import SubjectSubmission
from app.models.audit import AuditLog
from app.models.report import DailyReport
from app.models.report_card import ReportCard, ReportCardVersion
from app.services.mis_service import get_mis_service
from app.services.report_card_service import get_report_card_service
from tests.test_services.test_access_scope import _user, as_user, world  # noqa: F401
from tests.test_services.test_assessment_phase4 import (  # noqa: F401
    _client,
    _exam_for,
    _series,
    _who,
    marking,
    school,
)
from tests.test_services.test_assessment_phase5 import _learner, _mark, ranked  # noqa: F401
from tests.test_services.test_assessment_phase6 import _board, _remark, _row, approved  # noqa: F401

svc = get_report_card_service()


async def _publish_class_a(db, school, ranked, approved):
    ids = await approved()
    with as_user(school["admin"]):
        await svc.publish(db, ranked["series"], class_id=school["class_a"].id, **_who(school["admin"]))
    await db.commit()
    return ids


async def _card(db, card_id) -> ReportCard:
    card = await db.get(ReportCard, card_id)
    await db.refresh(card)
    return card


class TestAmendments:
    async def test_amend_reopens_subject_and_republishes(self, db, school, ranked, approved):
        ids = await _publish_class_a(db, school, ranked, approved)
        admin, teacher = school["admin"], school["teacher"]
        with as_user(teacher), pytest.raises(ForbiddenException):
            await svc.amend(db, [ids["ann"]], reason="Typo", **_who(teacher))
        with as_user(admin), pytest.raises(ValidationException):
            await svc.amend(db, [ids["dan"]], reason="Not published", **_who(admin))
        with as_user(admin):
            out = await svc.amend(db, [ids["cat"]], reason="Maths mark typed wrong",
                                  subject_id=school["maths"], **_who(admin))
        await db.commit()
        assert out == {"amended": 1, "subjects_reopened": 1}
        cat = await _card(db, ids["cat"])
        assert cat.status == "IN_PROGRESS" and cat.version == 1 and cat.amendment_reason
        sub = (await db.execute(select(SubjectSubmission).where(
            SubjectSubmission.exam_id == ranked["exam_a"].id,
            SubjectSubmission.subject_id == school["maths"]))).scalar_one()
        await db.refresh(sub)
        assert sub.status == "RETURNED" and "Amendment" in sub.return_reason

        # Parents keep the published version meanwhile.
        pa_cat = await _parent_of(db, school, ranked["cat"])
        with as_user(pa_cat):
            seen = await svc.view(db, ids["cat"], **_who(pa_cat))
        assert seen["version"] == 1 and seen["totals"]["percentage"] == 75 and not seen["is_live"]

        # Cat's Maths 70 → 95: Cat moves above Ann. The change is audited.
        await _mark(db, school, ranked["exam_a"], school["maths"], {ranked["cat"]: 95})
        audit = (await db.execute(select(AuditLog).where(
            AuditLog.tenant_id == school["admin"].tenant_id, AuditLog.action == "academics.marks.update"))).scalars().all()
        assert audit and audit[-1].details["items"][0]["before"] == {"mark": "70"}
        assert audit[-1].details["items"][0]["after"] == {"mark": "95"}
        with as_user(admin):
            await marking.submit(db, exam_id=ranked["exam_a"].id, subject_id=school["maths"], **_who(admin))
        await db.commit()
        await _remark(db, teacher, ids["cat"], text="Corrected.")
        with as_user(teacher):
            await svc.submit_to_head(db, ranked["series"], school["class_a"].id, card_ids=[ids["cat"]],
                                     **_who(teacher))
        with as_user(admin):
            await svc.approve(db, [ids["cat"]], **_who(admin))
            out = await svc.publish(db, ranked["series"], card_ids=[ids["cat"]], **_who(admin))
        await db.commit()
        assert out["published"] == 1 and out["repositioned"] == 1   # Ann: joint 1st → 2nd
        cat = await _card(db, ids["cat"])
        assert cat.version == 2 and cat.amendment_reason is None
        assert cat.published_snapshot["positions"]["class"]["position"] == 1
        assert cat.published_snapshot["amendment"] == "Maths mark typed wrong"
        ann = await _card(db, ids["ann"])
        assert ann.version == 2 and ann.published_snapshot["positions"]["class"]["position"] == 2
        assert ann.published_snapshot["totals"]["percentage"] == 75          # nothing else changed
        reasons = (await db.execute(select(ReportCardVersion.version, ReportCardVersion.reason).where(
            ReportCardVersion.report_card_id == ann.id).order_by(ReportCardVersion.version))).all()
        assert [r[0] for r in reasons] == [1, 2] and "Positions" in reasons[1][1]
        with as_user(admin):
            history = await svc.versions(db, ids["cat"], **_who(admin))
        assert [v["version"] for v in history] == [1, 2]
        # The old version stays readable for staff, not for parents.
        with as_user(admin):
            v1 = await svc.view(db, ids["cat"], version=1, **_who(admin))
        assert v1["totals"]["percentage"] == 75
        assert (await db.execute(select(AuditLog).where(
            AuditLog.tenant_id == school["admin"].tenant_id, AuditLog.action == "academics.report_cards.amend"))).scalars().first()

    async def test_amend_without_subject_and_no_audit_before_submission(self, db, school, ranked, approved):
        # Marks typed before any submission are not audited.
        await _mark(db, school, ranked["exam_b"], school["maths"], {ranked["ben"]: 91})
        assert not (await db.execute(select(AuditLog).where(
            AuditLog.tenant_id == school["admin"].tenant_id, AuditLog.action == "academics.marks.update"))).scalars().all()
        ids = await _publish_class_a(db, school, ranked, approved)
        admin = school["admin"]
        with as_user(admin):
            out = await svc.amend(db, [ids["ann"]], reason="Head comment wording", **_who(admin))
        await db.commit()
        assert out["subjects_reopened"] == 0
        with as_user(admin):
            rows = await svc.progress(db, ranked["series"], **_who(admin))
        a = next(r for r in rows if r["class_id"] == str(school["class_a"].id))
        assert a["amending"] == 1 and a["ready"] == 1 and a["missing_marks"] == 0
        b = next(r for r in rows if r["class_id"] == str(school["class_b"].id))
        assert b["missing_marks"] == 0 and b["ready"] == 0       # class B: subjects not accepted


async def _parent_of(db, school, student_id):
    """Cat has no parent in the fixture: link parent_a (Ann's) to Cat too."""
    from app.models.student import ParentStudent
    import uuid

    pa = school["parent_a"]
    if not (await db.execute(select(ParentStudent).where(ParentStudent.parent_id == pa.id,
                                                          ParentStudent.student_id == student_id))).first():
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=pa.id, student_id=student_id,
                             relationship_type="PARENT", is_primary=False))
        await db.commit()
    return pa


class TestSeriesAndMis:
    async def test_series_exam_finalise_writes_no_daily_report(self, db, school, ranked):
        from app.services.exam_service import get_exam_service

        with as_user(school["admin"]):
            out = await get_exam_service().finalize_exam(db, ranked["exam_b"].id)
        await db.commit()
        assert out["series"] and out["reports_created"] == 0
        assert not (await db.execute(select(DailyReport).where(
            DailyReport.student_id == ranked["ben"]))).scalars().all()

    async def test_merit_list_reads_published_cards(self, db, school, ranked, approved):
        await _publish_class_a(db, school, ranked, approved)
        today = date.today()
        with as_user(school["admin"]):
            merit = await get_mis_service().merit_list(db, today - timedelta(days=1), today + timedelta(days=1),
                                                       scope="CLASS", class_id=school["class_a"].id)
        names = {r["student_id"]: r for r in merit["ranking"]}
        assert set(names) == {str(ranked["ann"]), str(ranked["cat"])}     # Dan's card not published
        assert names[str(ranked["ann"])]["mean_percentage"] == 75 and names[str(ranked["ann"])]["rank"] == 1


class TestApi:
    async def test_amend_and_versions_api(self, db, school, ranked, approved):
        ids = await _publish_class_a(db, school, ranked, approved)
        async with _client(school["teacher"]) as c:
            r = await c.post("/api/v1/report-cards/amend", json={"card_ids": [ids["ann"]], "reason": "x"})
            assert r.status_code == 403
            assert (await c.get(f"/api/v1/report-cards/{ids['ann']}/versions")).status_code == 200
        async with _client(school["admin"]) as c:
            r = await c.post("/api/v1/report-cards/amend", json={"card_ids": [ids["ann"]], "reason": "Spelling"})
            assert r.status_code == 200, r.text
            page = await c.get(f"/report-cards/{ids['ann']}")
            assert page.status_code == 200 and "Being amended" in page.text and "Version 1" in page.text
            assert (await c.get(f"/report-approval/{ranked['series'].id}")).status_code == 200
            assert (await c.get(f"/report-approval/{ranked['series'].id}/{school['class_a'].id}")).status_code == 200
        async with _client(school["parent_a"]) as c:
            page = await c.get(f"/report-cards/{ids['ann']}")
            assert page.status_code == 200 and "Being amended" not in page.text
            assert (await c.get(f"/api/v1/report-cards/{ids['ann']}/versions")).status_code == 403
