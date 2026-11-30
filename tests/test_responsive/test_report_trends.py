"""P-ACAD-05 at 375px: the parent reports list Progress card (chart)
and the report card's "vs last term" line.

Uses the demo parent (two children with three or more term report
cards in the Shumba demo school). Read only.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.test_responsive.test_tap_targets import SMALL_TARGETS_JS

pytestmark = pytest.mark.e2e

PHONE = (375, 812)
SHOTS = Path(os.environ["CLASSUP_E2E_SHOTS"]) if os.environ.get("CLASSUP_E2E_SHOTS") else None
OVERFLOW_JS = "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"


def _no_overflow(page):
    m = page.evaluate(OVERFLOW_JS)
    assert m["sw"] <= m["iw"] + 1, m


def _shot(page, name: str) -> None:
    if SHOTS is None:
        return
    try:
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SHOTS / name), full_page=True)
    except Exception:  # noqa: BLE001 — evidence only
        pass


def _child_with_chart(page) -> bool:
    """Switch to a child whose list has the chart; False when none."""
    if page.locator("#report-trend-chart").count():
        return True
    links = page.locator("main a[href*='child_id=']")
    hrefs = [links.nth(i).get_attribute("href") for i in range(links.count())]
    for href in hrefs:
        page.goto(href, wait_until="networkidle")
        if page.locator("#report-trend-chart").count():
            return True
    return False


def test_progress_chart_375(open_page):
    page = open_page("parent", PHONE, "/reports")
    page.wait_for_load_state("networkidle")
    if not _child_with_chart(page):
        pytest.skip("no child with three terms of report cards")
    card = page.locator("[data-report-progress]")
    assert card.is_visible()
    # Chart.js drew into the canvas, at most 220px tall, inside the card.
    box = page.locator("#report-trend-chart").bounding_box()
    assert box and 0 < box["height"] <= 220 and box["width"] <= 375
    drawn = page.evaluate("() => !!(window.Chart && Chart.getChart('report-trend-chart'))")
    assert drawn
    # Accessible equivalent: a visually hidden table with one row per point.
    rows = page.locator("[data-report-progress] table.sr-only tbody tr")
    assert 3 <= rows.count() <= 9
    assert page.locator("#report-trend-chart[role=img][aria-label]").count() == 1
    text = card.inner_text().lower()
    for word in ("rank", "position", "average"):
        assert word not in text
    _no_overflow(page)
    assert page.evaluate(SMALL_TARGETS_JS) == []
    _shot(page, "reports-progress-375.png")


def test_no_chartjs_on_card_page_and_trend_line_375(open_page):
    page = open_page("parent", PHONE, "/reports")
    page.wait_for_load_state("networkidle")
    if not _child_with_chart(page):
        pytest.skip("no child with three terms of report cards")
    first = page.locator("main ul a[href^='/reports/']").first.get_attribute("href")
    page.goto(first, wait_until="networkidle")
    assert page.evaluate("() => typeof window.Chart") == "undefined"
    line = page.locator("[data-trend-line]")
    assert line.count() == 1 and line.is_visible()
    # Phone rows carry the per-subject change as text, not colour only.
    changes = page.locator(".cu-marks-rows [data-subject-change]")
    assert changes.count() > 0
    assert any(t.strip() for t in changes.all_inner_texts())
    _no_overflow(page)
    assert page.evaluate(SMALL_TARGETS_JS) == []
    _shot(page, "report-card-trend-375.png")
