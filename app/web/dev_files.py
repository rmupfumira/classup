"""Serves files saved by local-disk storage (development only).

The stand-in for R2's presigned URLs: ``/dev-files/<token>`` where the token
is signed and expires (``app.services.local_storage``). Not found unless
local storage is active, so deployed services never serve from disk.
"""

from __future__ import annotations

import mimetypes

from fastapi import APIRouter
from fastapi.responses import Response

from app.config import settings
from app.services import local_storage

router = APIRouter(tags=["dev-files"])


@router.get("/dev-files/{token}", include_in_schema=False)
async def dev_file(token: str) -> Response:
    if not settings.local_file_storage:
        return Response(status_code=404)
    found = local_storage.verify(token)
    if found is None:
        return Response(status_code=404)
    key, disposition = found
    try:
        content = local_storage.get(key)
    except (OSError, ValueError):
        return Response(status_code=404)
    media_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
    return Response(content=content, media_type=media_type, headers={
        "Content-Disposition": disposition,
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    })
