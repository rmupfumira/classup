"""WP1 (server time and headers) — behaviour that must hold.

* A warm signed-in page uses at most 2 DB connections before the response
  starts (tenant + subscription share one, the handler has one); a warm API
  call uses only the handler's.
* Audit rows are written after the response, and audited writes are still
  recorded. Prefetches are never audited.
* Only "access granted" subscription verdicts are cached: a suspended tenant
  is redirected at once, and reactivation takes effect on the next request.
* A prefetched thread view leaves messages unread.
* gzip, Server-Timing, Cache-Control and Clear-Site-Data headers.
"""

from __future__ import annotations

import gzip
import uuid
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import engine
from app.main import app
from app.middleware import subscription as sub_mw
from app.models import AuditLog, Tenant, User
from app.models.message import Message, MessageRecipient
from app.models.subscription import SubscriptionPlan, TenantSubscription
from app.services import audit_service
from app.utils.security import create_access_token

PREFETCH = {"Sec-Purpose": "prefetch"}


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


class CheckoutCounter:
    """Counts pool checkouts, and remembers the count at response start."""

    def __init__(self) -> None:
        self.total = 0
        self.at_response_start: int | None = None

    def __call__(self, *_args) -> None:
        self.total += 1


def counting_app(counter: CheckoutCounter):
    async def wrapped(scope, receive, send):
        async def send_wrapper(message):
            if message["type"] == "http.response.start" and counter.at_response_start is None:
                counter.at_response_start = counter.total
            await send(message)

        await app(scope, receive, send_wrapper)

    return wrapped


async def request(method: str, path: str, *, user: User | None = None, headers=None,
                  counter: CheckoutCounter | None = None, **kwargs) -> httpx.Response:
    cookies = {}
    if user is not None:
        cookies["access_token"] = create_access_token(
            user.id, user.tenant_id, user.role, f"{user.first_name} {user.last_name}"
        )
    asgi = counting_app(counter) if counter else app
    if counter:
        event.listen(engine.sync_engine.pool, "checkout", counter)
    try:
        transport = httpx.ASGITransport(app=asgi)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", cookies=cookies
        ) as client:
            return await client.request(
                method, path, headers=headers, follow_redirects=False, **kwargs
            )
    finally:
        if counter:
            event.remove(engine.sync_engine.pool, "checkout", counter)


def force_audit_config(level: str) -> None:
    import time

    audit_service._config_cache["value"] = {"enabled": True, "level": level, "retention_days": 90}
    audit_service._config_cache["expires"] = time.monotonic() + 600


@pytest_asyncio.fixture
async def active_sub(db: AsyncSession, test_tenant: Tenant):
    """An ACTIVE subscription on a throwaway plan for the test tenant."""
    plan = SubscriptionPlan(
        id=uuid.uuid4(), name=f"WP1 plan {uuid.uuid4().hex[:6]}",
        price_monthly=Decimal("10.00"), trial_days=30, is_active=False,
        features={"messaging": True},
    )
    db.add(plan)
    await db.flush()
    sub = TenantSubscription(
        id=uuid.uuid4(), tenant_id=test_tenant.id, plan_id=plan.id,
        status="ACTIVE", current_period_start=date.today(),
        current_period_end=date.today() + timedelta(days=30),
    )
    db.add(sub)
    await db.commit()
    sub_id, plan_id, tenant_id = sub.id, plan.id, test_tenant.id
    sub_mw.invalidate_subscription_cache()
    try:
        yield sub
    finally:
        sub_mw.invalidate_subscription_cache()
        audit_service.invalidate_config_cache()
        await db.rollback()
        await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tenant_id))
        # F-20: platform invoices no longer cascade from the subscription.
        from sqlalchemy import delete as _sa_delete
        from app.models.subscription import PlatformInvoice as _PlatformInvoice
        await db.execute(_sa_delete(_PlatformInvoice).where(_PlatformInvoice.subscription_id == sub_id))
        await db.execute(delete(TenantSubscription).where(TenantSubscription.id == sub_id))
        await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == plan_id))
        await db.commit()


@pytest_asyncio.fixture
async def thread(db: AsyncSession, test_tenant: Tenant, test_admin: User, test_teacher: User,
                 active_sub):
    """A teacher → admin message the admin hasn't read yet."""
    msg = Message(
        id=uuid.uuid4(), tenant_id=test_tenant.id, sender_id=test_teacher.id,
        message_type="STUDENT_MESSAGE", subject="WP1 thread", body="Hello",
    )
    db.add(msg)
    await db.flush()
    rec = MessageRecipient(id=uuid.uuid4(), message_id=msg.id, user_id=test_admin.id, is_read=False)
    db.add(rec)
    await db.commit()
    return msg, rec


async def recipient_is_read(db: AsyncSession, rec_id) -> bool:

    stmt = select(MessageRecipient).where(MessageRecipient.id == rec_id)
    row = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one()
    return row.is_read


async def audit_rows(db: AsyncSession, user: User, path: str) -> list[AuditLog]:

    stmt = select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.path == path)
    return list((await db.execute(stmt.execution_options(populate_existing=True))).scalars().all())


# ---------------------------------------------------------------------------
# Connection checkouts
# ---------------------------------------------------------------------------


class TestConnectionCheckouts:
    async def test_warm_web_page_uses_at_most_two(self, active_sub, test_admin: User):
        force_audit_config("STANDARD")
        cold = CheckoutCounter()
        resp = await request("GET", "/messages", user=test_admin, counter=cold)
        assert resp.status_code == 200

        warm = CheckoutCounter()
        resp = await request("GET", "/messages", user=test_admin, counter=warm)
        assert resp.status_code == 200
        # Tenant load (subscription verdict cached) + handler.
        assert warm.at_response_start is not None
        assert warm.at_response_start <= 2, warm.at_response_start
        # And nothing extra after the response for an unaudited GET.
        assert warm.total <= 2, warm.total
        # Cold: tenant + subscription share one session.
        assert cold.at_response_start <= 2, cold.at_response_start

    async def test_warm_api_call_uses_only_the_handler(self, active_sub, test_admin: User):
        force_audit_config("STANDARD")
        cold = CheckoutCounter()
        resp = await request("GET", "/api/v1/messages/unread-count", user=test_admin, counter=cold)
        assert resp.status_code == 200
        assert cold.at_response_start <= 2, cold.at_response_start

        warm = CheckoutCounter()
        resp = await request("GET", "/api/v1/messages/unread-count", user=test_admin, counter=warm)
        assert resp.status_code == 200
        assert warm.at_response_start <= 1, warm.at_response_start

    async def test_server_timing_reports_app_and_db(self, active_sub, test_admin: User):
        resp = await request("GET", "/api/v1/messages/unread-count", user=test_admin)
        timing = resp.headers.get("server-timing", "")
        assert "app;dur=" in timing
        assert "db;dur=" in timing


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


class TestAudit:
    async def test_audited_write_is_recorded_after_the_response(
        self, db: AsyncSession, active_sub, test_admin: User
    ):
        force_audit_config("STANDARD")
        counter = CheckoutCounter()
        resp = await request(
            "POST", "/api/v1/classes", user=test_admin, counter=counter,
            json={"name": f"WP1 class {uuid.uuid4().hex[:6]}"},
        )
        assert resp.status_code in (200, 201), resp.text
        rows = await audit_rows(db, test_admin, "/api/v1/classes")
        assert len(rows) == 1
        row = rows[0]
        assert row.method == "POST"
        assert row.tenant_id == test_admin.tenant_id
        assert row.user_email == test_admin.email
        assert row.tenant_name  # denormalised name still filled in
        # The audit session opened after the response had started.
        assert counter.total > counter.at_response_start

    async def test_prefetch_is_never_audited(self, db: AsyncSession, active_sub, test_admin: User):
        force_audit_config("STANDARD")
        # Signing out is the one GET that changes state, so it is audited —
        # but not when the browser merely prefetches it.
        resp = await request("GET", "/logout", user=test_admin, headers=PREFETCH)
        assert await audit_rows(db, test_admin, "/logout") == []

        resp = await request("GET", "/logout", user=test_admin)
        assert resp.status_code == 302
        assert len(await audit_rows(db, test_admin, "/logout")) == 1

    @pytest.mark.parametrize("level", ["MINIMAL", "STANDARD", "VERBOSE"])
    async def test_reads_are_never_audited(
        self, db: AsyncSession, active_sub, test_admin: User, level: str
    ):
        """Owner decision 2026-12-05: only state changes are logged. A GET
        writes no audit row at any level, even a refused one or an auth
        screen."""
        force_audit_config(level)
        for path in ("/messages", "/api/v1/messages/unread-count", "/login",
                     "/admin/audit"):  # /admin/audit is refused (403) for a school admin
            counter = CheckoutCounter()
            resp = await request("GET", path, user=test_admin, counter=counter)
            assert resp.status_code < 500, (path, resp.status_code)
            assert await audit_rows(db, test_admin, path) == [], (level, path)
            # Nothing at all runs after the response for a read.
            assert counter.total == counter.at_response_start, (level, path)
        resp = await request("HEAD", "/login")
        resp = await request("OPTIONS", "/api/v1/classes", user=test_admin)
        stmt = select(AuditLog).where(AuditLog.path.in_(["/login", "/api/v1/classes"]),
                                      AuditLog.tenant_id == test_admin.tenant_id)
        assert (await db.execute(stmt)).scalars().all() == []

    @pytest.mark.parametrize("level", ["STANDARD", "VERBOSE"])
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    async def test_writes_are_still_audited(
        self, db: AsyncSession, active_sub, test_admin: User, level: str, method: str
    ):
        force_audit_config(level)
        path = f"/api/v1/classes/{uuid.uuid4()}"  # missing class: still an audited write
        await request(method, path, user=test_admin, json={"name": "x"})
        rows = await audit_rows(db, test_admin, path)
        assert len(rows) == 1 and rows[0].method == method

    def test_should_log_matrix(self):
        from app.middleware.audit import AuditMiddleware

        log = AuditMiddleware.should_log
        for level in ("MINIMAL", "STANDARD", "VERBOSE"):
            cfg = {"enabled": True, "level": level}
            for method in ("GET", "HEAD", "OPTIONS"):
                for path, status in (("/students", 200), ("/login", 200),
                                     ("/admin/tenants", 200), ("/students", 403)):
                    assert not log(cfg, path, method, status), (level, method, path, status)
            assert log(cfg, "/logout", "GET", 302)
            assert log(cfg, "/api/v1/auth/login", "POST", 200)
            assert log(cfg, "/api/v1/admin/tenants", "POST", 200)
        assert not log({"level": "MINIMAL"}, "/api/v1/students", "POST", 201)
        assert log({"level": "STANDARD"}, "/api/v1/students", "POST", 201)
        assert not log({"enabled": False, "level": "STANDARD"}, "/api/v1/students", "POST", 201)

    async def test_config_change_clears_cache(self, db: AsyncSession):
        force_audit_config("STANDARD")
        service = audit_service.get_audit_service()
        before = await service.get_config(db)
        try:
            await service.update_config(db, level="MINIMAL")
            assert audit_service._config_cache["value"] is None
        finally:
            await db.rollback()
        assert before  # sanity
        audit_service.invalidate_config_cache()

    async def test_config_cached_between_calls(self, monkeypatch):
        audit_service.invalidate_config_cache()
        service = audit_service.get_audit_service()
        calls = 0
        real = service.get_config

        async def counting(db):
            nonlocal calls
            calls += 1
            return await real(db)

        monkeypatch.setattr(service, "get_config", counting)
        await service.get_config_cached()
        await service.get_config_cached()
        assert calls == 1
        audit_service.invalidate_config_cache()


# ---------------------------------------------------------------------------
# Subscription gate
# ---------------------------------------------------------------------------


class TestSubscriptionGate:
    async def test_suspended_tenant_redirected_and_reactivation_is_immediate(
        self, db: AsyncSession, active_sub: TenantSubscription, test_admin: User
    ):
        active_sub.status = "SUSPENDED"
        await db.commit()

        resp = await request("GET", "/messages", user=test_admin)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/subscription"
        resp = await request("GET", "/api/v1/messages/unread-count", user=test_admin)
        assert resp.status_code == 402

        # Reactivate (e.g. a payment webhook): the very next request is let in.
        active_sub.status = "ACTIVE"
        await db.commit()
        resp = await request("GET", "/messages", user=test_admin)
        assert resp.status_code == 200

    async def test_suspension_in_process_drops_the_cached_grant(
        self, db: AsyncSession, active_sub: TenantSubscription, test_admin: User
    ):
        resp = await request("GET", "/messages", user=test_admin)
        assert resp.status_code == 200
        assert sub_mw.cached_access_granted(test_admin.tenant_id)

        active_sub.status = "SUSPENDED"
        await db.commit()
        assert not sub_mw.cached_access_granted(test_admin.tenant_id)

        resp = await request("GET", "/messages", user=test_admin)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/subscription"

    async def test_blocked_verdict_is_not_cached(
        self, db: AsyncSession, active_sub: TenantSubscription, test_admin: User
    ):
        active_sub.status = "CANCELLED"
        await db.commit()
        resp = await request("GET", "/messages", user=test_admin)
        assert resp.status_code == 302
        assert not sub_mw.cached_access_granted(test_admin.tenant_id)

    async def test_query_runs_once(self, monkeypatch, db: AsyncSession, active_sub, test_admin: User):
        from app.services.subscription_service import SubscriptionService

        calls = 0
        real = SubscriptionService.get_tenant_subscription

        async def counting(self, db_, tenant_id):
            nonlocal calls
            calls += 1
            return await real(self, db_, tenant_id)

        monkeypatch.setattr(SubscriptionService, "get_tenant_subscription", counting)
        sub_mw.invalidate_subscription_cache()
        resp = await request("GET", "/api/v1/messages/unread-count", user=test_admin)
        assert resp.status_code == 200
        assert calls == 1


# ---------------------------------------------------------------------------
# Prefetch of side-effecting GETs
# ---------------------------------------------------------------------------


class TestPrefetch:
    async def test_prefetched_thread_leaves_messages_unread(
        self, db: AsyncSession, thread, test_admin: User
    ):
        msg, rec = thread
        for headers in (PREFETCH, {"Sec-Purpose": "prefetch;prerender"}, {"Purpose": "prefetch"}):
            resp = await request("GET", f"/messages/thread/{msg.id}", user=test_admin, headers=headers)
            assert resp.status_code == 503
            assert resp.headers["cache-control"] == "no-store"
            assert not await recipient_is_read(db, rec.id)

        # A real visit still marks it read.
        resp = await request("GET", f"/messages/thread/{msg.id}", user=test_admin)
        assert resp.status_code == 200
        assert await recipient_is_read(db, rec.id)

    async def test_thread_handler_guard_without_middleware(self, thread):
        """The handler declines prefetches on its own too."""
        from starlette.requests import Request

        from app.web.messages import messages_thread

        msg, _rec = thread
        req = Request({
            "type": "http", "method": "GET", "path": f"/messages/thread/{msg.id}",
            "headers": [(b"sec-purpose", b"prefetch")], "query_string": b"",
        })
        resp = await messages_thread(req, msg.id, db=None)
        assert resp.status_code == 503

    async def test_prefetched_logout_does_not_log_out(self, test_admin: User):
        resp = await request("GET", "/logout", user=test_admin, headers=PREFETCH)
        assert resp.status_code == 503
        assert "set-cookie" not in resp.headers

    @pytest.mark.parametrize("path", [
        "/dashboard/select-child", f"/events/{uuid.uuid4()}/rsvp",
    ])
    async def test_other_side_effect_gets_declined(self, path, test_admin: User):
        resp = await request("GET", path, user=test_admin, headers=PREFETCH)
        assert resp.status_code == 503


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


class TestHeaders:
    async def test_large_html_is_gzipped(self, active_sub, test_admin: User):
        resp = await request("GET", "/messages", user=test_admin,
                             headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert resp.headers.get("content-encoding") == "gzip"
        assert "accept-encoding" in resp.headers.get("vary", "").lower()
        assert "<html" in resp.text.lower()

    async def test_small_response_not_gzipped(self):
        resp = await request("GET", "/health", headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert "content-encoding" not in resp.headers

    async def test_range_request_not_gzipped(self):
        resp = await request("GET", "/static/css/app.css",
                             headers={"Accept-Encoding": "gzip", "Range": "bytes=0-99"})
        assert resp.status_code == 206
        assert "content-encoding" not in resp.headers

    async def test_gzip_round_trip_is_valid(self):
        """Raw bytes decompress to the page (no double encoding)."""
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            async with client.stream("GET", "/login", headers={"Accept-Encoding": "gzip"}) as resp:
                raw = b"".join([chunk async for chunk in resp.aiter_raw()])
        if resp.headers.get("content-encoding") == "gzip":
            assert b"<html" in gzip.decompress(raw).lower()

    async def test_signed_in_html_is_private_no_cache(self, active_sub, test_admin: User):
        resp = await request("GET", "/messages", user=test_admin)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "private, no-cache"

    async def test_signed_in_json_untouched(self, active_sub, test_admin: User):
        resp = await request("GET", "/api/v1/messages/unread-count", user=test_admin)
        assert resp.headers.get("cache-control") != "private, no-cache"

    async def test_anonymous_login_page_not_marked_private(self):
        resp = await request("GET", "/login")
        assert resp.status_code == 200
        assert "private" not in resp.headers.get("cache-control", "")

    async def test_explicit_cache_control_kept(self):
        resp = await request("GET", "/sw.js")
        assert resp.headers["cache-control"] == "no-cache, no-store, must-revalidate"

    async def test_logout_clears_site_cache(self, active_sub, test_admin: User):
        resp = await request("GET", "/logout", user=test_admin)
        assert resp.status_code == 302
        assert resp.headers["clear-site-data"] == '"cache"'
        assert "access_token" in resp.headers.get("set-cookie", "")

    async def test_unauthenticated_deep_link_keeps_next(self):
        resp = await request("GET", "/messages")
        assert resp.status_code in (302, 303)
        assert "next=" in resp.headers["location"]


# ---------------------------------------------------------------------------
# Startup worker count
# ---------------------------------------------------------------------------


class TestWebConcurrency:
    def _load(self):
        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parents[2] / "scripts" / "startup.py"
        spec = importlib.util.spec_from_file_location("classup_startup", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    @pytest.mark.parametrize("raw,expected", [(None, 2), ("", 2), ("3", 3), ("0", 1), ("x", 2)])
    def test_worker_count(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
        else:
            monkeypatch.setenv("WEB_CONCURRENCY", raw)
        assert self._load().web_concurrency() == expected
