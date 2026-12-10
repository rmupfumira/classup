"""Pages that only matter inside the Android/iOS app."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.config import settings
from app.exceptions import NotFoundException
from app.templates_config import templates
from app.utils.tenant_context import get_current_language
from app.web._parent_context import safe_next_path

router = APIRouter()


@router.get("/app/renew", response_class=HTMLResponse)
async def renew_session(request: Request, next: str | None = None):
    """The app's web view lost its access cookie (expired or revoked).

    The page asks the native layer for a fresh one-time code, exchanges it
    and continues to ``next`` (same-site paths only). If that fails — or
    this isn't the app — it goes to the login page.
    """
    if not settings.mobile_app_enabled:
        raise NotFoundException("Not found")
    return templates.TemplateResponse(
        "mobile/renew.html",
        {
            "request": request,
            "next": safe_next_path(next),
            "current_language": get_current_language(),
        },
    )
