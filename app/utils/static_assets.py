"""Content-hashed static asset URLs + Tailwind mode (speed plan WP4).

``asset_url("css/tailwind.css")`` returns ``/static/css/tailwind.css?v=<hash>``
where ``<hash>`` is the first 12 hex chars of the file's SHA-256. The URL
changes whenever the file's bytes change, so the response can be cached
for a year (``immutable``) — see ``HashedStaticFiles``.

``tailwind_built()`` decides whether pages load the prebuilt stylesheet
(``TAILWIND_MODE=built``, the default) or the Tailwind CDN
(``TAILWIND_MODE=cdn``, the one-release rollback switch). Built mode falls
back to the CDN, with a warning, when ``app/static/css/tailwind.css`` has not
been built (local dev / tests without ``scripts/build_css.py``).
"""

from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from urllib.parse import parse_qs

from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from app.config import settings

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
TAILWIND_CSS = "css/tailwind.css"
HASH_LEN = 12
IMMUTABLE = "public, max-age=31536000, immutable"

# path -> (mtime_ns, size, hash). A stat per lookup keeps it correct if a
# file is rebuilt while the server runs (local --watch builds).
_hash_cache: dict[str, tuple[int, int, str]] = {}
_lock = threading.Lock()
_warned_missing = False


def _resolve(path: str) -> Path | None:
    rel = path.lstrip("/")
    if rel.startswith("static/"):
        rel = rel[len("static/"):]
    full = (STATIC_DIR / rel).resolve()
    try:
        full.relative_to(STATIC_DIR.resolve())
    except ValueError:
        return None
    return full


def asset_hash(path: str) -> str | None:
    """Short content hash of a file under app/static, or None if missing."""
    full = _resolve(path)
    if full is None:
        return None
    try:
        st = full.stat()
    except OSError:
        return None
    key = str(full)
    cached = _hash_cache.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    digest = hashlib.sha256(full.read_bytes()).hexdigest()[:HASH_LEN]
    with _lock:
        _hash_cache[key] = (st.st_mtime_ns, st.st_size, digest)
    return digest


def asset_url(path: str) -> str:
    """``/static/<path>?v=<content hash>`` (no ``?v`` if the file is missing)."""
    rel = path.lstrip("/")
    if rel.startswith("static/"):
        rel = rel[len("static/"):]
    digest = asset_hash(rel)
    return f"/static/{rel}?v={digest}" if digest else f"/static/{rel}"


def tailwind_built() -> bool:
    """True when pages should load the prebuilt Tailwind stylesheet."""
    global _warned_missing
    mode = (getattr(settings, "tailwind_mode", "built") or "built").strip().lower()
    if mode == "cdn":
        return False
    if asset_hash(TAILWIND_CSS) is None:
        if not _warned_missing:
            _warned_missing = True
            logger.warning(
                "TAILWIND_MODE=built but app/static/%s is missing — falling back "
                "to the Tailwind CDN. Run `python scripts/build_css.py`.",
                TAILWIND_CSS,
            )
        return False
    return True


class HashedStaticFiles(StaticFiles):
    """StaticFiles that marks content-hashed requests as immutable.

    Only a request whose ``?v=`` equals the file's current content hash gets
    the one-year ``immutable`` header. Hand-versioned URLs (``?v=15``) and
    bare URLs keep the default revalidating behaviour.
    """

    async def get_response(self, path: str, scope: Scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            version = _query_param(scope, "v")
            if version and len(version) == HASH_LEN and version == asset_hash(path):
                response.headers["Cache-Control"] = IMMUTABLE
        return response


def _query_param(scope: Scope, name: str) -> str | None:
    raw = scope.get("query_string", b"").decode("latin-1")
    values = parse_qs(raw).get(name)
    return values[0] if values else None
