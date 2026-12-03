#!/usr/bin/env python3
"""Docker HEALTHCHECK for the ClassUp image (F-26). Standard library only
(the slim image has no curl).

Web container: GET http://127.0.0.1:$PORT/health (liveness; /health/ready
also checks Postgres and Redis and is what Railway's healthcheckPath
uses). Exit 0 = healthy.

Worker container (same image, ``startup.py worker`` / WORKER_MODE=true,
PID 1 is arq): no HTTP server, so report healthy while PID 1 runs; the
restart policy covers a crash.

Railway ignores Docker HEALTHCHECK; this is for plain Docker / compose
and other orchestrators.
"""

import os
import sys
import urllib.request


def _pid1_cmdline() -> str:
    try:
        with open("/proc/1/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def is_worker_container() -> bool:
    if os.environ.get("WORKER_MODE", "").strip().lower() in {"1", "true", "yes"}:
        return True
    cmd = _pid1_cmdline()
    return "arq" in cmd or "startup.py worker" in cmd or "app.worker_runtime" in cmd


def main() -> int:
    if is_worker_container():
        return 0
    port = os.environ.get("PORT", "8000")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=4) as resp:
            return 0 if resp.status == 200 else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
