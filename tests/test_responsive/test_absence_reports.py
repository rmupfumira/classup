"""P-ATT-03 at 375px: the parent's multi-day absence modal and the
teacher's register overlay.

Runs against a throwaway school created for the test (and deleted after),
never the demo data: ``_absence_seed.py`` runs in a subprocess so its
asyncio loop stays away from Playwright's. Screenshots only when
``CLASSUP_E2E_SHOTS`` names a folder.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.test_responsive.test_tap_targets import SMALL_TARGETS_JS

pytestmark = pytest.mark.e2e

PHONE = (375, 812)
SHOTS = Path(os.environ["CLASSUP_E2E_SHOTS"]) if os.environ.get("CLASSUP_E2E_SHOTS") else None
SEED = Path(__file__).with_name("_absence_seed.py")
OVERFLOW_JS = "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"


def _in(selector: str) -> str:
    return SMALL_TARGETS_JS.replace("document.querySelector('main') || document.body", selector)


def _shot(page, name: str) -> None:
    if SHOTS is None:
        return
    try:
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SHOTS / name), full_page=False)
    except Exception:  # noqa: BLE001 — evidence only
        pass


def _no_overflow(page):
    m = page.evaluate(OVERFLOW_JS)
    assert m["sw"] <= m["iw"] + 1, m


@pytest.fixture(scope="module")
def seeded(base_url):
    out = subprocess.run([sys.executable, str(SEED), "create"], capture_output=True, text=True, timeout=120)
    line = next((ln for ln in out.stdout.splitlines() if ln.startswith("SEED ")), None)
    if line is None:
        pytest.skip(f"could not seed the e2e school: {out.stderr[-400:]}")
    data = json.loads(line[5:])
    yield data
    subprocess.run([sys.executable, str(SEED), "delete", data["tenant_id"], data["plan_id"]],
                   capture_output=True, text=True, timeout=120)


@pytest.fixture
def login(browser, base_url):
    contexts = []

    def _open(email: str, password: str, path: str):
        ctx = browser.new_context(base_url=base_url, viewport={"width": PHONE[0], "height": PHONE[1]},
                                  is_mobile=True, has_touch=True, service_workers="block")
        contexts.append(ctx)
        resp = ctx.request.post("/api/v1/auth/login", data={"email": email, "password": password})
        if not resp.ok:
            pytest.skip(f"login failed for {email}: {resp.status}")
        page = ctx.new_page()
        page.goto(path, wait_until="networkidle")
        return page

    yield _open
    for ctx in contexts:
        ctx.close()


def _next_weekday(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def test_parent_reports_several_days_375(seeded, login):
    page = login(seeded["parent_email"], seeded["password"], f"/attendance/student/{seeded['student_id']}")
    page.click("#report-absence-btn")
    page.locator("#absence-modal[open]").wait_for()
    page.wait_for_timeout(500)
    _shot(page, "absence-modal-375.png")
    assert page.evaluate(_in("document.getElementById('absence-modal')")) == []

    # Several days: From / Until + live summary.
    page.click('.absence-when[data-when="range"]')
    assert page.get_attribute('.absence-when[data-when="range"]', "aria-checked") == "true"
    start = _next_weekday(date.fromisoformat(page.get_attribute("#absence-modal", "data-today")))
    end = start + timedelta(days=4)           # a week: weekend days drop out
    page.fill("#absence-from", start.isoformat())
    page.dispatch_event("#absence-from", "change")
    page.fill("#absence-until", end.isoformat())
    page.dispatch_event("#absence-until", "change")
    summary = page.inner_text("#absence-summary")
    assert "school day" in summary, summary
    page.click('.absence-reason[data-reason="SICK"]')
    page.fill("#absence-note", "Flu, back when the fever is gone")
    _shot(page, "absence-modal-range-375.png")
    assert page.evaluate(_in("document.getElementById('absence-modal')")) == []
    _no_overflow(page)

    # Too long → the office link, no submit needed.
    page.fill("#absence-until", (start + timedelta(days=30)).isoformat())
    page.dispatch_event("#absence-until", "change")
    assert page.locator("#absence-error-link").is_visible()
    assert "topic=ABSENCE" in page.get_attribute("#absence-error-link", "href")
    page.fill("#absence-until", end.isoformat())
    page.dispatch_event("#absence-until", "change")

    page.click("#absence-submit-btn")
    page.locator("#absence-done:not(.hidden)").wait_for()
    assert "Chipo Chimanimani (Form 3B)" in page.inner_text("#absence-done-text")
    _shot(page, "absence-modal-done-375.png")
    assert page.evaluate(_in("document.getElementById('absence-modal')")) == []

    page.click("#absence-done button")
    page.wait_for_load_state("networkidle")
    card = page.locator("[data-absence-reports]")
    card.wait_for()
    assert card.locator('[data-day-state="REPORTED"]').count() >= 1
    assert page.locator("[data-withdraw-report]").count() == 1
    _shot(page, "absence-attendance-card-375.png")
    assert page.evaluate(SMALL_TARGETS_JS) == []
    _no_overflow(page)
    seeded["reported_day"] = start.isoformat()


def test_teacher_register_overlay_375(seeded, login):
    day = seeded.get("reported_day")
    if not day:
        pytest.skip("the parent flow didn't file a report")
    page = login(seeded["teacher_email"], seeded["password"],
                 f"/attendance?class_id={seeded['class_id']}&target_date={day}")
    row = page.locator(f'[data-student-id="{seeded["student_id"]}"]')
    badge = row.locator("[data-absence-badge]")
    badge.wait_for()
    assert "Parent reported · Sick · day 1 of" in badge.inner_text()
    excused = row.locator('.status-btn[data-status="EXCUSED"]')
    assert "bg-neutral-600" in (excused.get_attribute("class") or "")   # pre-selected
    assert "reported absent by parents" in page.inner_text("[data-reported-count]")
    badge.click()
    assert row.locator(f"#absence-detail-{seeded['student_id']}").is_visible()
    assert "Flu, back when the fever is gone" in row.inner_text()
    assert "not shown to parents" in (row.locator("[data-notes]").get_attribute("placeholder") or "")
    _shot(page, "absence-register-overlay-375.png")
    assert page.evaluate(SMALL_TARGETS_JS) == []
    _no_overflow(page)
