"""Operations hardening: fail-safe config (F-11), request IDs, log context,
Sentry scrubbing and readiness (F-16), safe startup (F-18), database
timeouts (F-20) and job failure alerts (F-21)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app import observability
from app.config import Settings, UnsafeConfigError, check_secrets

GOOD_APP = "a3f1c9e07b5d4e2a8c6b1f0e9d7c5b3a1f2e4d6c8b0a9e7d"
GOOD_JWT = "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d9c8b7a6f"
DB = "postgresql+asyncpg://u:p@localhost:5432/x"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    # Only the kwargs below may reach Settings (no .env, no stray vars).
    for name in ("APP_ENV", "APP_DEBUG", "APP_SECRET_KEY", "JWT_SECRET_KEY",
                 "RAILWAY_ENVIRONMENT", "DATABASE_URL", "SETTINGS_ENCRYPTION_KEY",
                 "SETTINGS_ENCRYPTION_OLD_KEYS"):
        monkeypatch.delenv(name, raising=False)


# A valid Fernet key (test constant). Its absence on a deployed instance
# is covered in test_settings_crypto.py.
GOOD_SETTINGS_KEY = "AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA="


def make(**kw) -> Settings:
    kw.setdefault("database_url", DB)
    kw.setdefault("app_secret_key", GOOD_APP)
    kw.setdefault("settings_encryption_key", GOOD_SETTINGS_KEY)
    return Settings(_env_file=None, **kw)


# ---------------------------------------------------------------------------
# F-11 fail-safe configuration
# ---------------------------------------------------------------------------


class TestConfigRefusal:
    def test_development_needs_no_new_variables(self):
        s = make(app_secret_key="short", app_debug=True)
        assert s.app_env == "development" and s.app_debug
        assert s.docs_enabled and s.sql_echo

    @pytest.mark.parametrize("env", ["production", "staging"])
    def test_good_secrets_start(self, env):
        s = make(app_env=env, jwt_secret_key=GOOD_JWT)
        assert s.is_deployed and not s.docs_enabled and not s.sql_echo

    @pytest.mark.parametrize("kw,needle", [
        ({}, "JWT_SECRET_KEY is missing"),
        ({"jwt_secret_key": "x" * 10 + "abc"}, "JWT_SECRET_KEY is shorter"),
        ({"app_secret_key": "tooshort-1234", "jwt_secret_key": GOOD_JWT},
         "APP_SECRET_KEY is shorter"),
        ({"jwt_secret_key": GOOD_APP}, "must differ"),
        ({"app_secret_key": "your-random-64-char-hex-key-here-change-this-in-production-abc",
          "jwt_secret_key": GOOD_JWT}, "APP_SECRET_KEY is a placeholder"),
        ({"jwt_secret_key": "changeme-changeme-changeme-changeme-1234"},
         "JWT_SECRET_KEY is a placeholder"),
        ({"jwt_secret_key": "0" * 64}, "JWT_SECRET_KEY is a placeholder"),
    ])
    def test_production_refuses_unsafe_secrets(self, kw, needle):
        with pytest.raises(UnsafeConfigError) as exc:
            make(app_env="production", **kw)
        message = str(exc.value)
        assert needle in message
        # The values themselves never appear in the error.
        for value in kw.values():
            assert value not in message

    def test_railway_without_app_env_refuses(self):
        with pytest.raises(UnsafeConfigError, match="APP_ENV is not set but RAILWAY_ENVIRONMENT"):
            make(railway_environment="production", jwt_secret_key=GOOD_JWT)

    def test_railway_env_var_is_detected(self, monkeypatch):
        monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
        with pytest.raises(UnsafeConfigError, match="APP_ENV is not set"):
            make(jwt_secret_key=GOOD_JWT)
        monkeypatch.setenv("APP_ENV", "production")
        assert make(jwt_secret_key=GOOD_JWT).is_production

    def test_railway_development_still_checks_secrets(self):
        with pytest.raises(UnsafeConfigError, match="JWT_SECRET_KEY is missing"):
            make(railway_environment="pr-12", app_env="development")

    def test_debug_forced_off_in_production(self, caplog):
        caplog.set_level(logging.WARNING, logger="app.config")
        s = make(app_env="production", jwt_secret_key=GOOD_JWT, app_debug=True)
        assert s.app_debug is False and not s.docs_enabled and not s.sql_echo
        assert any("APP_DEBUG=true ignored" in r.getMessage() for r in caplog.records)

    def test_check_secrets_ok(self):
        assert check_secrets(GOOD_APP, GOOD_JWT) == []


# ---------------------------------------------------------------------------
# F-16 request IDs + log context + Sentry scrubbing
# ---------------------------------------------------------------------------


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self.addFilter(observability.RequestContextFilter())

    def emit(self, record):
        self.records.append(record)


def _logging_app():
    from app.utils.tenant_context import _current_user_id, _tenant_id

    tenant, user = uuid.uuid4(), uuid.uuid4()

    async def handler(request):
        t1, t2 = _tenant_id.set(tenant), _current_user_id.set(user)
        try:
            logging.getLogger("app.test_ops").warning("inside the handler")
        finally:
            _tenant_id.reset(t1)
            _current_user_id.reset(t2)
        return PlainTextResponse(request.scope["state"]["request_id"])

    app = observability.RequestIDMiddleware(Starlette(routes=[Route("/", handler)]))
    return app, tenant, user


async def _get(app, path="/", headers=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path, headers=headers or {})


class TestRequestId:
    async def test_inbound_id_is_kept(self):
        resp = await _get(_logging_app()[0], headers={"X-Request-ID": "abc-123_XYZ.789"})
        assert resp.headers["X-Request-ID"] == "abc-123_XYZ.789" == resp.text

    @pytest.mark.parametrize("bad", ["short", "has space in it", "x" * 200, "quote\"injection1"])
    async def test_malformed_inbound_id_is_replaced(self, bad):
        resp = await _get(_logging_app()[0], headers={"X-Request-ID": bad})
        rid = resp.headers["X-Request-ID"]
        assert rid != bad and len(rid) == 32 and int(rid, 16) >= 0

    async def test_generated_when_absent_and_unique(self):
        app = _logging_app()[0]
        a, b = await _get(app), await _get(app)
        assert a.headers["X-Request-ID"] != b.headers["X-Request-ID"]

    async def test_real_app_returns_request_id(self):
        from app.main import app

        resp = await _get(app, "/health", headers={"X-Request-ID": "trace-0000-1111"})
        assert resp.headers["X-Request-ID"] == "trace-0000-1111"

    async def test_log_records_carry_request_tenant_and_user(self):
        app, tenant, user = _logging_app()
        handler = _ListHandler()
        logging.getLogger("app.test_ops").addHandler(handler)
        try:
            resp = await _get(app, headers={"X-Request-ID": "req-abcdef-42"})
        finally:
            logging.getLogger("app.test_ops").removeHandler(handler)
        record = next(r for r in handler.records if r.getMessage() == "inside the handler")
        assert record.request_id == "req-abcdef-42" == resp.headers["X-Request-ID"]
        assert record.tenant_id == str(tenant)
        assert record.user_id == str(user)

    @pytest.fixture
    def _no_context(self):
        # Another test earlier in the session may leave tenant context set.
        from app.utils.tenant_context import _current_user_id, _tenant_id

        tokens = (_tenant_id.set(None), _current_user_id.set(None))
        yield
        _tenant_id.reset(tokens[0])
        _current_user_id.reset(tokens[1])

    @pytest.mark.usefixtures("_no_context")
    def test_outside_a_request_fields_are_dashes(self):
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "m", None, None)
        observability.RequestContextFilter().filter(record)
        assert (record.request_id, record.tenant_id, record.user_id) == ("-", "-", "-")

    @pytest.mark.usefixtures("_no_context")
    def test_text_and_json_formats(self):
        record = logging.LogRecord("app.x", logging.ERROR, __file__, 1, "boom %s", ("now",), None)
        observability.RequestContextFilter().filter(record)
        text_line = observability.build_formatter("text").format(record)
        assert "request_id=- tenant_id=- user_id=-" in text_line and "boom now" in text_line
        payload = json.loads(observability.build_formatter("json").format(record))
        assert payload["message"] == "boom now" and payload["level"] == "ERROR"
        assert {"request_id", "tenant_id", "user_id", "ts", "logger"} <= set(payload)


class TestSentryScrub:
    def test_scrubs_cookies_auth_and_pii(self):
        event = {
            "request": {
                "cookies": {"access_token": "jwt"},
                "headers": {"Cookie": "access_token=jwt", "Authorization": "Bearer x",
                            "User-Agent": "ua"},
                "data": {"password": "pw"},
                "query_string": "email=a@b.co",
            },
            "user": {"id": "u1", "email": "parent@example.com", "ip_address": "1.2.3.4"},
            "message": "parent jane@school.co.za on +27 82 555 1234 failed",
            "extra": {"phone": "+27825551234", "note": "call 0825551234"},
        }
        out = observability.scrub_event(event)
        assert "cookies" not in out["request"] and "data" not in out["request"]
        assert out["request"]["headers"]["Cookie"] == "[Filtered]"
        assert out["request"]["headers"]["Authorization"] == "[Filtered]"
        assert out["request"]["headers"]["User-Agent"] == "ua"
        assert out["user"] == {"id": "u1"}
        assert "jane@school.co.za" not in out["message"] and "555" not in out["message"]
        assert out["extra"]["phone"] == "[Filtered]" and "0825551234" not in out["extra"]["note"]

    def test_before_send_tags_tenant(self):
        from app.utils.tenant_context import _tenant_id

        tid = uuid.uuid4()
        token = _tenant_id.set(tid)
        try:
            out = observability.before_send({"message": "x"})
        finally:
            _tenant_id.reset(token)
        assert out["tags"]["tenant_id"] == str(tid)

    def test_sentry_off_without_dsn(self):
        assert observability.init_sentry(None, "development") is False


# ---------------------------------------------------------------------------
# F-16 readiness
# ---------------------------------------------------------------------------


class TestReadiness:
    async def test_health_is_cheap_and_hides_env(self):
        from app.main import app

        resp = await _get(app, "/health")
        assert resp.status_code == 200 and resp.json() == {"status": "healthy"}

    async def test_ready_200_with_live_db(self, monkeypatch):
        from app.config import settings
        from app.main import app

        monkeypatch.setattr(settings, "redis_url", None)
        resp = await _get(app, "/health/ready")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ready", "checks": {"database": {"status": "ok"}}}

    async def test_ready_503_when_db_down(self, monkeypatch):
        from app import health
        from app.config import settings
        from app.main import app

        async def down():
            raise ConnectionRefusedError("connect to postgres://user:secret@db failed")

        monkeypatch.setattr(settings, "redis_url", None)
        monkeypatch.setattr(health, "check_database", down)
        resp = await _get(app, "/health/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["checks"]["database"] == {"status": "error",
                                              "error": "ConnectionRefusedError"}
        assert "secret" not in resp.text and "postgres://" not in resp.text

    async def test_ready_times_out(self, monkeypatch):
        from app import health
        from app.config import settings

        async def hang():
            await asyncio.sleep(5)

        monkeypatch.setattr(settings, "redis_url", None)
        monkeypatch.setattr(health, "check_database", hang)
        status, body = await health.readiness(timeout=0.05)
        assert status == 503 and body["checks"]["database"]["error"] == "timeout"

    async def test_ready_checks_redis_when_configured(self, monkeypatch):
        from app import health
        from app.config import settings

        async def ok():
            return None

        async def redis_down():
            raise ConnectionError("down")

        monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1")
        monkeypatch.setattr(health, "check_database", ok)
        monkeypatch.setattr(health, "check_redis", redis_down)
        status, body = await health.readiness()
        assert status == 503
        assert body["checks"]["redis"]["status"] == "error"
        assert body["checks"]["database"]["status"] == "ok"


# ---------------------------------------------------------------------------
# F-18 startup script
# ---------------------------------------------------------------------------


def _startup():
    path = Path(__file__).resolve().parents[2] / "scripts" / "startup.py"
    spec = importlib.util.spec_from_file_location("classup_startup_ops", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestStartup:
    def test_migration_failure_exits_non_zero_without_starting_web(self, monkeypatch):
        mod = _startup()
        execs = []
        monkeypatch.setattr(mod, "run_migrations", lambda: False)
        monkeypatch.setattr(mod.os, "execvp", lambda *a: execs.append(a))
        monkeypatch.setattr(mod, "create_super_admin", lambda *a: execs.append("admin"))
        with pytest.raises(SystemExit) as exc:
            mod.main()
        assert exc.value.code == 1 and execs == []

    def test_successful_migration_starts_uvicorn(self, monkeypatch):
        mod = _startup()
        execs = []
        monkeypatch.setattr(mod, "run_migrations", lambda: True)
        monkeypatch.setattr(mod, "create_super_admin", lambda *a: None)
        monkeypatch.setattr(mod.os, "execvp", lambda prog, args: execs.append(prog))
        mod.main()
        assert execs == ["uvicorn"]

    def test_failed_alembic_returns_false(self, monkeypatch):
        mod = _startup()
        seen = []

        class Lock:
            def __enter__(self):
                seen.append("locked")

            def __exit__(self, *exc):
                seen.append("unlocked")

        def run(cmd, description):
            seen.append(cmd)
            return False

        assert mod.run_migrations(lock=Lock, run=run) is False
        assert seen == ["locked", ["alembic", "upgrade", "head"], "unlocked"]

    def test_real_alembic_failure_is_reported(self, monkeypatch):
        mod = _startup()
        import subprocess

        def fail(*a, **k):
            raise subprocess.CalledProcessError(3, a[0])

        monkeypatch.setattr(mod.subprocess, "run", fail)
        assert mod.run_command(["alembic", "upgrade", "head"], "migrate") is False

    def test_lock_failure_returns_false(self):
        mod = _startup()

        def broken_lock():
            raise OSError("could not connect")

        assert mod.run_migrations(lock=broken_lock, run=lambda *a: True) is False

    def test_advisory_lock_taken_and_released(self):
        mod = _startup()
        sql: list = []

        class Cursor:
            def execute(self, query, params=None):
                sql.append((query, params))

        class Conn:
            autocommit = False
            closed = False

            def cursor(self):
                return Cursor()

            def close(self):
                self.closed = True

        conn = Conn()
        with mod.migration_lock("postgresql://x", connect=lambda dsn: conn):
            sql.append("migrating")
        assert conn.autocommit is True and conn.closed is True
        assert sql[0][0].startswith("SET lock_timeout")
        assert sql[1] == ("SELECT pg_advisory_lock(%s)", (mod.MIGRATION_LOCK_KEY,))
        assert sql[2] == "migrating"
        assert sql[3] == ("SELECT pg_advisory_unlock(%s)", (mod.MIGRATION_LOCK_KEY,))

    def test_advisory_lock_against_postgres(self):
        """Second session cannot take the lock while the first holds it."""
        import psycopg2

        from app.config import settings

        mod = _startup()
        with mod.migration_lock(settings.sync_database_url):
            other = psycopg2.connect(settings.sync_database_url)
            try:
                cur = other.cursor()
                cur.execute("SELECT pg_try_advisory_lock(%s)", (mod.MIGRATION_LOCK_KEY,))
                assert cur.fetchone()[0] is False
            finally:
                other.close()
        other = psycopg2.connect(settings.sync_database_url)
        try:
            cur = other.cursor()
            cur.execute("SELECT pg_try_advisory_lock(%s)", (mod.MIGRATION_LOCK_KEY,))
            assert cur.fetchone()[0] is True
            cur.execute("SELECT pg_advisory_unlock(%s)", (mod.MIGRATION_LOCK_KEY,))
        finally:
            other.close()

    def test_super_admin_password_never_in_argv(self, monkeypatch):
        mod = _startup()
        env = {"SUPER_ADMIN_EMAIL": "root@example.com", "SUPER_ADMIN_PASSWORD": "Sup3r-Secret!"}
        calls = []

        class Done:
            returncode = 0

        monkeypatch.setattr(mod.subprocess, "run",
                            lambda cmd, env=None: calls.append((cmd, env)) or Done())
        mod.create_super_admin(env)
        (cmd, child_env), = calls
        assert "Sup3r-Secret!" not in " ".join(cmd)
        assert "--password" not in cmd and "--password-from-env" in cmd
        assert child_env["SUPER_ADMIN_PASSWORD"] == "Sup3r-Secret!"

    def test_super_admin_skipped_when_not_configured(self):
        assert _startup().super_admin_command({}) is None


# ---------------------------------------------------------------------------
# F-20 database timeouts
# ---------------------------------------------------------------------------


class TestDatabaseSettings:
    def test_web_and_worker_server_settings(self):
        from app.database import server_settings

        s = make(app_env="production", jwt_secret_key=GOOD_JWT)
        web = server_settings(s, worker=False)
        assert web == {
            "application_name": "classup-web",
            "statement_timeout": "30000",
            "lock_timeout": "10000",
            "idle_in_transaction_session_timeout": "60000",
        }
        assert server_settings(s, worker=True)["statement_timeout"] == "300000"

    def test_deployed_pool_settings(self):
        from app.database import engine_kwargs

        s = make(app_env="production", jwt_secret_key=GOOD_JWT, app_debug=True)
        kw = engine_kwargs(s, worker=False)
        assert kw["pool_pre_ping"] is True and kw["echo"] is False
        assert kw["pool_size"] == 10 and kw["max_overflow"] == 5
        assert kw["pool_timeout"] == 10 and kw["pool_recycle"] == 1800
        assert "poolclass" not in kw
        assert kw["connect_args"]["server_settings"]["lock_timeout"] == "10000"

    def test_timeouts_are_configurable(self):
        from app.database import server_settings

        s = make(database_statement_timeout_ms=0, database_lock_timeout_ms=2500)
        out = server_settings(s, worker=False)
        assert out["statement_timeout"] == "0" and out["lock_timeout"] == "2500"

    @pytest.mark.parametrize("argv,env,expected", [
        (["uvicorn"], {}, False),
        (["/opt/venv/bin/arq", "app.worker.WorkerSettings"], {}, True),
        (["pytest"], {"WORKER_MODE": "true"}, True),
        (["python"], {"CLASSUP_PROCESS": "worker"}, True),
    ])
    def test_worker_detection(self, argv, env, expected):
        from app.database import is_worker_process

        assert is_worker_process(argv, env) is expected

    async def test_live_connection_has_the_timeouts(self):
        from app.config import settings
        from app.database import engine

        async with engine.connect() as conn:
            stmt = (await conn.execute(text("SHOW statement_timeout"))).scalar()
            lock = (await conn.execute(text("SHOW lock_timeout"))).scalar()
            idle = (await conn.execute(
                text("SHOW idle_in_transaction_session_timeout"))).scalar()

        def ms(value: str) -> int:
            units = {"ms": 1, "s": 1000, "min": 60_000, "h": 3_600_000}
            for unit in sorted(units, key=len, reverse=True):
                if value.endswith(unit):
                    return int(value[: -len(unit)]) * units[unit]
            return int(value)

        assert ms(stmt) == settings.database_statement_timeout_ms
        assert ms(lock) == settings.database_lock_timeout_ms
        assert ms(idle) == settings.database_idle_in_transaction_timeout_ms


# ---------------------------------------------------------------------------
# F-21 job failure summaries
# ---------------------------------------------------------------------------


class TestJobFailureAlerts:
    def test_failures_logged_at_error(self, caplog):
        caplog.set_level(logging.INFO, logger="app.jobs.summary")
        failed = observability.report_job_failures(
            "billing_overdue", {"t1": "failed", "t2": {"marked": 1}, "t3": "failed"})
        assert failed == 2
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "billing_overdue" in errors[0].getMessage()
        assert "2 school(s) failed" in errors[0].getMessage()

    def test_clean_run_logs_info_only(self, caplog):
        caplog.set_level(logging.INFO, logger="app.jobs.summary")
        assert observability.report_job_failures("event_reminders", {"t1": {"sent": 2}}) == 0
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("event_reminders finished" in r.getMessage() for r in caplog.records)

    def test_failures_sent_to_sentry_when_enabled(self, monkeypatch):
        sent = []
        monkeypatch.setattr(observability, "capture_message",
                            lambda msg, level="error", **tags: sent.append((msg, tags)))
        observability.report_job_failures("year_end", {"t1": "failed"})
        assert sent == [("Job year_end: 1 school(s) failed", {"job": "year_end"})]

    async def test_for_each_tenant_reports_failed_schools(self, caplog, test_tenant):
        from app import jobs

        async def fn(db, tenant_id):
            if tenant_id == test_tenant.id:
                raise RuntimeError("boom")
            return None

        caplog.set_level(logging.INFO)
        results = await jobs.for_each_tenant("ops_test_job", fn)
        assert results[str(test_tenant.id)] == "failed"
        summary = [r for r in caplog.records
                   if r.name == "app.jobs.summary" and r.levelno == logging.ERROR]
        assert summary and "ops_test_job" in summary[0].getMessage()
        assert "1 school(s) failed" in summary[0].getMessage()

    async def test_cron_heartbeat_logs_each_tick(self, caplog):
        from app import worker
        from app.jobs import Job

        async def tick(ctx):
            return {"t1": "failed", "t2": {"ok": 1}}

        wrapped = worker._with_heartbeat(Job("ops_tick", tick, scheduled=True, minute={0}))
        caplog.set_level(logging.INFO, logger="app.worker")
        assert await wrapped({}) == {"t1": "failed", "t2": {"ok": 1}}
        messages = [r.getMessage() for r in caplog.records if r.name == "app.worker"]
        assert "Cron tick: ops_tick started" in messages
        assert any("ops_tick finished" in m and "1 failed" in m for m in messages)

    async def test_cron_crash_logged_at_error(self, caplog):
        from app import worker
        from app.jobs import Job

        async def tick(ctx):
            raise RuntimeError("down")

        wrapped = worker._with_heartbeat(Job("ops_crash", tick, scheduled=True, minute={0}))
        caplog.set_level(logging.INFO, logger="app.worker")
        with pytest.raises(RuntimeError):
            await wrapped({})
        assert any(r.levelno == logging.ERROR and "ops_crash crashed" in r.getMessage()
                   for r in caplog.records)
