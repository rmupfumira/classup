"""Super admin AI settings page: the model picker offers the current
models (Haiku 5.5, Sonnet 5.5) and the cost card uses the measured
per-question figures."""

from __future__ import annotations

import uuid

import httpx
from sqlalchemy import delete

from app.database import get_db_context
from app.main import app
from app.models import User
from app.models.user import Role
from app.utils.security import create_access_token, hash_password


async def test_ai_settings_offers_haiku_5_5_and_measured_costs():
    sa = User(id=uuid.uuid4(), tenant_id=None, email=f"sa-{uuid.uuid4().hex[:8]}@t.test",
              password_hash=hash_password("x"), first_name="Ops", last_name="Admin",
              role=Role.SUPER_ADMIN.value, is_active=True)
    async with get_db_context() as db:
        db.add(sa)
        await db.commit()
    try:
        token = create_access_token(sa.id, None, sa.role, sa.first_name)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://t",
                                     cookies={"access_token": token}) as c:
            r = await c.get("/admin/ai-settings")
        assert r.status_code == 200
        for model in ("claude-haiku-5-5", "claude-haiku-4-5", "claude-sonnet-5-5",
                      "claude-sonnet-5"):
            assert f'<option value="{model}"' in r.text
        assert "Measured on staging" in r.text
        assert "$0.001</strong> per parent question" in r.text
    finally:
        async with get_db_context() as db:
            await db.execute(delete(User).where(User.id == sa.id))
            await db.commit()


async def test_signed_out_visitor_cannot_open_ai_settings():
    # No session: redirected to log in (or refused), never the page.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as c:
        r = await c.get("/admin/ai-settings")
    assert r.status_code in (302, 303, 401, 403)
