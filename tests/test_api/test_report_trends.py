"""P-ACAD-05: report-card trend across terms on the parent pages.

* the reports list Progress card: change from the 2nd term card, chart
  (and Chart.js) only from the 3rd;
* the report card's "vs last term" line and per-subject arrows;
* term report cards only (progress reports and drafts never count);
* parents only see their own children; tenant isolation;
* no extra queries per report (budget);
* finalising stores the subjects' totals in report_data (Q-T3);
* the card's numbers equal the old in-template maths (parity).

Reuses the WP6 ``school`` fixture (parent Pam: Leo in Lions, Tia in
Tigers; another family Otto: Lara, Toby).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timezone

import httpx
import jinja2
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import DailyReport, Tenant
from app.models.academic import ClassSubject, GradingSystem, Subject
from app.models.report import ReportTemplate
from app.services import report_summary as rs
from app.utils.security import create_access_token
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id
from tests.test_api.test_route_speed_wp6 import _get, school  # noqa: F401

BANDS = [
    {"min": 0, "max": 49, "grade": "F"},
    {"min": 50, "max": 59, "grade": "C"},
    {"min": 60, "max": 69, "grade": "B"},
    {"min": 70, "max": 100, "grade": "A"},
]
SEC = "sec-trend-grades"
# Distinct years → "Term 1 2025", "Term 2 2025", ... by the N-07 ordinal
# rule (tenant country with no calendar, no school terms).
DATES = [date(2025, 3, 14), date(2025, 6, 13), date(2025, 9, 12),
         date(2026, 3, 13), date(2026, 6, 12), date(2026, 9, 11),
         date(2027, 3, 12), date(2027, 6, 11)]


@pytest_asyncio.fixture
async def acad(db: AsyncSession, school):  # noqa: F811
    tenant = school["tenant"]
    tid = tenant.id
    tenant.settings = {**(tenant.settings or {}), "country": "XX"}
    subjects = [
        Subject(id=uuid.uuid4(), tenant_id=tid, name=n, code=f"TR{i}{uuid.uuid4().hex[:4]}",
                default_total_marks=100, is_active=True)
        for i, n in enumerate(["Maths", "English", "Science", "History"])
    ]
    db.add_all(subjects)
    db.add(GradingSystem(id=uuid.uuid4(), tenant_id=tid, name="Trend scale",
                         is_default=True, is_active=True, grades=BANDS))
    await db.flush()
    db.add_all([
        ClassSubject(id=uuid.uuid4(), class_id=school["lions"].id, subject_id=s.id, display_order=i)
        for i, s in enumerate(subjects)
    ])
    card_tpl = ReportTemplate(
        id=uuid.uuid4(), tenant_id=tid, name="Trend Term Card", report_type="REPORT_CARD",
        frequency="TERMLY", is_active=True,
        sections=[{"id": SEC, "type": "ACADEMIC_GRADES", "title": "Academic performance"}],
    )
    progress_tpl = ReportTemplate(
        id=uuid.uuid4(), tenant_id=tid, name="Trend Progress Report", report_type="PROGRESS_REPORT",
        frequency="TERMLY", is_active=True,
        sections=[{"id": SEC, "type": "ACADEMIC_GRADES", "title": "Progress"}],
    )
    db.add_all([card_tpl, progress_tpl])
    await db.commit()
    return {**school, "subjects": subjects, "card_tpl": card_tpl, "progress_tpl": progress_tpl}


async def add_card(db, ctx, d, marks, *, status="FINALIZED", template=None, student=None,
                   report_data=None):
    student = student or ctx["leo"]
    sids = [str(s.id) for s in ctx["subjects"]]
    data = report_data or {"sections": {SEC: {
        sid: {"marks_obtained": m, "remarks": ""} for sid, m in zip(sids, marks)}}}
    r = DailyReport(
        id=uuid.uuid4(), tenant_id=ctx["tenant"].id, student_id=student.id,
        class_id=student.class_id, template_id=(template or ctx["card_tpl"]).id,
        report_date=d, report_data=data, status=status,
        finalized_at=datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc) if status == "FINALIZED" else None,
        created_by=ctx["admin"].id,
    )
    db.add(r)
    await db.commit()
    return r


def progress_html(html: str) -> str:
    m = re.search(r"data-report-progress.*?</section>", html, re.S)
    return m.group(0) if m else ""


def chart_data(html: str) -> dict | None:
    m = re.search(r'id="report-trend-data">(.*?)</script>', html, re.S)
    return json.loads(m.group(1)) if m else None


async def get_as(user, path: str) -> httpx.Response:
    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver",
                                 cookies={"access_token": token}) as client:
        return await client.get(path)


async def parent_list(ctx, child=None, role="parent"):
    child = child or ctx["leo"]
    resp = await get_as(ctx[role], f"/reports?child_id={child.id}")
    assert resp.status_code == 200
    return resp.text


# ---------------------------------------------------------------------------
# Reports list: Progress card
# ---------------------------------------------------------------------------

class TestProgressCard:
    async def test_one_card_no_progress_no_chartjs(self, db, acad):
        await add_card(db, acad, DATES[0], [50, 50, 50, 50])
        html = await parent_list(acad)
        assert "data-report-progress" not in html
        assert "chart.umd" not in html and "report-trend.js" not in html

    async def test_two_cards_change_but_no_chart(self, db, acad):
        await add_card(db, acad, DATES[0], [50, 50, 50, 50])
        await add_card(db, acad, DATES[1], [60, 60, 60, 60])
        html = await parent_list(acad)
        card = progress_html(html)
        assert "Term 2 · 2025" in card and "60.0%" in card
        assert 'data-trend-change="up"' in card
        assert "Up 10 points" in card and "on Term 1 · 2025" in card
        assert "chart.umd" not in html and chart_data(html) is None
        assert "three terms" in card

    async def test_three_cards_chart_with_table(self, db, acad):
        for d, m in zip(DATES, (50, 60, 58)):
            await add_card(db, acad, d, [m] * 4)
        html = await parent_list(acad)
        assert "chart.umd" in html and "report-trend.js" in html
        data = chart_data(html)
        assert [p["pct"] for p in data["points"]] == [50.0, 60.0, 58.0]
        assert [p["label"] for p in data["points"]] == ["Term 1 · 2025", "Term 2 · 2025", "Term 3 · 2025"]
        assert [b["grade"] for b in data["bands"]] == ["F", "C", "B", "A"]
        card = progress_html(html)
        assert '<table class="sr-only">' in card
        words = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", card))
        assert "Steady since Term 2 · 2025" in words    # 58 vs 60 = -2
        for word in ("rank", "position", "average"):
            assert word not in card.lower()

    async def test_progress_reports_and_drafts_excluded(self, db, acad):
        await add_card(db, acad, DATES[0], [50] * 4)
        await add_card(db, acad, DATES[1], [60] * 4)
        await add_card(db, acad, DATES[2], [95] * 4, template=acad["progress_tpl"])
        await add_card(db, acad, DATES[3], [10] * 4, status="DRAFT")
        html = await parent_list(acad)
        assert chart_data(html) is None              # still only 2 term cards
        card = progress_html(html)
        assert "Term 2 · 2025" in card and "95" not in card and "10.0%" not in card

    async def test_card_with_under_three_marks_is_not_a_point(self, db, acad):
        await add_card(db, acad, DATES[0], [50] * 4)
        await add_card(db, acad, DATES[1], [90, 90, "", ""])
        html = await parent_list(acad)
        assert "data-report-progress" not in html

    async def test_other_family_sees_no_series(self, db, acad):
        for d, m in zip(DATES, (50, 60, 70)):
            await add_card(db, acad, d, [m] * 4)
        # Otto asks for Leo: the switcher ignores a child that isn't his.
        html = await parent_list(acad, child=acad["leo"], role="other_parent")
        assert "data-report-progress" not in html and "Leo" not in html

    async def test_staff_list_has_no_progress_card(self, db, acad):
        for d, m in zip(DATES, (50, 60, 70)):
            await add_card(db, acad, d, [m] * 4)
        resp, _ = await _get(acad, "admin", "/reports", warm=False)
        assert "data-report-progress" not in resp.text and "chart.umd" not in resp.text


# ---------------------------------------------------------------------------
# Report card: "vs last term"
# ---------------------------------------------------------------------------

class TestCardChange:
    async def test_first_card_has_no_change_second_has(self, db, acad):
        first = await add_card(db, acad, DATES[0], [50, 60, 70, 80])
        second = await add_card(db, acad, DATES[1], [56, 60, 66, 82])
        html = (await _get(acad, "parent", f"/reports/{first.id}", warm=False))[0].text
        assert "data-trend-line" not in html and "data-subject-change" not in html

        html = (await _get(acad, "parent", f"/reports/{second.id}", warm=False))[0].text
        # Hand calc: 264/400 = 66.0% vs 260/400 = 65.0% → +1.0 → steady.
        assert re.search(r'data-trend-line="steady">\s*Overall 66.0% \(B\)', html)
        assert "Steady</strong> since Term 1 · 2025" in html
        # Per subject (table + phone rows each carry one): +6, 0, -4, +2.
        changes = re.findall(r'data-subject-change="(\w*)"', html)
        assert changes[:4] == ["up", "steady", "down", "steady"]
        assert "▲ 6" in html and "▼ 4" in html
        assert "up 6 points since Term 1 · 2025" in html    # screen-reader text
        assert "Since Term 1 · 2025" in html                 # table header

    async def test_card_under_three_marks_has_no_line(self, db, acad):
        await add_card(db, acad, DATES[0], [50, 50, 50, ""])
        cur = await add_card(db, acad, DATES[1], [60, "", "", 70])
        html = (await _get(acad, "parent", f"/reports/{cur.id}", warm=False))[0].text
        assert "data-trend-line" not in html
        assert "65.0%" in html   # the card itself still shows its overall

    async def test_like_for_like_note_when_subjects_differ(self, db, acad):
        await add_card(db, acad, DATES[0], [50, 50, 50, ""])
        cur = await add_card(db, acad, DATES[1], [60, 60, 60, 100])
        html = (await _get(acad, "parent", f"/reports/{cur.id}", warm=False))[0].text
        assert "Up 10 points</strong> on Term 1 · 2025" in html
        assert "Compared on the 3 subjects marked in both terms." in html

    async def test_duplicate_term_label_latest_finalised_wins(self, db, acad):
        t1 = await add_card(db, acad, DATES[0], [50] * 4)
        # Same calendar year, same template: ordinal rule makes these
        # Term 2 and Term 3; force one label by giving the school terms.
        acad["tenant"].settings = {**acad["tenant"].settings, "academic_terms": [
            {"number": 1, "label": "Term 1", "year": 2025, "start": "2025-01-10", "end": "2025-04-01"},
            {"number": 2, "label": "Term 2", "year": 2025, "start": "2025-05-01", "end": "2025-08-01"},
        ]}
        await db.commit()
        may = await add_card(db, acad, date(2025, 5, 15), [60] * 4)
        aug = await add_card(db, acad, date(2025, 8, 15), [70] * 4)   # 2 weeks after Term 2 → Term 2
        html = await parent_list(acad)
        card = progress_html(html)
        assert "Latest: <span class=\"font-semibold text-navy-900\">Term 2 · 2025</span>" in card
        assert "70.0%" in card and "Up 20 points" in card
        # The May card still shows its change, and says the trend uses the later one.
        html = (await _get(acad, "parent", f"/reports/{may.id}", warm=False))[0].text
        assert "Up 10 points</strong> on Term 1 · 2025" in html
        assert "the term trend uses that one" in html
        html = (await _get(acad, "parent", f"/reports/{aug.id}", warm=False))[0].text
        assert "the term trend uses that one" not in html
        assert t1  # noqa

    async def test_staff_card_has_no_trend(self, db, acad):
        await add_card(db, acad, DATES[0], [50] * 4)
        second = await add_card(db, acad, DATES[1], [60] * 4)
        html = (await _get(acad, "admin", f"/reports/{second.id}", warm=False))[0].text
        assert "data-trend-line" not in html
        assert "60.0%" in html     # the card itself still renders from the helper

    async def test_other_parent_cannot_open_card(self, db, acad):
        r = await add_card(db, acad, DATES[0], [50] * 4)
        resp = await get_as(acad["other_parent"], f"/reports/{r.id}")
        assert resp.status_code == 302 and resp.headers["location"] == "/reports"


# ---------------------------------------------------------------------------
# Isolation at the loader
# ---------------------------------------------------------------------------

class TestLoaderIsolation:
    async def test_other_tenant_student_returns_nothing(self, db, acad):
        from app.services.report_trends import load_card_rows

        await add_card(db, acad, DATES[0], [50] * 4)
        other = Tenant(id=uuid.uuid4(), name="Other trend school",
                       slug=f"other-trend-{uuid.uuid4().hex[:8]}", email="o@trend.test",
                       education_type="PRIMARY_SCHOOL", settings={}, is_active=True)
        db.add(other)
        await db.commit()
        try:
            t = _tenant_id.set(other.id)
            u = _current_user_id.set(acad["admin"].id)
            r = _current_user_role.set("SCHOOL_ADMIN")
            try:
                assert await load_card_rows(db, acad["leo"].id) == []
            finally:
                _tenant_id.reset(t)
                _current_user_id.reset(u)
                _current_user_role.reset(r)
            # Same tenant, parent of another family: nothing either.
            t = _tenant_id.set(acad["tenant"].id)
            u = _current_user_id.set(acad["other_parent"].id)
            r = _current_user_role.set("PARENT")
            try:
                assert await load_card_rows(db, acad["leo"].id) == []
            finally:
                _tenant_id.reset(t)
                _current_user_id.reset(u)
                _current_user_role.reset(r)
        finally:
            await db.execute(delete(Tenant).where(Tenant.id == other.id))
            await db.commit()


# ---------------------------------------------------------------------------
# Query budget: no N+1 per report
# ---------------------------------------------------------------------------

class TestTrendBudget:
    async def test_list_and_card_queries_do_not_grow_with_reports(self, db, acad):
        cards = [await add_card(db, acad, d, [50 + i, 55, 60, 65]) for i, d in enumerate(DATES[:2])]
        _, list_2 = await _get(acad, "parent", f"/reports?child_id={acad['leo'].id}")
        _, card_2 = await _get(acad, "parent", f"/reports/{cards[-1].id}")
        for i, d in enumerate(DATES[2:], start=2):
            cards.append(await add_card(db, acad, d, [50 + i, 55, 60, 65]))
        _, list_8 = await _get(acad, "parent", f"/reports?child_id={acad['leo'].id}")
        _, card_8 = await _get(acad, "parent", f"/reports/{cards[-1].id}")
        assert list_8 == list_2, (list_2, list_8)
        assert card_8 == card_2, (card_2, card_8)

    async def test_card_without_snapshot_in_another_class_is_one_query(self, db, acad):
        """A child who changed class: the other class's subjects load in
        one query whatever the number of classes."""
        cards = [await add_card(db, acad, d, [55] * 4) for d in DATES[:3]]
        _, base = await _get(acad, "parent", f"/reports/{cards[-1].id}")
        # Move two older cards to Tigers (no subjects there → template has
        # none either → those cards stop being points; still one query).
        for c in cards[:2]:
            c.class_id = acad["tigers"].id
        await db.commit()
        _, moved = await _get(acad, "parent", f"/reports/{cards[-1].id}")
        assert moved <= base + 1, (base, moved)


# ---------------------------------------------------------------------------
# Q-T3: totals snapshot at finalisation
# ---------------------------------------------------------------------------

class TestFinaliseSnapshot:
    async def _finalise(self, ctx, report_id):
        admin = ctx["admin"]
        token = create_access_token(admin.id, admin.tenant_id, admin.role, "Ada Admin")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver",
                                     cookies={"access_token": token}) as client:
            return await client.post(f"/api/v1/reports/{report_id}/finalize",
                                     json={"notify_parents": False})

    async def test_finalise_stores_totals_and_old_card_keeps_them(self, db, acad):
        cs = (await db.execute(select(ClassSubject).where(
            ClassSubject.class_id == acad["lions"].id).order_by(ClassSubject.display_order))).scalars().all()
        cs[0].total_marks = 50
        await db.commit()
        draft = await add_card(db, acad, DATES[0], [40, 60, 60, 60], status="DRAFT")
        resp = await self._finalise(acad, draft.id)
        assert resp.status_code == 200, resp.text

        await db.refresh(draft)
        snap = draft.report_data[rs.SNAPSHOT_KEY]
        rows = snap["sections"][SEC]
        assert [r["name"] for r in rows] == ["Maths", "English", "Science", "History"]
        assert [r["total_marks"] for r in rows] == [50, 100, 100, 100]
        assert rows[0]["id"] == str(acad["subjects"][0].id)
        assert draft.report_data["sections"][SEC][str(acad["subjects"][0].id)]["marks_obtained"] == 40

        # The school later changes Maths to out of 100: the published card
        # keeps 40/50 = 80% (A), overall 220/350 = 62.9%.
        cs[0].total_marks = 100
        await db.commit()
        html = (await _get(acad, "parent", f"/reports/{draft.id}", warm=False))[0].text
        assert "62.9%" in html

        # The PDF keeps the snapshot totals too.
        from types import SimpleNamespace

        from app.services.report_pdf import _enrich_sections
        tok = _tenant_id.set(acad["tenant"].id)
        try:
            fake = SimpleNamespace(
                id=draft.id, class_id=acad["lions"].id, report_data=draft.report_data,
                template=SimpleNamespace(sections=[{"id": SEC, "type": "ACADEMIC_GRADES"}],
                                         grading_system_id=None),
            )
            sections = await _enrich_sections(db, fake)
        finally:
            _tenant_id.reset(tok)
        assert [s["total_marks"] for s in sections[0]["subjects"]] == [50, 100, 100, 100]
        await db.commit()

    async def test_no_academic_section_no_snapshot(self, db, acad):
        tpl = ReportTemplate(id=uuid.uuid4(), tenant_id=acad["tenant"].id, name="Plain card",
                             report_type="REPORT_CARD", frequency="TERMLY", is_active=True,
                             sections=[{"id": "n", "type": "NARRATIVE", "title": "Comments", "fields": []}])
        db.add(tpl)
        await db.commit()
        draft = await add_card(db, acad, DATES[0], [], status="DRAFT", template=tpl,
                               report_data={"sections": {}})
        resp = await self._finalise(acad, draft.id)
        assert resp.status_code == 200, resp.text
        await db.refresh(draft)
        assert rs.SNAPSHOT_KEY not in draft.report_data
        assert draft.status == "FINALIZED"
        await db.commit()  # close the read transaction before fixture teardown


# ---------------------------------------------------------------------------
# Parity with the old in-template maths
# ---------------------------------------------------------------------------

# The marks block the card used before P-ACAD-05 (view_report_card.html),
# reduced to its maths. Subjects are passed as template-style dicts.
LEGACY = jinja2.Environment().from_string("""
{%- set total_marks = {'value': 0} -%}
{%- set total_obtained = {'value': 0} -%}
{%- set rows = [] -%}
{%- for item in subjects_list -%}
{%- set subject_id = item.id -%}
{%- set total_for_subject = item.total_marks -%}
{%- set subject_data = section_data.get(subject_id, {}) -%}
{%- set marks_obtained = subject_data.get('marks_obtained', '') -%}
{%- set ns = namespace(grade='') -%}
{%- if marks_obtained != '' and marks_obtained is not none -%}
{%- set percentage = (marks_obtained | float / total_for_subject * 100) | round(0) | int -%}
{%- for g in grades_config -%}{%- if percentage >= g.min and percentage <= g.max -%}{%- set ns.grade = g.grade -%}{%- endif -%}{%- endfor -%}
{%- if total_marks.update({'value': total_marks.value + total_for_subject}) -%}{%- endif -%}
{%- if total_obtained.update({'value': total_obtained.value + (marks_obtained | float)}) -%}{%- endif -%}
{%- endif -%}
{%- if rows.append(ns.grade) -%}{%- endif -%}
{%- endfor -%}
{%- set overall_percentage = (total_obtained.value / total_marks.value * 100) if total_marks.value > 0 else 0 -%}
{%- set ns_overall = namespace(grade='') -%}
{%- for g in grades_config -%}{%- if overall_percentage >= g.min and overall_percentage <= g.max -%}{%- set ns_overall.grade = g.grade -%}{%- endif -%}{%- endfor -%}
{{ overall_percentage | round(2) }}|{{ ns_overall.grade }}|{{ rows | join(',') }}|{{ total_marks.value }}|{{ total_obtained.value | round(0) | int }}
""")


def legacy(section_data, subjects, grades):
    out = LEGACY.render(section_data=section_data, subjects_list=subjects, grades_config=grades).strip()
    pct, grade, rows, total, obtained = out.split("|")
    return float(pct), grade, rows.split(",") if rows else [], float(total), int(obtained)


def assert_parity(report_data, section, subjects, grades):
    old_pct, old_grade, old_rows, old_total, old_obtained = legacy(
        (report_data.get("sections") or {}).get(section["id"], {}), subjects, grades)
    new = rs.summarise_academic(report_data, [section], subjects, grades)[str(section["id"])]
    if not new.counted:
        # Deliberate change: a card with no marks used to read "0% / F";
        # it now shows no percentage and no grade.
        assert old_pct == 0 and new.overall_pct is None and new.overall_grade == ""
        return
    assert round(new.overall_pct or 0, 2) == old_pct
    assert [s.grade for s in new.subjects] == old_rows
    assert float(new.total_marks) == old_total
    assert int(round(new.total_obtained)) == old_obtained
    if old_grade:
        assert new.overall_grade == old_grade
    else:   # old card: a value in a gap got no grade; now the band below
        assert new.overall_grade == rs.grade_for(round(new.overall_pct or 0, 1), grades)


class TestParityWithOldCard:
    @pytest.mark.parametrize("marks", [
        [64, 59, 69, 64], [100, 0, 50, 49.5], ["", 70, 71, 72], [33.3, 66.6, 99.9, 12],
        ["", "", "", ""], [79, 80, 81, 79.4],
    ])
    def test_synthetic_cards(self, marks):
        subjects = [{"id": f"s{i}", "name": f"S{i}", "total_marks": t, "source": "class"}
                    for i, t in enumerate((100, 100, 80, 120))]
        data = {"sections": {SEC: {f"s{i}": {"marks_obtained": m} for i, m in enumerate(marks)}}}
        assert_parity(data, {"id": SEC, "type": "ACADEMIC_GRADES"}, subjects, BANDS)

    async def test_every_finalised_card_in_the_database(self, db):
        """Acceptance 1: for the seed cards on this database (the Shumba
        demo school when loaded) the helper equals the old card."""
        rows = (await db.execute(text("""
            select r.report_data, t.sections, r.class_id, t.grading_system_id, c.grading_system_id, r.tenant_id
            from daily_reports r
            join report_templates t on t.id = r.template_id
            left join school_classes c on c.id = r.class_id
            where r.status = 'FINALIZED' and r.deleted_at is null and t.report_type = 'REPORT_CARD'
            order by r.created_at limit 400"""))).all()
        checked = 0
        for report_data, sections, class_id, tpl_gs, class_gs, tenant_id in rows:
            sections = sections or []
            ag = [s for s in sections if isinstance(s, dict) and s.get("type") == "ACADEMIC_GRADES"]
            if not ag or rs.SNAPSHOT_KEY in (report_data or {}):
                continue
            cs = (await db.execute(text("""
                select s.id, s.name, coalesce(cs.total_marks, s.default_total_marks)
                from class_subjects cs join subjects s on s.id = cs.subject_id
                where cs.class_id = :c order by cs.display_order, cs.subject_id"""),
                {"c": class_id})).all() if class_id else []
            gs = None
            for gid in (tpl_gs, class_gs):
                if gid and gs is None:
                    gs = (await db.execute(text(
                        "select grades from grading_systems where id = :g and deleted_at is null"),
                        {"g": gid})).scalar()
            if gs is None:
                gs = (await db.execute(text(
                    "select grades from grading_systems where tenant_id = :t and is_default "
                    "and is_active and deleted_at is null"), {"t": tenant_id})).scalar()
            for section in ag:
                subjects = ([{"id": str(i), "name": n, "total_marks": t, "source": "class"} for i, n, t in cs]
                            or [{"id": str(s.get("id")), "name": s.get("name"), "total_marks": s.get("total_marks"),
                                 "source": "template"} for s in section.get("subjects") or []])
                if any(not s["total_marks"] for s in subjects):
                    continue  # the old card crashed on these
                grades = gs if gs is not None else (section.get("grading_system") or [])
                assert_parity(report_data or {}, section, subjects, grades)
                checked += 1
        if not checked:
            pytest.skip("no finalised academic report cards on this database")
