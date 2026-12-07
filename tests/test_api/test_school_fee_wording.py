"""School-fee wording (docs/school-finance/terminology.md, phase 1 part A).

Staff billing pages speak school language (fees billed / collected /
outstanding / overdue, fee collection rate), invoice statuses and payment
methods read the same everywhere, teachers never see a learner's fee
amounts (at most a three-word status the school switches on), and the
admin's own ClassUp subscription isn't filed under School fees.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.middleware import subscription as sub_mw
from app.models import Tenant
from app.models.billing import BillingInvoice
from app.models.school_class import TeacherClass
from app.models.subscription import SubscriptionPlan, TenantSubscription
from app.models.user import Role
from app.services import audit_service
from app.templates_config import templates
from app.utils.security import create_access_token
from app.web.billing import fee_collection_rate, next_payment_due
from app.web.students import (
    TEACHER_FEE_OUTSTANDING,
    TEACHER_FEE_REFER,
    TEACHER_FEE_UP_TO_DATE,
    teacher_fee_status_label,
)
from tests.test_services.test_statement_dating import _user, build_family


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def school(db: AsyncSession, test_tenant: Tenant):
    """A billing school (plan + active subscription) with a family: Rudo
    owes on open invoices due in 10 days, Tatenda is paid up, and a
    teacher who teaches their class."""
    plan = SubscriptionPlan(
        id=uuid.uuid4(), name=f"Wording plan {uuid.uuid4().hex[:6]}",
        price_monthly=Decimal("10.00"), trial_days=30, is_active=False,
        features={"billing": True, "messaging": True, "attendance_tracking": True},
    )
    db.add(plan)
    await db.flush()
    sub = TenantSubscription(
        id=uuid.uuid4(), tenant_id=test_tenant.id, plan_id=plan.id, status="ACTIVE",
        current_period_start=date.today(), current_period_end=date.today() + timedelta(days=30),
    )
    db.add(sub)
    await db.commit()
    data = await build_family(db, test_tenant)

    # Rudo's open invoices fall due in 10 days, whatever today is.
    due = date.today() + timedelta(days=10)
    await db.execute(
        update(BillingInvoice)
        .where(BillingInvoice.student_id == data["Rudo"].id)
        .values(due_date=due)
    )
    teacher = _user(test_tenant.id, Role.TEACHER.value, "teacher")
    db.add(teacher)
    await db.flush()
    db.add(TeacherClass(id=uuid.uuid4(), teacher_id=teacher.id,
                        class_id=data["Rudo"].class_id, is_primary=True))
    await db.commit()
    data.update(teacher=teacher, due=due)
    sub_id, plan_id = sub.id, plan.id

    sub_mw.invalidate_subscription_cache()
    try:
        yield data
    finally:
        sub_mw.invalidate_subscription_cache()
        audit_service.invalidate_config_cache()
        await db.rollback()
        from app.models.subscription import PlatformInvoice
        await db.execute(delete(PlatformInvoice).where(PlatformInvoice.subscription_id == sub_id))
        await db.execute(delete(TenantSubscription).where(TenantSubscription.id == sub_id))
        await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == plan_id))
        await db.commit()


async def _get(user, path: str) -> httpx.Response:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token},
    ) as client:
        return await client.get(path)


async def _post(user, path: str, data: dict) -> httpx.Response:
    token = create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token},
    ) as client:
        return await client.post(path, data=data)


async def _set_teacher_fee_status(db: AsyncSession, tenant: Tenant, on: bool) -> None:
    tenant.settings = {**(tenant.settings or {}), "billing": {"teacher_fee_status": on}}
    await db.commit()


def _section(html: str, name: str) -> str:
    """The sidebar section ``data-section=name`` up to the next section."""
    start = html.index(f'data-section="{name}"')
    nxt = html.find('data-section="', start + 1)
    return html[start: nxt if nxt != -1 else len(html)]


MONEY = re.compile(r"\$\s?\d|\d[\d,]*\.\d{2}")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_collection_rate(self):
        summary = SimpleNamespace(total_invoiced=Decimal("800"), total_collected=Decimal("600"))
        assert fee_collection_rate(summary) == 75

    def test_collection_rate_nothing_billed(self):
        summary = SimpleNamespace(total_invoiced=Decimal("0"), total_collected=Decimal("0"))
        assert fee_collection_rate(summary) is None

    def test_teacher_status_words(self):
        assert teacher_fee_status_label(Decimal("0"), 0) == TEACHER_FEE_UP_TO_DATE
        assert teacher_fee_status_label(Decimal("-50"), 0) == TEACHER_FEE_UP_TO_DATE
        assert teacher_fee_status_label(Decimal("100"), 0) == TEACHER_FEE_OUTSTANDING
        assert teacher_fee_status_label(Decimal("100"), 1) == TEACHER_FEE_REFER

    def test_next_payment_due_earliest_open_invoice(self):
        today = date(2026, 6, 1)

        def row(due, balance, mod="due"):
            return {"invoice": SimpleNamespace(due_date=due, balance=Decimal(balance)), "status_mod": mod}

        fees = [
            {"to_pay": [row(date(2026, 6, 20), "100"), row(date(2026, 6, 10), "40")]},
            {"to_pay": [row(date(2026, 6, 10), "60"), row(date(2026, 5, 1), "999", "overdue")]},
        ]
        assert next_payment_due(fees, today) == {"date": date(2026, 6, 10), "amount": Decimal("100")}
        assert next_payment_due([{"to_pay": []}], today) is None


class TestSharedMacros:
    def render(self, src: str) -> str:
        return templates.env.from_string(
            '{% from "billing/_status.html" import invoice_status, payment_method, '
            'invoice_status_options %}' + src
        ).render()

    @pytest.mark.parametrize("stored,words", [
        ("DRAFT", "Draft"), ("SENT", "Awaiting payment"), ("PARTIALLY_PAID", "Part-paid"),
        ("PAID", "Paid in full"), ("OVERDUE", "Overdue"), ("CANCELLED", "Cancelled"),
    ])
    def test_status_words(self, stored, words):
        html = self.render("{{ invoice_status('%s') }}" % stored)
        assert f">{words}</span>" in html
        assert stored not in html

    def test_status_filter_options(self):
        html = self.render("{{ invoice_status_options('PAID') }}")
        assert '<option value="PAID" selected>Paid in full</option>' in html
        assert ">Awaiting payment<" in html

    @pytest.mark.parametrize("stored,words", [
        ("CASH", "Cash"), ("BANK_TRANSFER", "Bank transfer"), ("EFT", "EFT"),
        ("CARD", "Card"), ("CHEQUE", "Cheque"), ("OTHER", "Other"),
    ])
    def test_payment_method_words(self, stored, words):
        assert self.render("{{ payment_method('%s') }}" % stored) == words


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


class TestStaffPages:
    async def test_dashboard_tiles_and_rate(self, school):

        resp = await _get(school["admin"], "/billing")
        assert resp.status_code == 200
        html = resp.text
        for label in ("Fees billed", "Fees collected", "Outstanding school fees",
                      "Overdue school fees", "Fee collection rate"):
            assert label in html
        for link in ("What the school charges", "School fee invoices", "Payments received",
                     "Record many payments at once", "Outstanding fees by age"):
            assert link in html
        assert "Arrears" not in html
        # Billed (sent, not draft/cancelled): Tatenda 3,300 + Rudo 3,300 +
        # Pia 1,000 + Stranger 77 = 7,677. Collected on those: 3,300 +
        # 1,000 + 1,500 = 5,800 -> 75.6% -> 76%.
        assert ">76%<" in html

    async def test_payments_list_uses_plain_method_words(self, school):
        html = (await _get(school["admin"], "/billing/payments")).text
        assert "Bank transfer" in html
        assert "BANK TRANSFER" not in html and ">BANK_TRANSFER<" not in html

    async def test_invoice_list_status_words(self, school):
        html = (await _get(school["admin"], "/billing/invoices")).text
        assert "Every school fee invoice, and what&#39;s still owed" in html or \
            "Every school fee invoice, and what's still owed" in html
        assert "Part-paid" in html and "Awaiting payment" in html
        assert "Partially Paid" not in html

    async def test_invoice_detail_staff_wording(self, school, db):
        inv_id = (await db.execute(
            BillingInvoice.__table__.select().where(BillingInvoice.student_id == school["Rudo"].id,
                                                    BillingInvoice.status == "SENT")
        )).first().id
        html = (await _get(school["admin"], f"/billing/invoices/{inv_id}")).text
        for words in ("Fees on this invoice", "Still owed", "Record a payment", "Period", "Created by"):
            assert words in html
        for old in ("Line Items", "Unit Price", "Balance Outstanding", "Payment Summary", "Billing Period"):
            assert old not in html

    async def test_invoice_payment_form_is_a_popup(self, school, db):
        """The payment form sits in a dialog opened from a "Record a payment"
        button at the top of the invoice, not open on the page."""
        inv_id = (await db.execute(
            BillingInvoice.__table__.select().where(BillingInvoice.student_id == school["Rudo"].id,
                                                    BillingInvoice.status == "SENT")
        )).first().id
        html = (await _get(school["admin"], f"/billing/invoices/{inv_id}")).text
        assert "data-open-record-payment" in html
        dialog_at = html.index('<dialog id="record-payment-modal"')
        assert dialog_at < html.index('id="record-payment-form"') < html.index("</dialog>", dialog_at)
        assert 'data-onclick="closeRecordPayment()"' in html

    async def test_payment_row_amount_and_note_stay_together(self, school, db):
        """On phones each cell is a label/value row: the amount and its
        "of a ... payment" note must be one block, not two loose pieces.
        An overpayment makes the note appear (the rest is account credit)."""
        inv = (await db.execute(
            BillingInvoice.__table__.select().where(BillingInvoice.student_id == school["Rudo"].id,
                                                    BillingInvoice.status == "SENT")
        )).first()
        admin = school["admin"]
        token = create_access_token(admin.id, admin.tenant_id, admin.role, "Admin")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver",
                                     cookies={"access_token": token}) as client:
            resp = await client.post("/api/v1/billing/payments", json={
                "invoice_id": str(inv.id), "amount": str(inv.balance + 100),
                "payment_method": "CASH", "payment_date": date.today().isoformat(),
            })
        assert resp.status_code in (200, 201), resp.text
        html = (await _get(admin, f"/billing/invoices/{inv.id}")).text
        at = html.index('data-label="Towards this invoice"')
        cell = html[at:html.index("</td>", at)]
        assert "data-towards-invoice" in cell and "payment</span>" in cell
        block = cell[cell.index("data-towards-invoice"):]
        assert f"{inv.balance:.2f}" in block and "of a" in block

    async def test_paid_invoice_has_no_payment_popup(self, school, db):
        inv = (await db.execute(
            BillingInvoice.__table__.select().where(BillingInvoice.status == "PAID",
                                                    BillingInvoice.tenant_id == school["tenant"].id)
        )).first()
        if inv is None:
            pytest.skip("seed has no paid invoice")
        html = (await _get(school["admin"], f"/billing/invoices/{inv.id}")).text
        assert '<dialog id="record-payment-modal"' not in html
        assert "data-open-record-payment" not in html

    async def test_arrears_page_and_csv(self, school):
        html = (await _get(school["admin"], "/billing/arrears")).text
        assert "Outstanding fees by age" in html and "Which families owe, and for how long" in html
        assert "Over 90 days overdue" in html and "Not yet due" in html
        csv_text = (await _get(school["admin"], "/billing/arrears/export/csv")).text
        header = csv_text.splitlines()[0]
        assert header.startswith("Learner,Class,Fees billed,Paid,Outstanding,Not yet due")

    async def test_sidebar_subscription_not_under_school_fees(self, school):
        html = (await _get(school["admin"], "/billing")).text
        finance = _section(html, "finance")
        assert 'href="/billing"' in finance and "School fees" in finance
        assert "Accounts" not in finance or 'href="/accounting"' in finance
        assert 'href="/subscription"' not in finance
        assert 'href="/subscription"' in _section(html, "setup")


class TestParentStatement:
    async def test_next_payment_due_and_words(self, school):
        resp = await _get(school["parent"], f"/billing/statement?child_id={school['Rudo'].id}")
        assert resp.status_code == 200
        html = resp.text
        assert f"Next payment due: {school['due'].strftime('%d %b %Y')} &middot; $2,300.00" in html
        assert "Family outstanding balance" in html  # three children on the account
        for words in ("Fees due", "Payment history", "Account statement",
                      "How to pay", "Download invoice"):
            assert words in html


class TestTeacherView:
    async def test_admin_sees_financials_tab(self, school):
        html = (await _get(school["admin"], f"/students/{school['Rudo'].id}")).text
        assert 'data-tab="financials"' in html and 'data-tab-panel="financials"' in html
        assert "Account statement" in html

    async def test_teacher_has_no_financials_and_no_badge_by_default(self, school):
        resp = await _get(school["teacher"], f"/students/{school['Rudo'].id}")
        assert resp.status_code == 200
        html = resp.text
        assert "Financials" not in html
        assert 'data-tab-panel="financials"' not in html
        assert "data-teacher-fee-status" not in html
        assert "/api/v1/billing" not in html

    @pytest.mark.parametrize("kid,words", [
        ("Rudo", TEACHER_FEE_OUTSTANDING), ("Tatenda", TEACHER_FEE_UP_TO_DATE),
    ])
    async def test_teacher_badge_when_switched_on(self, school, db, kid, words):
        await _set_teacher_fee_status(db, school["tenant"], True)
        html = (await _get(school["teacher"], f"/students/{school[kid].id}")).text
        badge = re.search(r"<p class=\"mt-3\" data-teacher-fee-status>(.*?)</p>", html, re.S).group(1)
        assert words in badge
        assert not MONEY.search(badge)
        assert "Financials" not in html
        for amount in ("2,300.00", "1,100.00", "$"):
            assert amount not in badge

    async def test_teacher_badge_overdue_refers_to_office(self, school, db):
        await _set_teacher_fee_status(db, school["tenant"], True)
        await db.execute(
            update(BillingInvoice)
            .where(BillingInvoice.student_id == school["Rudo"].id, BillingInvoice.status == "SENT")
            .values(status="OVERDUE")
        )
        await db.commit()
        html = (await _get(school["teacher"], f"/students/{school['Rudo'].id}")).text
        assert TEACHER_FEE_REFER in html
        assert "2,300.00" not in html

    async def test_settings_toggle_saves(self, school, db):
        admin = school["admin"]
        page = (await _get(admin, "/settings/billing")).text
        assert 'name="billing_teacher_fee_status"' in page and "never shows amounts" in page
        resp = await _post(admin, "/settings/billing", {
            "billing_currency": "USD", "billing_teacher_fee_status": "on",
            "billing_overdue_reminder_interval_days": "7",
        })
        assert resp.status_code == 302
        await db.refresh(school["tenant"])
        assert school["tenant"].settings["billing"]["teacher_fee_status"] is True
        resp = await _post(admin, "/settings/billing", {
            "billing_currency": "USD", "billing_overdue_reminder_interval_days": "7",
        })
        await db.refresh(school["tenant"])
        assert school["tenant"].settings["billing"]["teacher_fee_status"] is False


async def test_prorate_switch_and_fee_messages_tab(school, db):
    """Settings → Billing links to Fee messages and saves the pro-rata
    switch the invoice runs read."""
    admin = school["admin"]
    page = (await _get(admin, "/settings/billing")).text
    assert 'href="/settings/fee-messages"' in page
    assert 'name="billing_prorate_new_enrolments"' in page
    await _post(admin, "/settings/billing", {
        "billing_currency": "USD", "billing_overdue_reminder_interval_days": "7",
        "billing_prorate_new_enrolments": "on",
    })
    await db.refresh(school["tenant"])
    assert school["tenant"].settings["billing"]["prorate_new_enrolments"] is True


def test_school_words_mid_sentence_are_lower_case():
    """Schools that saved "Parents" read "which parents still owe" in a
    sentence; acronyms stay as typed."""
    from types import SimpleNamespace

    from app.services.terminology import term_for

    school = SimpleNamespace(settings={"terminology": {"parents": "Parents", "bursar": "SGB treasurer"}})
    assert term_for(school, "parents") == "parents"
    assert term_for(school, "parents", cap=True) == "Parents"
    assert term_for(school, "bursar") == "SGB treasurer"
