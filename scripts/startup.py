#!/usr/bin/env python3
"""
Startup script for Railway deployment.

Web (default): run migrations under a Postgres advisory lock, create the
super admin if configured, then exec uvicorn. A failed migration exits
non-zero, so the web server never starts on a half-migrated schema and
Railway keeps the previous deploy.

Worker (``startup.py worker`` or WORKER_MODE=true): exec the arq worker
(or, with WA_PIPELINE_V2, the supervisor ``python -m app.worker_runtime``),
no migrations.
"""

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Arbitrary, fixed 64-bit key for pg_advisory_lock: every replica that boots
# at the same time queues on it, so only one runs ``alembic upgrade``.
MIGRATION_LOCK_KEY = 7_406_311_842_015_001
# How long a replica waits for another replica's migrations before giving up.
MIGRATION_LOCK_TIMEOUT = "600s"


def run_command(cmd: list[str], description: str, env: dict | None = None) -> bool:
    """Run a command and return success status."""
    print(f"\n=== {description} ===", flush=True)
    try:
        subprocess.run(cmd, check=True, env=env)
        return True
    except subprocess.CalledProcessError as e:
        print(f"ERROR: {description} failed with code {e.returncode}", flush=True)
        return False
    except FileNotFoundError:
        print(f"ERROR: {description} failed: {cmd[0]} not found", flush=True)
        return False


def database_dsn() -> str:
    """Sync (psycopg2) DSN from app settings. Importing the settings also
    runs the production config checks before anything touches the DB."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.config import settings

    return settings.sync_database_url


@contextmanager
def migration_lock(dsn: str | None = None, connect=None):
    """Hold a session-level Postgres advisory lock for the block."""
    if connect is None:
        import psycopg2

        connect = psycopg2.connect
    conn = connect(dsn or database_dsn())
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(f"SET lock_timeout = '{MIGRATION_LOCK_TIMEOUT}'")
        print("Waiting for the migration lock...", flush=True)
        cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        try:
            yield
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
    finally:
        conn.close()


def run_migrations(lock=migration_lock, run=None) -> bool:
    """``alembic upgrade head`` while holding the advisory lock. False on
    any failure (lock, connection or migration)."""
    run = run or run_command
    try:
        with lock():
            return run(["alembic", "upgrade", "head"], "Running database migrations")
    except Exception as e:  # lock / connection errors
        # Type only: driver messages can include connection details.
        print(f"ERROR: could not take the migration lock ({type(e).__name__})", flush=True)
        return False


def super_admin_command(environ=os.environ) -> list[str] | None:
    """argv for creating the super admin, or None when not configured.
    The password is never on the command line: the child reads
    SUPER_ADMIN_PASSWORD from its environment."""
    email = environ.get("SUPER_ADMIN_EMAIL", "").strip()
    password = environ.get("SUPER_ADMIN_PASSWORD", "").strip()
    if not (email and password):
        return None
    return [
        sys.executable, "scripts/create_super_admin.py",
        "--email", email,
        "--password-from-env",
        "--first-name", environ.get("SUPER_ADMIN_FIRST_NAME", "Super").strip(),
        "--last-name", environ.get("SUPER_ADMIN_LAST_NAME", "Admin").strip(),
    ]


def create_super_admin(environ=os.environ) -> None:
    cmd = super_admin_command(environ)
    if cmd is None:
        print("\nSkipping super admin creation (SUPER_ADMIN_EMAIL/PASSWORD not set)")
        return
    print("\n=== Creating Super Admin ===", flush=True)
    result = subprocess.run(cmd, env=dict(environ))
    # Don't fail if super admin already exists
    if result.returncode != 0:
        print("Note: Super admin creation returned non-zero (may already exist)")


def main():
    print("\n" + "=" * 50)
    print("ClassUp Startup Script")
    print("=" * 50, flush=True)

    if not run_migrations():
        print("\nMigrations failed: refusing to start the web server.", flush=True)
        sys.exit(1)

    create_super_admin()

    # Start uvicorn
    port = os.environ.get("PORT", "8000")
    workers = web_concurrency()
    print(f"\n=== Starting uvicorn on port {port} with {workers} worker(s) ===\n", flush=True)

    os.execvp("uvicorn", [
        "uvicorn",
        "app.main:app",
        "--host", "0.0.0.0",
        "--port", port,
        "--workers", str(workers),
    ])


def web_concurrency(default: int = 2) -> int:
    """Uvicorn worker count from ``WEB_CONCURRENCY`` (default 2).

    Two workers keep one slow request (e.g. a PDF render) from stalling
    every other user. Set WEB_CONCURRENCY=1 on Railway if memory is tight.
    Each worker has its own DB pool, so pool_size + max_overflow applies
    per worker.
    """
    raw = os.environ.get("WEB_CONCURRENCY", "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        print(f"Warning: ignoring invalid WEB_CONCURRENCY={raw!r}, using {default}")
        return default
    return max(1, value)


def is_worker(argv: list[str], environ=os.environ) -> bool:
    """Worker service: ``startup.py worker`` (.railway/railway.ts) or WORKER_MODE=true."""
    return (len(argv) > 1 and argv[1] == "worker") or environ.get("WORKER_MODE", "").strip().lower() == "true"


def wa_pipeline_v2_enabled() -> bool:
    """WA_PIPELINE_V2 from the app settings (which also runs the
    production config checks)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.config import settings

    return bool(settings.wa_pipeline_v2)


def worker_main(pipeline_v2: bool | None = None) -> None:
    # Migrations are the web service's job; two services racing
    # ``alembic upgrade`` on the same deploy can deadlock.
    if pipeline_v2 is None:
        pipeline_v2 = wa_pipeline_v2_enabled()
    if pipeline_v2:
        # Supervisor: WhatsApp dispatchers + arq, arq restarted on exit
        # (app/worker_runtime.py). CLASSUP_PROCESS marks it as a worker
        # (longer statement timeout, worker application_name).
        print("\n=== Starting worker supervisor (python -m app.worker_runtime) ===\n", flush=True)
        os.environ["CLASSUP_PROCESS"] = "worker"
        os.execvp(sys.executable, [sys.executable, "-m", "app.worker_runtime"])
        return
    print("\n=== Starting background worker (arq app.worker.WorkerSettings) ===\n", flush=True)
    os.execvp("arq", ["arq", "app.worker.WorkerSettings"])


if __name__ == "__main__":
    if is_worker(sys.argv):
        worker_main()
    else:
        main()
