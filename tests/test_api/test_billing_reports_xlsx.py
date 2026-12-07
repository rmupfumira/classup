"""Fee reports: Excel downloads, the payment arrangements report pages and
the invoices register filtered by type of fee (fee category).

Uses the fee reports fixture school (two learners, invoices, payments, a
reversal, a credit note, a refund). Every workbook is opened with openpyxl
and checked cell by cell: header row, real numbers in money cells with a
two-decimal format, real dates, the totals row and the filters."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.models.billing import BillingFeeCategory, BillingFeeItem
from tests.test_api.test_billing_reports_api import API, REPORTS, TODAY, setup  # noqa: F401
from tests.test_api.test_fee_setup_api import _client

XLSX = ("overview", "outstanding", "invoices", "payments", "credits", "discounts", "monthly",
        "arrangements")
NOTE = "Agreed at the gate; grandmother pays"
REASON = "Father asked to stop, private matter"


def _book(resp):
    assert resp.status_code == 200, resp.text[:300]
    assert resp.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    return load_workbook(io.BytesIO(resp.content))


def _number(value) -> bool:
    """A real number in the cell (openpyxl reads 350.0 back as 350)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _rows(ws) -> list[list]:
    return [[c.value for c in row] for row in ws.iter_rows()]


async def test_every_report_downloads_as_excel(setup):
    async with _client(setup["admin"]) as c:
        for name in XLSX:
            wb = _book(await c.get(f"/billing/reports/{name}/export.xlsx"))
            ws = wb.worksheets[0]
            assert ws.max_row >= 1, name
            assert all(cell.font.bold for cell in ws[1] if cell.value is not None), name
            assert wb["About"]["A1"].value == "School", name
        assert (await c.get("/billing/reports/nonsense/export.xlsx")).status_code == 404
        for path in ("", "/payments", "/arrangements"):
            html = (await c.get(f"/billing/reports{path}")).text
            assert "Download Excel" in html and "Download CSV" in html
            assert "export.xlsx" in html


async def test_payments_excel_numbers_dates_totals_and_filters(setup):
    start, end = TODAY - timedelta(days=1), TODAY + timedelta(days=1)
    async with _client(setup["admin"]) as c:
        resp = await c.get("/billing/reports/payments/export.xlsx", params={
            "date_from": start.isoformat(), "date_to": end.isoformat()})
        assert (f"filename=payments_{start.isoformat()}_to_{end.isoformat()}.xlsx"
                in resp.headers["content-disposition"])
        ws = _book(resp).worksheets[0]
        rows = _rows(ws)
        assert rows[0] == ["Date", "Learner", "Class", "Method", "Reference", "Amount",
                           "Matched to invoices", "Not yet matched", "Invoices", "Reversed on",
                           "Reason"]
        assert ws.freeze_panes == "A2"
        body = rows[1:-2]
        assert len(body) == 3                               # EFT, cash, the reversed cheque
        amounts = sorted(r[5] for r in body)
        assert amounts == [50.0, 200.0, 350.0]
        for n in range(2, 2 + len(body)):
            assert _number(ws.cell(row=n, column=6).value)
            assert ws.cell(row=n, column=6).number_format == "#,##0.00"
            assert isinstance(ws.cell(row=n, column=1).value, datetime)
            assert ws.cell(row=n, column=1).value.date() == TODAY
        stood, reversed_ = rows[-2], rows[-1]
        assert stood[0] == "Payments that stood" and stood[5] == 550.0
        assert reversed_[0] == "Reversed" and reversed_[5] == 50.0
        assert ws.cell(row=ws.max_row - 1, column=1).font.bold
        assert ws.cell(row=ws.max_row - 1, column=6).number_format == "#,##0.00"

        # The method filter applies, like the CSV.
        ws = _book(await c.get("/billing/reports/payments/export.xlsx",
                               params={"method": "EFT"})).worksheets[0]
        rows = _rows(ws)
        assert [r[5] for r in rows[1:-2]] == [200.0]
        assert rows[-2][5] == 200.0
        # A date range with nothing in it: header and zero totals.
        ws = _book(await c.get("/billing/reports/payments/export.xlsx", params={
            "date_to": (TODAY - timedelta(days=30)).isoformat()})).worksheets[0]
        rows = _rows(ws)
        assert len(rows) == 3 and rows[1][5] == 0.0


async def test_invoices_excel_matches_the_csv(setup):
    async with _client(setup["admin"]) as c:
        ws = _book(await c.get("/billing/reports/invoices/export.xlsx")).worksheets[0]
        csv_rows = list(csv.reader(io.StringIO(
            (await c.get("/billing/reports/invoices/export.csv")).text)))
    rows = _rows(ws)
    assert rows[0] == csv_rows[0]
    assert len(rows) == len(csv_rows) == 4                   # header, 2 invoices, totals
    total = rows[-1]
    assert total[0] == "Fees billed (not drafts or cancelled)"
    assert total[6] == 800.0 and csv_rows[-1][6] == "800.00"
    for row, text in zip(rows[1:], csv_rows[1:]):
        for n in (6, 7, 8, 9):
            assert _number(row[n]) and f"{row[n]:.2f}" == text[n]


async def test_invoices_filtered_by_type_of_fee(db, setup):
    """An invoice that mixes fee categories is listed under each, with the
    part that is that category in its own column (page, JSON, CSV, Excel)."""
    tid = setup["tenant"].id
    tuition = BillingFeeCategory(id=uuid.uuid4(), tenant_id=tid, name="Tuition XL")
    transport = BillingFeeCategory(id=uuid.uuid4(), tenant_id=tid, name="Transport XL")
    db.add_all([tuition, transport])
    await db.flush()
    fees = {
        "tuition": BillingFeeItem(id=uuid.uuid4(), tenant_id=tid, name="School fees",
                                  amount=Decimal("500.00"), frequency="MONTHLY", applies_to="ALL",
                                  is_active=True, category_id=tuition.id),
        "bus": BillingFeeItem(id=uuid.uuid4(), tenant_id=tid, name="Bus", amount=Decimal("200.00"),
                              frequency="MONTHLY", applies_to="ALL", is_active=True,
                              category_id=transport.id),
    }
    db.add_all(fees.values())
    await db.commit()
    kid = setup["kids"][0]
    async with _client(setup["admin"]) as c:
        made = []
        for lines in ((("tuition", "500.00"), ("bus", "200.00")), (("tuition", "300.00"),),
                      (("bus", "150.00"),)):
            r = await c.post(f"{API}/invoices", json={
                "student_id": str(kid.id), "due_date": (TODAY + timedelta(days=10)).isoformat(),
                "items": [{"fee_item_id": str(fees[k].id), "description": fees[k].name,
                           "unit_amount": a} for k, a in lines]})
            assert r.status_code == 200, r.text
            made.append(r.json()["data"]["invoice_number"])
        params = {"category_id": str(transport.id)}
        data = (await c.get(f"{REPORTS}/invoices", params=params)).json()["data"]
        listed = {r["invoice_number"]: Decimal(r["category_amount"]) for r in data["rows"]}
        assert listed == {made[0]: Decimal("200.00"), made[2]: Decimal("150.00")}
        assert data["category_name"] == "Transport XL"
        assert Decimal(data["totals"]["category_amount"]) == 0   # both still drafts
        html = (await c.get("/billing/reports/invoices", params=params)).text
        assert "Type of fee (fee category)" in html and "Transport XL fees" in html
        assert made[1] not in html

        ws = _book(await c.get("/billing/reports/invoices/export.xlsx", params=params)).worksheets[0]
        rows = _rows(ws)
        assert rows[0][7] == "Transport XL fees on the invoice"
        got = {r[1]: (r[6], r[7]) for r in rows[1:-1]}
        assert got == {made[0]: (700.0, 200.0), made[2]: (150.0, 150.0)}
        text = (await c.get("/billing/reports/invoices/export.csv", params=params)).text
        assert "Transport XL fees on the invoice" in text and made[1] not in text

        # Once sent, the category part counts in the total.
        for number in (made[0], made[2]):
            iid = next(r["id"] for r in data["rows"] if r["invoice_number"] == number)
            assert (await c.post(f"{API}/invoices/{iid}/send")).status_code == 200
        data = (await c.get(f"{REPORTS}/invoices", params=params)).json()["data"]
        assert Decimal(data["totals"]["category_amount"]) == Decimal("350.00")
        assert Decimal(data["totals"]["billed"]) == Decimal("850.00")


async def _arrangement(setup) -> str:
    """An arrangement for Chipo (with notes), then cancelled with a reason,
    and a second one that stays active."""
    kid = setup["kids"][0]
    async with _client(setup["admin"]) as c:
        r = await c.post(f"{API}/students/{kid.id}/payment-plans", json={
            "start_date": (TODAY + timedelta(days=3)).isoformat(), "instalment_count": 2,
            "notes": NOTE})
        assert r.status_code == 200, r.text
        first = r.json()["data"]["id"]
        r = await c.post(f"{API}/payment-plans/{first}/cancel", json={"reason": REASON})
        assert r.status_code == 200, r.text
        r = await c.post(f"{API}/students/{kid.id}/payment-plans", json={
            "start_date": (TODAY + timedelta(days=3)).isoformat(), "instalment_count": 3,
            "notes": NOTE})
        assert r.status_code == 200, r.text
        return r.json()["data"]["id"]


async def test_arrangements_report_page_csv_excel(setup):
    await _arrangement(setup)
    async with _client(setup["admin"]) as c:
        html = (await c.get("/billing/reports/arrangements")).text
        assert "Which families are on an arrangement, and are they keeping to it?" in html
        assert "Chipo Banda" in html and "Arrangement status" in html
        assert "Cancelled" in html and "Active" in html

        data = (await c.get(f"{REPORTS}/arrangements")).json()["data"]
        assert [r["status"] for r in data["rows"]] == ["ACTIVE", "CANCELLED"]
        assert data["rows"][0]["instalment_count"] == 3

        ws = _book(await c.get("/billing/reports/arrangements/export.xlsx",
                               params={"plan_status": "active"})).worksheets[0]
        rows = _rows(ws)
        assert rows[0] == ["Learner", "Class", "Agreed on", "Amount covered", "Instalments",
                           "Instalment amount", "Paid so far", "Still to pay",
                           "Next instalment due", "Missed instalments", "Status"]
        assert len(rows) == 3 and rows[1][0] == "Chipo Banda" and rows[1][10] == "Active"
        assert _number(rows[1][3]) and ws.cell(row=2, column=4).number_format == "#,##0.00"
        assert isinstance(rows[1][2], datetime) and isinstance(rows[1][8], datetime)
        assert rows[1][4] == "3 monthly"
        assert rows[-1][0].startswith("Totals") and rows[-1][3] == rows[1][3]
        assert ws.freeze_panes == "A2"

        csv_text = (await c.get("/billing/reports/arrangements/export.csv")).text
        assert csv_text.splitlines()[0].startswith("Learner,Class,Agreed on,Amount covered")
        # The date filter: nothing agreed last year.
        empty = (await c.get(f"{REPORTS}/arrangements", params={
            "date_to": (TODAY - timedelta(days=400)).isoformat()})).json()["data"]
        assert empty["rows"] == []


async def test_arrangements_report_hides_cancel_reasons_and_notes(setup):
    await _arrangement(setup)
    async with _client(setup["admin"]) as c:
        outputs = [
            (await c.get("/billing/reports/arrangements")).text,
            (await c.get("/billing/reports/arrangements?plan_status=CANCELLED")).text,
            (await c.get(f"{REPORTS}/arrangements")).text,
            (await c.get("/billing/reports/arrangements/export.csv")).text,
        ]
        wb = _book(await c.get("/billing/reports/arrangements/export.xlsx"))
        outputs.append(repr([_rows(ws) for ws in wb.worksheets]))
    for text in outputs:
        assert "Chipo Banda" in text
        assert NOTE not in text and REASON not in text


@pytest.mark.parametrize("who", ["teacher", "parent"])
async def test_teachers_and_parents_refused_excel_and_arrangements(setup, who):
    async with _client(setup[who]) as c:
        for name in XLSX:
            r = await c.get(f"/billing/reports/{name}/export.xlsx")
            assert r.status_code == 403, (name, r.status_code)
            assert b"Chipo" not in r.content
        r = await c.get("/billing/reports/arrangements")
        assert r.status_code == 403 and "Chipo" not in r.text
        assert (await c.get(f"{REPORTS}/arrangements")).status_code == 403
        assert (await c.get("/billing/reports/arrangements/export.csv")).status_code == 403


def test_xlsx_filename():
    from app.services.billing_report_service import ReportFilters
    from app.web.billing_reports import xlsx_filename

    f = ReportFilters(date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
    assert xlsx_filename("payments", f) == "payments_2026-01-01_to_2026-03-31.xlsx"
    assert xlsx_filename("arrangements", ReportFilters()) == \
        f"payment_arrangements_{date.today().isoformat()}.xlsx"
    assert xlsx_filename("", ReportFilters(date_to=date(2026, 2, 1))) == \
        "fee_overview_start_to_2026-02-01.xlsx"
