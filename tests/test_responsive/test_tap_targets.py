"""Every control in page content is at least 44x44 on a phone.

test_mobile_shell covers the tab bar and header; this covers what is on
the pages: buttons, links, fields, filter pills, icon buttons, toast
close. Exempt, as in WCAG 2.5.8: links inside running text, disabled
controls, field labels (the field is the target), checkboxes/radios
(their label is), and links that stretch over a whole card.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e

PHONE = (375, 812)

SMALL_TARGETS_JS = r"""() => {
  const root = document.querySelector('main') || document.body;
  const out = [];
  for (const el of root.querySelectorAll('a[href], button, input:not([type=hidden]), select, [role=button], summary')) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || el.closest('[hidden], dialog:not([open]), .hidden, .sr-only')) continue;
    if (el.disabled || el.classList.contains('sr-only')) continue;
    if (el.tagName === 'INPUT' && ['checkbox', 'radio', 'file'].includes(el.type)) continue;
    if (el.tagName === 'A' && cs.display === 'inline' && el.closest('p')) continue;   // in a sentence
    if (el.classList.contains('cu-stretched-link')) continue;                         // whole card is the target
    if (r.height < 43.5 || r.width < 43.5) {
      const name = (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').trim().replace(/\s+/g, ' ').slice(0, 40);
      out.push(`${el.tagName.toLowerCase()} ${JSON.stringify(name)} ${Math.round(r.width)}x${Math.round(r.height)}`);
    }
  }
  return out;
}"""

PAGES = {
    "admin": [
        "/students", "/students/{student}", "/classes/{class}", "/announcements",
        "/announcements/create", "/events", "/exams", "/timetable", "/billing",
        "/billing/invoices", "/billing/invoices/{invoice}", "/reports/templates/manage",
        "/imports/enrollment", "/messages/compose", "/documents/upload", "/photos/upload",
        "/reports/create", "/parents", "/notifications", "/messages?tab=school", "/settings/messaging",
    ],
    "teacher": ["/students", "/students/{student}", "/classes/{class}", "/attendance", "/exams", "/messages?tab=school",
                "/notifications"],
    "parent": ["/dashboard", "/billing/statement", "/billing/invoices/{invoice}", "/messages/compose",
               "/attendance/my-child", "/events", "/reports", "/reports/{report}", "/notifications",
               "/profile"],  # includes the WhatsApp connect section
}

# Parents can't list reports through the API: take the first report the
# reports page links to (the latest, a term report card on the demo).
FIRST_REPORT_JS = r"""() => {
  const a = document.querySelector("main ul a[href^='/reports/']:not([href$='/pdf'])");
  return a ? a.getAttribute('href') : null;
}"""

_IDS = {
    "student": "/api/v1/students?page_size=1",
    "class": "/api/v1/classes?page_size=1",
    "invoice": "/api/v1/billing/invoices?page_size=1",
}


def _fill(page, path: str) -> str | None:
    if path == "/reports/{report}":
        page.goto("/reports", wait_until="domcontentloaded")
        return page.evaluate(FIRST_REPORT_JS)
    for key, api in _IDS.items():
        if "{" + key + "}" in path:
            data = (page.request.get(api).json() or {}).get("data") or []
            if not data:
                return None
            path = path.replace("{" + key + "}", str(data[0]["id"]))
    return path


@pytest.mark.parametrize("role,path", [(r, p) for r, ps in PAGES.items() for p in ps])
def test_page_controls_are_44px(open_page, role, path):
    page = open_page(role, PHONE, "/dashboard")
    target = _fill(page, path)
    if target is None:
        pytest.skip(f"no {path} record for {role}")
    resp = page.goto(target, wait_until="networkidle")
    if resp is None or resp.status != 200:
        pytest.skip(f"{role} {target}: HTTP {resp.status if resp else '?'}")
    small = page.evaluate(SMALL_TARGETS_JS)
    assert small == [], f"{role} {target} has controls under 44px: {small}"


def test_toast_close_is_44px(open_page):
    page = open_page("admin", PHONE, "/students")
    page.evaluate("ClassUp.toast('Saved', 'success')")
    close = page.locator('[aria-label="Dismiss"]').last
    close.wait_for()
    box = close.bounding_box()
    assert box["width"] >= 44 and box["height"] >= 44, box


def test_parent_compose_for_each_child_is_44px(open_page):
    """Covers the no-teacher fallback (office phone / email buttons)."""
    page = open_page("parent", PHONE, "/dashboard")
    kids = (page.request.get("/api/v1/students/my-children").json() or {}).get("data") or []
    if not kids:
        pytest.skip("parent has no children")
    for kid in kids:
        page.goto(f"/messages/compose?student_id={kid['id']}", wait_until="networkidle")
        small = page.evaluate(SMALL_TARGETS_JS)
        assert small == [], f"compose for {kid['id']} has controls under 44px: {small}"


@pytest.mark.parametrize("role", ["parent", "admin"])
def test_notifications_sheet_is_44px(open_page, role):
    """P-COMM-01: the bell's inbox sheet (header, chips, rows, footer)."""
    page = open_page(role, PHONE, "/dashboard")
    page.locator("header [data-notifications-bell]:visible").first.click()
    page.locator("#notifications-sheet[open]").wait_for()
    page.locator('#ns-list[aria-busy="false"]').wait_for()
    page.wait_for_timeout(600)  # let the open animation finish
    small = page.evaluate(SMALL_TARGETS_JS.replace(
        "document.querySelector('main') || document.body", "document.getElementById('notifications-sheet')"))
    assert small == [], f"notifications sheet has controls under 44px: {small}"


def test_parent_absence_modal_is_44px(open_page):
    """N-04: the attendance page's Report-an-absence modal."""
    page = open_page("parent", PHONE, "/attendance/my-child")
    btn = page.locator("#report-absence-btn")
    if not btn.count():
        pytest.skip("parent attendance page not available")
    btn.click()
    page.locator("#absence-modal[open]").wait_for()
    page.wait_for_timeout(600)  # let the open (scale-in) animation finish
    small = page.evaluate(SMALL_TARGETS_JS.replace(
        "document.querySelector('main') || document.body", "document.getElementById('absence-modal')"))
    assert small == [], f"absence modal has controls under 44px: {small}"
    # P-ATT-03: the "Several days" state (From / Until, reason chips). Nothing is submitted.
    page.click('.absence-when[data-when="range"]')
    page.click('.absence-reason[data-reason="SICK"]')
    small = page.evaluate(SMALL_TARGETS_JS.replace(
        "document.querySelector('main') || document.body", "document.getElementById('absence-modal')"))
    assert small == [], f"absence modal (several days) has controls under 44px: {small}"
