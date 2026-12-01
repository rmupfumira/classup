"""N-01 smoke test: the navbar bell opens the notifications sheet.

The bell broke once because app.js declared ``const ClassUp`` (not a
window property) while the sheet and pwa.js attached their functions to
a separate ``window.ClassUp``. These tests pin the single shared object
and the tap that matters.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e

PHONE = (375, 812)
DESKTOP = (1440, 900)


@pytest.mark.parametrize("role", ["parent", "admin"])
def test_one_classup_object_with_sheet_and_install_hooks(open_page, role):
    page = open_page(role, PHONE, "/dashboard")
    page.wait_for_function("() => window.ClassUp && typeof window.ClassUp.canInstall === 'function'")
    assert page.evaluate("() => window.ClassUp === ClassUp")
    assert page.evaluate("() => typeof ClassUp.openNotificationsSheet") == "function"
    # pwa.js hangs its install hooks off the same object.
    assert page.evaluate("() => typeof ClassUp.installApp") == "function"
    assert page.evaluate("() => typeof ClassUp.isStandalone") == "function"


@pytest.mark.parametrize("role", ["parent", "admin"])
@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_tapping_the_bell_opens_the_sheet(open_page, role, viewport):
    page = open_page(role, viewport, "/dashboard")
    bell = page.locator('header button[data-onclick*="openNotificationsSheet"]:visible').first
    bell.wait_for()
    bell.click()
    sheet = page.locator("#notifications-sheet")
    sheet.wait_for(state="visible", timeout=5000)
    assert page.evaluate("() => document.getElementById('notifications-sheet').open")
