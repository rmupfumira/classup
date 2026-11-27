#!/usr/bin/env python3
"""
Startup script for Railway deployment.
Runs migrations and creates super admin if configured.
"""

import os
import subprocess
import sys


def run_command(cmd: list[str], description: str) -> bool:
    """Run a command and return success status."""
    print(f"\n=== {description} ===")
    try:
        result = subprocess.run(cmd, check=True)
        return True
    except subprocess.CalledProcessError as e:
        print(f"Warning: {description} failed with code {e.returncode}")
        return False


def main():
    # Run Alembic migrations
    print("\n" + "=" * 50)
    print("ClassUp Startup Script")
    print("=" * 50)

    run_command(["alembic", "upgrade", "head"], "Running database migrations")

    # Create super admin if environment variables are set
    email = os.environ.get("SUPER_ADMIN_EMAIL", "").strip()
    password = os.environ.get("SUPER_ADMIN_PASSWORD", "").strip()

    if email and password:
        first_name = os.environ.get("SUPER_ADMIN_FIRST_NAME", "Super").strip()
        last_name = os.environ.get("SUPER_ADMIN_LAST_NAME", "Admin").strip()

        print("\n=== Creating Super Admin ===")
        result = subprocess.run([
            "python", "scripts/create_super_admin.py",
            "--email", email,
            "--password", password,
            "--first-name", first_name,
            "--last-name", last_name
        ])
        # Don't fail if super admin already exists
        if result.returncode != 0:
            print("Note: Super admin creation returned non-zero (may already exist)")
    else:
        print("\nSkipping super admin creation (SUPER_ADMIN_EMAIL/PASSWORD not set)")

    # Start uvicorn
    port = os.environ.get("PORT", "8000")
    workers = web_concurrency()
    print(f"\n=== Starting uvicorn on port {port} with {workers} worker(s) ===\n")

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
    """Worker service: ``startup.py worker`` (railway.worker.toml) or WORKER_MODE=true."""
    return (len(argv) > 1 and argv[1] == "worker") or environ.get("WORKER_MODE", "").strip().lower() == "true"


def worker_main() -> None:
    # Migrations are the web service's job; two services racing
    # ``alembic upgrade`` on the same deploy can deadlock.
    print("\n=== Starting background worker (arq app.worker.WorkerSettings) ===\n")
    os.execvp("arq", ["arq", "app.worker.WorkerSettings"])


if __name__ == "__main__":
    if is_worker(sys.argv):
        worker_main()
    else:
        main()
