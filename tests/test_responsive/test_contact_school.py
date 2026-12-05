"""Contact the school at 375px: the parent compose ("School office" +
topic chips) and the staff "School contact" inbox.

Nothing is sent: the compose test fills the form and checks layout only,
so repeated runs never create threads in the demo school.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.test_responsive.test_tap_targets import SMALL_TARGETS_JS

pytestmark = pytest.mark.e2e

PHONE = (375, 812)
# Screenshots only when CLASSUP_E2E_SHOTS names a folder (kept out of the repo).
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
    except Exception:  # noqa: BLE001 — screenshots are evidence, never a failure
        pass


def test_parent_compose_school_office_375(open_page):
    page = open_page("parent", PHONE, "/messages/compose")
    if not page.locator("#to-group").count():
        pytest.skip("Contact the school is switched off for this school")
    options = page.locator("#student-select option[value]:not([value='']):not([value='family'])")
    if options.count() == 0:
        pytest.skip("parent has no children")
    page.select_option("#student-select", options.first.get_attribute("value"))
    page.wait_for_selector("#to-group:not(.hidden)")
    page.click("#to-school")
    assert page.get_attribute("#to-school", "aria-checked") == "true"
    assert page.locator("#topic-block").is_visible()
    assert not page.locator("#recipient-block").is_visible()
    chips = page.locator(".cu-topic-chip")
    assert chips.count() == 6
    chips.nth(3).click()  # Fees
    assert "school office" in page.inner_text("#topic-route").lower()
    page.fill("#message-body", "Checking the e2e layout only.")
    # Every control at least 44 x 44.
    assert page.evaluate(SMALL_TARGETS_JS) == []
    _no_overflow(page)
    # Send is visible and clear of the bottom tab bar.
    send = page.locator("#send-btn")
    assert send.is_visible()
    box = send.bounding_box()
    tabbar = page.locator("nav.cu-tabbar")
    if tabbar.count() and tabbar.is_visible():
        assert box["y"] + box["height"] <= tabbar.bounding_box()["y"] + 1
    # Scrolled to the end, the Send bar sits below "Add a photo or PDF",
    # never on top of it (the card used to clip, pinning the bar 72px up).
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    attach = page.locator("#attach-block").bounding_box()
    bar = page.locator("#send-btn").locator("xpath=..").bounding_box()
    assert attach["y"] + attach["height"] <= bar["y"] + 1, (attach, bar)
    _shot(page, "contact-compose-375.png")
    # Back to the teacher option when the child has one: regression path.
    if page.locator("#to-teacher").is_visible():
        page.click("#to-teacher")
        assert page.locator("#recipient-block").is_visible()
        assert not page.locator("#topic-block").is_visible()


@pytest.mark.parametrize("role", ["admin", "teacher"])
def test_staff_contact_inbox_375(open_page, role):
    page = open_page(role, PHONE, "/messages?tab=school")
    assert page.locator("#tab-school-contact").get_attribute("aria-current") == "page"
    assert page.evaluate(SMALL_TARGETS_JS) == []
    _no_overflow(page)
    _shot(page, f"contact-inbox-{role}-375.png")


def test_settings_messaging_375(open_page):
    page = open_page("admin", PHONE, "/settings/messaging")
    assert page.locator("#messaging-settings").is_visible()
    assert page.evaluate(SMALL_TARGETS_JS) == []
    _no_overflow(page)
    _shot(page, "settings-messaging-375.png")
