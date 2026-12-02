"""Offline-first register in a real browser (Playwright, real network cut).

The teacher marks children with the network off; the marks are kept on the
device (IndexedDB), survive the tab being closed, and sync from the next
ClassUp page opened online, with the server answering for every event.

Throwaway school from ``_absence_seed.py`` (never the demo data).
Run: pytest -m e2e tests/test_responsive/test_attendance_offline.py
"""

from __future__ import annotations

import time
from datetime import date

import pytest

from tests.test_responsive._absence_seed import PASSWORD
from tests.test_responsive.test_absence_reports import login, seeded  # noqa: F401  (fixtures)

pytestmark = pytest.mark.e2e



def _wait_status(page, ok, timeout: float = 10) -> dict:
    """Poll the device queue (wait_for_function would not await an async
    predicate: a returned Promise counts as true at once)."""
    deadline = time.monotonic() + timeout
    while True:
        st = page.evaluate("async () => await window.ClassUpAttendance.status()")
        if ok(st):
            return st
        if time.monotonic() > deadline:
            raise AssertionError(f"queue never reached the expected state: {st}")
        page.wait_for_timeout(250)


def _register_state(page, class_id: str) -> dict:
    day = date.today().isoformat()
    resp = page.context.request.get(f"/api/v1/attendance/class/{class_id}/date/{day}")
    assert resp.ok, resp.status
    return {s["student_id"]: s["status"] for s in resp.json()["data"]["students"]}


@pytest.mark.skipif(date.today().weekday() >= 5, reason="the register is closed at weekends")
def test_marks_made_offline_survive_closing_the_tab_and_sync_later(seeded, login):  # noqa: F811
    cid = seeded["class_id"]
    page = login(seeded["teacher_email"], PASSWORD, f"/attendance?class_id={cid}")
    page.wait_for_function("() => !!window.ClassUpAttendance")
    ctx = page.context
    rows = page.locator("[data-student-id]")
    ids = [rows.nth(i).get_attribute("data-student-id") for i in range(2)]

    ctx.set_offline(True)
    rows.nth(0).locator("[data-status='ABSENT']").click()
    rows.nth(1).locator("[data-status='PRESENT']").click()
    _wait_status(page, lambda s: s["pending"] == 2)
    assert rows.nth(0).locator("[data-sync-badge]").inner_text() == "Saved on this device"
    # The UI moved on without the server.
    assert rows.nth(0).locator("[data-status='ABSENT']").get_attribute("aria-pressed") == "true"
    page.locator("#register-sync-status-mobile").wait_for()
    assert "Offline" in page.locator("#register-sync-status-mobile").inner_text()

    # Submit while offline: nothing is lost, the teacher is told.
    page.locator("[data-save-attendance]:visible").click()
    page.get_by_text("saved on this device and will sync").wait_for()

    # Nothing reached the server yet (APIRequestContext isn't offline).
    before = _register_state(page, cid)
    assert before[ids[0]] is None and before[ids[1]] is None

    # "Restart": close the tab while offline, come back online and open
    # some other ClassUp page. The queued marks go from there.
    page.close()
    ctx.set_offline(False)
    page2 = ctx.new_page()
    page2.goto("/dashboard", wait_until="networkidle")
    _wait_status(page2, lambda s: s["pending"] == 0 and s["synced"] >= 2, timeout=20)
    after = _register_state(page2, cid)
    assert after[ids[0]] == "ABSENT" and after[ids[1]] == "PRESENT"

    # Back on the register the device's answers show as saved.
    page2.goto(f"/attendance?class_id={cid}", wait_until="networkidle")
    page2.wait_for_function("() => document.querySelector('[data-sync-badge]').textContent === 'Saved'")
    assert page2.locator("#register-sync-status").inner_text() == "All changes saved" or \
        page2.locator("#register-sync-status-mobile").inner_text() == "All changes saved"


@pytest.mark.skipif(date.today().weekday() >= 5, reason="the register is closed at weekends")
def test_a_resent_event_is_recognised_not_duplicated(seeded, login):  # noqa: F811
    """The same stored event sent twice (lost response) is answered
    ALREADY_PROCESSED, and the device keeps one copy."""
    cid = seeded["class_id"]
    page = login(seeded["teacher_email"], PASSWORD, f"/attendance?class_id={cid}")
    page.wait_for_function("() => !!window.ClassUpAttendance")
    result = page.evaluate("""async (cid) => {
        const row = document.querySelectorAll('[data-student-id]')[0];
        const ev = await ClassUpAttendance.record({student_id: row.dataset.studentId, class_id: cid,
            attendance_date: document.querySelector('[data-attendance-register]').dataset.date,
            action: 'MARK', status: 'LATE'});
        await ClassUpAttendance.sync({force: true});
        const body = {device_id: await ClassUpAttendance.deviceId(), events: [{
            event_id: ev.event_id, student_id: ev.student_id, class_id: ev.class_id,
            attendance_date: ev.attendance_date, action: ev.action, status: ev.status,
            occurred_at: ev.occurred_at, source: ev.source, offline: ev.offline, note: ev.note}]};
        const again = await fetch('/api/v1/attendance/events/sync', {method: 'POST',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}).then(r => r.json());
        const mine = (await ClassUpAttendance.list()).filter(e => e.event_id === ev.event_id);
        return {again: again.data.results[0].status, copies: mine.length, state: mine[0].state};
    }""", cid)
    assert result == {"again": "ALREADY_PROCESSED", "copies": 1, "state": "synced"}
