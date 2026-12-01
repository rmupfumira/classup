"""Request body size limits, enforced while the body streams (audit F-19).

* A declared ``Content-Length`` over the limit is refused with 413 before a
  single body byte is read.
* A body without one (chunked) is counted as it arrives; the moment it
  passes the limit the read fails with a 413 ``HTTPException``, so the
  multipart parser never spools more than the limit to disk.

Bulk import uploads get their own, smaller limit (``MAX_IMPORT_SIZE_MB``);
every other request is capped at one upload plus 1 MB of form overhead.
"""

from __future__ import annotations

import json

from fastapi import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

IMPORT_UPLOAD_PATHS = (
    "/api/v1/imports/upload",
    "/api/v1/imports/enrollment/upload",
)

# Multipart framing + the other form fields around the file.
_MULTIPART_SLACK = 64 * 1024


class RequestTooLarge(HTTPException):
    def __init__(self, limit: int) -> None:
        super().__init__(
            status_code=413,
            detail=f"Upload is too large. The limit is {limit // (1024 * 1024)} MB.",
        )


def limit_for_path(path: str) -> tuple[int, int]:
    """(hard byte limit for the body, file-size limit shown to the user)."""
    if path.rstrip("/") in IMPORT_UPLOAD_PATHS:
        return settings.max_import_size_bytes + _MULTIPART_SLACK, settings.max_import_size_bytes
    return settings.max_request_body_bytes, settings.max_upload_size_bytes


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return

        limit, shown_limit = limit_for_path(scope["path"])

        declared = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                break
        if declared is not None and declared > limit:
            await _send_413(scope, send, shown_limit)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise RequestTooLarge(shown_limit)
            return message

        await self.app(scope, limited_receive, send)


async def _send_413(scope: Scope, send: Send, limit: int) -> None:
    detail = f"Upload is too large. The limit is {limit // (1024 * 1024)} MB."
    if scope["path"].startswith("/api/"):
        body = json.dumps({"detail": detail}).encode()
        ctype = b"application/json"
    else:
        body = detail.encode()
        ctype = b"text/plain; charset=utf-8"
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", ctype),
            (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
        ],
    })
    await send({"type": "http.response.body", "body": body})
