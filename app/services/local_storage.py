"""Local-disk file storage for development without R2 credentials.

Used by ``FileService`` when ``settings.local_file_storage`` is true (never on
a deployed service: settings refuse it there). Files keep their R2 key as a
relative path under ``settings.local_file_dir``. Download links mimic R2's
presigned URLs: ``/dev-files/<token>``, where the token carries the key, the
Content-Disposition and an expiry, signed with ``app_secret_key``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from pathlib import Path

from app.config import settings

URL_PREFIX = "/dev-files/"


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def base_dir() -> Path:
    """``local_file_dir``; a relative one is under the project folder, not
    wherever the server happened to be started from."""
    path = Path(settings.local_file_dir)
    return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()


def path_for(key: str) -> Path:
    """The file for ``key``, refusing anything outside the storage folder."""
    root = base_dir()
    path = (root / key).resolve()
    if path != root and root not in path.parents:
        raise ValueError("storage key escapes the storage folder")
    return path


def put(key: str, content: bytes) -> None:
    path = path_for(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(content)
    tmp.replace(path)


def get(key: str) -> bytes:
    return path_for(key).read_bytes()


def _sign(payload: bytes) -> str:
    mac = hmac.new(settings.app_secret_key.encode(), b"dev-files:" + payload, hashlib.sha256)
    return base64.urlsafe_b64encode(mac.digest()[:16]).decode().rstrip("=")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def url(key: str, disposition: str, expires_in: int = 3600, *, now: float | None = None) -> str:
    exp = int((now if now is not None else time.time()) + expires_in)
    payload = json.dumps({"k": key, "d": disposition, "e": exp}, separators=(",", ":")).encode()
    return f"{URL_PREFIX}{_b64(payload)}.{_sign(payload)}"


def verify(token: str, *, now: float | None = None) -> tuple[str, str] | None:
    """``(key, disposition)`` for a valid, unexpired token, else None."""
    try:
        body, sig = token.rsplit(".", 1)
        payload = _unb64(body)
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(sig, _sign(payload)):
        return None
    try:
        data = json.loads(payload)
        key, disposition, exp = str(data["k"]), str(data["d"]), int(data["e"])
    except (ValueError, KeyError, TypeError):
        return None
    if exp < (now if now is not None else time.time()):
        return None
    return key, disposition
