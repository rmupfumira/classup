"""P-COMM-01 in a real browser: the bell sheet and the /notifications page.

Seeds three rows for the demo parent through the normal writer
(``NotificationService.create_notification``), and removes exactly those
rows afterwards, so the demo school's data is left as it was:

* an ABSENT attendance row about the first child (counts, opens the
  child's attendance page),
* a routine PRESENT row (quiet: listed, never counted),
* an urgent school announcement row with no target (counts; a button
  that marks it read in place).
"""

from __future__ import annotations

import asyncio
import threading
import uuid

import pytest

from tests.test_responsive.conftest import creds
from tests.test_responsive.test_tap_targets import SMALL_TARGETS_JS

pytestmark = pytest.mark.e2e

PHONE = (375, 812)
DESKTOP = (1440, 900)


def _run(coro_factory):
    """Run a coroutine on a private loop + engine in a worker thread
    (Playwright's sync API owns the main thread's loop)."""
    out: dict = {}

    def target():
        async def main():
            from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

            from app.config import get_settings

            engine = create_async_engine(get_settings().database_url)
            try:
                factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
                async with factory() as db:
                    return await coro_factory(db)
            finally:
                await engine.dispose()

        try:
            out["value"] = asyncio.run(main())
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            out["error"] = exc

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if "error" in out:
        raise out["error"]
    return out.get("value")


async def _seed(db, email: str):
    from sqlalchemy import select

    from app.models import ParentStudent, Student, User
    from app.services.notification_service import get_notification_service

    parent = (await db.execute(
        select(User).where(User.email == email, User.deleted_at.is_(None))
    )).scalars().first()
    if parent is None:
        return None
    child = (await db.execute(
        select(Student).join(ParentStudent, ParentStudent.student_id == Student.id)
        .where(ParentStudent.parent_id == parent.id, Student.deleted_at.is_(None))
        .order_by(Student.first_name, Student.id)
    )).scalars().first()
    if child is None:
        return None
    svc = get_notification_service()
    tag = uuid.uuid4().hex[:6]
    absent = await svc.create_notification(
        db, parent.id, f"Attendance: {child.first_name} (e2e {tag})",
        f"{child.first_name} was marked absent today.", "ATTENDANCE_ABSENT",
        reference_type="attendance", reference_id=child.id,
        tenant_id=parent.tenant_id, student_id=child.id,
    )
    present = await svc.create_notification(
        db, parent.id, f"Attendance: {child.first_name} present (e2e {tag})",
        f"{child.first_name} was marked present today.", "ATTENDANCE_MARKED",
        reference_type="attendance", reference_id=child.id,
        tenant_id=parent.tenant_id, student_id=child.id,
    )
    urgent = await svc.create_notification(
        db, parent.id, f"[URGENT] Early closing (e2e {tag})",
        "School closes at 12:00 today.", "ANNOUNCEMENT_URGENT",
        tenant_id=parent.tenant_id,
    )
    return {"absent": str(absent.id), "present": str(present.id), "urgent": str(urgent.id),
            "child_id": str(child.id)}


async def _cleanup(db, ids: dict):
    from sqlalchemy import delete

    from app.models.notification import Notification

    keys = [uuid.UUID(ids[k]) for k in ("absent", "present", "urgent")]
    await db.execute(delete(Notification).where(Notification.id.in_(keys)))
    await db.commit()


@pytest.fixture
def seeded(base_url):
    email = creds("parent")[0]
    try:
        ids = _run(lambda db: _seed(db, email))
    except Exception as exc:  # noqa: BLE001 - no DB access from the test host
        pytest.skip(f"could not seed notifications: {exc}")
    if not ids:
        pytest.skip(f"{email} not found or has no children")
    yield ids
    _run(lambda db: _cleanup(db, ids))


def _unread_total(page) -> int:
    return page.request.get("/api/v1/notifications/unread-count").json()["data"]["total"]


def _open_sheet(page):
    bell = page.locator("header [data-notifications-bell]:visible").first
    bell.wait_for()
    bell.click()
    page.locator("#notifications-sheet[open]").wait_for()
    page.locator('#ns-list[aria-busy="false"]').wait_for()
    page.wait_for_timeout(300)  # open animation
    return bell


def _badge_text(page) -> str:
    return page.evaluate("() => { const b = document.getElementById('notification-badge'); "
                         "return b && !b.classList.contains('hidden') ? b.textContent.trim() : ''; }")


def _expected_badge(n: int) -> str:
    return "" if n == 0 else ("9+" if n > 9 else str(n))


def test_badge_matches_unread_count(open_page, seeded):
    page = open_page("parent", PHONE, "/dashboard")
    total = _unread_total(page)
    assert total >= 2  # the seeded absent + urgent rows
    page.wait_for_function(
        "(want) => { const b = document.getElementById('notification-badge');"
        " return b && !b.classList.contains('hidden') && b.textContent.trim() === want; }",
        arg=_expected_badge(total), timeout=5000,
    )
    label = page.locator("header [data-notifications-bell]:visible").first.get_attribute("aria-label")
    assert label == f"Notifications, {total} unread"


def test_sheet_lists_rows_quiet_ones_included(open_page, seeded):
    page = open_page("parent", PHONE, "/dashboard")
    _open_sheet(page)
    for key in ("absent", "present", "urgent"):
        assert page.locator(f'#ns-list [data-notification-id="{seeded[key]}"]').count() == 1, key
    assert page.locator("#ns-list h3", has_text="Today").count() == 1
    # Full-width bottom sheet, no sideways scroll.
    box = page.locator("#notifications-sheet").bounding_box()
    assert box["width"] >= PHONE[0] - 1 and box["x"] <= 1
    assert page.evaluate("() => { const s = document.getElementById('ns-list'); return s.scrollWidth <= s.clientWidth + 1; }")


def test_tapping_a_row_marks_it_read_and_badge_drops(open_page, seeded):
    page = open_page("parent", PHONE, "/dashboard")
    before = _unread_total(page)
    _open_sheet(page)
    row = page.locator(f'#ns-list [data-notification-id="{seeded["urgent"]}"]')
    assert row.evaluate("el => el.tagName") == "BUTTON"  # nothing to open: marks read in place
    row.click()
    page.wait_for_function(
        "(id) => document.querySelector(`#ns-list [data-notification-id=\"${id}\"]`).dataset.unread === '0'",
        arg=seeded["urgent"], timeout=5000,
    )
    page.wait_for_function(
        "(want) => { const b = document.getElementById('notification-badge');"
        " return (b.classList.contains('hidden') ? '' : b.textContent.trim()) === want; }",
        arg=_expected_badge(before - 1), timeout=5000,
    )
    assert _unread_total(page) == before - 1


def test_tapping_a_linked_row_opens_the_child_page(open_page, seeded):
    page = open_page("parent", PHONE, "/dashboard")
    before = _unread_total(page)
    _open_sheet(page)
    row = page.locator(f'#ns-list a[data-notification-id="{seeded["absent"]}"]')
    with page.expect_navigation():
        row.click()
    page.wait_for_load_state("load")
    assert f"/attendance/student/{seeded['child_id']}" in page.url
    assert _unread_total(page) == before - 1
    page.wait_for_function(
        "(want) => { const b = document.getElementById('notification-badge');"
        " return (b.classList.contains('hidden') ? '' : b.textContent.trim()) === want; }",
        arg=_expected_badge(before - 1), timeout=5000,
    )


async def _mark_unread(db, ids: list[str]):
    from sqlalchemy import update

    from app.models.notification import Notification

    if ids:
        await db.execute(update(Notification).where(
            Notification.id.in_([uuid.UUID(i) for i in ids])
        ).values(is_read=False, read_at=None))
        await db.commit()


def test_mark_all_read_clears_the_badge(open_page, seeded):
    page = open_page("parent", PHONE, "/dashboard")
    # Rows that were unread before this test (not ours) are put back after.
    listing = page.request.get("/api/v1/notifications?unread_only=true&page_size=100").json()
    mine = {seeded["absent"], seeded["present"], seeded["urgent"]}
    others = [n["id"] for n in listing["data"] if n["id"] not in mine]
    try:
        _open_sheet(page)
        page.locator("#ns-mark-all").click()
        page.wait_for_function(
            "() => document.getElementById('notification-badge').classList.contains('hidden')",
            timeout=5000,
        )
        assert _unread_total(page) == 0
    finally:
        _run(lambda db: _mark_unread(db, others))


def test_sheet_controls_are_44px(open_page, seeded):
    page = open_page("parent", PHONE, "/dashboard")
    _open_sheet(page)
    small = page.evaluate(SMALL_TARGETS_JS.replace(
        "document.querySelector('main') || document.body",
        "document.getElementById('notifications-sheet')"))
    assert small == [], f"notifications sheet has controls under 44px: {small}"
    # The phone-alerts panel too.
    page.locator("#ns-alerts-toggle").click()
    page.locator("#ns-alerts:not(.hidden)").wait_for()
    small = page.evaluate(SMALL_TARGETS_JS.replace(
        "document.querySelector('main') || document.body",
        "document.getElementById('notifications-sheet')"))
    assert small == [], f"phone alerts panel has controls under 44px: {small}"


def test_desktop_popover_escape_returns_focus_to_bell(open_page, seeded):
    page = open_page("parent", DESKTOP, "/dashboard")
    bell = _open_sheet(page)
    box = page.locator("#notifications-sheet").bounding_box()
    assert 395 <= box["width"] <= 405
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.getElementById('notifications-sheet').open")
    assert bell.evaluate("el => el === document.activeElement")


def test_full_page_lists_seeded_rows(open_page, seeded):
    page = open_page("parent", PHONE, "/notifications")
    for key in ("absent", "present", "urgent"):
        assert page.locator(f'main [data-notification-id="{seeded[key]}"]').count() == 1, key
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
