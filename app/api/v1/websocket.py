"""WebSocket API endpoint for real-time updates.

Authentication (F-22): the client first calls ``POST /api/v1/ws/ticket``
(cookie or bearer auth) and connects to ``/api/v1/ws/{ticket}``. A ticket
is random, single use and valid for 60 seconds, so the value that ends up
in proxy access logs is worthless. For older clients a JWT in the path
still works, but only an *access* token whose ``tv`` is current — refresh,
password-reset, MFA-challenge and pre-auth tokens are refused.
"""

import json
import logging
import secrets

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect

from app.exceptions import UnauthorizedException
from app.rate_limit import WS_TICKET_LIMIT, limiter
from app.schemas.common import APIResponse
from app.services.realtime_service import get_connection_manager
from app.services.security_store import store
from app.utils.security import decode_access_token
from app.utils.tenant_context import get_current_user_id_or_none, get_tenant_id_or_none

logger = logging.getLogger(__name__)

router = APIRouter(tags=["websocket"])

TICKET_TTL_SECONDS = 60
MAX_MESSAGE_BYTES = 4096


def _ticket_key(ticket: str) -> str:
    return f"ws_ticket:{ticket}"


@router.post("/ws/ticket", response_model=APIResponse[dict])
@limiter.limit(WS_TICKET_LIMIT)
async def create_ws_ticket(request: Request):
    """Issue a 60-second, single-use ticket for opening the WebSocket."""
    user_id = get_current_user_id_or_none()
    if not user_id:
        raise UnauthorizedException("Not authenticated")
    tenant_id = get_tenant_id_or_none()
    ticket = secrets.token_urlsafe(32)
    await store.set(
        _ticket_key(ticket),
        json.dumps({"sub": str(user_id), "tenant_id": str(tenant_id) if tenant_id else None}),
        ttl=TICKET_TTL_SECONDS,
    )
    return APIResponse(data={"ticket": ticket, "expires_in": TICKET_TTL_SECONDS})


async def authenticate_ws(token: str) -> dict | None:
    """Resolve a ticket or access JWT to ``{"sub", "tenant_id"}`` or None."""
    from app.services import token_version

    if not token:
        return None
    if "." not in token:
        raw = await store.getdel(_ticket_key(token))
        if not raw:
            return None
        try:
            claims = json.loads(raw)
        except ValueError:
            return None
        # The user may have been deactivated in the last minute.
        if await token_version.current_version(claims["sub"]) == token_version.REVOKED:
            return None
        return claims
    payload = decode_access_token(token)
    if not payload or not payload.get("sub"):
        return None
    if not await token_version.token_is_current(payload):
        return None
    if "tv" not in payload:
        # Legacy token: still refuse inactive / deleted users.
        if await token_version.current_version(payload["sub"]) == token_version.REVOKED:
            return None
    return {"sub": payload["sub"], "tenant_id": payload.get("tenant_id")}


@router.websocket("/ws/{token}")
async def websocket_endpoint(websocket: WebSocket, token: str):
    """
    WebSocket endpoint for real-time updates.

    ``token`` is a ticket from ``POST /ws/ticket`` (preferred) or an access
    JWT (legacy).
    """
    claims = await authenticate_ws(token)
    if not claims:
        await websocket.close(code=4001, reason="Invalid or expired token")
        return

    user_id = claims.get("sub")
    tenant_id = claims.get("tenant_id")

    if not user_id:
        await websocket.close(code=4001, reason="Invalid token payload")
        return

    # Super admins don't have a tenant_id
    if not tenant_id:
        tenant_id = "super_admin"

    manager = get_connection_manager()

    try:
        await manager.connect(websocket, user_id, tenant_id)

        # Send initial connection success message
        await websocket.send_json({
            "type": "connected",
            "data": {
                "message": "WebSocket connection established",
                "user_id": user_id,
            },
        })

        # Keep connection alive and handle incoming messages
        while True:
            try:
                text = await websocket.receive_text()
                if len(text) > MAX_MESSAGE_BYTES:
                    await websocket.close(code=1009, reason="Message too big")
                    break
                data = json.loads(text)

                # Handle client-side events
                if data.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
                elif data.get("type") == "mark_read":
                    # Client can send events to mark notifications as read, etc.
                    # These would be processed here
                    pass

            except WebSocketDisconnect:
                raise
            except Exception as e:
                # JSON decode error or other receive error
                logger.debug(f"WebSocket receive error: {e}")
                break

    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected: {user_id}")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
    finally:
        await manager.disconnect(websocket, user_id, tenant_id)
