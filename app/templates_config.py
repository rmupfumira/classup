"""Shared Jinja2 templates configuration."""

from pathlib import Path

from starlette.templating import Jinja2Templates

from app.config import settings
from app.services.i18n_service import get_i18n_service
from app.utils.attendance_wording import in_school_text
from app.utils.static_assets import asset_url, tailwind_built

# Initialize templates
templates = Jinja2Templates(
    directory=str(Path(__file__).resolve().parent / "templates")
)

# Setup template globals
i18n = get_i18n_service()


def t(key: str, lang: str = "en", **kwargs) -> str:
    """Translation function for templates."""
    return i18n.t(key, lang, **kwargs)


# Add globals to templates
templates.env.globals["settings"] = settings
templates.env.globals["t"] = t
templates.env.globals["app_name"] = settings.app_name
templates.env.globals["asset_url"] = asset_url
templates.env.globals["tailwind_built"] = tailwind_built
templates.env.globals["in_school_text"] = in_school_text
# CSP nonce for inline <script> blocks: <script nonce="{{ csp_nonce() }}">
from app.middleware.csp import get_csp_nonce  # noqa: E402
templates.env.globals["csp_nonce"] = get_csp_nonce


def wa_verified(user) -> bool:
    """True when the user proved their WhatsApp number in the last 12
    months (read-only badge on admin parent views)."""
    from app.services.whatsapp_verification import is_verified_for
    return is_verified_for(user)


templates.env.globals["wa_verified"] = wa_verified
from app.models.absence_report import ABSENCE_REASON_LABELS, reason_label as _absence_reason_label  # noqa: E402
templates.env.globals["absence_reason_label"] = _absence_reason_label
templates.env.globals["ABSENCE_REASONS"] = list(ABSENCE_REASON_LABELS.items())


def school_languages(tenant) -> tuple[str, ...]:
    """Languages a school may pick (Afrikaans only for South African
    schools). Uses the school's saved country; ``None`` (super admin)
    falls back to South Africa, so both languages show."""
    from app.services.jurisdiction_service import resolve_jurisdiction
    return resolve_jurisdiction(tenant).languages


templates.env.globals["school_languages"] = school_languages

# School wording: {{ term('student') }} -> "learner" (or the school's own
# word, Settings -> Terminology). See app/services/terminology.py.
from jinja2 import pass_context  # noqa: E402

from app.services.terminology import jinja_term  # noqa: E402

templates.env.globals["term"] = pass_context(jinja_term)

# Payment methods in plain words (Cash, Bank transfer, EFT, ...): the one
# mapping the PDFs use too. Pages reach it through billing/_status.html.
from app.services.document_pdf import PAYMENT_METHOD_LABELS, payment_method_label  # noqa: E402

templates.env.globals["payment_method_label"] = payment_method_label
templates.env.globals["PAYMENT_METHOD_LABELS"] = PAYMENT_METHOD_LABELS
