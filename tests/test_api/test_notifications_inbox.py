"""P-COMM-01 notifications inbox — API, web routes and query budgets.

Uses the WP6 fixture school: parent Pam with Leo (Lions) and Tia (Tigers),
another family (Otto: Lara + Toby), admin Ada, teacher Tess.

Owner rulings pinned here:
Q-C1  rows about a child the parent is no longer linked to are hidden
      from the list and the counts (kept in the table).
Q-C2  quiet rows (present, checked out, photos, documents, routine
      announcements, child linked) are listed but never counted.
Q-C3  archived rows (12-month job) are neither listed nor counted.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models import ParentStudent, Tenant
from app.models.notification import Notification
from app.utils.security import create_access_token
from tests.test_api.test_route_speed_wp6 import school  # noqa: F401  (fixture)

_QUERIES = re.compile(r'desc="(\d+) queries')

# Warm-request statement budgets (today's count + 2).
BUDGET = {
    ("parent", "/api/v1/notifications"): 5,               # children, count, rows
    ("parent", "/api/v1/notifications/unread-count"): 4,  # children, grouped count
    ("parent", "/notifications"): 8,
    ("admin", "/api/v1/notifications"): 4,
    ("admin", "/api/v1/notifications/unread-count"): 3,
    ("admin", "/notifications"): 7,
}


def _token(user) -> str:
    return create_access_token(user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}")


async def _call(user, method: str, path: str, **kw) -> httpx.Response:
    cookies = {"access_token": _token(user)} if user is not None else {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies,
    ) as client:
        return await client.request(method, path, **kw)


def _row(tenant_id, user_id, ntype, *, student=None, title=None, minutes_ago=0,
         ref_type=None, ref_id=None, is_read=False, archived=False) -> Notification:
    created = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return Notification(
        id=uuid.uuid4(), tenant_id=tenant_id, user_id=user_id,
        student_id=student.id if student is not None else None,
        title=title or ntype.title(), body=f"{ntype} body", notification_type=ntype,
        reference_type=ref_type, reference_id=ref_id, is_read=is_read,
        created_at=created, updated_at=created,
        archived_at=created if archived else None,
    )


@pytest_asyncio.fixture
async def inbox(db: AsyncSession, school):  # noqa: F811
    tid = school["tenant"].id
    pam, otto = school["parent"], school["other_parent"]
    leo, tia, lara = school["leo"], school["tia"], school["lara"]
    other_tenant = Tenant(
        id=uuid.uuid4(), name="Inbox Other School", slug=f"inbox-other-{uuid.uuid4().hex[:8]}",
        email="other@inbox.test", education_type="PRIMARY_SCHOOL", settings={},
        is_active=True, onboarding_completed=True,
    )
    db.add(other_tenant)
    await db.flush()
    rows = {
        "leo_absent": _row(tid, pam.id, "ATTENDANCE_ABSENT", student=leo, minutes_ago=5,
                           ref_type="attendance", ref_id=leo.id),
        "leo_present": _row(tid, pam.id, "ATTENDANCE_MARKED", student=leo, minutes_ago=10,
                            ref_type="attendance", ref_id=leo.id),
        "leo_invoice": _row(tid, pam.id, "INVOICE_SENT", student=leo, minutes_ago=15,
                            ref_type="invoice", ref_id=school["inv_leo"].id),
        "tia_report": _row(tid, pam.id, "REPORT_FINALIZED", student=tia, minutes_ago=60 * 26,
                           ref_type="report", ref_id=uuid.uuid4()),
        "urgent": _row(tid, pam.id, "ANNOUNCEMENT_URGENT", minutes_ago=60 * 24 * 10,
                       ref_type="announcement", ref_id=uuid.uuid4()),
        "routine": _row(tid, pam.id, "ANNOUNCEMENT", minutes_ago=30),
        "tampered": _row(tid, pam.id, "MESSAGE_RECEIVED", minutes_ago=40,
                         ref_type="https://evil.example", ref_id=uuid.uuid4()),
        # Hidden from Pam: about another family's child, archived, other school.
        "about_lara": _row(tid, pam.id, "ATTENDANCE_ABSENT", student=lara, minutes_ago=1),
        "archived": _row(tid, pam.id, "INVOICE_OVERDUE", minutes_ago=2, archived=True),
        "other_school": _row(other_tenant.id, pam.id, "INVOICE_SENT", minutes_ago=3),
        # Otto's own row.
        "otto": _row(tid, otto.id, "ATTENDANCE_ABSENT", student=lara, minutes_ago=4),
        # Staff rows.
        "admin_signup": _row(tid, school["admin"].id, "NEW_PARENT_SIGNED_UP", minutes_ago=6),
    }
    db.add_all(rows.values())
    await db.commit()
    try:
        yield {**school, "rows": rows, "other_tenant": other_tenant}
    finally:
        # End the test's read transaction with a commit, not a rollback: a
        # rollback expires the WP6 fixture's objects before its teardown.
        await db.commit()
        await db.execute(delete(Notification).where(Notification.tenant_id == other_tenant.id))
        await db.execute(delete(Tenant).where(Tenant.id == other_tenant.id))
        await db.commit()


def _ids(resp) -> list[str]:
    return [n["id"] for n in resp.json()["data"]]


class TestList:
    async def test_parent_sees_own_visible_rows_newest_first(self, inbox):
        resp = await _call(inbox["parent"], "GET", "/api/v1/notifications")
        assert resp.status_code == 200
        r = inbox["rows"]
        expected = ["leo_absent", "leo_present", "leo_invoice", "routine", "tampered",
                    "tia_report", "urgent"]
        assert _ids(resp) == [str(r[k].id) for k in expected]
        assert resp.json()["pagination"]["total_items"] == len(expected)

    async def test_rows_carry_child_category_and_open_url(self, inbox):
        resp = await _call(inbox["parent"], "GET", "/api/v1/notifications")
        by_id = {n["id"]: n for n in resp.json()["data"]}
        absent = by_id[str(inbox["rows"]["leo_absent"].id)]
        assert absent["child"] == {"id": str(inbox["leo"].id), "first_name": "Leo"}
        assert absent["category"] == "attendance" and absent["is_quiet"] is False
        assert absent["open_url"] == f"/notifications/{absent['id']}/open"
        routine = by_id[str(inbox["rows"]["routine"].id)]
        assert routine["child"] is None and routine["is_quiet"] is True
        assert routine["open_url"] is None  # nothing to open
        assert by_id[str(inbox["rows"]["tampered"].id)]["open_url"] is None

    async def test_filter_by_child_and_school(self, inbox):
        r = inbox["rows"]
        leo = await _call(inbox["parent"], "GET", f"/api/v1/notifications?child_id={inbox['leo'].id}")
        assert set(_ids(leo)) == {str(r[k].id) for k in ("leo_absent", "leo_present", "leo_invoice")}
        school_rows = await _call(inbox["parent"], "GET", "/api/v1/notifications?child_id=school")
        assert set(_ids(school_rows)) == {str(r[k].id) for k in ("urgent", "routine", "tampered")}

    async def test_other_familys_child_is_forbidden(self, inbox):
        resp = await _call(inbox["parent"], "GET", f"/api/v1/notifications?child_id={inbox['lara'].id}")
        assert resp.status_code == 403
        junk = await _call(inbox["parent"], "GET", "/api/v1/notifications?child_id=not-a-uuid")
        assert junk.status_code == 403

    async def test_unread_only_and_category(self, inbox):
        r = inbox["rows"]
        fees = await _call(inbox["parent"], "GET", "/api/v1/notifications?category=fees")
        assert _ids(fees) == [str(r["leo_invoice"].id)]
        unknown = await _call(inbox["parent"], "GET", "/api/v1/notifications?category=nope")
        assert unknown.json()["data"] == []
        unread = await _call(inbox["parent"], "GET", "/api/v1/notifications?unread_only=true")
        assert str(r["leo_absent"].id) in _ids(unread)

    async def test_staff_see_their_own_rows(self, inbox):
        resp = await _call(inbox["admin"], "GET", "/api/v1/notifications")
        assert resp.status_code == 200
        assert _ids(resp) == [str(inbox["rows"]["admin_signup"].id)]
        count = await _call(inbox["admin"], "GET", "/api/v1/notifications/unread-count")
        assert count.json()["data"]["total"] == 1

    async def test_unlinked_child_rows_vanish(self, db, inbox):
        """Q-C1: unlink Tia → her rows leave the list and the counts."""
        await db.execute(delete(ParentStudent).where(
            ParentStudent.parent_id == inbox["parent"].id,
            ParentStudent.student_id == inbox["tia"].id,
        ))
        await db.commit()
        resp = await _call(inbox["parent"], "GET", "/api/v1/notifications")
        assert str(inbox["rows"]["tia_report"].id) not in _ids(resp)
        counts = (await _call(inbox["parent"], "GET", "/api/v1/notifications/unread-count")).json()["data"]
        assert str(inbox["tia"].id) not in counts["by_child"]
        assert counts["total"] == 4  # Leo absent + invoice, urgent announcement, message
        still_there = await db.get(Notification, inbox["rows"]["tia_report"].id)
        assert still_there is not None  # kept for audit


class TestUnreadCount:
    async def test_quiet_rows_do_not_count(self, inbox):
        resp = await _call(inbox["parent"], "GET", "/api/v1/notifications/unread-count")
        data = resp.json()["data"]
        # Counted: Leo absent + invoice, Tia report, urgent announcement, the
        # message row. Quiet: present, routine announcement. Hidden: Lara,
        # archived, other school.
        assert data["by_child"] == {str(inbox["leo"].id): 2, str(inbox["tia"].id): 1}
        assert data["school"] == 2
        assert data["total"] == 5
        assert [c["first_name"] for c in data["children"]] == ["Leo", "Tia"]

    async def test_read_rows_drop_out(self, db, inbox):
        row = inbox["rows"]["leo_absent"]
        row.is_read = True
        await db.commit()
        data = (await _call(inbox["parent"], "GET", "/api/v1/notifications/unread-count")).json()["data"]
        assert data["by_child"][str(inbox["leo"].id)] == 1


class TestMarkRead:
    async def test_mark_own_row_read(self, db, inbox):
        row = inbox["rows"]["leo_invoice"]
        resp = await _call(inbox["parent"], "PUT", f"/api/v1/notifications/{row.id}/read")
        assert resp.status_code == 200
        await db.refresh(row)
        assert row.is_read and row.read_at is not None

    async def test_another_users_row_is_404_and_unchanged(self, db, inbox):
        row = inbox["rows"]["otto"]
        resp = await _call(inbox["parent"], "PUT", f"/api/v1/notifications/{row.id}/read")
        assert resp.status_code == 404
        await db.refresh(row)
        assert row.is_read is False

    async def test_other_school_row_is_404(self, inbox):
        row = inbox["rows"]["other_school"]
        resp = await _call(inbox["parent"], "PUT", f"/api/v1/notifications/{row.id}/read")
        assert resp.status_code == 404

    async def test_mark_all_for_one_child_leaves_the_other(self, db, inbox):
        resp = await _call(inbox["parent"], "PUT", f"/api/v1/notifications/read-all?child_id={inbox['leo'].id}")
        assert resp.status_code == 200 and resp.json()["data"]["updated"] == 3
        r = inbox["rows"]
        for key in ("leo_absent", "leo_present", "leo_invoice", "tia_report", "otto", "about_lara"):
            await db.refresh(r[key])
        assert r["leo_absent"].is_read and r["leo_invoice"].is_read
        assert not r["tia_report"].is_read
        assert not r["otto"].is_read and not r["about_lara"].is_read

    async def test_mark_all(self, db, inbox):
        resp = await _call(inbox["parent"], "PUT", "/api/v1/notifications/read-all")
        assert resp.status_code == 200
        data = (await _call(inbox["parent"], "GET", "/api/v1/notifications/unread-count")).json()["data"]
        assert data["total"] == 0
        await db.refresh(inbox["rows"]["otto"])
        assert inbox["rows"]["otto"].is_read is False

    async def test_mark_all_for_other_familys_child_is_forbidden(self, inbox):
        resp = await _call(inbox["parent"], "PUT", f"/api/v1/notifications/read-all?child_id={inbox['lara'].id}")
        assert resp.status_code == 403

    async def test_signed_out_is_rejected(self, inbox):
        resp = await _call(None, "GET", "/api/v1/notifications")
        assert resp.status_code in (401, 403)


class TestOpenRoute:
    async def test_child_row_switches_child_then_lands_on_target(self, db, inbox):
        row = inbox["rows"]["leo_invoice"]
        resp = await _call(inbox["parent"], "GET", f"/notifications/{row.id}/open")
        assert resp.status_code == 302
        loc = urlsplit(resp.headers["location"])
        assert loc.path == "/dashboard/select-child" and not loc.netloc
        qs = parse_qs(loc.query)
        assert qs["child_id"] == [str(inbox["leo"].id)]
        assert unquote(qs["next"][0]) == f"/billing/invoices/{inbox['inv_leo'].id}"
        await db.refresh(row)
        assert row.is_read

    async def test_select_child_then_lands_on_the_invoice(self, inbox):
        """Acceptance 3: the selected child becomes Leo and we land on his invoice."""
        row = inbox["rows"]["leo_invoice"]
        first = await _call(inbox["parent"], "GET", f"/notifications/{row.id}/open")
        second = await _call(inbox["parent"], "GET", first.headers["location"])
        assert second.status_code == 302
        assert second.headers["location"] == f"/billing/invoices/{inbox['inv_leo'].id}"

    async def test_school_row_redirects_straight_to_target(self, inbox):
        row = inbox["rows"]["urgent"]
        resp = await _call(inbox["parent"], "GET", f"/notifications/{row.id}/open")
        assert resp.headers["location"] == f"/announcements/{row.reference_id}"

    async def test_tampered_reference_never_leaves_the_site(self, db, inbox):
        row = inbox["rows"]["tampered"]
        resp = await _call(inbox["parent"], "GET", f"/notifications/{row.id}/open")
        assert resp.status_code == 302
        assert resp.headers["location"] == "/notifications"
        await db.refresh(row)
        assert row.is_read

    async def test_another_users_row_is_404(self, db, inbox):
        row = inbox["rows"]["otto"]
        resp = await _call(inbox["parent"], "GET", f"/notifications/{row.id}/open")
        assert resp.status_code == 404
        await db.refresh(row)
        assert row.is_read is False

    async def test_hidden_child_row_is_404(self, inbox):
        row = inbox["rows"]["about_lara"]
        resp = await _call(inbox["parent"], "GET", f"/notifications/{row.id}/open")
        assert resp.status_code == 404

    async def test_signed_out_keeps_next(self, inbox):
        row = inbox["rows"]["leo_invoice"]
        resp = await _call(None, "GET", f"/notifications/{row.id}/open")
        assert resp.status_code == 302
        loc = resp.headers["location"]
        assert loc.startswith("/login?next=")
        assert unquote(loc.split("next=", 1)[1]) == f"/notifications/{row.id}/open"

    async def test_prefetch_does_not_mark_read(self, db, inbox):
        row = inbox["rows"]["leo_absent"]
        resp = await _call(inbox["parent"], "GET", f"/notifications/{row.id}/open",
                           headers={"Sec-Purpose": "prefetch"})
        assert resp.status_code != 302
        await db.refresh(row)
        assert row.is_read is False


class TestPage:
    async def test_parent_page_lists_rows_with_chips(self, inbox):
        resp = await _call(inbox["parent"], "GET", "/notifications")
        assert resp.status_code == 200
        html = resp.text
        assert f'/notifications/{inbox["rows"]["leo_absent"].id}/open' in html
        assert str(inbox["rows"]["about_lara"].id) not in html
        assert str(inbox["rows"]["archived"].id) not in html
        assert "?child=school" in html and f"?child={inbox['leo'].id}" in html
        assert "5 unread" in html
        for label in ("Today", "This week", "Earlier"):
            assert label in html

    async def test_child_chip_filters_page(self, inbox):
        resp = await _call(inbox["parent"], "GET", f"/notifications?child={inbox['tia'].id}")
        html = resp.text
        assert str(inbox["rows"]["tia_report"].id) in html
        assert str(inbox["rows"]["leo_absent"].id) not in html

    async def test_foreign_child_chip_falls_back_to_all(self, inbox):
        resp = await _call(inbox["parent"], "GET", f"/notifications?child={inbox['lara'].id}")
        assert resp.status_code == 200
        assert str(inbox["rows"]["about_lara"].id) not in resp.text
        assert str(inbox["rows"]["leo_absent"].id) in resp.text

    async def test_empty_state(self, inbox):
        resp = await _call(inbox["teacher"], "GET", "/notifications")
        assert resp.status_code == 200
        assert "You're all caught up." in resp.text or "You&#39;re all caught up." in resp.text

    async def test_signed_out_page_keeps_next(self, inbox):
        resp = await _call(None, "GET", "/notifications")
        assert resp.status_code == 302 and resp.headers["location"].startswith("/login?next=")

    async def test_bell_and_sheet_markup_on_every_page(self, inbox):
        html = (await _call(inbox["parent"], "GET", "/dashboard")).text
        assert 'id="notification-badge"' in html and "data-notifications-bell" in html
        assert 'id="ns-list"' in html and 'id="ns-mark-all"' in html
        assert "js/notifications.js" in html


class TestQueryBudgets:
    @pytest.mark.parametrize("role,path", sorted(BUDGET))
    async def test_within_budget(self, inbox, role, path):
        user = inbox[{"parent": "parent", "admin": "admin"}[role]]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            cookies={"access_token": _token(user)},
        ) as client:
            await client.get(path)
            resp = await client.get(path)
        assert resp.status_code == 200, (role, path, resp.status_code)
        m = _QUERIES.search(resp.headers.get("server-timing", ""))
        assert m, resp.headers.get("server-timing")
        assert int(m.group(1)) <= BUDGET[(role, path)], (
            f"{role} {path}: {m.group(1)} queries > budget {BUDGET[(role, path)]}"
        )

    async def test_list_does_not_grow_with_rows(self, db, inbox):
        async def count() -> int:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                cookies={"access_token": _token(inbox["parent"])},
            ) as client:
                await client.get("/api/v1/notifications")
                resp = await client.get("/api/v1/notifications")
            return int(_QUERIES.search(resp.headers["server-timing"]).group(1))

        before = await count()
        tid = inbox["tenant"].id
        db.add_all([
            _row(tid, inbox["parent"].id, "REPORT_FINALIZED", student=inbox["tia"], minutes_ago=100 + i)
            for i in range(10)
        ])
        await db.commit()
        assert await count() == before
