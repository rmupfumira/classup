"""Accounting transaction lists: query budget and unchanged rows.

Each income row linked to a pupil used to pull in the pupil's class, grade,
grading system, teachers and parents (and each user their own links), so
/accounting/income ran ~40 statements on the demo school and grew with
the number of pupils on the page. The list, the income/expenses pages
and the CSV now load only the names they show.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal

import httpx
import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.models import ParentStudent, SchoolClass, Student, TeacherClass, Tenant, User
from app.models.user import Role
from app.services.accounting_service import get_accounting_service
from app.utils.security import create_access_token, hash_password
from app.utils.tenant_context import _tenant_id

TODAY = date.today()
_QUERIES = re.compile(r'desc="(\d+) queries')

# Warm count on the fixture books + 2.
BUDGET = {
    "/accounting/income": 15,
    "/accounting/expenses": 15,
    "/api/v1/accounting/transactions?page_size=100": 11,
    "/api/v1/accounting/transactions.csv": 11,
}


def _client(user: User) -> httpx.AsyncClient:
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token}, headers={"Authorization": f"Bearer {token}"},
    )


async def _get(user: User, path: str) -> tuple[httpx.Response, int]:
    async with _client(user) as c:
        await c.get(path)  # warm
        resp = await c.get(path)
    assert resp.status_code == 200, (path, resp.status_code, resp.text[:300])
    m = _QUERIES.search(resp.headers.get("server-timing", ""))
    assert m, resp.headers.get("server-timing")
    return resp, int(m.group(1))


class _Books:
    def __init__(self, db, tenant: Tenant, admin: User):
        self.db, self.tenant, self.admin = db, tenant, admin
        self.svc = get_accounting_service()
        self.n = 0

    async def setup(self):
        t = self.tenant
        t.settings = {**(t.settings or {}),
                      "features": {**(t.settings or {}).get("features", {}), "accounting": True}}
        flag_modified(t, "settings")
        await self.db.commit()
        await self.svc.seed_defaults_for_tenant(self.db, t.id)
        await self.db.commit()
        self.home = (await self.svc.list_bank_accounts(self.db))[0]
        self.savings = await self.svc.create_bank_account(self.db, name="Savings WP7")
        self.vendor = await self.svc.create_vendor(self.db, name="Stationery WP7")
        self.fees = await self.svc.get_account_by_code(self.db, "4030")  # 4000 is billing-only
        self.rent = await self.svc.get_account_by_code(self.db, "5010")
        await self.svc.record_expense(self.db, date_=TODAY, amount=Decimal("300"),
                                      account_id=self.rent.id, bank_account_id=self.home.id,
                                      vendor_id=self.vendor.id, description="Rent WP7")
        await self.svc.record_transfer(self.db, date_=TODAY, amount=Decimal("50"),
                                       from_bank_id=self.home.id, to_bank_id=self.savings.id,
                                       description="Move WP7")
        await self.db.commit()

    async def add_pupils(self, count: int):
        """Pupils in their own class with a teacher and a parent, each paying fees."""
        tid = self.tenant.id
        _tenant_id.set(tid)  # a request in between resets the context
        for _ in range(count):
            self.n += 1
            cls = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name=f"Class WP7 {self.n}",
                              is_active=True, grade_level="Grade 1")
            teacher = User(id=uuid.uuid4(), tenant_id=tid, email=f"t{self.n}.{uuid.uuid4().hex[:6]}@example.com",
                           password_hash=hash_password("x"), first_name="Teach", last_name=f"N{self.n}",
                           role=Role.TEACHER.value, is_active=True)
            parent = User(id=uuid.uuid4(), tenant_id=tid, email=f"p{self.n}.{uuid.uuid4().hex[:6]}@example.com",
                          password_hash=hash_password("x"), first_name="Par", last_name=f"N{self.n}",
                          role=Role.PARENT.value, is_active=True)
            pupil = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Pupil",
                            last_name=f"Wp7n{self.n}", class_id=cls.id, is_active=True)
            self.db.add_all([cls, teacher, parent])
            await self.db.flush()
            self.db.add_all([pupil, TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id,
                                                 class_id=cls.id, is_primary=True)])
            await self.db.flush()
            self.db.add(ParentStudent(id=uuid.uuid4(), parent_id=parent.id, student_id=pupil.id,
                                      relationship_type="PARENT", is_primary=True))
            await self.svc.record_income(self.db, date_=TODAY, amount=Decimal("100"),
                                         account_id=self.fees.id, bank_account_id=self.home.id,
                                         student_id=pupil.id, description=f"Fees {self.n}")
        await self.db.commit()


@pytest.fixture
async def books(db, test_tenant, test_admin):
    b = _Books(db, test_tenant, test_admin)
    await b.setup()
    await b.add_pupils(2)
    return b


@pytest.mark.parametrize("path", list(BUDGET))
async def test_within_budget_and_flat_with_more_pupils(books, path):
    _, before = await _get(books.admin, path)
    assert before <= BUDGET[path], f"{path}: {before} queries (budget {BUDGET[path]})"
    await books.add_pupils(5)
    _, after = await _get(books.admin, path)
    assert after <= before, f"{path}: {before} -> {after} queries with 5 more pupils"


async def test_rows_still_carry_every_name(books):
    resp, _ = await _get(books.admin, "/api/v1/accounting/transactions?page_size=100")
    rows = {t["description"]: t for t in resp.json()["data"]}
    fees = rows["Fees 1"]
    assert (fees["account_code"], fees["bank_account_name"], fees["student_name"]) == (
        "4030", books.home.name, "Pupil Wp7n1")
    rent = rows["Rent WP7"]
    assert (rent["vendor_name"], rent["account_code"]) == ("Stationery WP7", "5010")
    move = rows["Move WP7"]
    assert (move["bank_account_name"], move["transfer_to_bank_account_name"]) == (
        books.home.name, "Savings WP7")

    csv = (await _get(books.admin, "/api/v1/accounting/transactions.csv"))[0].text
    assert "Pupil Wp7n2" in csv and "Stationery WP7" in csv and "Savings WP7" in csv


async def test_pages_show_the_rows(books):
    income = (await _get(books.admin, "/accounting/income"))[0].text
    assert "Fees 1" in income and "Pupil Wp7n2" in income
    expenses = (await _get(books.admin, "/accounting/expenses"))[0].text
    assert "Rent WP7" in expenses and "Stationery WP7" in expenses
