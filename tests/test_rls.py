"""Row-level security (production-readiness audit F-08).

The policies only bind a role that is neither the table owner nor a
superuser, so these tests create such a role (``classup_rls_test``) and
connect as it, with ``DB_RLS_ENFORCE`` on, through an engine carrying the
same hooks as the app's. Setup and cleanup run as the normal (owner)
connection.

Proves:
- every table with a tenant_id (and ``tenants``) has the policy and RLS on;
- a query that forgets ``WHERE tenant_id = …`` only sees its own school,
  and can't read, change, delete or create another school's rows;
- no tenant context means no rows (fail closed), also when enforcement is
  off but the app connects as the restricted role;
- the named bypass paths still work: login by email, invitation codes,
  the WhatsApp inbound pipeline (with the bot itself scoped), jobs fanning
  out over schools, super admins;
- every ``rls_bypass`` call site is on a reviewed list.
"""

from __future__ import annotations

import ast
import json
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models import ParentInvitation, Student, Tenant, User
from app.models.base import Base
from app.models.user import Role
from app.utils import rls
from app.utils.rls import rls_bypass, tenant_scope
from app.utils.security import hash_password
from app.utils.tenant_context import _current_user_role, _tenant_id

ROLE = "classup_rls_test"
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def probe_factory(db: AsyncSession):
    """Sessions connected as a non-owner, non-superuser role, with the app's
    RLS hooks installed."""
    password = secrets.token_hex(16)
    try:
        exists = (await db.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": ROLE}
        )).scalar()
        if exists:
            await db.execute(text(f"ALTER ROLE {ROLE} LOGIN PASSWORD '{password}'"))
        else:
            await db.execute(text(
                f"CREATE ROLE {ROLE} LOGIN PASSWORD '{password}' "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE"
            ))
        dbname = make_url(settings.async_database_url).database
        await db.execute(text(f'GRANT CONNECT ON DATABASE "{dbname}" TO {ROLE}'))
        await db.execute(text(f"GRANT USAGE ON SCHEMA public TO {ROLE}"))
        await db.execute(text(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {ROLE}"
        ))
        await db.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {ROLE}"))
        await db.commit()
    except DBAPIError as exc:  # no CREATEROLE on this database
        await db.rollback()
        pytest.skip(f"cannot create the RLS test role: {exc.orig}")

    url = make_url(settings.async_database_url).set(username=ROLE, password=password)
    engine = create_async_engine(url, poolclass=NullPool)
    rls.install(engine)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False,
                             autoflush=False)
    await engine.dispose()


@pytest.fixture
def enforce(monkeypatch):
    monkeypatch.setattr(settings, "db_rls_enforce", True)


@pytest.fixture(autouse=True)
def _clean_context():
    """No tenant / role leaks in from other tests' fixtures."""
    tokens = (_tenant_id.set(None), _current_user_role.set(None))
    yield
    _tenant_id.reset(tokens[0])
    _current_user_role.reset(tokens[1])


FEATURE = "rls_probe_" + uuid.uuid4().hex[:8]


@pytest_asyncio.fixture
async def schools(db: AsyncSession):
    """Two schools, each with a student and a school admin."""
    made = {}
    for key in ("a", "b"):
        tid = uuid.uuid4()
        slug = f"rls-{key}-{tid.hex[:8]}"
        db.add(Tenant(
            id=tid, name=f"RLS School {key.upper()}", slug=slug, email=f"a@{slug}.test",
            education_type="PRIMARY_SCHOOL", settings={"features": {FEATURE: True}},
            is_active=True, onboarding_completed=True,
        ))
        await db.flush()
        student = Student(id=uuid.uuid4(), tenant_id=tid, first_name=key.upper(),
                          last_name="Learner", is_active=True)
        admin = User(
            id=uuid.uuid4(), tenant_id=tid, email=f"admin-{tid.hex[:8]}@example.com",
            password_hash=hash_password("Correct-Horse-9"), first_name="Ada",
            last_name=key.upper(), role=Role.SCHOOL_ADMIN.value, is_active=True,
        )
        db.add_all([student, admin])
        made[key] = {"tenant_id": tid, "student_id": student.id, "admin": admin,
                     "admin_id": admin.id, "email": admin.email}
    await db.commit()
    try:
        yield made
    finally:
        await db.rollback()
        for key in ("a", "b"):
            tid = made[key]["tenant_id"]
            await db.execute(text("DELETE FROM whatsapp_outbound_messages WHERE tenant_id = :t"),
                             {"t": tid})
            await db.execute(text("DELETE FROM whatsapp_inbound_messages WHERE tenant_id = :t"),
                             {"t": tid})
            await db.execute(text("DELETE FROM audit_logs WHERE tenant_id = :t"), {"t": tid})
            await db.execute(delete(Tenant).where(Tenant.id == tid))
        await db.commit()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

# Platform-wide tables that carry a tenant_id for reference only. They are read
# by super admins and written by the worker outside any school (a crashed cron
# tick has no tenant), so they deliberately have no RLS policy.
PLATFORM_TABLES = {"job_dead_letters"}


def _tenant_tables() -> set[str]:
    import app.models  # noqa: F401  (register every model)

    return {
        name for name, t in Base.metadata.tables.items()
        if "tenant_id" in t.c and name not in PLATFORM_TABLES
    }


@pytest.mark.asyncio
async def test_every_tenant_table_has_the_policy(db: AsyncSession):
    """A new tenant_id table needs a migration calling enable_tenant_rls()."""
    expected = _tenant_tables() | {"tenants"}
    rows = (await db.execute(text(
        "SELECT c.relname, c.relrowsecurity, "
        "EXISTS (SELECT 1 FROM pg_policies p WHERE p.schemaname = 'public' "
        "        AND p.tablename = c.relname AND p.policyname = 'tenant_isolation') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = ANY(:t)"
    ), {"t": sorted(expected)})).all()
    found = {r[0]: (r[1], r[2]) for r in rows}
    missing = sorted(t for t in expected if found.get(t) != (True, True))
    assert not missing, f"tables without RLS + tenant_isolation policy: {missing}"


def test_migration_lists_every_tenant_table():
    import importlib.util

    path = ROOT / "alembic" / "versions" / "20261202_000101_tenant_rls.py"
    spec = importlib.util.spec_from_file_location("m000101", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Tables added after this migration go in their own migrations.
    assert set(mod.TENANT_TABLES) <= _tenant_tables()


def test_set_config_sql_only_takes_safe_values():
    tid = uuid.uuid4()
    assert f"'{tid}'" in rls.set_config_sql(str(tid), "off")
    assert "'app.tenant_id', ''" in rls.set_config_sql("", "on")
    with pytest.raises(ValueError):
        rls.set_config_sql("x'); DROP TABLE students; --", "off")
    with pytest.raises(ValueError):
        rls.set_config_sql("", "yes")


def test_bypass_needs_a_reason():
    with pytest.raises(ValueError):
        with rls_bypass(" "):
            pass


# ---------------------------------------------------------------------------
# Isolation with a forgotten filter
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unfiltered_query_sees_only_own_school(probe_factory, enforce, schools):
    a, b = schools["a"], schools["b"]
    async with probe_factory() as s:
        with tenant_scope(a["tenant_id"]):
            rows = (await s.execute(select(Student.id, Student.tenant_id))).all()
            users = (await s.execute(select(User.tenant_id))).scalars().all()
            tenants = (await s.execute(select(Tenant.id))).scalars().all()
    assert a["student_id"] in {r.id for r in rows}
    assert {r.tenant_id for r in rows} == {a["tenant_id"]}
    assert set(users) == {a["tenant_id"]}
    assert tenants == [a["tenant_id"]]


@pytest.mark.asyncio
async def test_other_school_row_by_id_is_invisible(probe_factory, enforce, schools):
    a, b = schools["a"], schools["b"]
    async with probe_factory() as s:
        with tenant_scope(a["tenant_id"]):
            assert await s.get(Student, b["student_id"]) is None
            assert await s.get(User, b["admin_id"]) is None
            assert await s.get(Tenant, b["tenant_id"]) is None


@pytest.mark.asyncio
async def test_other_school_rows_cannot_be_changed(probe_factory, enforce, schools, db):
    a, b = schools["a"], schools["b"]
    async with probe_factory() as s:
        with tenant_scope(a["tenant_id"]):
            upd = await s.execute(
                update(Student).where(Student.id == b["student_id"]).values(first_name="Hacked")
            )
            gone = await s.execute(delete(Student).where(Student.id == b["student_id"]))
            # Moving a row of your own into another school is refused too.
            with pytest.raises(DBAPIError, match="row-level security"):
                await s.execute(
                    update(Student).where(Student.id == a["student_id"])
                    .values(tenant_id=b["tenant_id"])
                )
            await s.rollback()
    assert upd.rowcount == 0 and gone.rowcount == 0
    still = (await db.execute(
        select(Student.first_name).where(Student.id == b["student_id"])
    )).scalar()
    assert still == "B"


@pytest.mark.asyncio
async def test_insert_into_other_school_refused(probe_factory, enforce, schools):
    a, b = schools["a"], schools["b"]
    async with probe_factory() as s:
        with tenant_scope(a["tenant_id"]):
            s.add(Student(id=uuid.uuid4(), tenant_id=b["tenant_id"], first_name="X",
                          last_name="Y", is_active=True))
            with pytest.raises(DBAPIError, match="row-level security"):
                await s.flush()
            await s.rollback()


@pytest.mark.asyncio
async def test_no_tenant_context_sees_nothing(probe_factory, enforce, schools):
    async with probe_factory() as s:
        assert (await s.execute(select(func.count(Student.id)))).scalar() == 0
        assert (await s.execute(select(func.count(Tenant.id)))).scalar() == 0


@pytest.mark.asyncio
async def test_restricted_role_without_enforcement_fails_closed(
    probe_factory, schools, monkeypatch,
):
    """DB_RLS_ENFORCE off but connected as the app role: nothing is visible
    (this is why the two are switched together, and rolled back together)."""
    monkeypatch.setattr(settings, "db_rls_enforce", False)
    async with probe_factory() as s:
        with tenant_scope(schools["a"]["tenant_id"]):
            assert (await s.execute(select(func.count(Student.id)))).scalar() == 0


@pytest.mark.asyncio
async def test_context_change_mid_transaction_is_applied(probe_factory, enforce, schools):
    a, b = schools["a"], schools["b"]
    async with probe_factory() as s:
        with tenant_scope(a["tenant_id"]):
            first = (await s.execute(select(Student.tenant_id))).scalars().all()
        with tenant_scope(b["tenant_id"]):
            second = (await s.execute(select(Student.tenant_id))).scalars().all()
        with rls_bypass("test: bypass inside a transaction"):
            both = set((await s.execute(select(Student.tenant_id))).scalars().all())
        after = (await s.execute(select(func.count(Student.id)))).scalar()
    assert set(first) == {a["tenant_id"]}
    assert set(second) == {b["tenant_id"]}
    assert {a["tenant_id"], b["tenant_id"]} <= both
    assert after == 0  # bypass ended with the block


# ---------------------------------------------------------------------------
# Bypass paths
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_super_admin_sees_every_school(probe_factory, enforce, schools):
    token = _current_user_role.set("SUPER_ADMIN")
    try:
        async with probe_factory() as s:
            seen = set((await s.execute(select(Student.tenant_id))).scalars().all())
    finally:
        _current_user_role.reset(token)
    assert {schools["a"]["tenant_id"], schools["b"]["tenant_id"]} <= seen


@pytest.mark.asyncio
async def test_login_by_email_works(probe_factory, enforce, schools):
    from app.schemas.auth import LoginRequest
    from app.services.auth_service import get_auth_service

    async with probe_factory() as s:
        result = await get_auth_service().login(
            s, LoginRequest(email=schools["b"]["email"], password="Correct-Horse-9"),
        )
    assert result.tokens is not None
    assert result.user.tenant_id == schools["b"]["tenant_id"]
    # Sign-in time was written (scoped to the user's school, after the
    # bypassed lookup ended).
    async with probe_factory() as s:
        with tenant_scope(schools["b"]["tenant_id"]):
            last = (await s.execute(
                select(User.last_login_at).where(User.id == schools["b"]["admin_id"])
            )).scalar()
    assert last is not None


@pytest.mark.asyncio
async def test_invitation_code_lookup_works(probe_factory, enforce, schools, db):
    from app.services.invitation_service import get_invitation_service

    b = schools["b"]
    code = uuid.uuid4().hex[:8].upper()
    db.add(ParentInvitation(
        id=uuid.uuid4(), tenant_id=b["tenant_id"], student_id=b["student_id"],
        email="parent@rls.test", first_name="P", last_name="Q", invitation_code=code,
        status="PENDING", created_by=b["admin_id"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=3),
    ))
    await db.commit()

    async with probe_factory() as s:
        result = await get_invitation_service().verify_invitation(s, code, "parent@rls.test")
    assert result["valid"] is True
    # Student and school names come from the scoped follow-up reads.
    assert result["school_name"] == "RLS School B"
    assert result["student_name"] == "B Learner"


@pytest.mark.asyncio
async def test_jobs_fan_out_with_each_school_scoped(probe_factory, enforce, schools):
    from app.jobs import for_each_tenant

    async def count_visible(db, tenant_id):
        rows = (await db.execute(select(Student.tenant_id))).scalars().all()
        return {"tenants": sorted({str(t) for t in rows}), "n": len(rows)}

    results = await for_each_tenant("rls-test", count_visible, feature=FEATURE,
                                    session_factory=probe_factory)
    a, b = str(schools["a"]["tenant_id"]), str(schools["b"]["tenant_id"])
    assert results[a] == {"tenants": [a], "n": 1}
    assert results[b] == {"tenants": [b], "n": 1}


@pytest.mark.asyncio
async def test_whatsapp_pipeline_matches_sender_and_scopes_the_bot(
    probe_factory, enforce, schools, db, monkeypatch,
):
    """Sender matching looks across schools; the bot then runs scoped to
    the matched parent's school."""
    from app.api.v1 import whatsapp as wa_api
    from app.services import ai_telemetry
    from app.services.whatsapp_bot import BotMode
    from app.services.whatsapp_menu_bot import TextReply
    from app.services.whatsapp_service import WhatsAppConfig, WhatsAppService

    b = schools["b"]
    phone = "+2784" + str(uuid.uuid4().int)[:7]
    parent = User(
        id=uuid.uuid4(), tenant_id=b["tenant_id"], email=f"p-{uuid.uuid4().hex[:6]}@rls.test",
        password_hash="x", first_name="Pat", last_name="Parent", role=Role.PARENT.value,
        is_active=True, phone=phone, whatsapp_phone=phone, whatsapp_opted_in=True,
        whatsapp_verified_at=datetime.now(timezone.utc),
    )
    db.add(parent)
    await db.commit()

    class Svc(WhatsAppService):
        def __init__(self):
            super().__init__(WhatsAppConfig(phone_number_id="1", business_account_id="2",
                                            access_token="t", verify_token="v", app_secret="s"))

        async def send_text_message(self, to_phone, body, preview_url=False):
            return {"messages": [{"id": "wamid.out-rls"}]}

    async def _svc(_db):
        return Svc()

    seen_in_bot = {}

    async def fake_bot(*, db, tenant, user, **kw):
        seen_in_bot["students"] = set((await db.execute(select(Student.tenant_id))).scalars())
        seen_in_bot["bypass"] = rls.current_bypass_reason()
        return BotMode.MENU, TextReply(body="hello")

    async def _allow(*a, **k):
        return True

    @asynccontextmanager
    async def probe_ctx():
        async with probe_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    monkeypatch.setattr(wa_api, "get_db_context", probe_ctx)
    monkeypatch.setattr(wa_api, "get_whatsapp_service_from_db", _svc)
    monkeypatch.setattr(wa_api, "handle_inbound_message", fake_bot)
    monkeypatch.setattr(ai_telemetry, "check_phone_rate_limit", _allow)
    monkeypatch.setattr(ai_telemetry, "check_user_rate_limit", _allow)

    digits = "".join(c for c in phone if c.isdigit())
    raw = {"entry": [{"changes": [{"value": {"messages": [
        {"from": digits, "id": f"wamid.rls{uuid.uuid4().hex}", "timestamp": "1700000000",
         "type": "text", "text": {"body": "hi"}}]}}]}]}
    msg = wa_api.parse_webhook_messages(raw)[0]
    inbound_id = await wa_api.process_inbound_message(msg, raw)
    assert inbound_id is not None

    assert seen_in_bot["students"] == {b["tenant_id"]}
    assert seen_in_bot["bypass"] is None
    row = (await db.execute(text(
        "SELECT matched_user_id, tenant_id, auto_replied FROM whatsapp_inbound_messages "
        "WHERE id = :i"), {"i": inbound_id})).one()
    assert row.matched_user_id == parent.id
    assert row.tenant_id == b["tenant_id"]
    assert row.auto_replied is True


# ---------------------------------------------------------------------------
# Every bypass is on a reviewed list
# ---------------------------------------------------------------------------

# (file, reason) for every rls_bypass(...) / account_scope(..., reason).
# Adding one means: it is a lookup that must cross schools before one is
# known (or is cross-school by design), it is as narrow as possible, and
# the work after it is scoped with tenant_scope().
ALLOWED_BYPASSES = {
    # Calendar automations: which schools have due runs (ids only; each
    # school's runs are then claimed and run in its own tenant scope), and
    # the platform re-run of one dead-lettered run by id.
    ("app/services/automation_engine.py", "automations: schools with due runs"),
    ("app/services/automation_engine.py", "automations: requeue a dead-lettered run"),
    # Android/iOS app sessions: single rows by an id taken from a verified
    # one-time code or token, before the tenant is known (or to revoke).
    ("app/api/v1/mobile_app.py", "app: load user for web view session"),
    # Push: a phone's token moves to whoever signs in on it (any school);
    # the push job reads the notification rows its own commit hook queued.
    ("app/api/v1/push.py", "push: claim app token by value"),
    ("app/services/push_dispatch.py", "push: deliver notifications by id"),
    # Platform notices for super admins (NULL tenant), also emailed.
    ("app/api/v1/auth.py", "trial signup: notify super admins in-app"),
    ("app/services/wa_bot/health.py", "whatsapp health: notify super admins in-app"),
    ("app/services/mobile_session_service.py", "app: start device session"),
    ("app/services/mobile_session_service.py", "app: device session check"),
    ("app/services/mobile_session_service.py", "app: load device session by id"),
    ("app/services/mobile_session_service.py", "app: device session refreshed"),
    ("app/services/mobile_session_service.py", "app: revoke device session by id"),
    ("app/services/mobile_session_service.py", "app: list my devices"),
    ("app/api/v1/auth.py", "auth: forgot password by email"),
    ("app/api/v1/auth.py", "auth: load user for password reset"),
    ("app/api/v1/auth.py", "auth: super admin password reset"),
    ("app/api/v1/auth.py", "trial signup: find super admin emails"),
    ("app/api/v1/payment_webhooks.py", "payments: verified gateway webhook"),
    ("app/api/v1/subscriptions.py", "payments: verified Paystack webhook"),
    ("app/api/v1/subscriptions.py", "platform: notify super admins of an EFT submission"),
    ("app/api/v1/whatsapp.py", "whatsapp: store inbound message"),
    ("app/api/v1/whatsapp.py", "whatsapp: inbound pipeline (message log, sender matching)"),
    ("app/api/v1/whatsapp.py", "whatsapp: store delivery receipts"),
    ("app/services/ai_telemetry.py", "whatsapp: inbound rate-limit fallback count"),
    ("app/services/wa_bot/claims.py", "whatsapp: inbound work queue (claims, fenced writes)"),
    ("app/job_definitions.py", "jobs: WhatsApp log retention (platform-wide)"),
    ("app/job_definitions.py", "jobs: WhatsApp health check (platform-wide)"),
    ("app/jobs.py", "jobs: list schools to run for"),
    # Knowledge sweep: which schools have stuck uploads, unindexed versions
    # or old chunk generations (school ids only); the work is tenant-scoped.
    ("app/services/knowledge_ingest.py", "jobs: find schools with knowledge ingestion work"),
    ("app/main.py", "startup: platform audit log purge"),
    ("app/middleware/audit.py", "audit: platform-level audit row"),
    ("app/services/notification_outbox_service.py", "outbox: find schools with notifications due"),
    ("app/services/auth_service.py", "auth: find sign-in accounts by email"),
    ("app/services/auth_service.py", "auth: school chooser after verified password"),
    ("app/services/auth_service.py", "auth: load user for MFA challenge"),
    ("app/services/auth_service.py", "auth: record super admin sign-in"),
    ("app/services/auth_service.py", "auth: find parent invitation by code"),
    ("app/services/auth_service.py", "auth: find teacher invitation by code"),
    ("app/services/auth_service.py", "auth: load user for refresh token"),
    ("app/services/auth_service.py", "auth: revoke super admin on refresh reuse"),
    ("app/services/auth_service.py", "auth: verify parent invitation code"),
    ("app/services/email_service.py", "email: recipient id for List-Unsubscribe"),
    ("app/services/invitation_service.py", "invitation: look up parent invitation by code"),
    # One person, several schools: the invitation names the email to look
    # for; linked rows are found by person_id only. Writes run per school
    # under tenant_scope (school_join_service).
    ("app/services/school_join_service.py",
     "join school: existing accounts for the invited email"),
    ("app/services/school_join_service.py",
     "join school: linked accounts of the same person"),
    ("app/services/school_join_service.py",
     "join school: invitation named by a verified two-factor challenge"),
    ("app/services/teacher_invitation_service.py",
     "invitation: look up teacher invitation by code"),
    ("app/services/token_version.py", "auth: token version check"),
    ("app/services/whatsapp_bot.py", "whatsapp: STOP/START for every account on the number"),
    # Orchestrator delivery (platform tables; recipes render as the school).
    ("app/services/wa_bot/outbound/parts.py", "whatsapp: plan outbound parts"),
    ("app/services/wa_bot/outbound/dispatcher.py", "whatsapp: outbound part delivery"),
    ("app/services/wa_bot/outbound/receipts.py", "whatsapp: delivery receipts"),
    # v2 turn: load the claimed inbound row and match the sender across
    # schools; the bot then runs under tenant_scope (wa_bot.pipeline).
    ("app/services/wa_bot/pipeline.py", "whatsapp: v2 turn (message log, sender matching)"),
    ("app/services/year_end_service.py", "jobs: list schools for year end"),
    ("app/web/auth.py", "public school landing page by slug"),
    ("app/web/events.py", "events: signed RSVP link (load event)"),
    ("app/web/unsubscribe.py", "unsubscribe: signed link (load user)"),
    ("app/web/unsubscribe.py", "unsubscribe: super admin account"),
    ("scripts/create_super_admin.py", "script: create super admin"),
    # Local load test (refuses non-local databases): seeds, reads and
    # deletes only its own throw-away school and that school's phones.
    ("scripts/wa_load_test.py",
     "script: WhatsApp load test (throw-away school and its WhatsApp rows)"),
}


def _bypass_call_sites() -> set[tuple[str, str]]:
    found = set()
    for base in ("app", "scripts"):
        for path in (ROOT / base).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if rel == "app/utils/rls.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name == "rls_bypass":
                    arg = node.args[0] if node.args else None
                elif name == "account_scope":
                    arg = node.args[1] if len(node.args) > 1 else None
                else:
                    continue
                if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                    found.add((rel, "<non-literal reason>"))
                else:
                    found.add((rel, arg.value))
    return found


def test_every_bypass_is_reviewed():
    sites = _bypass_call_sites()
    assert sites - ALLOWED_BYPASSES == set(), "new RLS bypass: review it and add it here"
    assert ALLOWED_BYPASSES - sites == set(), "stale entry in ALLOWED_BYPASSES"
