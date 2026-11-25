"""Year-end endpoints through the real app: full cycle and role gates."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import date

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.database import async_session_factory
from app.models import GradeLevel, SchoolClass, Student, StudentEnrollment
from app.models.school_class import TeacherClass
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
    tid = test_tenant.id
    grades = [GradeLevel(id=uuid.uuid4(), tenant_id=tid, name=f"Form {n}", code=f"F{n}",
                         display_order=n, is_active=True) for n in (1, 2)]
    db.add_all(grades)
    await db.flush()
    one, two = (SchoolClass(id=uuid.uuid4(), tenant_id=tid, name=f"Form {n}A",
                            grade_level_id=g.id, is_active=True)
                for n, g in zip((1, 2), grades))
    db.add_all([one, two])
    await db.flush()
    student = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Ann", last_name="Z",
                      class_id=one.id, is_active=True)
    db.add(student)
    await db.flush()
    await db.execute(update(StudentEnrollment).where(StudentEnrollment.tenant_id == tid)
                     .values(academic_year=YEAR - 1, start_date=date(YEAR - 1, 1, 10)))
    await db.commit()
    return one.id, two.id, student.id


async def _class_of(student_id):
    async with async_session_factory() as fresh:
        return (await fresh.execute(
            select(Student.class_id).where(Student.id == student_id))).scalar()


async def test_full_cycle(db, school, test_admin):
    one, two, student = school
    async with client_for(test_admin) as c:
        start = await c.get(BASE)
        assert start.status_code == 200, start.text
        body = {"to_year": YEAR, "effective_date": date.today().isoformat()}
        created = await c.post(BASE, json=body)
        assert created.status_code == 201, created.text
        plan = f"{BASE}/{created.json()['data']['id']}"
        assert (await c.post(BASE, json=body)).status_code == 409

        assert (await c.put(plan, json={"effective_date": body["effective_date"]})).status_code == 200
        r = await c.put(f"{plan}/class", json={
            "from_class_id": str(one), "outcome": "PROMOTED", "to_class_id": str(two)})
        assert r.json()["data"]["changed"] == 1
        r = await c.put(f"{plan}/student", json={
            "student_id": str(student), "outcome": "PROMOTED", "to_class_id": str(two)})
        assert r.status_code == 200
        detail = (await c.get(plan)).json()["data"]
        assert detail["blockers"] == [] and len(detail["items"]) == 1

        assert (await c.post(f"{plan}/apply")).json()["data"] == {"PROMOTED": 1}
        assert await _class_of(student) == two
        history = (await c.get(f"{BASE}/students/{student}/history")).json()["data"]
        assert [h["class_name"] for h in history] == ["Form 2A", "Form 1A"]

        assert (await c.post(f"{plan}/undo")).json()["data"]["restored"] == 1
        assert await _class_of(student) == one
        again = (await c.post(BASE, json=body)).json()["data"]["id"]
        assert (await c.delete(f"{BASE}/{again}")).status_code == 200
        assert (await c.get(f"{BASE}/{again}")).status_code == 404


@pytest.mark.parametrize("role", [Role.TEACHER.value, Role.PARENT.value])
async def test_only_admins(db, school, test_tenant, role):
    user = _user(test_tenant.id, role, "nope")
    db.add(user)
    await db.commit()
    plan = f"{BASE}/{uuid.uuid4()}"
    async with client_for(user) as c:
        for method, url in (("GET", BASE), ("POST", BASE), ("GET", plan), ("PUT", plan),
                            ("DELETE", plan), ("PUT", f"{plan}/class"), ("PUT", f"{plan}/student"),
                            ("POST", f"{plan}/apply"), ("POST", f"{plan}/undo"), ("GET", f"{BASE}/leavers"),
                            ("GET", f"{BASE}/setup"), ("POST", f"{BASE}/setup/copy-subjects"),
                            ("POST", f"{BASE}/students/{uuid.uuid4()}/re-enrol"),
                            ("POST", f"{plan}/accept-recommendations"),
                            ("POST", f"{plan}/move-teachers"),
                            ("POST", f"{plan}/notify-parents")):
            payload = None if method in ("GET", "DELETE") else {
                "to_year": YEAR, "effective_date": date.today().isoformat(),
                "outcome": "PROMOTED", "student_id": str(uuid.uuid4()), "from_class_id": str(uuid.uuid4()),
                "to_class_id": str(uuid.uuid4())}
            r = await c.request(method, url, json=payload)
            assert r.status_code == 403, (method, url, r.status_code)
        leavers = await c.get("/year-end/leavers", follow_redirects=False)
        assert leavers.status_code == 302 and leavers.headers["location"] == "/dashboard"
        page = await c.get("/year-end", follow_redirects=False)
        mine = await c.get(f"{BASE}/recommendations")
        if role == Role.TEACHER.value:
            assert page.status_code == 200 and "Suggest who should move up" in page.text
            assert mine.json()["data"]["plan"] is None
            r = await c.put(f"{BASE}/recommendations", json={
                "student_id": str(school[2]), "outcome": "REPEATED"})
            assert r.status_code == 404
        else:
            assert page.status_code == 302 and mine.status_code == 403


async def test_stage_two_endpoints(db, school, test_admin, test_tenant):
    one, two, student = school
    teacher = _user(test_tenant.id, Role.TEACHER.value, "ct")
    db.add(teacher)
    await db.flush()
    db.add(TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id, class_id=one, is_primary=True))
    await db.commit()
    async with client_for(test_admin) as admin, client_for(teacher) as t:
        plan_id = (await admin.post(BASE, json={
            "to_year": YEAR, "effective_date": date.today().isoformat()})).json()["data"]["id"]
        r = await t.put(f"{BASE}/recommendations", json={
            "student_id": str(student), "outcome": "REPEATED", "note": "x"})
        assert r.status_code == 200, r.text
        assert len((await t.get(f"{BASE}/recommendations")).json()["data"]["students"]) == 1
        plan = f"{BASE}/{plan_id}"
        r = await admin.post(f"{plan}/accept-recommendations?student_id={student}")
        assert r.json()["data"] == {"used": 1}
        await admin.put(f"{plan}/student", json={
            "student_id": str(student), "outcome": "PROMOTED", "to_class_id": str(two)})
        assert (await admin.post(f"{plan}/apply")).status_code == 200
        assert (await admin.post(f"{plan}/move-teachers")).json()["data"]["moved"] == 1
        assert (await admin.post(f"{plan}/notify-parents")).json()["data"] == {"parents": 0}
        assert (await admin.post(f"{plan}/notify-parents")).status_code == 409
        assert len((await admin.get(f"{BASE}/setup")).json()["data"]) == 2
        r = await admin.post(f"{BASE}/setup/copy-subjects", json={
            "from_class_id": str(one), "to_class_id": str(two)})
        assert r.json()["data"] == {"copied": 0}
        assert (await admin.get(f"{BASE}/leavers")).json()["data"] == []
        r = await admin.post(f"{BASE}/students/{student}/re-enrol", json={})
        assert r.status_code == 404
        assert "Leavers" in (await admin.get("/year-end/leavers")).text
        assert (await admin.post(f"{plan}/undo")).status_code == 200


async def test_page_renders_for_admin_and_keeps_next(school, test_admin):
    async with client_for(test_admin) as c:
        page = await c.get("/year-end")
        assert page.status_code == 200 and 'id="ye-root"' in page.text
        student = await c.get(f"/students/{school[2]}")
        assert "enrollment-history" in student.text
    from app.main import app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as anon:
        r = await anon.get("/year-end", follow_redirects=False)
        assert r.status_code == 302 and "next=/year-end" in r.headers["location"]
