"""School-editable fee messages (docs/school-finance/terminology.md §6).

Defaults, school overrides, safe placeholder filling, HTML escaping,
length limits, the three fee emails using the school's text, and the
Settings → Fee messages page (admin only).
"""

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from app.models import Tenant, User
from app.models.user import Role
from app.services import fee_messages
from app.services.email_service import EmailService
from app.utils.security import create_access_token, hash_password

ALL_VALUES = {
    "guardian_name": "Thandi",
    "student_name": "Sipho Dlamini",
    "school_name": "Sunrise Primary",
    "invoice_number": "INV-2027-0042",
    "invoice_amount": "R 4,500.00",
    "outstanding_amount": "R 2,000.00",
    "amount_paid": "R 2,500.00",
    "due_date": "31 Jan 2027",
    "billing_period": "1 Jan 2027 to 31 Mar 2027",
    "payment_link": "https://example.test/billing",
    "school_phone": "011 555 0123",
    "school_email": "office@sunrise.test",
    "instalment_number": "2 of 4",
    "instalment_amount": "R 1,125.00",
    "arrangement_total": "R 4,500.00",
    "instalments_summary": "4 monthly instalments",
    "first_instalment_amount": "R 1,125.00",
    "first_instalment_date": "15 Jan 2027",
}


def _school(templates=None, **kw):
    settings = {"billing": {"message_templates": templates}} if templates is not None else {}
    return SimpleNamespace(settings=settings, name=kw.get("name", "Sunrise Primary"),
                           phone=kw.get("phone"), email=kw.get("email"))


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", [k for k, _t, _w in fee_messages.TEMPLATE_KEYS])
def test_defaults_render_with_every_variable(key):
    subject, body = fee_messages.render(None, key, ALL_VALUES)
    assert "{{" not in subject and "{{" not in body
    assert "Sipho Dlamini" in body
    assert body.startswith("Dear Thandi,")
    assert body.rstrip().endswith("Sunrise Primary Administration")


def test_default_wording_matches_the_standard():
    _s, body = fee_messages.render(None, "invoice_issued", ALL_VALUES)
    assert ("Please find attached the school fee invoice for Sipho Dlamini for "
            "1 Jan 2027 to 31 Mar 2027. The amount payable is R 4,500.00, with payment "
            "due on 31 Jan 2027.") in body
    _s, body = fee_messages.render(None, "overdue_reminder", ALL_VALUES)
    assert "remain outstanding. The current outstanding balance is R 2,000.00." in body
    _s, body = fee_messages.render(None, "payment_reminder", ALL_VALUES)
    assert "friendly reminder that the school fees for Sipho Dlamini are due on 31 Jan 2027" in body
    _s, body = fee_messages.render(None, "payment_received", ALL_VALUES)
    assert "Thank you. We have received your payment of R 2,500.00 for Sipho Dlamini" in body


def test_school_override_is_used_and_blank_fields_fall_back():
    school = _school({"overdue_reminder": {"subject": "Fees for {{ student_name }}", "body": ""}})
    subject, body = fee_messages.render(school, "overdue_reminder", ALL_VALUES)
    assert subject == "Fees for Sipho Dlamini"
    assert body == fee_messages.render(None, "overdue_reminder", ALL_VALUES)[1]
    assert fee_messages.template_for(school, "overdue_reminder")["customised"] is True
    assert fee_messages.template_for(school, "invoice_issued")["customised"] is False


def test_unknown_placeholder_and_code_are_left_untouched():
    school = _school({"invoice_issued": {
        "subject": "Invoice {{invoice_number}}",
        "body": "Hi {{ parent_nme }} {{ guardian_name.__class__ }} {% if 1 %}x{% endif %} {0} {{school_name}}",
    }})
    _subject, body = fee_messages.render(school, "invoice_issued", ALL_VALUES)
    assert "{{ parent_nme }}" in body
    assert "{{ guardian_name.__class__ }}" in body
    assert "{% if 1 %}x{% endif %} {0}" in body
    assert body.endswith("Sunrise Primary")
    assert fee_messages.unknown_placeholders(body) == ["parent_nme"]


def test_values_are_not_re_expanded():
    """A value that itself looks like a placeholder is inserted as text."""
    values = {**ALL_VALUES, "guardian_name": "{{school_name}}"}
    _s, body = fee_messages.render(None, "invoice_issued", values)
    assert body.startswith("Dear {{school_name}},")


def test_html_is_escaped_in_the_email_body():
    school = _school({"invoice_issued": {"subject": "S", "body": "<b>Hello</b> {{guardian_name}}\nline 2\n\nPara 2"}})
    values = {**ALL_VALUES, "guardian_name": "<script>alert(1)</script>"}
    _subject, html = fee_messages.render_html(school, "invoice_issued", values)
    assert "<script>" not in html and "<b>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;b&gt;Hello&lt;/b&gt;" in html
    assert "<br>line 2" in html
    assert html.count("<p ") == 2


def test_subject_is_one_line():
    school = _school({"invoice_issued": {"subject": "A {{student_name}}", "body": "B"}})
    subject, _b = fee_messages.render(school, "invoice_issued",
                                      {**ALL_VALUES, "student_name": "X\r\nBcc: evil@test"})
    assert "\n" not in subject and "\r" not in subject


def test_length_validation():
    assert fee_messages.validate("ok", "ok") == []
    assert fee_messages.validate("x" * 200, "y" * 4000) == []
    assert fee_messages.validate("x" * 201, "ok")
    assert fee_messages.validate("ok", "y" * 4001)
    assert fee_messages.validate("  ", "ok")
    assert fee_messages.validate("ok", "")


def test_billing_period_text():
    inv = SimpleNamespace(billing_period_start=date(2027, 1, 1), billing_period_end=date(2027, 3, 31),
                          due_date=date(2027, 1, 31))
    assert fee_messages.billing_period_text(inv) == "1 Jan 2027 to 31 Mar 2027"
    inv = SimpleNamespace(billing_period_start=None, billing_period_end=None, due_date=date(2027, 2, 5))
    assert fee_messages.billing_period_text(inv) == "February 2027"


# ---------------------------------------------------------------------------
# The three fee emails use the school's text (provider never called)
# ---------------------------------------------------------------------------

async def _capture(call):
    with patch.object(EmailService, "send", new=AsyncMock(return_value="m1")) as send:
        svc = EmailService()
        await call(svc)
    kw = send.await_args.kwargs
    return kw["subject"], svc._render_template(kw["template_name"], kw["context"])


async def test_invoice_email_uses_school_template():
    school = _school({"invoice_issued": {
        "subject": "Fees {{invoice_number}} - {{student_name}}",
        "body": "Good day {{guardian_name}},\n\nFees for {{billing_period}}: {{invoice_amount}}.\n\n{{school_name}} Bursar",
    }}, phone="011 1")
    subject, html = await _capture(lambda svc: svc.send_invoice_notification(
        to="p@test.local", parent_name="Thandi", student_name="Sipho", invoice_number="INV-1",
        total_amount="100.00", due_date="31 Jan 2027", view_url="https://x.test/billing",
        tenant_name="Sunrise Primary", currency="R", tenant=school,
        billing_period="Term 1", line_items=[{"description": "Tuition", "quantity": 1, "total_amount": 100.0}],
        banking_details="ABSA 123",
    ))
    assert subject == "Fees INV-1 - Sipho"
    assert "Good day Thandi," in html and "Fees for Term 1: R 100.00." in html
    assert "Sunrise Primary Bursar" in html
    assert "Tuition" in html and "ABSA 123" in html  # structure kept
    assert "Hi Thandi" not in html


async def test_default_emails_read_as_school_office():
    subject, html = await _capture(lambda svc: svc.send_overdue_reminder(
        to="p@test.local", parent_name="Thandi", student_name="Sipho", invoice_number="INV-1",
        outstanding_balance="R700.00", due_date="1 Jan 2027", view_url="https://x.test",
        tenant_name="Sunrise Primary"))
    assert subject == "School fees outstanding for Sipho"
    assert "Our records indicate that the school fees for Sipho remain outstanding" in html
    assert "Sunrise Primary Administration" in html

    subject, html = await _capture(lambda svc: svc.send_payment_confirmation(
        to="p@test.local", parent_name="Thandi", student_name="Sipho", invoice_number="INV-1",
        payment_amount="R400.00", remaining_balance="R300.00", payment_method="Cash",
        view_url="https://x.test", tenant_name="Sunrise Primary"))
    assert subject == "Payment received for Sipho"
    assert "We have received your payment of R400.00 for Sipho" in html


# ---------------------------------------------------------------------------
# Settings → Fee messages
# ---------------------------------------------------------------------------

def _client(user: User) -> httpx.AsyncClient:
    from app.main import app

    token = create_access_token(user.id, user.tenant_id, user.role, user.first_name)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                             cookies={"access_token": token})


def _form(**overrides):
    data = {}
    for key, _t, _w in fee_messages.TEMPLATE_KEYS:
        data[f"subject_{key}"] = fee_messages.DEFAULT_TEMPLATES[key]["subject"]
        data[f"body_{key}"] = fee_messages.DEFAULT_TEMPLATES[key]["body"]
    data.update(overrides)
    return data


async def _saved(db, tenant_id):
    t = (await db.execute(select(Tenant).where(Tenant.id == tenant_id)
                          .execution_options(populate_existing=True))).scalar_one()
    return ((t.settings or {}).get("billing") or {}).get("message_templates")


async def test_settings_page_shows_and_saves(db, test_tenant, test_admin):
    async with _client(test_admin) as c:
        page = await c.get("/settings/fee-messages")
        assert page.status_code == 200
        assert "Messages to parents" in page.text
        assert "Restore default" in page.text
        assert "can&#39;t be edited here" in page.text or "can't be edited here" in page.text
        assert "{{guardian_name}}" in page.text  # variable list
        assert "Dear Thandi," in page.text  # preview with sample values

        r = await c.post("/settings/fee-messages", data=_form(**{
            "subject_overdue_reminder": "Fees for {{student_name}}",
            "body_overdue_reminder": "Dear {{guardian_name}},\r\n\r\nPlease pay.\r\n{{school_name}}",
        }))
        assert r.status_code == 302
    saved = await _saved(db, test_tenant.id)
    # Only what differs from the default is stored, with plain line ends.
    assert saved == {"overdue_reminder": {
        "subject": "Fees for {{student_name}}",
        "body": "Dear {{guardian_name}},\n\nPlease pay.\n{{school_name}}",
    }}
    async with _client(test_admin) as c:
        page = await c.get("/settings/fee-messages")
    assert "Fees for Sipho Dlamini" in page.text  # preview of the saved text

    # Posting the defaults again (Restore default + save) clears the override.
    async with _client(test_admin) as c:
        r = await c.post("/settings/fee-messages", data=_form())
        assert r.status_code == 302
    assert await _saved(db, test_tenant.id) == {}


async def test_settings_rejects_too_long_text(db, test_tenant, test_admin):
    async with _client(test_admin) as c:
        r = await c.post("/settings/fee-messages", data=_form(**{
            "subject_invoice_issued": "x" * 201, "body_payment_received": "y" * 4001}))
    assert r.status_code == 422
    assert "Nothing was saved" in r.text
    assert "200 characters or fewer" in r.text and "4000 characters or fewer" in r.text
    assert await _saved(db, test_tenant.id) in (None, {})


@pytest.mark.parametrize("role", [Role.TEACHER, Role.PARENT])
async def test_settings_refused_for_teachers_and_parents(db, test_tenant, role):
    user = User(id=uuid.uuid4(), tenant_id=test_tenant.id, email=f"u-{uuid.uuid4().hex[:8]}@test.local",
                password_hash=hash_password("testpass123"), first_name="U", last_name="X",
                role=role.value, is_active=True, language="en")
    db.add(user)
    await db.commit()
    async with _client(user) as c:
        page = await c.get("/settings/fee-messages")
        r = await c.post("/settings/fee-messages", data=_form(**{"subject_invoice_issued": "Hacked"}))
    assert page.status_code in (302, 303, 307) and "Messages to parents" not in page.text
    assert r.status_code in (302, 303, 307)
    assert await _saved(db, test_tenant.id) is None
