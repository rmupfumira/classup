"""current_tenant(): reuse the middleware's Tenant without reading it again,
and never hand one school's record to another school's request."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy import event

from app.database import async_session_factory, engine
from app.models import Tenant
from app.utils.current_tenant import current_tenant


class _Count:
    def __init__(self):
        self.n = 0

    def __call__(self, *args, **kwargs):
        self.n += 1


async def _detached_copy(tenant_id) -> Tenant:
    """A Tenant loaded by another (closed) session, like the middleware's."""
    async with async_session_factory() as other:
        t = await other.get(Tenant, tenant_id)
    return t


def _request(tenant=None):
    return SimpleNamespace(state=SimpleNamespace(tenant=tenant))


async def _count_sql(coro):
    counter = _Count()
    event.listen(engine.sync_engine, "before_cursor_execute", counter)
    try:
        result = await coro
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", counter)
    return result, counter.n


async def test_reuses_middleware_copy_without_sql(test_tenant):
    loaded = await _detached_copy(test_tenant.id)
    async with async_session_factory() as db:
        tenant, n = await _count_sql(current_tenant(_request(loaded), db))
        assert n == 0
        assert tenant.id == test_tenant.id and tenant.name == test_tenant.name
        assert tenant is not loaded  # a session-bound copy
        # Later plain reads in the same session hit the identity map.
        again, n = await _count_sql(db.get(Tenant, test_tenant.id))
        assert n == 0 and again is tenant


async def test_falls_back_to_a_read_without_middleware_copy(test_tenant):
    async with async_session_factory() as db:
        tenant, n = await _count_sql(current_tenant(_request(None), db))
        assert n >= 1 and tenant.id == test_tenant.id
        tenant2, n = await _count_sql(current_tenant(None, db))
        assert n == 0 and tenant2 is tenant


async def test_ignores_another_schools_record(db, test_tenant):
    other = Tenant(
        id=uuid.uuid4(), name="Other WaveA", slug=f"other-wa-{uuid.uuid4().hex[:8]}",
        email="o@wa.test", education_type="PRIMARY_SCHOOL", settings={},
        is_active=True, onboarding_completed=True,
    )
    db.add(other)
    await db.commit()
    try:
        wrong = await _detached_copy(other.id)
        async with async_session_factory() as s:
            tenant = await current_tenant(_request(wrong), s)
            assert tenant.id == test_tenant.id
            assert tenant.name == test_tenant.name
    finally:
        await db.delete(other)
        await db.commit()


async def test_expired_copy_is_reloaded(test_tenant):
    async with async_session_factory() as db:
        first = await current_tenant(_request(await _detached_copy(test_tenant.id)), db)
        db.expire(first)
        tenant, n = await _count_sql(current_tenant(_request(None), db))
        assert n == 1 and tenant is first
        assert tenant.name == test_tenant.name
