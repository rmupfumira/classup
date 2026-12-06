"""Direct PDF sharing: who may generate each PDF, filenames, audit, emails."""

import json
import re
import shutil
import subprocess
import threading
import uuid
import zlib
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from starlette.requests import Request

from app.exceptions import ForbiddenException, NotFoundException
from app.models import (
    AttendanceRecord, AuditLog, BillingInvoice, BillingPayment, BillingPaymentAllocation, DailyReport,
    ParentStudent, SchoolClass, Student, Tenant, User,
)
from app.models.enrollment import StudentEnrollment
from app.models.report import ReportTemplate
from app.models.school_class import TeacherClass
from app.models.user import Role
from app.services.pdf_share import audit_pdf, safe_pdf_filename
from app.utils.security import hash_password
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id
from app.web.attendance import student_attendance_pdf
from app.web.billing import invoice_pdf, payment_receipt_pdf, student_statement_pdf
from app.web.reports import report_pdf
from app.web.students import students_export_pdf

ROOT = Path(__file__).resolve().parents[2]
DENIED = (NotFoundException, ForbiddenException)


def _request(intent=None):
    return Request({
        "type": "http", "method": "GET", "path": "/x", "raw_path": b"/x",
        "query_string": f"intent={intent}".encode() if intent else b"",
        "headers": [(b"user-agent", b"pytest")],
        "scheme": "http", "server": ("testserver", 80), "client": ("127.0.0.1", 1),
        "root_path": "", "state": {},
    })


def _page_request(w):
    from app.main import app
    req = _request()
    req.scope.update(app=app, state={"tenant": w["tenant"]}, headers=[(b"host", b"testserver")])
    return req


@contextmanager
def viewing_as(user):
    toks = (_tenant_id.set(user.tenant_id), _current_user_role.set(user.role), _current_user_id.set(user.id))
    try:
        yield
    finally:
        for var, tok in zip((_tenant_id, _current_user_role, _current_user_id), toks):
            var.reset(tok)


@pytest_asyncio.fixture
async def world(db, test_tenant, test_class, test_admin, test_teacher):
    tid = test_tenant.id
    test_tenant.settings = {**(test_tenant.settings or {}), "billing_currency": "USD"}

    def user(first, role=Role.PARENT.value, tenant_id=tid):
        return User(id=uuid.uuid4(), tenant_id=tenant_id, email=f"{first}-{uuid.uuid4().hex[:8]}@pdf.test",
                    password_hash=hash_password("x"), first_name=first, last_name="Pdf", role=role, is_active=True)

    other_tenant = Tenant(id=uuid.uuid4(), name="Elsewhere", slug=f"else-{uuid.uuid4().hex[:8]}",
                          email="e@pdf.test", education_type="PRIMARY_SCHOOL", settings={}, is_active=True)
    other_tenant_id = other_tenant.id
    other_class = SchoolClass(id=uuid.uuid4(), tenant_id=tid, name="Other class", is_active=True)
    db.add_all([other_tenant, other_class])
    await db.flush()
    parent, parent_b = user("Pat"), user("Bea")
    other_admin = user("Far", Role.SCHOOL_ADMIN.value, other_tenant.id)
    stranger = user("Teach", Role.TEACHER.value)
    kid = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Rudo", last_name="Masuku",
                  class_id=test_class.id, is_active=True)
    kid_b = Student(id=uuid.uuid4(), tenant_id=tid, first_name="Olly", last_name="Other",
                    class_id=other_class.id, is_active=True)
    tmpl = ReportTemplate(id=uuid.uuid4(), tenant_id=tid, name="Report Card", report_type="REPORT_CARD",
                          frequency="TERMLY", sections=[], is_active=True)
    db.add_all([parent, parent_b, other_admin, stranger, kid, kid_b, tmpl])
    await db.flush()
    for p, s in ((parent, kid), (parent_b, kid_b)):
        db.add(ParentStudent(id=uuid.uuid4(), parent_id=p.id, student_id=s.id,
                             relationship_type="PARENT", is_primary=True))
    db.add_all([
        TeacherClass(id=uuid.uuid4(), teacher_id=test_teacher.id, class_id=test_class.id, is_primary=True),
        TeacherClass(id=uuid.uuid4(), teacher_id=stranger.id, class_id=other_class.id, is_primary=True),
    ])

    def report(status, day):
        return DailyReport(id=uuid.uuid4(), tenant_id=tid, student_id=kid.id, class_id=kid.class_id,
                           template_id=tmpl.id, report_date=day, report_data={"sections": {}}, status=status,
                           finalized_at=datetime.now(timezone.utc) if status == "FINALIZED" else None,
                           created_by=test_admin.id)

    def invoice(status, paid="0.00"):
        return BillingInvoice(id=uuid.uuid4(), tenant_id=tid, student_id=kid.id,
                              invoice_number=f"INV-T-{uuid.uuid4().hex[:6]}", due_date=date.today(),
                              subtotal=Decimal("1100"), total_amount=Decimal("1100"), amount_paid=Decimal(paid),
                              balance=Decimal("1100") - Decimal(paid), status=status, created_by=test_admin.id)

    w = {
        "admin": test_admin, "teacher": test_teacher, "stranger": stranger, "parent": parent,
        "parent_b": parent_b, "other_admin": other_admin, "kid": kid, "tenant": test_tenant,
        "report": report("FINALIZED", date.today()),
        "draft_report": report("DRAFT", date.today() - timedelta(days=1)),
        "invoice": invoice("PARTIALLY_PAID", "400.00"), "draft_invoice": invoice("DRAFT"),
    }
    db.add_all([w[k] for k in ("report", "draft_report", "invoice", "draft_invoice")])
    await db.flush()

    def payment(inv, amount, ref="EFT-9"):
        return BillingPayment(id=uuid.uuid4(), tenant_id=tid, invoice_id=inv.id, student_id=kid.id,
                              amount=Decimal(amount), payment_method="EFT", reference_number=ref,
                              payment_date=date.today(), recorded_by=test_admin.id)
    w["payment"], w["draft_payment"] = payment(w["invoice"], "400"), payment(w["draft_invoice"], "50", "EFT-10")
    w["deleted_payment"] = payment(w["invoice"], "999")
    w["deleted_payment"].deleted_at = datetime.now(timezone.utc)
    db.add_all([w["payment"], w["draft_payment"], w["deleted_payment"], AttendanceRecord(
        id=uuid.uuid4(), tenant_id=tid, student_id=kid.id, class_id=kid.class_id, date=date.today(),
        status="LATE", recorded_by=test_admin.id)])
    await db.flush()
    # Each payment's match to its invoice, as recording (or the Phase 5
    # data migration) leaves it.
    db.add_all([BillingPaymentAllocation(
        id=uuid.uuid4(), tenant_id=tid, payment_id=p.id, invoice_id=p.invoice_id, student_id=kid.id,
        amount=p.amount, source="MIGRATION") for p in (w["payment"], w["draft_payment"])])
    await db.commit()
    db.expire_all()
    for obj in w.values():
        await db.refresh(obj)
    yield w
    await db.execute(delete(AuditLog).where(AuditLog.tenant_id == other_tenant_id))
    await db.execute(delete(Tenant).where(Tenant.id == other_tenant_id))
    await db.commit()


async def fetch(db, w, kind, intent="share"):
    req = _request(intent)
    if kind == "report":
        return await report_pdf(req, w["report"].id, db)
    if kind == "invoice":
        return await invoice_pdf(req, w["invoice"].id, db)
    if kind == "statement":
        return await student_statement_pdf(req, w["kid"].id, db)
    if kind == "receipt":
        return await payment_receipt_pdf(req, w["payment"].id, db)
    return await student_attendance_pdf(req, w["kid"].id, None, None, db)


async def is_denied(db, w, kind):
    """Refused, or the report route's redirect to /reports; never PDF bytes."""
    try:
        resp = await fetch(db, w, kind)
    except DENIED:
        return True
    return resp.status_code == 302 and resp.headers["location"] == "/reports"


async def rows_by(db, user):
    return (await db.execute(select(AuditLog).where(AuditLog.user_id == user.id))).scalars().all()


KINDS = ["report", "invoice", "statement", "receipt", "attendance"]


def _text(pdf: bytes) -> str:
    """The drawn text, read straight from the content streams (fpdf2 writes
    ``(...) Tj``) so no PDF-reading package is needed and nothing skips."""
    out = []
    for raw in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf, flags=re.S):
        try:
            # Not zlib.decompress: the regex may eat a final CR that is data.
            raw = zlib.decompressobj().decompress(raw)
        except zlib.error:
            continue
        out += re.findall(rb"\(((?:\\.|[^\\)])*)\)\s*Tj", raw, flags=re.S)
    text = b" ".join(out).decode("latin-1")
    assert text.strip(), "no text could be read from the PDF"
    return re.sub(r"\\([()\\])", r"\1", text)


class TestAccess:
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("who", ["parent", "admin"])
    async def test_family_and_admin_get_the_pdf(self, db, world, kind, who):
        with viewing_as(world[who]):
            resp = await fetch(db, world, kind)
        assert resp.status_code == 200 and resp.media_type == "application/pdf"
        assert resp.body.startswith(b"%PDF")

    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("who", ["parent_b", "other_admin", "stranger"])
    async def test_other_family_tenant_and_class_denied(self, db, world, kind, who):
        with viewing_as(world[who]):
            assert await is_denied(db, world, kind)
        assert await rows_by(db, world[who]) == []

    @pytest.mark.parametrize("kind", KINDS)
    async def test_class_teacher_own_class_but_no_fees(self, db, world, kind):
        with viewing_as(world["teacher"]):
            assert await is_denied(db, world, kind) == (kind not in ("report", "attendance"))

    @pytest.mark.parametrize("kind", KINDS)
    async def test_lapsed_leaver_parent_denied(self, db, world, kind):
        """Gone over a year with nothing owing: the parent link has lapsed."""
        kid_id, long_ago = world["kid"].id, date.today() - timedelta(days=400)
        await db.execute(update(Student).where(Student.id == kid_id).values(is_active=False))
        await db.execute(update(BillingInvoice).where(BillingInvoice.student_id == kid_id)
                         .values(balance=Decimal("0"), status="PAID"))
        ended = await db.execute(update(StudentEnrollment).where(StudentEnrollment.student_id == kid_id)
                                 .values(start_date=long_ago - timedelta(days=200), end_date=long_ago))
        assert ended.rowcount, "no enrolment history: the rule would not apply"
        await db.commit()
        db.expire_all()
        for obj in world.values():
            await db.refresh(obj)
        with viewing_as(world["parent"]):
            assert await is_denied(db, world, kind)
        with viewing_as(world["admin"]):
            assert not await is_denied(db, world, kind)

    async def test_drafts_never_reach_parents(self, db, world):
        with viewing_as(world["parent"]):
            assert (await report_pdf(_request(), world["draft_report"].id, db)).status_code == 302
            with pytest.raises(DENIED):
                await invoice_pdf(_request(), world["draft_invoice"].id, db)
            with pytest.raises(DENIED):
                await payment_receipt_pdf(_request(), world["draft_payment"].id, db)
            text = _text((await fetch(db, world, "statement")).body)
        assert world["invoice"].invoice_number in text
        assert world["draft_invoice"].invoice_number not in text

    async def test_deleted_payment_has_no_receipt(self, db, world):
        with viewing_as(world["admin"]), pytest.raises(NotFoundException):
            await payment_receipt_pdf(_request(), world["deleted_payment"].id, db)

    @pytest.mark.parametrize("path", [
        "/reports/{id}/pdf", "/billing/invoices/{id}/pdf", "/billing/students/{id}/statement/pdf",
        "/billing/payments/{id}/receipt/pdf", "/attendance/student/{id}/pdf", "/students/export/pdf",
    ])
    async def test_signed_out_goes_to_login_with_next(self, path):
        from app.main import app
        path = path.format(id=uuid.uuid4()) + "?intent=share"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            resp = await c.get(path, follow_redirects=False)
        loc = urlsplit(resp.headers["location"])
        assert resp.status_code == 302 and loc.path == "/login"
        assert parse_qs(loc.query)["next"] == [path]


class TestContent:
    async def test_statement_figures(self, db, world):
        with viewing_as(world["parent"]):
            text = _text((await fetch(db, world, "statement")).body)
        # $1,100 charged (draft hidden) less the $400 payment. The $50 paid
        # against the draft is hidden with it (no unmatched credit, §5.5).
        for expected in ("Rudo Masuku", "$1,100.00", "$400.00", "$700.00"):
            assert expected in text
        assert "999" not in text and "$450.00" not in text

    async def test_receipt_shows_stored_values(self, db, world):
        with viewing_as(world["parent"]):
            text = _text((await fetch(db, world, "receipt")).body)
        for expected in ("$400.00", "EFT-9", world["invoice"].invoice_number, "$700.00"):
            assert expected in text

    async def test_attendance_lists_the_late_day(self, db, world):
        with viewing_as(world["parent"]):
            text = _text((await fetch(db, world, "attendance")).body)
        assert "Rudo Masuku" in text and "Late" in text

    @pytest.mark.parametrize("kind,pattern", [
        ("report", r"Rudo-Masuku-Report-Card-[A-Za-z0-9-]+\.pdf"),
        ("invoice", r"INV-T-[0-9a-f]+\.pdf"),
        ("statement", r"Rudo-Masuku-Fees-Statement-[0-9-]+\.pdf"),
        ("receipt", r"Rudo-Masuku-Payment-Receipt-[0-9-]+\.pdf"),
        ("attendance", r"Rudo-Masuku-Attendance-[A-Za-z0-9-]+\.pdf"),
    ])
    async def test_filename(self, db, world, kind, pattern):
        with viewing_as(world["parent"]):
            header = (await fetch(db, world, kind)).headers["content-disposition"]
        assert re.fullmatch(f'attachment; filename="{pattern}"', header), header

    @pytest.mark.parametrize("raw", ["../../etc/passwd", "a\\b", 'x"; y', "Zoe\r\nX: 1", "", None, "日"])
    def test_filename_sanitised(self, raw):
        assert re.fullmatch(r"[A-Za-z0-9-]+\.pdf", safe_pdf_filename(raw))


class TestAudit:
    @pytest.mark.parametrize("kind,doc_type,id_key", [
        ("report", "report", "report"), ("invoice", "invoice", "invoice"),
        ("statement", "fees_statement", "kid"), ("receipt", "payment_receipt", "payment"),
        ("attendance", "attendance_summary", "kid"),
    ])
    @pytest.mark.parametrize("intent", ["share", "download"])
    async def test_row_written(self, db, world, kind, doc_type, id_key, intent):
        with viewing_as(world["parent"]):
            await fetch(db, world, kind, intent)
        [row] = await rows_by(db, world["parent"])
        assert (row.action, row.resource_type, row.resource_id) == (f"pdf.{intent}", doc_type, str(world[id_key].id))
        assert row.tenant_id == world["tenant"].id and row.user_role == "PARENT"
        assert row.details["intent"] == intent

    async def test_audit_failure_never_breaks_the_pdf(self, db, world):
        svc = MagicMock(log_event=AsyncMock(side_effect=RuntimeError("audit down")))
        with patch("app.services.audit_service.get_audit_service", return_value=svc), viewing_as(world["parent"]):
            assert (await fetch(db, world, "receipt")).body.startswith(b"%PDF")
        svc.log_event.assert_awaited_once()

    async def test_unknown_intent_is_a_download(self, db, world):
        with viewing_as(world["parent"]):
            await audit_pdf(db, _request("evil"), document_type="t", document_id="1", filename="f.pdf")
        [row] = await rows_by(db, world["parent"])
        assert row.action == "pdf.download"

    async def test_student_list_export_audited(self, db, world):
        with viewing_as(world["admin"]):
            resp = await students_export_pdf(_request("share"), None, None, None, db)
        assert resp.body.startswith(b"%PDF")
        [row] = await rows_by(db, world["admin"])
        assert (row.action, row.resource_type) == ("pdf.share", "student_list")


class TestEmailAttachments:
    async def test_report_email_attaches_pdf(self, db, world):
        from app.services.report_service import get_report_service
        email = MagicMock(send_report_ready=AsyncMock())
        with viewing_as(world["admin"]), \
                patch("app.services.email_service.get_email_service", return_value=email), \
                patch("app.services.parent_notifier.notify_report_ready", AsyncMock()):
            report = await get_report_service().get_report(db, world["report"].id)
            await get_report_service()._notify_parents_report_ready(db, report)
        [att] = email.send_report_ready.await_args.kwargs["attachments"]
        assert att["content"].startswith(b"%PDF") and att["filename"].startswith("Rudo-Masuku-Report-Card")

    @pytest.mark.parametrize("broken", [False, True])
    async def test_payment_email_attaches_receipt(self, db, world, broken):
        """A receipt that can't be built must not stop the email."""
        from app.services import document_pdf
        email = MagicMock(send_payment_confirmation=AsyncMock(), notify_admins=AsyncMock())
        builder = AsyncMock(side_effect=RuntimeError if broken else document_pdf.receipt_document)
        with patch("app.services.document_pdf.receipt_document", builder):
            await send_fee_emails(db, world, email, invoice=False, reminder=False)
        attachments = email.send_payment_confirmation.await_args.kwargs["attachments"]
        if broken:
            assert attachments is None
        else:
            [att] = attachments
            assert att["content"].startswith(b"%PDF")
            assert att["filename"].startswith("Rudo-Masuku-Payment-Receipt")

    async def test_email_service_passes_attachments_on(self):
        from app.services.email_service import EmailService
        svc, files = EmailService(), [{"filename": "a.pdf", "content": b"%PDF"}]
        common = dict(to="x@x.test", parent_name="P", student_name="S", view_url="u", tenant_name="T", attachments=files)
        with patch.object(svc, "send", AsyncMock()) as send:
            await svc.send_report_ready(report_type="R", report_date="d", **common)
            await svc.send_payment_confirmation(invoice_number="I", payment_amount="1", remaining_balance="0",
                                                payment_method="Cash", **common)
            await svc.send_overdue_reminder(invoice_number="I", outstanding_balance="1", due_date="d", **common)
        assert [c.kwargs["attachments"] for c in send.await_args_list] == [files] * 3


class TestFrontEnd:
    def test_share_hook_is_never_put_on_html(self):
        """data-pdf-share on <html> turned every click into a share."""
        js = (ROOT / "app/static/js/share.js").read_text(encoding="utf-8")
        assert "documentElement.dataset.pdfShare" not in js
        assert "closest('button[data-pdf-share]')" in js

    def test_one_classup_object(self):
        assert "window.ClassUp = ClassUp;" in (ROOT / "app/static/js/app.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# QA round 1
# ---------------------------------------------------------------------------

async def lapse(db, w):
    """Make Rudo a leaver of over a year with nothing owing."""
    kid_id, long_ago = w["kid"].id, date.today() - timedelta(days=400)
    await db.execute(update(Student).where(Student.id == kid_id).values(is_active=False))
    await db.execute(update(BillingInvoice).where(BillingInvoice.student_id == kid_id)
                     .values(balance=Decimal("0"), status="PAID"))
    await db.execute(update(StudentEnrollment).where(StudentEnrollment.student_id == kid_id)
                     .values(start_date=long_ago - timedelta(days=200), end_date=long_ago))
    await db.commit()
    db.expire_all()
    for obj in w.values():
        await db.refresh(obj)


async def set_invoice(db, w, **values):
    for k, v in values.items():
        setattr(w["invoice"], k, v)
    await db.flush()


async def send_fee_emails(db, w, email, *, invoice=True, reminder=True, payment=True):
    """Queue the fee emails the way the app does (invoice sent, an overdue
    reminder from the reminder run, the payment receipt) and let the
    notification outbox send them with ``email`` as the email service."""
    from datetime import time as _time

    from app.services import billing_reminder_service as reminders
    from app.services import notification_outbox_service as outbox
    from app.services.billing_service import _statement_tz, get_billing_service

    tz = _statement_tz(w["tenant"])
    today = datetime.now(tz).date()
    if reminder:
        w["tenant"].settings = {**w["tenant"].settings, "billing_overdue_reminders_enabled": True}
        await set_invoice(db, w, status="OVERDUE", due_date=today - timedelta(days=1))
    await db.commit()
    with viewing_as(w["admin"]), patch("app.services.email_service.get_email_service", return_value=email):
        svc = get_billing_service()
        if invoice:
            await svc._queue_generated_invoice_notices(db, [w["invoice"]], w["tenant"],
                                                       version=f"test:{uuid.uuid4()}")
        if payment:
            await svc._notify_parents_payment(db, w["payment"], w["invoice"],
                                              await svc._get_parent_ids_for_student(db, w["kid"].id))
        if reminder:
            await reminders.run_due_reminders(db, w["tenant"].id,
                                              now=datetime.combine(today, _time(10), tz))
        await db.commit()
        await outbox.dispatch_until_idle(w["tenant"].id, "EMAIL")


class TestServiceWorker:
    """Runs the real sw.js in Node with a fake cache."""

    HARNESS = """
const fs = require('fs'), vm = require('vm'), [,, file, scenario] = process.argv, s = JSON.parse(scenario);
const put = [], deleted = [], handlers = {};
const caches = { open: async () => ({ put: async (r) => { put.push(r.url); }, match: async () => undefined, add: async () => {} }),
  match: async (r) => r === '/offline' ? 'OFFLINE' : undefined, keys: async () => ['classup-runtime-v6'],
  delete: async (k) => { deleted.push(k); } };
const self = { addEventListener: (n, h) => { handlers[n] = h; }, location: { origin: 'https://x' }, clients: { claim() {} }, skipWaiting() {},
  registration: { navigationPreload: { enable: async () => {} } } };
const fetch = async () => { if (s.offline) throw new Error('offline');
  return { ok: true, type: 'basic', headers: { get: () => s.cacheControl || null }, clone() { return this; } }; };
vm.runInNewContext(fs.readFileSync(file, 'utf8'), { self, caches, fetch, URL, console, Promise, clients: {}, Response: function (b) { this.body = b; } });
(async () => {
  let responded = null; const waits = [];
  if (s.activate) { handlers.activate({ waitUntil: (p) => waits.push(p) }); }
  else handlers.fetch({ request: { url: 'https://x' + s.path, method: s.method || 'GET', mode: s.mode || 'cors', headers: { get: () => s.accept || '' } },
    respondWith: (p) => { responded = p; }, waitUntil: (p) => waits.push(p) });
  const body = await responded; await Promise.all(waits); await new Promise(r => setTimeout(r, 5));
  console.log(JSON.stringify({ put, deleted, handled: responded !== null, body: typeof body === 'string' ? body : null }));
})();
"""

    def run(self, tmp_path, **scenario):
        node = shutil.which("node")
        if not node:
            pytest.fail("node is needed to run the service worker test")
        harness = tmp_path / "h.js"
        harness.write_text(self.HARNESS, encoding="utf-8")
        out = subprocess.run([node, str(harness), str(ROOT / "app/static/sw.js"), json.dumps(scenario)],
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    @pytest.mark.parametrize("path,mode,accept", [
        ("/billing/invoices/1/pdf?intent=share", "cors", "application/pdf"),
        ("/reports/1/pdf", "navigate", "text/html"),
        ("/dashboard", "navigate", "text/html"),
        ("/students", "cors", "text/html"),
        ("/api/v1/students", "cors", "application/json"),
        ("/anything/else.json", "cors", "*/*"),
    ])
    def test_private_responses_are_never_stored(self, tmp_path, path, mode, accept):
        assert self.run(tmp_path, path=path, mode=mode, accept=accept)["put"] == []

    def test_static_files_still_cached_unless_marked_private(self, tmp_path):
        assert self.run(tmp_path, path="/static/js/app.js")["put"]
        for cc in ("private, no-store", "private", "no-store"):
            assert self.run(tmp_path, path="/static/js/app.js", cacheControl=cc)["put"] == []

    @pytest.mark.parametrize("path,method", [
        ("/logout", "GET"), ("/login", "POST"), ("/api/v1/auth/login", "POST"), ("/api/v1/auth/logout", "POST")])
    def test_sign_in_and_out_clear_the_runtime_cache(self, tmp_path, path, method):
        [gone] = self.run(tmp_path, path=path, method=method)["deleted"]
        assert gone.startswith("classup-runtime-")

    def test_old_caches_purged_on_activate(self, tmp_path):
        assert self.run(tmp_path, activate=True)["deleted"] == ["classup-runtime-v6"]

    def test_offline_page_shown_for_pages(self, tmp_path):
        assert self.run(tmp_path, path="/dashboard", mode="navigate", offline=True)["body"] == "OFFLINE"


class TestCancelledInvoice:
    async def test_invoice_and_receipt(self, db, world):
        world["tenant"].settings = {**world["tenant"].settings, "billing_banking_details": "BANK-77"}
        await set_invoice(db, world, status="CANCELLED")
        with viewing_as(world["parent"]):
            inv = _text((await fetch(db, world, "invoice")).body)
            rec = _text((await fetch(db, world, "receipt")).body)
        for text in (inv, rec):
            assert "CANCELLED" in text
            assert "$700.00" not in text and "BANK-77" not in text
            for phrase in ("BALANCE DUE", "AMOUNT DUE", "LEFT TO PAY", "STILL TO PAY", "TOTAL DUE"):
                assert phrase not in text.upper()


class TestOffTheEventLoop:
    @pytest.mark.parametrize("kind,target", [
        ("invoice", "app.services.invoice_pdf.BrandedPDF"), ("statement", "app.services.document_pdf.BrandedPDF"),
        ("receipt", "app.services.document_pdf.BrandedPDF"), ("attendance", "app.services.document_pdf.BrandedPDF"),
        ("report", "app.services.report_pdf._render_with_fpdf"),
    ])
    async def test_drawing_runs_in_a_worker_thread(self, db, world, kind, target, monkeypatch):
        import importlib
        module, name = target.rsplit(".", 1)
        mod = importlib.import_module(module)
        real, seen = getattr(mod, name), []

        def spy(*a, **k):
            seen.append(threading.current_thread() is threading.main_thread())
            return real(*a, **k)
        monkeypatch.setattr(mod, name, spy)
        if kind == "report":
            monkeypatch.setattr(mod, "_try_import_weasyprint", lambda: None)
        with viewing_as(world["parent"]):
            await fetch(db, world, kind)
        assert seen == [False]

    async def test_report_thread_gets_plain_copies(self, db, world, monkeypatch):
        from app.services import report_pdf as mod
        seen = []
        monkeypatch.setattr(mod, "_render", lambda report, *a: seen.append(report) or b"%PDF")
        with viewing_as(world["parent"]):
            await fetch(db, world, "report")
        assert not hasattr(seen[0], "_sa_instance_state") and not hasattr(seen[0].student, "_sa_instance_state")

    def test_fit_measures_a_long_text_only_a_few_times(self):
        from app.services.pdf_brand import BrandedPDF, fit
        pdf = BrandedPDF()
        pdf.set_font("Helvetica", "", 10)
        real, calls = pdf.get_string_width, []
        pdf.get_string_width = lambda t: calls.append(1) or real(t)
        got = fit(pdf, "word " * 20000, 50)
        assert len(calls) < 40
        assert got.endswith("...") and real(got) <= 50
        assert real(got[:-3] + "wordd" + "...") > 50  # as long as will fit
        assert fit(pdf, "short", 50) == "short"


class TestUploadedDocument:
    @pytest_asyncio.fixture
    async def upload(self, db, world):
        from app.models import FileEntity

        def make(name, ctype):
            return FileEntity(id=uuid.uuid4(), tenant_id=world["tenant"].id, storage_path=f"p/{name}",
                              original_name=name, content_type=ctype, file_size=10, file_category="DOCUMENT",
                              uploaded_by=world["admin"].id)
        pdf, doc = make("Fees ../2026.pdf", "application/pdf"), make("a.docx", "application/msword")
        db.add_all([pdf, doc])
        await db.commit()
        return pdf, doc

    async def get(self, db, entity):
        from app.web.documents import document_file_pdf
        return await document_file_pdf(_request("share"), entity.id, db)

    async def test_served_as_file_and_audited(self, db, world, upload):
        from app.services.file_service import FileService
        with viewing_as(world["admin"]), patch.object(FileService, "read_bytes", AsyncMock(return_value=b"%PDF-x")):
            resp = await self.get(db, upload[0])
        assert resp.body == b"%PDF-x" and "no-store" in resp.headers["cache-control"]
        assert resp.headers["content-disposition"] == 'attachment; filename="Fees-2026.pdf"'
        [row] = await rows_by(db, world["admin"])
        assert (row.action, row.resource_type) == ("pdf.share", "uploaded_document")

    @pytest.mark.parametrize("who", ["parent", "stranger", "other_admin"])
    async def test_denied_before_storage_is_touched(self, db, world, upload, who):
        from app.services.file_service import FileService
        with viewing_as(world[who]), patch.object(FileService, "read_bytes", AsyncMock()) as read:
            with pytest.raises(DENIED):
                await self.get(db, upload[0])
        read.assert_not_awaited()

    async def test_only_pdfs(self, db, world, upload):
        with viewing_as(world["admin"]), pytest.raises(NotFoundException):
            await self.get(db, upload[1])

    async def test_storage_failure_is_a_clear_error(self, db, world, upload):
        from botocore.exceptions import EndpointConnectionError
        from app.exceptions import ClassUpException
        from app.services.file_service import FileService
        boom = AsyncMock(side_effect=EndpointConnectionError(endpoint_url="x"))
        with viewing_as(world["admin"]), patch.object(FileService, "read_bytes", boom):
            with pytest.raises(ClassUpException) as e:
                await self.get(db, upload[0])
        assert e.value.status_code == 503

    async def test_signed_out(self):
        from app.main import app
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            resp = await c.get(f"/documents/files/{uuid.uuid4()}/pdf", follow_redirects=False)
        assert resp.status_code == 302 and resp.headers["location"].startswith("/login?next=")

    def test_page_never_shares_the_storage_link(self):
        html = (ROOT / "app/templates/documents/list.html").read_text(encoding="utf-8")
        assert html.count("pdf_actions('/documents/files/") == 2


class TestOverdueReminder:
    async def test_attaches_the_invoice(self, db, world):
        email = MagicMock(send_overdue_reminder=AsyncMock(), notify_admins=AsyncMock())
        await send_fee_emails(db, world, email, invoice=False, payment=False)
        assert email.send_overdue_reminder.await_count == 1
        sent = email.send_overdue_reminder.await_args.kwargs
        [att] = sent["attachments"]
        assert att["filename"] == f"{world['invoice'].invoice_number}.pdf"
        assert "$700.00" in _text(att["content"]) and sent["outstanding_balance"] == "$700.00"


class TestPeriodLink:
    @pytest.mark.parametrize("ctx,expected", [
        ({"period": "term"}, "period=term"),
        ({"period": "custom", "date_from": "2026-01-01", "date_to": None}, "date_from=2026-01-01"),
        ({"period": "custom", "date_from": None, "date_to": "2026-02-01"}, "date_to=2026-02-01"),
        ({"period": "custom", "date_from": "2026-01-01", "date_to": "2026-02-01"},
         "date_from=2026-01-01&date_to=2026-02-01"),
        ({"period": None, "date_from": None, "date_to": None}, ""),
    ])
    def test_empty_dates_left_out(self, ctx, expected):
        from jinja2 import Environment
        src = (ROOT / "app/templates/attendance/student_history.html").read_text(encoding="utf-8")
        macro = re.search(r"{% macro period_qs.*?{%- endmacro %}", src, re.S).group(0)
        assert Environment().from_string(macro + "{{ period_qs() }}").render(**ctx) == expected


class TestOneCurrency:
    @pytest.mark.parametrize("country,setting,code,symbol", [
        ("ZW", None, "USD", "$"), ("ZA", None, "ZAR", "R"), ("ZA", "USD", "USD", "$"),
        ("ZW", "ZAR", "ZAR", "R"), ("ZW", "R", "ZAR", "R"), ("KE", None, "KES", "KSh"),
    ])
    async def test_screens_pdfs_emails_and_whatsapp_agree(self, db, world, country, setting, code, symbol):
        from app.services.parent_dashboard_service import build_parent_dashboard
        from app.services.whatsapp_bot_tools import get_child_balance
        from app.web.billing import statement_page
        kept = {k: v for k, v in world["tenant"].settings.items() if k != "billing_currency"}
        world["tenant"].settings = {**kept, "country": country, "billing_overdue_reminders_enabled": True,
                                    **({"billing_currency": setting} if setting else {})}
        await set_invoice(db, world, status="OVERDUE")
        before = (world["invoice"].balance, world["invoice"].total_amount)
        with viewing_as(world["parent"]):
            for kind in ("invoice", "statement", "receipt"):
                assert f"{symbol}400.00" in _text((await fetch(db, world, kind)).body), kind
            page = await statement_page(_page_request(world), db)
            assert page.context["currency"] == code
            assert f"{symbol}700.00".encode() in page.body
        dash = await build_parent_dashboard(db, world["parent"].id, world["tenant"].id)
        assert dash.billing_currency == code
        assert (await get_child_balance(db, world["parent"].id, world["kid"].id)).currency == code
        email = MagicMock(send_overdue_reminder=AsyncMock(), send_invoice_notification=AsyncMock(),
                          send_payment_confirmation=AsyncMock(), notify_admins=AsyncMock())
        await send_fee_emails(db, world, email)
        assert email.send_overdue_reminder.await_args.kwargs["outstanding_balance"] == f"{symbol}700.00"
        assert email.send_invoice_notification.await_args.kwargs["currency"] == symbol
        assert email.send_payment_confirmation.await_args.kwargs["payment_amount"] == f"{symbol}400.00"
        # WhatsApp reads the same outbox payloads.
        from app.models import NotificationOutbox
        payloads = (await db.execute(select(NotificationOutbox.payload).where(
            NotificationOutbox.tenant_id == world["tenant"].id))).scalars().all()
        assert {p.get("currency") for p in payloads} == {symbol}
        assert (world["invoice"].balance, world["invoice"].total_amount) == before

    async def test_platform_default_is_last(self, db):
        from app.services.jurisdiction_service import billing_currency_code
        defaults = MagicMock(to_dict=lambda: {"default_currency": "BWP"})
        with patch("app.services.platform_service.get_defaults", AsyncMock(return_value=defaults)):
            assert await billing_currency_code(db, Tenant(settings={})) == "BWP"
            assert await billing_currency_code(db, Tenant(settings={"country": "ZA"})) == "ZAR"

    def test_fees_documents_and_emails_have_no_second_source(self):
        for f in ("services/billing_service.py", "services/document_pdf.py"):
            assert "get_jurisdiction_for_tenant" not in (ROOT / "app" / f).read_text(encoding="utf-8")


class TestStatementCredit:
    @pytest.mark.parametrize("total,phrase", [("300.00", "In credit by $100.00"), ("400.00", "Paid in full")])
    async def test_wording(self, db, world, total, phrase):
        await set_invoice(db, world, total_amount=Decimal(total))
        with viewing_as(world["parent"]):
            text = _text((await fetch(db, world, "statement")).body)
        assert phrase in text and "paid up)" not in text


class TestLapsedLeaverEmails:
    async def send_all(self, db, w):
        from app.services.report_service import get_report_service
        email = MagicMock(send_report_ready=AsyncMock(), send_payment_confirmation=AsyncMock(),
                          send_invoice_notification=AsyncMock(), notify_admins=AsyncMock())
        with viewing_as(w["admin"]), \
                patch("app.services.email_service.get_email_service", return_value=email), \
                patch("app.services.parent_notifier.notify_report_ready", AsyncMock()):
            report = await get_report_service().get_report(db, w["report"].id)
            await get_report_service()._notify_parents_report_ready(db, report)
        # Invoice and receipt go through the notification outbox.
        await send_fee_emails(db, w, email, reminder=False)
        return [email.send_report_ready.await_count, email.send_invoice_notification.await_count,
                email.send_payment_confirmation.await_count]

    async def test_current_family_is_emailed(self, db, world):
        assert await self.send_all(db, world) == [1, 1, 1]

    async def test_lapsed_family_is_not(self, db, world):
        await lapse(db, world)
        assert await self.send_all(db, world) == [0, 0, 0]

    async def test_leaver_who_still_owes_is_emailed(self, db, world):
        await lapse(db, world)
        await set_invoice(db, world, status="OVERDUE", balance=Decimal("10"))
        assert await self.send_all(db, world) == [1, 1, 1]

    async def test_whatsapp_bot_follows_the_same_rule(self, db, world):
        from app.services.whatsapp_bot_tools import _verify_parent_owns_child
        args = (db, world["parent"].id, world["kid"].id, world["tenant"].id)
        await _verify_parent_owns_child(*args)
        await lapse(db, world)
        with pytest.raises(ForbiddenException):
            await _verify_parent_owns_child(*args)


class TestFinalPayment:
    async def test_leaver_who_clears_the_last_balance_gets_that_receipt(self, db, world):
        from app.schemas.billing import PaymentCreate
        from app.services.billing_service import get_billing_service
        await lapse(db, world)
        await set_invoice(db, world, status="OVERDUE", balance=Decimal("700"))
        svc = get_billing_service()
        email = MagicMock(send_payment_confirmation=AsyncMock(), notify_admins=AsyncMock())
        from app.services import notification_outbox_service as outbox
        with viewing_as(world["admin"]), \
                patch("app.services.email_service.get_email_service", return_value=email):
            await svc.record_payment(db, PaymentCreate(
                invoice_id=world["invoice"].id, amount=Decimal("700"), payment_method="CASH",
                payment_date=date.today()))
            assert await svc._get_parent_ids_for_student(db, world["kid"].id) == []  # now lapsed
            await db.commit()
            await outbox.dispatch_until_idle(world["tenant"].id, "EMAIL")
        [att] = email.send_payment_confirmation.await_args.kwargs["attachments"]
        assert "$700.00" in _text(att["content"])


class TestCancelledOnScreen:
    async def test_parent_page_asks_for_nothing(self, db, world):
        from app.web.billing import invoice_detail
        with viewing_as(world["parent"]):
            live = (await invoice_detail(_page_request(world), world["invoice"].id, db)).body.decode()
            await set_invoice(db, world, status="CANCELLED")
            gone = (await invoice_detail(_page_request(world), world["invoice"].id, db)).body.decode()
        assert "$700.00" in live and "Left to pay" in live
        assert "$700.00" not in gone and "Left to pay" not in gone and "How to pay" not in gone
        assert "Nothing to pay on this invoice" in gone and "Cancelled" in gone


class TestSmallThings:
    def test_payments_use_cards_until_the_table_fits(self):
        html = (ROOT / "app/templates/billing/payments/list.html").read_text(encoding="utf-8")
        assert "hidden xl:block overflow-x-auto" in html and "xl:hidden" in html

    async def test_nul_in_student_search(self, db, world):
        with viewing_as(world["admin"]):
            resp = await students_export_pdf(_request(), None, None, "\x00", db)
        assert resp.body.startswith(b"%PDF")


# ---------------------------------------------------------------------------
# QA round 2
# ---------------------------------------------------------------------------

class TestLapsedLeaverEverywhere:
    """A lapsed leaver's parent isn't told or shown anything about the
    child, whoever is viewing. Every check also runs for a current family."""

    async def seen(self, db, w):
        from types import SimpleNamespace as NS
        from app.models import Announcement, SchoolEvent
        from app.services import event_service, whatsapp_bot_tools as bot
        from app.services.document_service import get_document_service
        from app.services.message_service import get_message_service
        from app.services.photo_service import get_photo_service
        from app.services.student_service import get_student_service
        from app.utils.access_scope import child_was_in_class
        parent, kid, tid = w["parent"].id, w["kid"].id, w["tenant"].id
        class_news = Announcement(
            id=uuid.uuid4(), tenant_id=tid, created_by=w["admin"].id, title="Class news", body="b",
            level="CLASS", severity="INFO", class_id=w["kid"].class_id,
            created_at=datetime.now(timezone.utc) - timedelta(days=500))
        db.add(class_news)
        # The child was in the class when that was posted, in both states.
        await db.execute(update(StudentEnrollment).where(StudentEnrollment.student_id == kid)
                         .values(start_date=date.today() - timedelta(days=600)))
        await db.flush()
        tags = [NS(student_id=kid)]
        email = MagicMock(send_attendance_alert=AsyncMock(), send_pickup_alert=AsyncMock())
        notify = MagicMock(notify_attendance_marked=AsyncMock(), notify_pickup=AsyncMock())
        with viewing_as(w["admin"]), \
                patch("app.services.email_service.get_email_service", return_value=email), \
                patch("app.services.notification_service.get_notification_service", return_value=notify), \
                patch("app.services.parent_notifier.notify_attendance_alert", AsyncMock()), \
                patch("app.services.parent_notifier.notify_pickup_alert", AsyncMock()):
            docs = await get_document_service()._get_recipient_ids(
                db, NS(scope="STUDENT", tags=tags, shared_by=uuid.uuid4(), class_id=None))
            photos = await get_photo_service()._get_parent_recipient_ids(
                db, NS(class_id=uuid.uuid4(), tags=tags, shared_by=uuid.uuid4()))
            invited = [u.id for u in await event_service.resolve_audience(
                db, SchoolEvent(tenant_id=tid, scope="STUDENT", student_id=kid))]
            from app.services.attendance_events_service import AttendanceCommand, AttendanceEventsService
            ctx = await AttendanceEventsService()._load_context(db, [AttendanceCommand(
                event_id=uuid.uuid4(), student_id=kid, attendance_date=date.today(), action="MARK",
                status="ABSENT", occurred_at=datetime.now(timezone.utc))], None)
            told = [p.id for p in ctx.parents.get(kid, [])]  # who attendance alerts go to
            admin_list = [u.id for u, _ in await get_student_service().get_student_parents(db, kid)]
        with viewing_as(w["teacher"]):
            try:
                await get_message_service()._validate_can_message(db, w["teacher"].id, "TEACHER", kid, parent)
                message = True
            except ForbiddenException:
                message = False
        assert admin_list == [parent]  # admins always see the link
        in_class = (await db.execute(select(Announcement.id).where(
            Announcement.id == class_news.id,
            child_was_in_class(parent, Announcement.class_id, Announcement.created_at)))).first()
        news = [a.title for a in await bot.get_recent_announcements(db, parent)]
        return {
            "documents": parent in docs, "photos": parent in photos, "events": parent in invited,
            "attendance": parent in told,
            "pickup": parent in told, "message": message,
            "bot children": bool(await bot.get_my_children(db, parent)),
            "class history": in_class is not None, "bot announcements": "Class news" in news,
        }

    async def test_current_family(self, db, world):
        got = await self.seen(db, world)
        assert all(got.values()), got

    async def test_lapsed_family(self, db, world):
        await lapse(db, world)
        got = await self.seen(db, world)
        assert not any(got.values()), got


class TestUploadedPdfBytes:
    @pytest_asyncio.fixture
    async def entity(self, db, world):
        from app.models import FileEntity
        e = FileEntity(id=uuid.uuid4(), tenant_id=world["tenant"].id, storage_path="p", original_name="a.pdf",
                       content_type="application/pdf", file_size=1, file_category="DOCUMENT",
                       uploaded_by=world["admin"].id)
        db.add(e)
        await db.commit()
        return e

    @pytest.mark.parametrize("body,ok", [
        (b"%PDF-1.7 x", True), (b"\xef\xbb\xbf\r\n %PDF-1.4", True), (b"\n" * 1000 + b"%PDF-1.4", True),
        (b"<html>%PDF-1.4", False), (b"MZ\x90", False), (b"", False), (b" " * 1024 + b"%PDF-1.4", False),
    ])
    async def test_only_real_pdfs(self, db, world, entity, body, ok):
        from app.services.file_service import FileService
        from app.web.documents import document_file_pdf
        with viewing_as(world["admin"]), patch.object(FileService, "read_bytes", AsyncMock(return_value=body)):
            if ok:
                assert (await document_file_pdf(_request(), entity.id, db)).body == body
            else:
                with pytest.raises(NotFoundException):
                    await document_file_pdf(_request(), entity.id, db)
        assert bool(await rows_by(db, world["admin"])) == ok

    async def test_unconfigured_storage_is_503(self, db, world, entity):
        from app.exceptions import ClassUpException
        from app.services.file_service import get_file_service
        from app.web.documents import document_file_pdf
        with viewing_as(world["admin"]), patch.object(get_file_service(), "_client", None), \
                patch("app.services.file_service.boto3.client", side_effect=ValueError("Invalid endpoint: ")):
            with pytest.raises(ClassUpException) as e:
                await document_file_pdf(_request(), entity.id, db)
        assert e.value.status_code == 503


class TestEmailedPdfAudit:
    async def send(self, db, w, message_id="id-1", pdf_ok=True):
        from app.services import document_pdf, report_pdf
        from app.services.report_service import get_report_service
        sent = AsyncMock(return_value=message_id)
        email = MagicMock(send_report_ready=sent, send_payment_confirmation=sent, send_invoice_notification=sent,
                          send_overdue_reminder=sent, notify_admins=AsyncMock())
        broken = AsyncMock(side_effect=RuntimeError)
        with viewing_as(w["admin"]), \
                patch("app.services.email_service.get_email_service", return_value=email), \
                patch.object(document_pdf, "invoice_document", document_pdf.invoice_document if pdf_ok else broken), \
                patch.object(document_pdf, "receipt_document", document_pdf.receipt_document if pdf_ok else broken), \
                patch.object(report_pdf, "render_report_pdf", report_pdf.render_report_pdf if pdf_ok else broken), \
                patch("app.services.parent_notifier.notify_report_ready", AsyncMock()):
            report = await get_report_service().get_report(db, w["report"].id)
            await get_report_service()._notify_parents_report_ready(db, report)
            # Invoice, overdue reminder and receipt go through the outbox.
            await send_fee_emails(db, w, email)
        assert sent.await_count == 4
        # The reminder is sent by the job, so its row has no acting user.
        mine = [r for r in await rows_by(db, w["admin"]) if r.action == "pdf.email"]
        system = (await db.execute(select(AuditLog).where(
            AuditLog.tenant_id == w["tenant"].id, AuditLog.user_id.is_(None),
            AuditLog.action == "pdf.email"))).scalars().all()
        return mine + list(system)

    async def test_one_row_per_emailed_document(self, db, world):
        rows = await self.send(db, world)
        inv = ("invoice", str(world["invoice"].id))
        assert sorted((r.resource_type, r.resource_id) for r in rows) == sorted([
            ("report", str(world["report"].id)), inv, inv, ("payment_receipt", str(world["payment"].id))])
        for r in rows:
            assert r.tenant_id == world["tenant"].id
            assert r.details["student_id"] == str(world["kid"].id)
            assert r.details["recipient_user_ids"] == [str(world["parent"].id)]
            assert "@" not in json.dumps(r.details)

    async def test_nothing_when_not_sent(self, db, world):
        assert await self.send(db, world, message_id=None) == []

    async def test_nothing_when_no_pdf_went_out(self, db, world):
        assert await self.send(db, world, pdf_ok=False) == []

    async def test_audit_failure_does_not_stop_emails(self, db, world):
        svc = MagicMock(log_event=AsyncMock(side_effect=RuntimeError("down")))
        with patch("app.services.audit_service.get_audit_service", return_value=svc):
            assert await self.send(db, world) == []
        assert svc.log_event.await_count == 4


class TestStudentListNotShared:
    def render(self, call):
        from jinja2 import Environment, FileSystemLoader
        env = Environment(loader=FileSystemLoader(str(ROOT / "app/templates")))
        src = '{% from "components/_pdf_actions.html" import pdf_actions %}' + call
        return env.from_string(src).render(export_query="")

    def test_download_only(self):
        src = (ROOT / "app/templates/students/list.html").read_text(encoding="utf-8")
        html = self.render(re.search(r"{{ pdf_actions\('/students/export/pdf'.*?}}", src, re.S).group(0))
        assert "data-pdf-download" in html and "data-pdf-share" not in html

    def test_other_documents_still_share(self):
        assert "data-pdf-share" in self.render("{{ pdf_actions('/x') }}")


class TestDocumentsLayout:
    def test_touch_targets_and_wrapping(self):
        html = (ROOT / "app/templates/documents/list.html").read_text(encoding="utf-8")
        assert html.count("min-h-[44px]") >= 5 and html.count("[overflow-wrap:anywhere]") == 2


class TestAccountingCurrencyLabels:
    def test_accounting_pages_label_money_with_its_own_currency(self):
        # Stored amounts carry their own currency (see test_accounting_currency);
        # no page may relabel them with one school-wide symbol.
        for page in ("dashboard", "banks", "expenses", "income", "reports"):
            html = (ROOT / "app/templates/accounting" / f"{page}.html").read_text(encoding="utf-8")
            assert "CURRENCY_SYMBOL" not in html and "Acct.fmt" in html
