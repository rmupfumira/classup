"""Android / iOS app endpoints (docs/mobile-architecture-assessment.md §4.3).

All of them 404 while ``MOBILE_APP_ENABLED`` is off.

* ``POST /app/installations`` — register an app install (public key only).
* ``POST /auth/app-session/code`` — the app (bearer + installation
  signature) asks for a 30-second, single-use code for its web view.
* ``POST /auth/app-session/exchange`` — the web view (JSON, same origin)
  swaps the code for an HttpOnly access cookie. Never a refresh cookie.
* ``GET /app/sessions`` / ``DELETE /app/sessions/{sid}`` — "My devices".

Login, MFA, refresh, school switch and logout stay on the existing
``/auth/*`` endpoints; with installation signature headers they bind to a
device session (see ``app/api/v1/auth.py``).
"""

import logging
import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.exceptions import ForbiddenException, NotFoundException, UnauthorizedException
from app.models import User
from app.rate_limit import limiter
from app.schemas.common import APIResponse
from app.services import mobile_session_service as mobile
from app.services import token_version
from app.utils.auth_cookies import set_app_session_cookies
from app.utils.permissions import require_authenticated
from app.utils.rls import rls_bypass
from app.utils.security import create_access_token, decode_access_token
from app.utils.tenant_context import get_current_user_id_or_none

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Mobile app"])


# ---------------------------------------------------------------------------
# Installations
# ---------------------------------------------------------------------------


class InstallationIn(BaseModel):
    platform: str = Field(..., min_length=3, max_length=10)
    public_key: str = Field(..., min_length=40, max_length=400)
    app_version: str | None = Field(None, max_length=40)
    os_version: str | None = Field(None, max_length=40)


class InstallationOut(BaseModel):
    installation_id: uuid.UUID


@router.post("/app/installations", response_model=APIResponse[InstallationOut], status_code=201)
@limiter.limit("10/minute")
async def register_installation(
    request: Request, body: InstallationIn, db: AsyncSession = Depends(get_db),
):
    mobile.ensure_enabled()
    inst = await mobile.register_installation(
        db, platform=body.platform, public_key=body.public_key,
        app_version=body.app_version, os_version=body.os_version,
    )
    return APIResponse(data=InstallationOut(installation_id=inst.id))


# ---------------------------------------------------------------------------
# Exchange: native session -> web view cookie
# ---------------------------------------------------------------------------


class ExchangeCodeOut(BaseModel):
    code: str
    expires_in: int


def _bearer_payload(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
    payload = decode_access_token(token) if token else None
    if not payload or not payload.get("sid"):
        raise UnauthorizedException("Not signed in on this app")
    return payload


@router.post("/auth/app-session/code", response_model=APIResponse[ExchangeCodeOut])
@limiter.limit("30/minute")
async def create_exchange_code(request: Request, db: AsyncSession = Depends(get_db)):
    mobile.ensure_enabled()
    inst = await mobile.verify_request(db, request)
    payload = _bearer_payload(request)
    if str(payload.get("iid")) != str(inst.id):
        raise UnauthorizedException("Not signed in on this app")
    sess = await mobile.get_active_session(
        db, payload["sid"], user_id=payload.get("sub"), installation_id=inst.id,
    )
    tv = await token_version.current_version(payload["sub"])
    if "tv" in payload and int(payload["tv"]) != tv:
        raise UnauthorizedException("Your session has ended. Please sign in again.")
    code = await mobile.create_exchange_code(sess, tv)
    return APIResponse(data=ExchangeCodeOut(
        code=code, expires_in=settings.mobile_exchange_code_ttl_seconds,
    ))


class ExchangeIn(BaseModel):
    code: str = Field(..., min_length=20, max_length=128)


def _app_origin() -> str:
    parts = urlsplit(settings.app_base_url)
    return f"{parts.scheme}://{parts.netloc}"


@router.post("/auth/app-session/exchange", status_code=204)
@limiter.limit("30/minute")
async def exchange_code(request: Request, body: ExchangeIn, db: AsyncSession = Depends(get_db)):
    """Called by the page inside the app's web view. JSON only and same
    origin only, so another site can't post a code here."""
    mobile.ensure_enabled()
    if request.headers.get("Origin") != _app_origin():
        raise ForbiddenException("Wrong origin")
    if request.headers.get("X-ClassUp-App") != "1":
        raise ForbiddenException("Not an app request")

    data = await mobile.consume_exchange_code(body.code)
    sess = await mobile.get_active_session(
        db, data["sid"], user_id=data["uid"], installation_id=data["iid"],
    )
    if await token_version.current_version(data["uid"]) != int(data["tv"]):
        raise UnauthorizedException("Your session has ended. Please sign in again.")
    with rls_bypass("app: load user for web view session"):
        user = await db.get(User, uuid.UUID(data["uid"]))
    if user is None or not user.is_active or user.deleted_at is not None:
        raise UnauthorizedException("Your session has ended. Please sign in again.")

    access = create_access_token(
        user_id=user.id, tenant_id=user.tenant_id, role=user.role, name=user.full_name,
        token_version=int(data["tv"]),
        extra_claims={"sid": sess.id, "iid": sess.installation_id},
    )
    response = Response(status_code=204)
    set_app_session_cookies(response, access)
    return response


# ---------------------------------------------------------------------------
# My devices
# ---------------------------------------------------------------------------


class DeviceSessionOut(BaseModel):
    sid: uuid.UUID
    platform: str
    app_version: str | None
    os_version: str | None
    signed_in_at: str
    last_active_at: str | None
    current: bool


async def _current_user(db: AsyncSession) -> User:
    from app.services.auth_service import get_auth_service

    uid = get_current_user_id_or_none()
    if uid is None:
        raise UnauthorizedException("Not authenticated")
    return await get_auth_service().get_current_user(db, uid)


def _current_sid(request: Request) -> str | None:
    from app.utils.auth_cookies import ACCESS_COOKIE

    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else None
    payload = decode_access_token(token or request.cookies.get(ACCESS_COOKIE) or "") or {}
    return payload.get("sid")


@router.get("/app/sessions", response_model=APIResponse[list[DeviceSessionOut]])
@require_authenticated()
async def my_devices(request: Request, db: AsyncSession = Depends(get_db)):
    mobile.ensure_enabled()
    user = await _current_user(db)
    current = _current_sid(request)
    rows = await mobile.list_sessions(db, user)
    return APIResponse(data=[
        DeviceSessionOut(
            sid=s.id, platform=i.platform, app_version=i.app_version, os_version=i.os_version,
            signed_in_at=s.created_at.isoformat(),
            last_active_at=s.last_refreshed_at.isoformat() if s.last_refreshed_at else None,
            current=str(s.id) == str(current),
        )
        for s, i in rows
    ])


@router.delete("/app/sessions/{sid}", response_model=APIResponse[None])
@require_authenticated()
async def sign_out_device(sid: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db)):
    mobile.ensure_enabled()
    user = await _current_user(db)
    owned = {str(s.id) for s, _ in await mobile.list_sessions(db, user)}
    if str(sid) not in owned:
        raise NotFoundException("Device not found")
    await mobile.revoke_session(db, sid, "signed_out_remotely")
    return APIResponse(message="Signed out on that device.")
