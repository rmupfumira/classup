"""A4: process-wide caches for platform settings and the plan catalogue.

* A save is visible to the very next read in this process.
* A version bump in Redis from another process invalidates on expiry; an
  unchanged version renews without a database read.
* The parent dashboard's second render reads no system_settings.
* Plan snapshots are immutable and dropped when a plan is saved.
* Uncommitted changes never leak into the shared cache.
"""

from __future__ import annotations

import copy
import time
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import engine, get_db_context
from app.models import SystemSettings
from app.models.subscription import SubscriptionPlan
from app.services import config_cache
from app.services import whatsapp_service as ws
from app.services.subscription_service import PlanSnapshot, get_plan_snapshot


class FakeRedis:
    """Shared "Redis" between two simulated processes."""

    def __init__(self):
        self.data: dict[str, int] = {}
        self.gets = 0

    async def get(self, key):
        self.gets += 1
        v = self.data.get(key)
        return None if v is None else str(v)

    async def incr(self, key):
        self.data[key] = self.data.get(key, 0) + 1
        return self.data[key]


class StatementCounter:
    def __init__(self, needle: str):
        self.needle = needle
        self.count = 0

    def __call__(self, conn, cursor, statement, *a):
        if self.needle in statement:
            self.count += 1

    def __enter__(self):
        event.listen(engine.sync_engine, "before_cursor_execute", self)
        return self

    def __exit__(self, *exc):
        event.remove(engine.sync_engine, "before_cursor_execute", self)


@pytest_asyncio.fixture
async def wa_row():
    """Snapshot the whatsapp_config row and put it back afterwards."""
    async with get_db_context() as s:
        row = (await s.execute(
            select(SystemSettings).where(SystemSettings.key == ws.WHATSAPP_SETTINGS_KEY)
        )).scalar_one_or_none()
        saved = copy.deepcopy(row.value) if row else None
    config_cache.invalidate_all()
    yield
    async with get_db_context() as s:
        await s.execute(delete(SystemSettings).where(SystemSettings.key == ws.WHATSAPP_SETTINGS_KEY))
        if saved is not None:
            s.add(SystemSettings(key=ws.WHATSAPP_SETTINGS_KEY, value=saved))
        await s.commit()
    config_cache.invalidate_all()


@pytest.fixture
def fake_redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr("app.redis.get_redis", lambda: r)
    monkeypatch.setattr(config_cache, "_redis_skip_until", 0.0)
    return r


def _expire(cache):
    for entry in cache._entries.values():
        entry.expires = time.monotonic() - 1


async def _save(values: dict) -> None:
    async with get_db_context() as s:
        await ws.save_config(s, values)
        await s.commit()


async def _read() -> ws.WhatsAppConfig:
    async with get_db_context() as s:
        return await ws.get_config(s)


class TestWhatsAppConfigCache:
    async def test_cached_between_reads(self, wa_row):
        await _save({"phone_number_id": "111", "access_token": "tok-a",
                     "verify_token": "v-a", "app_secret": "s-a"})
        await _read()
        with StatementCounter("system_settings") as c:
            for _ in range(3):
                assert (await _read()).phone_number_id == "111"
        assert c.count == 0

    async def test_save_then_read_sees_new_value(self, wa_row):
        await _save({"phone_number_id": "111", "access_token": "tok-a",
                     "verify_token": "v-a", "app_secret": "s-a"})
        assert (await _read()).access_token == "tok-a"
        await _save({"phone_number_id": "222", "access_token": "tok-b"})
        cfg = await _read()
        assert (cfg.phone_number_id, cfg.access_token, cfg.app_secret) == ("222", "tok-b", "s-a")

    async def test_direct_row_writes_invalidate(self, wa_row):
        """Any write to the row (not only save_config) drops the cache:
        ORM objects, and Core update/delete statements."""
        await _save({"phone_number_id": "111", "access_token": "t", "verify_token": "v"})
        assert (await _read()).configured
        async with get_db_context() as s:
            await s.execute(delete(SystemSettings).where(
                SystemSettings.key == ws.WHATSAPP_SETTINGS_KEY))
            await s.commit()
        assert (await _read()).phone_number_id == (ws.settings.whatsapp_phone_number_id or "")
        async with get_db_context() as s:
            s.add(SystemSettings(key=ws.WHATSAPP_SETTINGS_KEY,
                                 value={"phone_number_id": "333"}))
            await s.commit()
        assert (await _read()).phone_number_id == "333"

    async def test_uncommitted_change_never_cached(self, wa_row):
        await _save({"phone_number_id": "111"})
        assert (await _read()).phone_number_id == "111"
        async with get_db_context() as s:
            await ws.save_config(s, {"phone_number_id": "999"})
            # The writing session sees its own change...
            assert (await ws.get_config(s)).phone_number_id == "999"
            # ...other requests don't, and nothing is cached from it.
            assert (await _read()).phone_number_id == "111"
            await s.rollback()
        assert (await _read()).phone_number_id == "111"

    async def test_other_process_bump_invalidates_on_expiry(self, wa_row, fake_redis):
        await _save({"phone_number_id": "111"})
        assert (await _read()).phone_number_id == "111"
        cache = config_cache.system_settings_cache

        # Same version after expiry: renewed without a database read.
        _expire(cache)
        with StatementCounter("system_settings") as c:
            assert (await _read()).phone_number_id == "111"
        assert c.count == 0

        # "Another process" saves: the row changes behind our back (raw SQL
        # on its own connection, so no in-process hook fires) and it bumps
        # the shared version.
        async with engine.begin() as conn:
            await conn.execute(
                SystemSettings.__table__.update()
                .where(SystemSettings.key == ws.WHATSAPP_SETTINGS_KEY)
                .values(value={"phone_number_id": "444"})
            )
        assert (await _read()).phone_number_id == "111"  # still fresh locally
        await cache.bump_version()
        _expire(cache)
        assert (await _read()).phone_number_id == "444"

    async def test_commit_bumps_the_shared_version(self, wa_row, fake_redis):
        import asyncio

        await _save({"phone_number_id": "555"})
        for _ in range(5):
            await asyncio.sleep(0)  # let the after-commit bump run
        assert fake_redis.data.get("cfg:system_settings:v", 0) >= 1

    async def test_snapshot_is_immutable(self, wa_row):
        await _save({"phone_number_id": "111"})
        cfg = await _read()
        with pytest.raises(Exception):
            cfg.phone_number_id = "x"  # frozen dataclass


class TestParentDashboard:
    async def test_second_render_reads_no_system_settings(self, wa_row):
        import httpx

        from app.main import app
        from app.middleware.subscription import remember_access_granted
        from app.utils.security import create_access_token

        async with get_db_context() as s:
            from app.models import User
            parent = (await s.execute(
                select(User).where(User.role == "PARENT", User.deleted_at.is_(None),
                                   User.is_active.is_(True), User.tenant_id.is_not(None))
                .limit(1)
            )).scalar_one_or_none()
        if parent is None:
            pytest.skip("no parent in the local database")
        token = create_access_token(parent.id, parent.tenant_id, parent.role, parent.first_name,
                                    token_version=getattr(parent, "token_version", 0) or 0)
        remember_access_granted(parent.tenant_id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            first = await client.get("/dashboard", cookies={"access_token": token})
            assert first.status_code == 200
            with StatementCounter("system_settings") as c:
                second = await client.get("/dashboard", cookies={"access_token": token})
            assert second.status_code == 200
        assert c.count == 0


@pytest_asyncio.fixture
async def plan(db: AsyncSession):
    p = SubscriptionPlan(id=uuid.uuid4(), name=f"A4 plan {uuid.uuid4().hex[:6]}",
                         price_monthly=Decimal("1.00"), is_active=False,
                         features={"whatsapp_enabled": True, "nested": {"a": 1}})
    db.add(p)
    await db.commit()
    yield p
    await db.execute(delete(SubscriptionPlan).where(SubscriptionPlan.id == p.id))
    await db.commit()
    config_cache.invalidate_all()


class TestPlanCache:
    async def test_cached_and_immutable(self, plan):
        async with get_db_context() as s:
            snap = await get_plan_snapshot(s, plan.id)
        assert isinstance(snap, PlanSnapshot)
        assert snap.features["whatsapp_enabled"] is True
        with pytest.raises(TypeError):
            snap.features["whatsapp_enabled"] = False  # read-only mapping
        with StatementCounter("subscription_plans") as c:
            async with get_db_context() as s:
                again = await get_plan_snapshot(s, plan.id)
        assert c.count == 0 and again is snap

    async def test_plan_save_drops_cache(self, plan, db: AsyncSession):
        async with get_db_context() as s:
            assert (await get_plan_snapshot(s, plan.id)).features["whatsapp_enabled"]
        from app.services.subscription_service import get_subscription_service
        await get_subscription_service().update_plan(db, plan.id, features={"whatsapp_enabled": False})
        await db.commit()
        async with get_db_context() as s:
            assert not (await get_plan_snapshot(s, plan.id)).features["whatsapp_enabled"]

    async def test_access_snapshot_reads_status_fresh(self, plan, db, test_tenant):
        """The plan is cached; the subscription status never is."""
        from datetime import date, timedelta

        from app.models.subscription import TenantSubscription
        from app.services.subscription_service import (
            get_subscription_service, subscription_block_reason,
        )

        sub = TenantSubscription(id=uuid.uuid4(), tenant_id=test_tenant.id, plan_id=plan.id,
                                 status="ACTIVE", current_period_start=date.today(),
                                 current_period_end=date.today() + timedelta(days=30))
        db.add(sub)
        await db.commit()
        try:
            svc = get_subscription_service()
            async with get_db_context() as s:
                access = await svc.get_access_snapshot(s, test_tenant.id)
            assert subscription_block_reason(access) is None
            assert access.plan.features["whatsapp_enabled"] is True
            sub.status = "SUSPENDED"
            await db.commit()
            async with get_db_context() as s:
                access = await svc.get_access_snapshot(s, test_tenant.id)
            assert subscription_block_reason(access) == "subscription-suspended"
        finally:
            await db.execute(delete(TenantSubscription).where(TenantSubscription.id == sub.id))
            await db.commit()
