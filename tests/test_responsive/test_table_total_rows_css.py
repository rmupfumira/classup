"""Total rows in report tables get the same padding as body rows.

Before this rule, tfoot cells had no padding: "Total" sat on the card edge
and the amount was clipped on the fee overview (desktop and phone).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_tfoot_cells_are_padded():
    css = (ROOT / "app/static/css/app.css").read_text(encoding="utf-8")
    assert ":where(.cu-table tfoot) :is(td, th)" in css
    rule = css.split(":where(.cu-table tfoot) :is(td, th)", 1)[1].split("}", 1)[0]
    assert "padding: 0.875rem 1rem" in rule


def test_fee_overview_labels_may_wrap_so_amounts_stay_on_the_card():
    html = (ROOT / "app/templates/billing/reports/overview.html").read_text(encoding="utf-8")
    for label in ("Total", "Fees before discounts and bursaries", "Discounts and bursaries", "Expected income"):
        assert f'<td class="cu-wrap">{label}</td>' in html
