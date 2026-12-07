"""School-editable fee messages (docs/school-finance/terminology.md §6).

Every fee email reads as if it came from the school office. A school can
rewrite the subject and body of each message in Settings → Messages to
parents; what it saves lives in
``tenant.settings["billing"]["message_templates"][key]`` as
``{"subject": ..., "body": ...}``. Anything not saved falls back to the
defaults below.

Placeholders are ``{{ name }}``. Only the names in ``VARIABLES`` are filled
in, by a plain regex replace: no Jinja, no ``str.format``, so text a
school types can never run code or reach other values. An unknown
placeholder is left exactly as written so the school can see the typo.

WhatsApp keeps the Meta-approved templates; these texts are for email
(and later in-app) only.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from markupsafe import Markup, escape

MAX_SUBJECT_LENGTH = 200
MAX_BODY_LENGTH = 4000

# Order shown on the settings page: (key, title, when it is sent).
TEMPLATE_KEYS: tuple[tuple[str, str, str], ...] = (
    ("invoice_issued", "Invoice issued", "Sent with the PDF when an invoice goes out."),
    ("payment_reminder", "Friendly reminder",
     "Sent before or on the due date while fees are still outstanding."),
    ("overdue_reminder", "Overdue reminder", "Sent after the due date has passed."),
    ("payment_received", "Payment received", "Sent with the receipt when a payment is recorded."),
    ("instalment_reminder", "Instalment reminder",
     "Payment arrangements: sent before or on an instalment's date while it is still unpaid."),
    ("instalment_overdue", "Instalment overdue",
     "Payment arrangements: sent after an instalment's date has passed and it is still unpaid."),
    ("payment_plan_agreed", "Payment arrangement agreed",
     "Payment arrangements: sent when an arrangement is set up, with every instalment's date and amount."),
    ("payment_plan_cancelled", "Payment arrangement ended",
     "Payment arrangements: sent when the school cancels an arrangement. Your reason is never included."),
    ("payment_plan_broken", "Payment arrangement missed",
     "Payment arrangements: sent when an instalment is not paid in time and the arrangement ends."),
)

# name -> what it is (shown on the settings page).
VARIABLES: dict[str, str] = {
    "guardian_name": "Parent or guardian's first name",
    "student_name": "Learner's full name",
    "school_name": "Your school's name",
    "invoice_number": "Invoice number, e.g. INV-2027-0001",
    "invoice_amount": "Total of the invoice",
    "outstanding_amount": "Amount still to pay",
    "amount_paid": "Amount of the payment just received",
    "due_date": "Date payment is due",
    "billing_period": "Period the invoice covers",
    "payment_link": "Link to view the invoice and how to pay",
    "school_phone": "School office phone number",
    "school_email": "School office email address",
    "instalment_number": "Which instalment, e.g. 2 of 4 (payment arrangements)",
    "instalment_amount": "Amount of the instalment (payment arrangements)",
    "arrangement_total": "Total agreed in the payment arrangement",
    "instalments_summary": "How it is paid, e.g. 4 monthly instalments (payment arrangements)",
    "first_instalment_amount": "Amount of the first instalment (payment arrangements)",
    "first_instalment_date": "Date of the first instalment (payment arrangements)",
}

# Values used for the settings-page preview.
SAMPLE_VALUES: dict[str, str] = {
    "guardian_name": "Thandi",
    "student_name": "Sipho Dlamini",
    "school_name": "Sunrise Primary School",
    "invoice_number": "INV-2027-0042",
    "invoice_amount": "R 4,500.00",
    "outstanding_amount": "R 2,000.00",
    "amount_paid": "R 2,500.00",
    "due_date": "31 Jan 2027",
    "billing_period": "1 Jan 2027 to 31 Mar 2027",
    "payment_link": "https://app.classup.co.za/billing",
    "school_phone": "011 555 0123",
    "school_email": "office@sunrise.example",
    "instalment_number": "2 of 4",
    "instalment_amount": "R 1,125.00",
    "arrangement_total": "R 4,500.00",
    "instalments_summary": "4 monthly instalments",
    "first_instalment_amount": "R 1,125.00",
    "first_instalment_date": "15 Jan 2027",
}

DEFAULT_TEMPLATES: dict[str, dict[str, str]] = {
    "invoice_issued": {
        "subject": "School fee invoice {{invoice_number}} for {{student_name}}",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "Please find attached the school fee invoice for {{student_name}} for "
            "{{billing_period}}. The amount payable is {{invoice_amount}}, with payment "
            "due on {{due_date}}.\n\n"
            "You can view your invoice and how to pay using the link below.\n\n"
            "Thank you.\n"
            "{{school_name}} Administration"
        ),
    },
    "payment_reminder": {
        "subject": "Friendly reminder: school fees for {{student_name}} due {{due_date}}",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "This is a friendly reminder that the school fees for {{student_name}} are due "
            "on {{due_date}}. The outstanding amount is {{outstanding_amount}}.\n\n"
            "If you have already made payment, kindly disregard this reminder. Thank you "
            "for your continued support.\n"
            "{{school_name}} Administration"
        ),
    },
    "overdue_reminder": {
        "subject": "School fees outstanding for {{student_name}}",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "Our records indicate that the school fees for {{student_name}} remain "
            "outstanding. The current outstanding balance is {{outstanding_amount}}.\n\n"
            "We kindly request that you arrange payment or contact the school office "
            "should you need assistance with a payment arrangement.\n\n"
            "Thank you for your attention.\n"
            "{{school_name}} Administration"
        ),
    },
    "payment_received": {
        "subject": "Payment received for {{student_name}}",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "Thank you. We have received your payment of {{amount_paid}} for "
            "{{student_name}} against invoice {{invoice_number}}. The outstanding amount "
            "is now {{outstanding_amount}}.\n\n"
            "Your receipt is attached for your records.\n\n"
            "Thank you for your continued support.\n"
            "{{school_name}} Administration"
        ),
    },
    "instalment_reminder": {
        "subject": "Instalment {{instalment_number}} for {{student_name}} due {{due_date}}",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "This is a friendly reminder that instalment {{instalment_number}} of the payment "
            "arrangement for {{student_name}} is due on {{due_date}}. The amount still to pay "
            "on this instalment is {{outstanding_amount}}.\n\n"
            "If you have already made payment, kindly disregard this reminder. Thank you for "
            "keeping to the arrangement.\n"
            "{{school_name}} Administration"
        ),
    },
    "instalment_overdue": {
        "subject": "Instalment {{instalment_number}} for {{student_name}} is overdue",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "Our records indicate that instalment {{instalment_number}} of the payment "
            "arrangement for {{student_name}}, due on {{due_date}}, has not been paid in full. "
            "The amount still to pay on this instalment is {{outstanding_amount}}.\n\n"
            "We kindly request that you make this payment, or contact the school office if "
            "your circumstances have changed so that we can discuss the arrangement.\n\n"
            "Thank you for your attention.\n"
            "{{school_name}} Administration"
        ),
    },
    "payment_plan_agreed": {
        "subject": "Payment arrangement for {{student_name}}",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "Thank you for agreeing a payment arrangement with us for the school fees of "
            "{{student_name}}. The total of {{arrangement_total}} will be paid in "
            "{{instalments_summary}}. The first instalment of {{first_instalment_amount}} is due "
            "on {{first_instalment_date}}.\n\n"
            "The date and amount of every instalment are listed below. Please pay each "
            "instalment by its date; as long as you do, no other payment is needed for the "
            "invoices this arrangement covers.\n\n"
            "Please contact the school office if your circumstances change.\n\n"
            "Thank you for your continued support.\n"
            "{{school_name}} Administration"
        ),
    },
    "payment_plan_cancelled": {
        "subject": "Payment arrangement for {{student_name}} has ended",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "Please note that the payment arrangement for the school fees of {{student_name}} "
            "has ended. The invoices are now due as normal again. The amount still outstanding "
            "is {{outstanding_amount}}.\n\n"
            "Please contact the school office if you have any questions.\n\n"
            "Thank you.\n"
            "{{school_name}} Administration"
        ),
    },
    "payment_plan_broken": {
        "subject": "Payment arrangement for {{student_name}} has ended",
        "body": (
            "Dear {{guardian_name}},\n\n"
            "Our records indicate that an instalment of the payment arrangement for "
            "{{student_name}} was not paid in time, so the arrangement has ended. The invoices "
            "are now due as normal again. The amount still outstanding is "
            "{{outstanding_amount}}.\n\n"
            "If you have recently made a payment, thank you; it will be counted towards the "
            "invoices. Please contact the school office so that we can discuss the fees, "
            "especially if your circumstances have changed.\n\n"
            "Thank you for your attention.\n"
            "{{school_name}} Administration"
        ),
    },
}

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def saved_templates(tenant: Any | None) -> dict[str, dict[str, str]]:
    """The school's saved overrides (may be empty or partial)."""
    if tenant is None:
        return {}
    settings = getattr(tenant, "settings", None) or {}
    billing = settings.get("billing") if isinstance(settings, dict) else None
    saved = (billing or {}).get("message_templates") if isinstance(billing, dict) else None
    return saved if isinstance(saved, dict) else {}


def template_for(tenant: Any | None, key: str) -> dict[str, str]:
    """``{"subject", "body", "customised"}`` for one message: the school's
    text where it saved some, the default otherwise (per field)."""
    if key not in DEFAULT_TEMPLATES:
        raise KeyError(key)
    default = DEFAULT_TEMPLATES[key]
    saved = saved_templates(tenant).get(key) or {}
    out = {}
    customised = False
    for field in ("subject", "body"):
        value = saved.get(field) if isinstance(saved, dict) else None
        if isinstance(value, str) and value.strip():
            out[field] = value
            customised = customised or value != default[field]
        else:
            out[field] = default[field]
    out["customised"] = customised
    return out


def fill(text: str, variables: dict[str, Any]) -> str:
    """Replace known ``{{ name }}`` placeholders; leave anything else."""
    def _swap(m: re.Match) -> str:
        name = m.group(1)
        if name not in VARIABLES or name not in variables:
            return m.group(0)
        value = variables[name]
        return "" if value is None else str(value)
    return _PLACEHOLDER.sub(_swap, text)


def render(tenant: Any | None, key: str, variables: dict[str, Any]) -> tuple[str, str]:
    """(subject, body) as plain text, ready to send."""
    tpl = template_for(tenant, key)
    subject = " ".join(fill(tpl["subject"], variables).split())  # one line
    return subject, fill(tpl["body"], variables)


def body_html(body: str) -> Markup:
    """Plain-text body -> safe HTML paragraphs. Everything (the school's
    own text and every value) is escaped first; blank lines split
    paragraphs, single newlines become ``<br>``."""
    paragraphs = [p.strip("\n") for p in re.split(r"\n\s*\n", body.replace("\r\n", "\n"))]
    parts = []
    for p in paragraphs:
        if not p.strip():
            continue
        lines = [str(escape(line)) for line in p.split("\n")]
        parts.append(
            '<p style="margin: 0 0 16px 0; font-size: 16px; color: #162f57; line-height: 1.6;">'
            + "<br>".join(lines) + "</p>"
        )
    return Markup("\n".join(parts))


def render_html(tenant: Any | None, key: str, variables: dict[str, Any]) -> tuple[str, Markup]:
    """(subject, escaped HTML body) for an email."""
    subject, body = render(tenant, key, variables)
    return subject, body_html(body)


def validate(subject: str, body: str) -> list[str]:
    """Problems with a school's text (empty list = fine)."""
    errors = []
    if not (subject or "").strip():
        errors.append("Subject can't be empty.")
    elif len(subject) > MAX_SUBJECT_LENGTH:
        errors.append(f"Subject must be {MAX_SUBJECT_LENGTH} characters or fewer.")
    if not (body or "").strip():
        errors.append("Message can't be empty.")
    elif len(body) > MAX_BODY_LENGTH:
        errors.append(f"Message must be {MAX_BODY_LENGTH} characters or fewer.")
    return errors


def unknown_placeholders(text: str) -> list[str]:
    """Placeholder names a school typed that we don't fill in."""
    return sorted({m.group(1) for m in _PLACEHOLDER.finditer(text or "")
                   if m.group(1) not in VARIABLES})


def billing_period_text(invoice: Any) -> str:
    """"1 Jan 2027 to 31 Mar 2027" from an invoice's period, or its due
    month when it has no period."""
    start = getattr(invoice, "billing_period_start", None)
    end = getattr(invoice, "billing_period_end", None)

    def _d(d: date) -> str:
        return f"{d.day} {d.strftime('%b %Y')}"

    if start and end:
        return f"{_d(start)} to {_d(end)}"
    if start:
        return f"the period from {_d(start)}"
    due = getattr(invoice, "due_date", None)
    return due.strftime("%B %Y") if due else "the current period"


def school_variables(tenant: Any | None, tenant_name: str | None = None) -> dict[str, str]:
    """school_name / school_phone / school_email from the school record."""
    return {
        "school_name": (getattr(tenant, "name", None) or tenant_name or ""),
        "school_phone": getattr(tenant, "phone", None) or "",
        "school_email": getattr(tenant, "email", None) or "",
    }
