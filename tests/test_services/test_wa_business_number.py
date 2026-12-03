"""remember_business_number (WA-QA-05): the best-effort store of Meta's
business display number never poisons the caller's session.

It runs on the turn's session (v2 pipeline and legacy webhook path). A
failed write (concurrent first turns racing on the ``whatsapp_config``
row's unique key, or any server-side error) must roll back only its own
savepoint: the caller's earlier work and later statements still go
through. The write is failed by injection, so the shared config row is
never changed by this test.
"""

from __future__ import annotations

import random

from sqlalchemy import text

from app.database import get_db_context
from app.services.wa_bot import inbound_steps as steps
from app.utils.rls import rls_bypass
from tests import wa_fakes as wf


def _settings_write(statement: str) -> bool:
    s = statement.lower()
    return "system_settings" in s and ("insert" in s or "update" in s)


def _display() -> str:
    return "+27 21 556 " + "".join(random.choice("0123456789") for _ in range(4))


async def test_failed_write_leaves_the_session_usable():
    with rls_bypass("test: business number on a turn-like session"):
        async with get_db_context() as session:
            assert (await session.execute(text("SELECT 1"))).scalar() == 1
            with wf.DBFailure(_settings_write, times=5, server_error=True) as failure:
                await steps.remember_business_number(session, _display())
            assert failure.hits == 1
            # The outer transaction is still alive (no 25P02 / PendingRollbackError).
            assert (await session.execute(text("SELECT 2"))).scalar() == 2
            await session.rollback()


async def test_connection_error_on_write_is_logged_not_raised(caplog):
    with rls_bypass("test: business number on a turn-like session"):
        async with get_db_context() as session:
            with wf.DBFailure(_settings_write, times=5) as failure:
                await steps.remember_business_number(session, _display())
            assert failure.hits == 1
            assert "Could not store the WhatsApp business display number" in caplog.text
            await session.rollback()
