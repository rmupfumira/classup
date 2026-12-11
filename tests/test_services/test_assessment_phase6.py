"""Assessment phase 6: term report cards — class teacher board, head
approval, publication (frozen snapshot + version), parent view, PDF and
notices. docs/assessment-reporting-design.md §6–§8, D2 / D4."""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from app.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.models.notification import Notification
from app.models.report_card import ReportCard, ReportCardVersion
from app.services import report_card_pdf
from app.services import staff_responsibility_service as resp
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

svc = get_report_card_service()


async def _accept_all(db, school, exam, absent=()):
    """Every subject submitted (accepted on submission, D5). A subject
    needs a mark, Absent or Exempt for every learner first."""
    admin = school["admin"]
    for sid in absent:
        await _mark(db, school, exam, school["english"], {sid: "A"})
    with as_user(admin):
        for subject in (school["maths"], school["english"]):
            await marking.submit(db, exam_id=exam.id, subject_id=subject, **_who(admin))
    await db.commit()


async def _board(db, school, ranked, user=None):
    user = user or school["teacher"]
    with as_user(user):
        b = await svc.board(db, ranked["series"], school["class_a"].id, **_who(user))
    await db.commit()
    return b


def _row(board, student_id):
    return next(x for x in board["learners"] if x["student_id"] == str(student_id))


async def _remark(db, user, card_id, text="Works hard.", extras=None):
    with as_user(user):
        await svc.save_remark(db, card_id, remark=text, extras=extras, **_who(user))
    await db.commit()


@pytest.fixture
def approved(db, school, ranked):
    """Ann and Cat (class A) remarked, all subjects accepted, submitted and
    approved; Dan absent for English and no remark yet."""
    async def make():
        await _accept_all(db, school, ranked["exam_a"], absent=[ranked["dan"]])
        b = await _board(db, school, ranked)
        teacher = school["teacher"]
        for sid in (ranked["ann"], ranked["cat"]):
            await _remark(db, teacher, _row(b, sid)["card_id"], extras={"Sport": "Netball", "Bogus": "x"})
        with as_user(teacher):
            out = await svc.submit_to_head(db, ranked["series"], school["class_a"].id, **_who(teacher))
        await db.commit()
        assert out["submitted"] == 2 and len(out["blocked"]) == 1
        ids = [_row(b, ranked["ann"])["card_id"], _row(b, ranked["cat"])["card_id"]]
        with as_user(school["admin"]):
            assert await svc.approve(db, ids, **_who(school["admin"])) == 2
        await db.commit()
        return {"ann": ids[0], "cat": ids[1], "dan": _row(b, ranked["dan"])["card_id"]}
    return make


class TestBoard:
    async def test_board_cards_and_problems(self, db, school, ranked):
        b = await _board(db, school, ranked)
        assert {s["name"] for s in b["subjects"]} == {"Maths", "English"}
        assert len(b["learners"]) == 3 and b["ready"] == 0
        ann = _row(b, ranked["ann"])
        codes = {p["code"] for p in ann["problems"]}
        assert codes == {"SUBJECT", "REMARK"}
        # Idempotent: one card per learner per series.
        await _board(db, school, ranked)
        cards = (await db.execute(select(ReportCard).where(ReportCard.series_id == ranked["series"].id))).scalars().all()
        assert len(cards) == 3

    async def test_who_may_open_the_board(self, db, school, ranked):
        for who in (school["stranger"], school["maths_t"]):
            with as_user(who), pytest.raises(ForbiddenException):
                await svc.board(db, ranked["series"], school["class_a"].id, **_who(who))
        await _board(db, school, ranked, school["admin"])   # admins may act as class teacher

    async def test_remark_rules(self, db, school, ranked):
        b = await _board(db, school, ranked)
        card_id = _row(b, ranked["ann"])["card_id"]
        with as_user(school["teacher"]), pytest.raises(ValidationException):
            await svc.save_remark(db, card_id, remark="x" * 1001, **_who(school["teacher"]))
        await _remark(db, school["teacher"], card_id, extras={"Sport": "Chess", "Bogus": "no"})
        card = await db.get(ReportCard, card_id)
        await db.refresh(card)
        assert card.class_remark == "Works hard." and card.extras == {"Sport": "Chess"}
        with as_user(school["stranger"]), pytest.raises(ForbiddenException):
            await svc.save_remark(db, card_id, remark="no", **_who(school["stranger"]))

    async def test_submit_needs_accepted_subjects_and_remark(self, db, school, ranked):
        b = await _board(db, school, ranked)
        card_id = _row(b, ranked["ann"])["card_id"]
        await _remark(db, school["teacher"], card_id)
        teacher = school["teacher"]
        with as_user(teacher), pytest.raises(ValidationException):
            await svc.submit_to_head(db, ranked["series"], school["class_a"].id, card_ids=[card_id], **_who(teacher))
        await _accept_all(db, school, ranked["exam_a"], absent=[ranked["dan"]])
        with as_user(teacher):
            out = await svc.submit_to_head(db, ranked["series"], school["class_a"].id, card_ids=[card_id],
                                           **_who(teacher))
        await db.commit()
        assert out["submitted"] == 1
        # Locked while with the head; heads were told.
        with as_user(teacher), pytest.raises(ValidationException):
            await svc.save_remark(db, card_id, remark="later", **_who(teacher))
        notes = (await db.execute(select(Notification).where(
            Notification.notification_type == "REPORTS_SUBMITTED",
            Notification.user_id == school["admin"].id))).scalars().all()
        assert notes and notes[0].reference_url == f"/report-approval/{ranked['series'].id}"


class TestHead:
    async def test_teacher_is_not_head_until_given_it(self, db, school, ranked, approved):
        ids = await approved()
        teacher = school["teacher"]
        with as_user(teacher), pytest.raises(ForbiddenException):
            await svc.approve(db, [ids["ann"]], **_who(teacher))
        with as_user(teacher), pytest.raises(ForbiddenException):
            await svc.publish(db, ranked["series"], **_who(teacher))
        with as_user(school["admin"]):
            await resp.assign(db, user_id=teacher.id, responsibility="HEAD", assigned_by=school["admin"].id)
        await db.commit()
        with as_user(teacher):
            rows = await svc.progress(db, ranked["series"], **_who(teacher))
        assert {r["class_name"] for r in rows} == {school["class_a"].name, school["class_b"].name}
        a = next(r for r in rows if r["class_id"] == str(school["class_a"].id))
        assert a["counts"]["APPROVED"] == 2 and a["counts"]["IN_PROGRESS"] == 1 and a["subjects_accepted"] == 2

    async def test_return_and_exception(self, db, school, ranked, approved):
        ids = await approved()
        admin = school["admin"]
        with as_user(admin), pytest.raises(ValidationException):
            await svc.return_card(db, ids["ann"], reason="  ", **_who(admin))
        with as_user(admin):
            card = await svc.return_card(db, ids["ann"], reason="Fix the spelling", **_who(admin))
        await db.commit()
        assert card.status == "RETURNED" and card.approved_by is None
        assert (await db.execute(select(Notification).where(
            Notification.notification_type == "REPORT_RETURNED",
            Notification.user_id == school["teacher"].id))).scalars().first()
        b = await _board(db, school, ranked)
        assert _row(b, ranked["ann"])["return_reason"] == "Fix the spelling"
        await _remark(db, school["teacher"], ids["ann"], text="Works very hard.")
        assert (await db.get(ReportCard, ids["ann"])).status == "IN_PROGRESS"
        # Dan: no remark — an exception lets the card go.
        with as_user(admin):
            await svc.add_exception(db, ids["dan"], reason="Joined late", **_who(admin))
        await db.commit()
        b = await _board(db, school, ranked)
        assert _row(b, ranked["dan"])["problems"] == []
        with as_user(admin):
            out = await svc.submit_to_head(db, ranked["series"], school["class_a"].id, **_who(admin))
        assert out["submitted"] == 2

    async def test_publish_freezes_and_notifies(self, db, school, ranked, approved):
        ids = await approved()
        admin = school["admin"]
        with as_user(admin):
            assert await svc.set_head_comment(db, [ids["ann"], ids["cat"]], comment="Well done.", **_who(admin)) == 2
            out = await svc.publish(db, ranked["series"], class_id=school["class_a"].id, **_who(admin))
        await db.commit()
        assert out["published"] == 2 and len(out["cards"]) == 2
        card = await db.get(ReportCard, ids["ann"])
        await db.refresh(card)
        snap = card.published_snapshot
        assert card.status == "PUBLISHED" and card.version == 1 and snap["version"] == 1
        assert snap["positions"]["class"] == {"position": 1, "population": 3}   # FINAL: Dan not ranked
        assert snap["totals"]["percentage"] == 75 and snap["head_comment"]["text"] == "Well done."
        assert {s["name"] for s in snap["subjects"]} == {"Maths", "English"}
        assert snap["extras"][0] == {"label": "Sport", "value": "Netball"}
        versions = (await db.execute(select(ReportCardVersion).where(
            ReportCardVersion.report_card_id == card.id))).scalars().all()
        assert [v.version for v in versions] == [1]
        note = (await db.execute(select(Notification).where(
            Notification.user_id == school["parent_a"].id,
            Notification.reference_type == "report_card"))).scalars().one()
        assert note.reference_url == f"/report-cards/{card.id}" and note.notification_type == "REPORT_FINALIZED"
        # A later mark change does not touch the published card.
        from app.models.exam import ExamResult, ExamSubject
        await db.execute(update(ExamResult).where(
            ExamResult.student_id == ranked["ann"],
            ExamResult.exam_subject_id.in_(select(ExamSubject.id).where(ExamSubject.exam_id == ranked["exam_a"].id)),
        ).values(marks_obtained=10))
        await db.commit()
        await db.refresh(card)
        assert card.published_snapshot["totals"]["percentage"] == 75
        with as_user(admin), pytest.raises(ValidationException):
            await svc.publish(db, ranked["series"], class_id=school["class_a"].id, **_who(admin))


class TestViewing:
    async def test_parent_and_staff_views(self, db, school, ranked, approved, test_tenant):
        ids = await approved()
        with as_user(school["admin"]):
            await svc.publish(db, ranked["series"], card_ids=[ids["ann"]], **_who(school["admin"]))
        await db.commit()
        pa, pb = school["parent_a"], school["parent_b"]
        with as_user(pa):
            mine = await svc.view(db, ids["ann"], **_who(pa))
            assert mine["status"] == "PUBLISHED" and not mine["is_live"]
            assert mine["positions"]["class"]["position"] == 1     # shown to parents by default
            rows = await svc.parent_term_cards(db, pa.id, ranked["ann"])
            assert [r["card_id"] for r in rows] == [ids["ann"]]
        with as_user(pb), pytest.raises(NotFoundException):
            await svc.view(db, ids["ann"], **_who(pb))
        test_tenant.settings = {**test_tenant.settings, "academics": {
            **test_tenant.settings["academics"], "ranking": {
                **test_tenant.settings["academics"]["ranking"], "show_to_parents": False}}}
        await db.commit()
        with as_user(pa):
            assert (await svc.view(db, ids["ann"], **_who(pa)))["positions"] is None
        # Staff see a live preview of an unpublished card, never fees.
        with as_user(school["teacher"]):
            live = await svc.view(db, ids["cat"], **_who(school["teacher"]))
        assert live["is_live"] and live["fees"] is None and live["status"] == "APPROVED"
        with as_user(school["stranger"]), pytest.raises(NotFoundException):
            await svc.view(db, ids["cat"], **_who(school["stranger"]))

    async def test_fees_on_parent_copy_only(self, db, school, ranked, approved, test_tenant):
        test_tenant.settings = {**test_tenant.settings, "features": {**(test_tenant.settings.get("features") or {}),
                                                                     "billing": True},
                                "billing_currency": "ZAR"}
        await db.commit()
        ids = await approved()
        with as_user(school["admin"]):
            await svc.publish(db, ranked["series"], card_ids=[ids["ann"]], **_who(school["admin"]))
        await db.commit()
        card = await db.get(ReportCard, ids["ann"])
        await db.refresh(card)
        assert card.published_snapshot["fees"]["owing"] == 0
        with as_user(school["parent_a"]):
            assert (await svc.view(db, ids["ann"], **_who(school["parent_a"])))["fees"]["owing"] == 0
        with as_user(school["teacher"]):
            assert (await svc.view(db, ids["ann"], **_who(school["teacher"])))["fees"] is None


class TestPdfAndNotices:
    def test_pdf_fallback_renders(self):
        snap = {"school": {"name": "Test School"}, "series": {"name": "End of Term", "term": 3, "academic_year": "2026"},
                "learner": {"first_name": "Ann", "last_name": "Test"}, "class": {"name": "4A"}, "grade": "Grade 4",
                "subjects": [{"name": "Maths", "state": "DONE", "percentage": 80, "grade": "A", "units": 1,
                              "components": [{"name": "P1", "possible": 100, "obtained": 80, "status": "ENTERED"}],
                              "comment": "Good", "comment_by": "T. Teacher"},
                             {"name": "Art", "state": "EXEMPT", "components": []}],
                "totals": {"obtained": 80, "possible": 100, "percentage": 80, "units": 1},
                "outcome": "Promoted", "positions": {"class": {"position": 1, "population": 30}},
                "attendance": {"present": 50, "late": 1, "absent": 2, "excused": 0},
                "extras": [{"label": "Sport", "value": "Netball"}],
                "class_remark": {"text": "Lovely term.", "by": "T. Teacher"}, "head_comment": {"text": None},
                "approved": {"by": "The Head", "at": "2026-12-01T00:00:00"},
                "fees": {"owing": 100.0, "owing_label": "R100.00", "next_term": None}, "layout": {"show_units": True}}
        pdf = report_card_pdf._render_fpdf(snap, True, None)
        assert pdf[:4] == b"%PDF"
        assert report_card_pdf.filename(snap).startswith("Ann-Test-Report-Term-3-2026")
        html = report_card_pdf._jinja().get_template("report_cards/pdf.html").render(
            **report_card_pdf.view_context(snap, include_fees=False), logo_uri=None)
        assert "Lovely term." in html and "R100.00" not in html and "Position in class" in html

    async def test_published_notices_email_with_pdf(self, db, school, ranked, approved, monkeypatch):
        from app.services import email_service, report_card_sources

        ids = await approved()
        with as_user(school["admin"]):
            out = await svc.publish(db, ranked["series"], card_ids=[ids["ann"]], **_who(school["admin"]))
        await db.commit()
        sent = []

        class FakeEmail:
            async def send_report_ready(self, **kw):
                sent.append(kw)
                return "msg-1"

        monkeypatch.setattr(email_service, "get_email_service", lambda: FakeEmail())
        card_id, version = out["cards"][0]
        result = await report_card_sources.send_published_notices(card_id, str(school["admin"].tenant_id), version)
        assert result["emails"] == 1 and sent[0]["to"] == school["parent_a"].email
        assert sent[0]["attachments"][0]["content"][:4] == b"%PDF"
        assert sent[0]["view_url"].endswith(f"/report-cards/{card_id}")
        # An old version is skipped.
        assert (await report_card_sources.send_published_notices(card_id, str(school["admin"].tenant_id), 99)) \
            == {"skipped": True}


class TestApiAndPages:
    async def test_flow_over_http(self, db, school, ranked):
        await _accept_all(db, school, ranked["exam_a"], absent=[ranked["dan"]])
        sid, cid = ranked["series"].id, school["class_a"].id
        async with _client(school["teacher"]) as c:
            r = await c.get(f"/api/v1/assessment-series/{sid}/classes/{cid}/report-cards")
            assert r.status_code == 200, r.text
            ann = _row(r.json()["data"], ranked["ann"])
            r = await c.put(f"/api/v1/report-cards/{ann['card_id']}/remark", json={"class_remark": "Great term."})
            assert r.status_code == 200, r.text
            r = await c.post(f"/api/v1/assessment-series/{sid}/classes/{cid}/report-cards/submit",
                             json={"card_ids": [ann["card_id"]]})
            assert r.status_code == 200 and r.json()["data"]["submitted"] == 1
            assert (await c.post("/api/v1/report-cards/approve", json={"card_ids": [ann["card_id"]]})).status_code == 403
            page = await c.get(f"/class-reports/{sid}/{cid}")
            assert page.status_code == 200 and "Great term." in page.text
            assert (await c.get("/class-reports")).status_code == 200
            assert (await c.get(f"/report-approval/{sid}")).status_code == 302
        async with _client(school["admin"]) as c:
            assert (await c.get(f"/report-approval/{sid}")).status_code == 200
            assert (await c.get(f"/report-approval/{sid}/{cid}")).status_code == 200
            assert (await c.post("/api/v1/report-cards/approve", json={"card_ids": [ann["card_id"]]})).status_code == 200
            r = await c.post(f"/api/v1/assessment-series/{sid}/publish", json={"class_id": str(cid)})
            assert r.status_code == 200 and r.json()["data"]["published"] == 1
            assert "cards" not in r.json()["data"]
        async with _client(school["parent_a"]) as c:
            page = await c.get(f"/report-cards/{ann['card_id']}")
            assert page.status_code == 200 and "Great term." in page.text
            # Parents can open each subject to see its papers.
            assert 'data-onclick="togglePapers(this)"' in page.text and "data-papers" in page.text
            pdf = await c.get(f"/report-cards/{ann['card_id']}/pdf")
            assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
            lst = await c.get(f"/reports?student_id={ranked['ann']}")
            assert lst.status_code == 200 and "Term reports" in lst.text
            assert (await c.get(f"/api/v1/report-cards/{ann['card_id']}")).status_code == 200
        async with _client(school["parent_b"]) as c:
            assert (await c.get(f"/report-cards/{ann['card_id']}")).status_code == 302
            assert (await c.get(f"/api/v1/report-cards/{ann['card_id']}")).status_code == 404
