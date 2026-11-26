"""Year-end endpoints through the real app: settings, run, undo, role gates."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import date

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.database import async_session_factory
from app.models import GradeLevel, SchoolClass, Student, StudentEnrollment, Tenant
from app.models.user import Role
from app.utils.security import create_access_token
from tests.test_services.test_access_scope import _user

YEAR = date.today().year
BASE = "/api/v1/year-end"


@asynccontextmanager
async def client_for(user):
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


@pytest_asyncio.fixture
async def school(db, test_tenant, test_admin):
    """Form 1A -> Form 2A, plus 'Odd' (no grade) which can't move. One student each."""
    tid = test_tenant.id
    grades = [GradeLevel(id=uuid.uuid4(), tenant_id=tid, name=f"Form {n}", code=f"F{n}",
                         display_order=n, is_active=True) for n in (1, 2)]
    db.add_all(grades)
    await db.flush()
    one, two = (SchoolClass(id=uuid.uuid4(), tenant_id=tid, name=f"Form {n}A",
                            grade_level_id=g.id, is_active=True)
                for n, g in zip((1, 2), grades))
    odd = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Odd", is_active=True)
    db.add_all([one, two, odd])
    await db.flush()
    student = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Ann", last_name="Z",
                      class_id=one.id, is_active=True)
    stuck = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Oz", last_name="Z",
                    class_id=odd.id, is_active=True)
    db.add_all([student, stuck])
    await db.flush()
    await db.execute(update(StudentEnrollment).where(StudentEnrollment.tenant_id == tid)
                     .values(academic_year=YEAR - 1, start_date=date(YEAR - 1, 1, 10)))
    await db.commit()
    return one.id, two.id, student.id, odd.id, stuck.id


async def _class_of(student_id):
    async with async_session_factory() as fresh:
        return (await fresh.execute(
            select(Student.class_id).where(Student.id == student_id))).scalar()


async def test_settings_save_and_validate(school, test_admin, test_tenant):
    async with client_for(test_admin) as c:
        got = (await c.get(f"{BASE}/settings")).json()["data"]
        assert (got["students"], got["class_teachers"], got["stage_transition"]) == (
            "manual", "stay", "enrol_fresh")
        r = await c.put(f"{BASE}/settings", json={
            "students": "auto", "class_teachers": "move_with_class"})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["students"] == "auto" and data["next_run"]["auto"] is True
        assert (await c.put(f"{BASE}/settings", json={"students": "often"})).status_code == 422
        page = await c.get("/settings/year-end")
        assert page.status_code == 200 and 'id="year-end-settings"' in page.text
        assert "Subject teachers" not in page.text  # primary school
        assert "Stay with their class (default)" in page.text
        assert "reassign any teacher by hand at any time" in page.text
        r = await c.put(f"{BASE}/settings", json={"class_teachers": "stay"})
        assert r.json()["data"]["class_teachers"] == "stay"
    async with async_session_factory() as fresh:
        tenant = await fresh.get(Tenant, test_tenant.id)
        assert tenant.settings["year_end"]["class_teachers"] == "stay"
        assert tenant.settings["features"]["messaging"] is True  # rest kept


async def test_run_now_undo_and_problems_on_the_dashboard(school, test_admin):
    one, two, student, odd, stuck = school
    async with client_for(test_admin) as c:
        assert (await c.get(BASE)).json()["data"]["runs"] == []
        # The settings say manual; the button still runs it now.
        run = await c.post(f"{BASE}/run")
        assert run.status_code == 200, run.text
        data = run.json()["data"]
        assert data["trigger"] == "MANUAL" and data["report"]["students_moved"] == 1
        assert await _class_of(student) == two and await _class_of(stuck) == odd
        assert (await c.post(f"{BASE}/run")).status_code == 409

        overview = (await c.get(BASE)).json()["data"]
        assert overview["run_now_blocked"].startswith("Everyone moved up into")
        latest = overview["runs"][0]
        assert latest["is_latest"] and [p["kind"] for p in latest["open_problems"]] == ["no_grade"]
        dash = await c.get("/dashboard")
        assert 'id="year-end-alert"' in dash.text and "Odd has no grade level" in dash.text

        history = (await c.get(f"{BASE}/students/{student}/history")).json()["data"]
        assert [h["class_name"] for h in history] == ["Form 2A", "Form 1A"]
        assert (await c.post(f"{BASE}/{data['id']}/notify-parents")).json()["data"] == {"parents": 0}
        assert (await c.post(f"{BASE}/{data['id']}/dismiss-problems")).status_code == 200
        assert 'id="year-end-alert"' not in (await c.get("/dashboard")).text

        assert (await c.post(f"{BASE}/{data['id']}/undo")).json()["data"]["restored"] == 1
        assert await _class_of(student) == one
        assert (await c.post(f"{BASE}/run")).status_code == 200  # again, after the undo


async def test_bulk_move_with_a_reason(school, test_admin):
    one, two, student, odd, stuck = school
    async with client_for(test_admin) as c:
        r = await c.post("/api/v1/students/bulk-move", json={
            "student_ids": [str(student), str(stuck)], "class_id": str(two), "reason": "PROMOTED"})
        assert r.json()["data"] == {"moved": 2}, r.text
        history = (await c.get(f"{BASE}/students/{stuck}/history")).json()["data"]
        assert [(h["class_name"], h["outcome"]) for h in history] == [
            ("Form 2A", None), ("Odd", "PROMOTED")]
        r = await c.post("/api/v1/students/bulk-move", json={
            "student_ids": [str(student)], "class_id": str(one), "reason": "EXPELLED"})
        assert r.status_code == 422
        # The student edit form records a reason too.
        r = await c.put(f"/api/v1/students/{student}", json={
            "class_id": str(one), "class_change_reason": "REPEATED"})
        assert r.status_code == 200, r.text
        history = (await c.get(f"{BASE}/students/{student}/history")).json()["data"]
        assert history[1]["outcome"] == "REPEATED"


@pytest.mark.parametrize("role", [Role.TEACHER.value, Role.PARENT.value])
async def test_only_admins(db, school, test_tenant, role):
    user = _user(test_tenant.id, role, "nope")
    db.add(user)
    await db.commit()
    run = f"{BASE}/{uuid.uuid4()}"
    body = {"students": "auto", "student_ids": [str(uuid.uuid4())], "class_id": str(uuid.uuid4()),
            "from_class_id": str(uuid.uuid4()), "to_class_id": str(uuid.uuid4())}
    async with client_for(user) as c:
        for method, url in (("GET", BASE), ("GET", f"{BASE}/settings"), ("PUT", f"{BASE}/settings"),
                            ("POST", f"{BASE}/run"), ("POST", f"{run}/undo"),
                            ("POST", f"{run}/dismiss-problems"), ("POST", f"{run}/notify-parents"),
                            ("GET", f"{BASE}/leavers"), ("GET", f"{BASE}/setup"),
                            ("POST", f"{BASE}/setup/copy-subjects"),
                            ("POST", f"{BASE}/students/{uuid.uuid4()}/re-enrol"),
                            ("POST", "/api/v1/students/bulk-move")):
            r = await c.request(method, url, json=None if method == "GET" else body)
            assert r.status_code == 403, (method, url, r.status_code)
        for page in ("/year-end", "/year-end/leavers", "/settings/year-end"):
            r = await c.get(page, follow_redirects=False)
            assert r.status_code == 302 and r.headers["location"] == "/dashboard", page
        # The old class-teacher suggestions are gone.
        assert (await c.get(f"{BASE}/recommendations")).status_code in (403, 404, 405, 422)


async def test_pages_render_for_admin_and_keep_next(school, test_admin):
    async with client_for(test_admin) as c:
        page = await c.get("/year-end")
        assert page.status_code == 200 and 'id="ye-root"' in page.text
        student = await c.get(f"/students/{school[2]}")
        assert "enrollment-history" in student.text
        edit = await c.get(f"/students/{school[2]}/edit")
        assert 'id="class_change_reason"' in edit.text
        cls = await c.get(f"/classes/{school[0]}")
        assert 'id="bulk-move"' in cls.text
        assert "Leavers" in (await c.get("/year-end/leavers")).text
    from app.main import app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as anon:
        r = await anon.get("/year-end", follow_redirects=False)
        assert r.status_code == 302 and "next=/year-end" in r.headers["location"]


async def test_student_page_change_after_a_run_survives_undo(school, test_admin):
    """QA 1: a hand change from the student page means undo leaves the pupil alone."""
    one, two, student, odd, stuck = school
    async with client_for(test_admin) as c:
        run_id = (await c.post(f"{BASE}/run")).json()["data"]["id"]
        r = await c.put(f"/api/v1/students/{student}", json={
            "class_id": str(one), "class_change_reason": "REPEATED"})
        assert r.status_code == 200, r.text
        undo = (await c.post(f"{BASE}/{run_id}/undo")).json()["data"]
        assert undo["restored"] == 0 and undo["skipped"] == [str(student)]
        history = (await c.get(f"{BASE}/students/{student}/history")).json()["data"]
        assert [(h["class_name"], h["outcome"]) for h in history] == [
            ("Form 1A", None), ("Form 1A", "REPEATED")]


class TestDashboardSafetyNet:
    """QA 8: emails after the response, quiet on a lost race, never on prefetch."""

    @pytest.fixture
    def calls(self, monkeypatch):
        from app.services import year_end_service as ye
        seen = {"runs": 0, "emails": []}

        async def fake_run(db):
            seen["runs"] += 1
            return seen.get("result")

        async def fake_send(emails):
            seen["emails"].append(emails)

        async def auto_on(db):
            return seen["auto"]

        seen["auto"] = True
        monkeypatch.setattr(ye, "run_if_due", fake_run)
        monkeypatch.setattr(ye, "send_admin_emails", fake_send)
        monkeypatch.setattr(ye, "auto_is_on", auto_on)
        return seen

    async def test_manual_school_never_tries(self, school, test_admin, calls):
        calls["auto"] = False
        async with client_for(test_admin) as c:
            assert (await c.get("/dashboard")).status_code == 200
        assert calls["runs"] == 0

    async def test_prefetch_does_not_run_it(self, school, test_admin, calls):
        async with client_for(test_admin) as c:
            for header in ({"Sec-Purpose": "prefetch;prerender"}, {"Purpose": "prefetch"}):
                assert (await c.get("/dashboard", headers=header)).status_code == 200
            assert calls["runs"] == 0
            await c.get("/dashboard")
            assert calls["runs"] == 1

    async def test_emails_go_out_as_a_background_task(self, school, test_admin, calls, monkeypatch):
        from starlette.background import BackgroundTasks

        from app.services import year_end_service as ye
        calls["result"] = [{"to": "x"}]
        added = []
        real_add = BackgroundTasks.add_task

        def spy(self, func, *args, **kwargs):
            added.append(func)
            return real_add(self, func, *args, **kwargs)

        monkeypatch.setattr(BackgroundTasks, "add_task", spy)
        async with client_for(test_admin) as c:
            assert (await c.get("/dashboard")).status_code == 200
        assert ye.send_admin_emails in added
        assert calls["emails"] == [[{"to": "x"}]]

    async def test_lost_race_logs_info_not_an_error(self, school, test_admin, monkeypatch):
        from app.exceptions import ConflictException
        from app.services import year_end_service as ye
        from app.web import dashboard

        async def raced(db):
            raise ConflictException("Everyone already moved up")

        logged = []

        class Spy:
            def __getattr__(self, level):
                return lambda msg, *a, **k: logged.append((level, msg % a if a else msg))

        async def auto_on(db):
            return True

        monkeypatch.setattr(ye, "run_if_due", raced)
        monkeypatch.setattr(ye, "auto_is_on", auto_on)
        monkeypatch.setattr(dashboard, "logger", Spy())
        async with client_for(test_admin) as c:
            assert (await c.get("/dashboard")).status_code == 200
        mine = [(lvl, m) for lvl, m in logged if "year end" in m.lower()]
        assert mine and all(lvl == "info" for lvl, _ in mine)
