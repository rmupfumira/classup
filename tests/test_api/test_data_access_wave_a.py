"""Wave A of the caching and data access plan (docs/perf/caching-and-data-access-2026-12-05.md).

Statement counts alone hid the over-fetching: one statement can pull in a
whole school's students and parents. So these tests also count rows and
check which tables a page touches.

* A1 messages inbox and thread: a budget with 3 threads x 5 replies that
  does not grow as replies are added.
* A2 class drop-downs: pages that only need a list of classes never read
  parents or a class's students.
* A3 the school record is read at most once per page.
* A6 opening a thread with nothing unread writes nothing.
"""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import engine
from app.main import app
from app.models.message import Message, MessageRecipient, MessageType
from app.utils.security import create_access_token
from tests.test_api.test_route_speed_wp6 import school  # noqa: F401  (fixture)

_TABLE = re.compile(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+"?(\w+)"?', re.I)


class _Recorder:
    def __init__(self) -> None:
        self.statements: list[tuple[str, int]] = []

    @property
    def count(self) -> int:
        return len(self.statements)

    @property
    def rows(self) -> int:
        return sum(n for _, n in self.statements)

    def tables(self) -> dict[str, int]:
        """Table name -> number of statements reading or writing it."""
        out: dict[str, int] = {}
        for sql, _ in self.statements:
            for t in set(_TABLE.findall(sql)):
                out[t] = out.get(t, 0) + 1
        return out

    def writes(self) -> list[str]:
        return [s for s, _ in self.statements
                if s.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
                and "audit_logs" not in s]

    def summary(self) -> str:
        return f"{self.count} statements, {self.rows} rows, tables={self.tables()}"


@contextmanager
def record_sql():
    """Record every statement (and the rows it returned) run on the app
    engine while the block runs."""
    rec = _Recorder()

    def _after(conn, cursor, statement, parameters, context, executemany):
        rows = getattr(cursor, "_rows", None)
        n = len(rows) if rows is not None else 0
        rec.statements.append((" ".join(statement.split()), n))

    event.listen(engine.sync_engine, "after_cursor_execute", _after)
    try:
        yield rec
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", _after)


async def fetch(user, path: str, *, warm: bool = True) -> tuple[httpx.Response, _Recorder]:
    """GET ``path`` as ``user`` (after one warm-up request) and record the
    SQL the second request runs."""
    token = create_access_token(user.id, user.tenant_id, user.role,
                                f"{user.first_name} {user.last_name}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        cookies={"access_token": token},
    ) as client:
        if warm:
            await client.get(path)
        with record_sql() as rec:
            resp = await client.get(path)
    return resp, rec


# ---------------------------------------------------------------------------
# A1 / A6 messages
# ---------------------------------------------------------------------------


async def _add_replies(db: AsyncSession, school, root: Message, n: int, start: datetime,
                       *, read: bool = True) -> None:
    parent, teacher = school["parent"], school["teacher"]
    for i in range(n):
        sender, to = (teacher, parent) if i % 2 == 0 else (parent, teacher)
        m = Message(
            id=uuid.uuid4(), tenant_id=root.tenant_id, sender_id=sender.id,
            message_type=MessageType.REPLY.value, body=f"Reply {i} on {root.subject}",
            student_id=root.student_id, class_id=root.class_id,
            parent_message_id=root.id, status="SENT",
            created_at=start + timedelta(minutes=i + 1),
        )
        db.add(m)
        await db.flush()
        db.add(MessageRecipient(id=uuid.uuid4(), message_id=m.id, user_id=to.id, is_read=read))
    await db.commit()


@pytest_asyncio.fixture
async def threads(db: AsyncSession, school):  # noqa: F811
    """3 threads between the parent and Leo's teacher, 5 replies each, all read."""
    parent, teacher, leo = school["parent"], school["teacher"], school["leo"]
    tid = school["tenant"].id
    base = datetime.now(timezone.utc) - timedelta(days=1)
    roots = []
    for k in range(3):
        root = Message(
            id=uuid.uuid4(), tenant_id=tid, sender_id=parent.id,
            message_type=MessageType.STUDENT_MESSAGE.value, subject=f"Topic WA{k}",
            body=f"Opening message {k}", student_id=leo.id, class_id=school["lions"].id,
            status="SENT", created_at=base + timedelta(hours=k),
        )
        db.add(root)
        await db.flush()
        db.add(MessageRecipient(id=uuid.uuid4(), message_id=root.id, user_id=teacher.id,
                                is_read=True))
        roots.append(root)
    await db.commit()
    for k, root in enumerate(roots):
        await _add_replies(db, school, root, 5, base + timedelta(hours=k))
    return roots


INBOX_BUDGET = 10
THREAD_BUDGET = 12


class TestMessagesInbox:
    async def test_inbox_budget_and_no_growth_with_replies(self, db, school, threads):
        for role in ("parent", "teacher"):
            user = school[role]
            resp, before = await fetch(user, "/api/v1/messages")
            assert resp.status_code == 200
            assert len(resp.json()["data"]) == 3
            page, before_page = await fetch(user, "/messages")
            assert page.status_code == 200
            assert "Topic WA0" in page.text and "Topic WA2" in page.text
            print(f"\n{role} /api/v1/messages: {before.summary()}")
            print(f"{role} /messages: {before_page.summary()}")
            assert before.count <= INBOX_BUDGET, before.summary()
            assert before_page.count <= INBOX_BUDGET + 8, before_page.summary()

        # 5 more replies on every thread: nothing grows but the reply rows.
        for k, root in enumerate(threads):
            await _add_replies(db, school, root, 5,
                               datetime.now(timezone.utc) - timedelta(hours=3 - k))
        for role in ("parent", "teacher"):
            _, after = await fetch(school[role], "/api/v1/messages")
            _, before = await fetch(school[role], "/api/v1/messages")
            assert after.count == before.count
            assert after.rows <= before.rows

    async def test_inbox_rows_do_not_grow_with_replies(self, db, school, threads):
        _, before = await fetch(school["parent"], "/api/v1/messages")
        for root in threads:
            await _add_replies(db, school, root, 5, datetime.now(timezone.utc))
        _, after = await fetch(school["parent"], "/api/v1/messages")
        assert after.count == before.count, (before.summary(), after.summary())
        assert after.rows == before.rows, (before.summary(), after.summary())

    async def test_inbox_shows_latest_reply_and_other_side(self, db, school, threads):
        resp, _ = await fetch(school["parent"], "/api/v1/messages", warm=False)
        rows = {r["subject"]: r for r in resp.json()["data"]}
        assert set(rows) == {"Topic WA0", "Topic WA1", "Topic WA2"}
        for k in range(3):
            row = rows[f"Topic WA{k}"]
            assert row["last_message_body"] == f"Reply 4 on Topic WA{k}"
            assert row["other_user_name"] == "Tess Lions"
            assert row["student_name"] == "Leo Parentkid"
            assert row["class_name"] == "Lions WP6"
        # Newest thread first.
        assert [r["subject"] for r in resp.json()["data"]] == ["Topic WA2", "Topic WA1", "Topic WA0"]

    async def test_inbox_does_not_load_family_tree(self, school, threads):
        _, rec = await fetch(school["parent"], "/api/v1/messages")
        tables = rec.tables()
        for t in ("parent_students", "teacher_classes", "grading_systems", "grade_levels"):
            assert t not in tables, rec.summary()


class TestMessagesThread:
    async def test_thread_budget_and_no_growth_with_replies(self, db, school, threads):
        root = threads[0]
        for role in ("parent", "teacher"):
            resp, rec = await fetch(school[role], f"/messages/thread/{root.id}")
            assert resp.status_code == 200
            assert "Reply 4 on Topic WA0" in resp.text and "Opening message 0" in resp.text
            api, api_rec = await fetch(school[role], f"/api/v1/messages/thread/{root.id}")
            assert api.status_code == 200 and len(api.json()["data"]) == 6
            print(f"\n{role} thread page: {rec.summary()}")
            print(f"{role} thread api: {api_rec.summary()}")
            assert api_rec.count <= THREAD_BUDGET, api_rec.summary()
            assert rec.count <= THREAD_BUDGET + 8, rec.summary()

        _, before = await fetch(school["parent"], f"/api/v1/messages/thread/{root.id}")
        await _add_replies(db, school, root, 5, datetime.now(timezone.utc))
        _, after = await fetch(school["parent"], f"/api/v1/messages/thread/{root.id}")
        assert after.count == before.count, (before.summary(), after.summary())
        # Only the 5 new messages (and their recipient rows) are new rows.
        assert after.rows <= before.rows + 10, (before.summary(), after.summary())

    async def test_thread_does_not_load_family_tree(self, school, threads):
        _, rec = await fetch(school["parent"], f"/messages/thread/{threads[0].id}")
        tables = rec.tables()
        for t in ("parent_students", "grading_systems", "grade_levels"):
            assert t not in tables, rec.summary()

    async def test_thread_api_fields(self, school, threads):
        resp, _ = await fetch(school["parent"], f"/api/v1/messages/thread/{threads[0].id}",
                              warm=False)
        first = resp.json()["data"][0]
        assert first["sender_name"] == "Pam Parent"
        assert first["student_name"] == "Leo Parentkid"
        assert first["class_name"] == "Lions WP6"


class TestThreadReadWrites:
    async def test_no_update_when_nothing_unread(self, school, threads):
        # warm request (fetch) already marked anything unread; second view
        # must not write.
        _, rec = await fetch(school["parent"], f"/messages/thread/{threads[1].id}")
        assert rec.writes() == [], rec.writes()
        _, rec = await fetch(school["parent"], f"/api/v1/messages/thread/{threads[1].id}")
        assert rec.writes() == [], rec.writes()

    async def test_unread_is_still_marked_read(self, db, school, threads):
        root = threads[2]
        await _add_replies(db, school, root, 1, datetime.now(timezone.utc), read=False)
        _, rec = await fetch(school["parent"], f"/messages/thread/{root.id}", warm=False)
        assert any(w.upper().startswith("UPDATE MESSAGE_RECIPIENTS") for w in rec.writes())
        resp, _ = await fetch(school["parent"], "/api/v1/messages/unread-count", warm=False)
        assert resp.json()["data"]["count"] == 0


# ---------------------------------------------------------------------------
# A2 class drop-downs
# ---------------------------------------------------------------------------


def _reads_student_rows(rec: _Recorder) -> list[str]:
    """Statements that read student rows (the grouped per-class count is fine)."""
    return [s for s, _ in rec.statements
            if re.search(r"\bFROM students\b", s) and "count(students.id)" not in s]


DROPDOWN_PAGES = [
    ("admin", "/photos"), ("teacher", "/photos"), ("admin", "/photos/upload"),
    ("admin", "/announcements"), ("teacher", "/announcements"),
    ("admin", "/announcements/create"),
    ("admin", "/documents"), ("admin", "/documents/upload"),
    ("admin", "/billing/fee-items"), ("admin", "/billing/invoices/generate"),
    ("admin", "/students/new"), ("admin", "/timetable/new"),
    ("admin", "/classes"), ("admin", "/api/v1/classes"),
]


class TestClassDropdowns:
    async def test_pages_list_classes_without_students_or_parents(self, db, school):
        tenant = school["tenant"]
        tenant.settings = {
            **tenant.settings,
            "features": {**tenant.settings.get("features", {}),
                         "photo_sharing": True, "document_sharing": True},
        }
        await db.commit()
        failures = []
        for role, path in DROPDOWN_PAGES:
            resp, rec = await fetch(school[role], path)
            print(f"\n{role} {path}: {resp.status_code} {rec.summary()}")
            if resp.status_code != 200:
                failures.append((role, path, resp.status_code))
                continue
            if "Lions WP6" not in resp.text:
                failures.append((role, path, "no class in dropdown"))
            tables = rec.tables()
            if "parent_students" in tables:
                failures.append((role, path, "parent_students"))
            if _reads_student_rows(rec):
                failures.append((role, path, _reads_student_rows(rec)[:1]))
        assert not failures, failures

    async def test_classes_list_keeps_counts_and_teachers(self, school):
        resp, _ = await fetch(school["admin"], "/api/v1/classes", warm=False)
        rows = {r["name"]: r for r in resp.json()["data"]}
        assert rows["Lions WP6"]["student_count"] == 2
        assert rows["Lions WP6"]["teacher_count"] == 1
        assert rows["Lions WP6"]["primary_teacher_name"] == "Tess Lions"
        html = (await fetch(school["admin"], "/classes", warm=False))[0].text
        assert "Lions WP6" in html and "1 teacher" in html


# ---------------------------------------------------------------------------
# A3 the school record is read once per page
# ---------------------------------------------------------------------------


def _tenant_reads(rec: _Recorder) -> list[str]:
    return [s for s, _ in rec.statements if re.search(r"\bFROM tenants\b", s)]


class TestTenantReadOnce:
    async def test_dashboard_and_students_read_tenant_at_most_once(self, school):
        failures = []
        for role in ("admin", "teacher", "parent"):
            for path in ("/dashboard", "/students"):
                resp, rec = await fetch(school[role], path)
                assert resp.status_code == 200, (role, path, resp.status_code)
                reads = _tenant_reads(rec)
                print(f"\n{role} {path}: {len(reads)} tenant reads; {rec.summary()}")
                if len(reads) > 1:
                    failures.append((role, path, len(reads)))
        assert not failures, failures

    async def test_feature_gate_reuses_tenant(self, school):
        # /billing/fee-items is behind require_feature("billing").
        resp, rec = await fetch(school["admin"], "/billing/fee-items")
        assert resp.status_code == 200
        assert len(_tenant_reads(rec)) <= 1, rec.summary()
