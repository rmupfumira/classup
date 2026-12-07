"""Invoice PDF generation — branded fpdf2 layout.

Pure function, no DB. Pins that the PDF renders for the shapes billing
actually sends, including the edge cases that used to crash core-font
fpdf renders (long descriptions, non-latin-1 punctuation, many rows).
"""

from __future__ import annotations

import re

from app.services.invoice_pdf import generate_invoice_pdf


def _items(n: int, desc: str = "Term 3 tuition fees") -> list[dict]:
    return [
        {"description": f"{desc} #{i}", "quantity": 1, "unit_amount": 100, "total_amount": 100}
        for i in range(n)
    ]


def _render(**overrides) -> bytes:
    kwargs = dict(
        invoice_number="INV-2026-0001",
        student_name="Tinashe Mahachi",
        due_date="15 Dec 2026",
        total_amount="300.00",
        currency="USD",
        line_items=_items(3),
        tenant_name="Shumba High School",
        tenant_address="14 Samora Machel Ave\nHarare",
        tenant_phone="+263 77 123 4567",
        tenant_email="accounts@shumba.co.zw",
        banking_details="Bank: CBZ\nAccount: 0123456789",
        payment_instructions="Use the invoice number as reference.",
    )
    kwargs.update(overrides)
    return generate_invoice_pdf(**kwargs)


def _page_count(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page[^s]", pdf))


class TestInvoicePdf:
    def test_renders_valid_pdf(self):
        pdf = _render()
        assert pdf.startswith(b"%PDF")
        assert len(pdf) > 2000

    def test_minimal_fields_only(self):
        pdf = _render(
            tenant_address=None, tenant_phone=None, tenant_email=None,
            banking_details=None, payment_instructions=None,
        )
        assert pdf.startswith(b"%PDF")

    def test_long_description_is_truncated_not_crashing(self):
        pdf = _render(line_items=_items(1, desc="Very long fee description " * 20))
        assert pdf.startswith(b"%PDF")

    def test_non_latin1_punctuation_does_not_crash(self):
        pdf = _render(
            tenant_name="St Mary’s — Harare",
            student_name="Ché Ndlovu \U0001F393",
            line_items=_items(1, desc="Fees – Term 3 “boarding”"),
        )
        assert pdf.startswith(b"%PDF")

    def test_many_line_items_spill_onto_extra_pages(self):
        pdf = _render(line_items=_items(80), total_amount="8000.00")
        assert _page_count(pdf) >= 2


def _pdf_text(pdf: bytes) -> str:
    """Inflate every content stream and return the drawn text (fpdf2
    writes text as ``(...) Tj`` operands)."""
    import zlib
    out = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf, flags=re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        out.extend(re.findall(rb"\((.*?)\)\s*Tj", raw, flags=re.S))
    return " ".join(b.decode("latin-1") for b in out)


class TestInvoicePdfPaymentState:
    """D1: the PDF must never present the full total as owing once a
    payment exists, and money reads "$1,100.00"."""

    def test_unpaid_legacy_call_shows_total_as_amount_due(self):
        text = _pdf_text(_render(currency="$", total_amount="1100.00"))
        assert "Amount due" in text or "AMOUNT DUE" in text.upper()
        assert "$1,100.00" in text
        assert "$ 1100.00" not in text

    def test_part_paid_shows_paid_and_balance(self):
        text = _pdf_text(_render(currency="$", total_amount="1100.00",
                                 amount_paid="500.00", balance_due="600.00"))
        assert "AMOUNT PAID" in text and "$500.00" in text
        assert "BALANCE DUE" in text and "$600.00" in text
        assert "$1,100.00" in text  # total still shown, as the total
        assert "PAID" not in text.replace("AMOUNT PAID", "")

    def test_fully_paid_shows_paid_state(self):
        text = _pdf_text(_render(currency="$", total_amount="1100.00",
                                 amount_paid="1100.00", balance_due="0.00"))
        assert "PAID" in text.replace("AMOUNT PAID", "")
        assert "paid in full" in text
        assert "Amount due" not in text

    def test_credit_note_and_part_payment_settle_the_invoice(self):
        """Staging INV-2026-0001: 650 total, 200 credit note, 450 paid.
        The PDF must show the credit note, not "650 paid in full" with
        only 450 paid."""
        text = _pdf_text(_render(currency="$", total_amount="650.00",
                                 amount_paid="450.00", balance_due="0.00",
                                 amount_credited="200.00",
                                 credit_notes=[("CN-2026-0001", "200.00")]))
        assert "CREDIT NOTE CN-2026-0001" in text and "-$200.00" in text
        assert "AMOUNT PAID" in text and "$450.00" in text
        assert "$450.00 paid, $200.00 credited" in text
        assert "paid in full" not in text

    def test_credit_note_on_part_paid_invoice(self):
        text = _pdf_text(_render(currency="$", total_amount="650.00",
                                 amount_paid="100.00", balance_due="350.00",
                                 amount_credited="200.00",
                                 credit_notes=[("CN-2026-0002", "200.00")]))
        assert "CREDIT NOTE CN-2026-0002" in text and "-$200.00" in text
        assert "BALANCE DUE" in text and "$350.00" in text

    def test_credited_amount_without_note_list_still_shows(self):
        text = _pdf_text(_render(currency="$", total_amount="650.00",
                                 amount_paid="450.00", balance_due="0.00",
                                 amount_credited="200.00"))
        assert "CREDIT NOTES" in text and "-$200.00" in text

    def test_no_credit_no_credit_line(self):
        text = _pdf_text(_render(currency="$", total_amount="650.00",
                                 amount_paid="650.00", balance_due="0.00",
                                 amount_credited="0.00", credit_notes=[]))
        assert "CREDIT" not in text
        assert "paid in full" in text

    def test_letter_code_currency_format(self):
        text = _pdf_text(_render(currency="USD", total_amount="2300"))
        assert "USD 2,300.00" in text


class TestSchoolLanguage:
    """terminology.md: a school fee invoice, for a learner (the school's
    word), with the parent or guardian, and the school's own logo."""

    def test_headings(self):
        text = _pdf_text(_render(student_label="Learner", guardian_name="Rudo Mahachi"))
        assert "SCHOOL FEE INVOICE" in text
        assert "FOR LEARNER" in text
        assert "Parent or guardian: Rudo Mahachi" in text
        for heading in ("FEE", "QTY", "AMOUNT", "TOTAL"):
            assert heading in text
        assert "DESCRIPTION" not in text and "UNIT PRICE" not in text
        assert "BILLED TO" not in text.upper()
        assert "HOW TO PAY" in text.upper()

    def test_school_word_is_used(self):
        assert "FOR PUPIL" in _pdf_text(_render(student_label="Pupil"))

    def test_school_logo_is_used_and_bad_logo_falls_back(self):
        with_icon = _render()
        with_logo = _render(logo_path="/static/img/icons/icon-512.png")
        assert with_logo.startswith(b"%PDF") and with_logo != with_icon
        # Missing, outside the static folder, or not an image: the ClassUp icon.
        for bad in ("/static/img/nope.png", "/static/../config.py", "/static/js/app.js",
                    "tenant/LOGO/missing.png"):
            assert _render(logo_path=bad).startswith(b"%PDF")

    def test_load_logo_rejects_non_images(self):
        from app.services.pdf_brand import load_logo
        assert load_logo(None) is None
        assert load_logo("/static/js/app.js") is None
        assert load_logo("/static/../app/config.py") is None
        assert load_logo("/static/img/icons/icon-512.png").startswith(bytes.fromhex("89504e47"))
