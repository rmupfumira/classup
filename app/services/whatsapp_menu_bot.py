"""Menu-driven WhatsApp bot — state machine dispatched by interactive-reply IDs.

Design choice: **no server-side session state.** The current position in
the menu is encoded in the ID of the button/list-row the user last tapped
— e.g. ``pick:balance:<child_id>`` means "user is answering the child
picker for the balance flow". This means we never touch Redis or a
sessions table for this bot; the state is fully in the message. When
Phase 2C adds AI mode we'll layer Redis on top for conversation memory,
but the menu bot doesn't need it.

Menu-ID vocabulary:

    menu:balance         Main menu → parent picked "Balance"
    menu:attendance      Main menu → parent picked "Attendance"
    menu:reports         Main menu → parent picked "Latest report"
    menu:teacher         Main menu → parent picked "Teacher contact"
    menu:announcements   Main menu → parent picked "Announcements"
    menu:contact         Main menu → "Contact the school" (whatsapp_contact_flow)
    menu:help            Main menu → parent picked "Help"
    menu:main            Special: send the main menu again (e.g. from Back)
    menu:next_due        Main menu → "Next payment due" (school fees)
    menu:arrangement     Main menu → "Payment arrangement" (school fees)
    menu:receipts        Main menu → "Receipts" (recent payments)

    pick:<flow>:<child>  Child picker → parent chose child for that flow
                          flow ∈ {balance, attendance, reports, teacher,
                          next_due, arrangement, receipts}
    receipt:<child>:<payment>
                         Receipts list → send that payment's receipt PDF

Anything else — plain text, unknown ID — resets to the main menu. This
"any input goes home" behaviour matches how most banking / utility
WhatsApp bots work and keeps stuck users unstuck.
"""

from __future__ import annotations

import logging
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ForbiddenException
from app.models import User
from app.services import whatsapp_bot_tools as tools
from app.services import whatsapp_school_switch as school_switch
from app.utils.tenant_context import _current_user_id, _current_user_role, _tenant_id

logger = logging.getLogger(__name__)

# The parent's schools on this number for the message being handled
# (``whatsapp_school_switch.SchoolSession``; set by
# ``whatsapp_bot.handle_inbound_message``). Every main menu of the turn
# reads it, so a parent with several schools always sees the school name
# and the "Switch school" row.
current_school: ContextVar[Any] = ContextVar("wa_current_school", default=None)


# ---------------------------------------------------------------------------
# Response types — thin discriminated union
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TextReply:
    body: str


@dataclass(frozen=True)
class ButtonReply:
    body: str
    buttons: list[dict[str, str]]  # {id, title}
    header: str | None = None
    footer: str | None = None


@dataclass(frozen=True)
class ListReply:
    body: str
    button_text: str
    sections: list[dict[str, Any]]  # {title, rows: [{id, title, description}]}
    header: str | None = None
    footer: str | None = None


@dataclass(frozen=True)
class DocumentReply:
    """Send a PDF/DOCX/XLSX as an actual WhatsApp attachment.

    The parent sees a document bubble they can tap-to-open in WhatsApp —
    no browser round-trip needed. This is core to the "WhatsApp is the
    primary UI" product positioning: reports/invoices are consumed IN
    the chat, not by clicking through to the web app.

    ``file_bytes`` is uploaded to Meta's Media API first; the caller
    (webhook dispatcher) handles that + the send. ``caption`` may
    accompany the doc — usually a short "here's Sarah's report".
    """
    file_bytes: bytes
    mime_type: str
    filename: str
    caption: str | None = None
    # v2 pipeline (WA_PIPELINE_V2): a render recipe (wa_bot.plan) instead
    # of bytes; the outbound dispatcher renders it at send time.
    recipe: Any = None


@dataclass(frozen=True)
class ImageReply:
    """Send a JPG/PNG as an actual WhatsApp image."""
    image_bytes: bytes
    mime_type: str
    caption: str | None = None
    # v2 pipeline: a ``photo`` recipe instead of bytes (see DocumentReply).
    recipe: Any = None


@dataclass(frozen=True)
class MultiReply:
    """Send multiple replies in sequence — e.g. a text intro + a PDF,
    or a caption + a batch of images. The dispatcher sends each in order.
    """
    parts: list[MenuResponse]


MenuResponse = (
    TextReply | ButtonReply | ListReply
    | DocumentReply | ImageReply | MultiReply
)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def handle_menu_message(
    db: AsyncSession,
    user: User,
    text: str,
    interactive_id: str | None,
) -> MenuResponse:
    """Route one inbound WhatsApp message to the right handler.

    Sets the user's tenant + role context so nested tool calls that rely
    on ``get_tenant_id()`` (billing, attendance, etc.) work correctly.
    Context is torn down at exit so the webhook worker session isn't
    contaminated across messages.
    """
    tenant_tok = _tenant_id.set(user.tenant_id) if user.tenant_id else None
    user_tok = _current_user_id.set(user.id)
    role_tok = _current_user_role.set(user.role)
    try:
        return await _dispatch(db, user, text, interactive_id)
    finally:
        _current_user_role.reset(role_tok)
        _current_user_id.reset(user_tok)
        if tenant_tok is not None:
            _tenant_id.reset(tenant_tok)


async def _dispatch(
    db: AsyncSession,
    user: User,
    text: str,
    interactive_id: str | None,
) -> MenuResponse:
    key = (interactive_id or "").strip()

    if not key:
        return await _main_menu(db, user)

    if key == "menu:main":
        return await _main_menu(db, user)

    if key == "menu:help":
        return _help()

    if key == school_switch.SWITCH_MENU_ID:
        # Only reaches the bot for a single-school parent (several schools
        # are handled by whatsapp_identity before the bot runs).
        return await _single_school(db, user)

    if key == "menu:announcements":
        return await _announcements(db, user)

    if key.startswith("menu:"):
        flow = key[len("menu:"):]
        if flow in CHILD_FLOWS:
            return await _choose_child(db, user, flow)

    if key.startswith(RECEIPT_PREFIX):
        parsed = parse_receipt_id(key)
        if parsed is None:
            return await _main_menu(db, user)
        return await _send_receipt(db, user, *parsed)

    if key.startswith("pick:"):
        # pick:<flow>:<child_uuid>
        parts = key.split(":", 2)
        if len(parts) == 3:
            _, flow, child_id_raw = parts
            try:
                child_id = uuid.UUID(child_id_raw)
            except ValueError:
                return await _main_menu(db, user)
            return await _answer_for_child(db, user, flow, child_id)

    # Unknown / stale button ID — send them home.
    return await _main_menu(db, user)


# Flows that need a child (picker → ``pick:<flow>:<child>``).
CHILD_FLOWS = ("balance", "attendance", "reports", "teacher",
               "next_due", "arrangement", "receipts")

# A receipts-list row: ``receipt:<child id>:<payment id>``.
RECEIPT_PREFIX = "receipt:"


def receipt_row_id(child_id: uuid.UUID, payment_id: uuid.UUID) -> str:
    return f"{RECEIPT_PREFIX}{child_id}:{payment_id}"


def parse_receipt_id(key: str) -> tuple[uuid.UUID, uuid.UUID] | None:
    parts = key[len(RECEIPT_PREFIX):].split(":")
    if len(parts) != 2:
        return None
    try:
        return uuid.UUID(parts[0]), uuid.UUID(parts[1])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Menus
# ---------------------------------------------------------------------------

async def _main_menu(db: AsyncSession, user: User) -> MenuResponse:
    return main_menu_reply(user.first_name, await _contact_available(db, user),
                           school=current_school.get())


async def _single_school(db: AsyncSession, user: User) -> MenuResponse:
    from app.models import Tenant

    tenant = await db.get(Tenant, user.tenant_id) if user.tenant_id else None
    return school_switch.single_school_reply(tenant.name if tenant else None)


def main_menu_reply(first_name: str, contact_available: bool, *,
                    school: school_switch.SchoolSession | None = None) -> MenuResponse:
    """The main menu (shared with the v2 MENU engine). ``school``: with
    several schools on the number the body names the current school (and
    confirms a switch made this turn) and the School section gets a
    "Switch school" row; WhatsApp allows 10 rows, so Help gives way when
    the list would be longer."""
    greeting = f"Hi {first_name}! 👋"
    school_line = school_switch.menu_school_line(school)
    body = "\n\n".join(
        [greeting, *([school_line] if school_line else []), "What would you like to check?"]
    )
    menu = ListReply(
        body=body,
        button_text="Open menu",
        header="ClassUp",
        footer="Reply with anything to see this menu again.",
        sections=[
            {
                "title": "Your child",
                "rows": [
                    {"id": "menu:attendance",  "title": "Attendance",     "description": "Last 7 days"},
                    {"id": "menu:reports",     "title": "Latest report",  "description": "Most recent finalised report"},
                    {"id": "menu:teacher",     "title": "Teacher contact","description": "Class teacher details"},
                ],
            },
            {
                "title": "School fees",
                "rows": [
                    {"id": "menu:balance",     "title": "Balance",        "description": "See outstanding invoices"},
                    {"id": "menu:next_due",    "title": "Next payment due", "description": "How much and by when"},
                    {"id": "menu:arrangement", "title": "Payment arrangement", "description": "Your instalments and how far you are"},
                    {"id": "menu:receipts",    "title": "Receipts",       "description": "Recent payments and receipt PDFs"},
                ],
            },
            {
                "title": "School",
                "rows": [
                    *([{"id": "menu:contact", "title": "✉️ Contact the school",
                         "description": "Message the head & class teacher"}]
                      if contact_available else []),
                    *([dict(school_switch.MENU_SWITCH_ROW)]
                      if school is not None and school.multi else []),
                    {"id": "menu:announcements", "title": "Announcements", "description": "Recent school news"},
                    {"id": "menu:help",          "title": "Help",          "description": "What this bot can do"},
                ],
            },
        ],
    )
    total = sum(len(s["rows"]) for s in menu.sections)
    if total > school_switch.LIST_ROWS_MAX:
        last = menu.sections[-1]
        rows = [r for r in last["rows"] if r["id"] != "menu:help"]
        menu = ListReply(body=menu.body, button_text=menu.button_text, header=menu.header,
                         footer=menu.footer,
                         sections=[*menu.sections[:-1], {**last, "rows": rows}])
    return menu


async def _contact_available(db: AsyncSession, user: User) -> bool:
    """Show "Contact the school" to parents of schools that have it on."""
    if user.role != "PARENT" or not user.tenant_id:
        return False
    from app.models import Tenant
    from app.services.contact_service import whatsapp_contact_enabled
    return whatsapp_contact_enabled(await db.get(Tenant, user.tenant_id))


def help_reply() -> MenuResponse:
    """The Help text (shared with the v2 MENU engine)."""
    return _help()


def _help() -> MenuResponse:
    from app.config import get_settings
    base_url = get_settings().app_base_url.rstrip("/")
    return TextReply(
        body=(
            "*School portal on WhatsApp — what I can do*\n\n"
            "• Check your child's *balance* and unpaid invoices\n"
            "• See when the *next payment* is due\n"
            "• Follow your *payment arrangement* (instalments)\n"
            "• Get *receipts* for payments as PDFs\n"
            "• Show recent *attendance*\n"
            "• Link you to the latest *report*\n"
            "• Show your child's *teacher* contact\n"
            "• List recent *school announcements*\n"
            "• *Contact the school* — message the office and class teacher\n\n"
            "Send *menu* (or any message) to see the options.\n"
            f"For anything else, log in at {base_url}\n\n"
            "Reply *STOP* to stop these messages, *START* to resume."
        )
    )


async def _choose_child(
    db: AsyncSession, user: User, flow: str
) -> MenuResponse:
    """After the parent picks a topic that needs a child, show a picker.

    If they only have one child, skip the picker and answer directly.
    """
    children = await tools.get_my_children(db, user.id)
    if not children:
        return TextReply(body=NO_CHILDREN_TEXT)
    if len(children) == 1:
        return await _answer_for_child(db, user, flow, children[0].id)
    return child_picker_reply(flow, [
        (f"pick:{flow}:{c.id}", c.first_name, c.class_name, c.teacher_name) for c in children
    ])


NO_CHILDREN_TEXT = (
    "You don't have any children linked to your ClassUp account "
    "yet. Please contact the school to have your child added."
)


def child_picker_reply(
    flow: str, children: list[tuple[str, str, str | None, str | None]],
) -> MenuResponse:
    """The child picker for ``flow``. ``children``: (row id, first name,
    class name, teacher name), in display order (shared with v2)."""
    prompt = {
        "balance":    "Whose balance would you like to see?",
        "attendance": "Whose attendance would you like to see?",
        "reports":    "Whose latest report would you like to see?",
        "teacher":    "Whose teacher would you like to contact?",
        "next_due":   "Whose next payment would you like to see?",
        "arrangement": "Whose payment arrangement would you like to see?",
        "receipts":   "Whose payments and receipts would you like to see?",
    }.get(flow, "Which child?")

    rows = [
        {
            "id": row_id,
            "title": first_name[:24],
            "description": (
                f"{class_name or 'No class'}"
                + (f" · {teacher_name}" if teacher_name else "")
            )[:72],
        }
        # WhatsApp caps at 10 rows per list. Schools with >10 kids at one
        # parent are unheard of but we clamp anyway.
        for row_id, first_name, class_name, teacher_name in children[:10]
    ]

    return ListReply(
        body=prompt,
        button_text="Pick child",
        sections=[{"title": "Your children", "rows": rows}],
        footer="Reply with anything to go back",
    )


# ---------------------------------------------------------------------------
# Per-flow answers
# ---------------------------------------------------------------------------

async def _answer_for_child(
    db: AsyncSession, user: User, flow: str, child_id: uuid.UUID
) -> MenuResponse:
    try:
        if flow == "balance":
            info = await tools.get_child_balance(db, user.id, child_id)
            return _format_balance(info)
        if flow == "attendance":
            info = await tools.get_child_attendance(db, user.id, child_id, days=7)
            return _format_attendance(info)
        if flow == "reports":
            info = await tools.get_child_latest_report(db, user.id, child_id)
            if info is None:
                from app.services.wa_bot import cards
                child_name = await _child_first_name(db, user.id, child_id)
                return TextReply(body=cards.no_report_card(child_name))
            return _format_report(info)
        if flow == "teacher":
            info = await tools.get_child_teacher(db, user.id, child_id)
            return _format_teacher(info)
        if flow == "next_due":
            from app.services.wa_bot import cards
            info = await tools.get_child_next_payment(db, user.id, child_id)
            return TextReply(body=cards.next_payment_card(info))
        if flow == "arrangement":
            from app.services.wa_bot import cards
            info = await tools.get_child_payment_arrangement(db, user.id, child_id)
            child_name = None
            if info is None:
                child_name = await _child_full_name(db, user.id, child_id)
            return TextReply(body=cards.arrangement_card(info, child_name))
        if flow == "receipts":
            info = await tools.get_child_receipts(db, user.id, child_id, limit=5)
            return receipts_reply(child_id, info.child_name, info.currency, info.payments)
    except ForbiddenException:
        # Someone tapped a stale menu button after being unlinked from the
        # child, or an ID from a different tenant. Silent fall-back to
        # main menu — don't leak the reason.
        logger.warning(
            "Parent %s tried to access child %s they don't own",
            user.id, child_id,
        )
        return await _main_menu(db, user)

    return await _main_menu(db, user)


async def _child_full_name(
    db: AsyncSession, parent_id: uuid.UUID, child_id: uuid.UUID
) -> str:
    from app.models import Student
    student = await db.get(Student, child_id)
    return f"{student.first_name} {student.last_name}".strip() if student else "your child"


def receipts_reply(child_id: uuid.UUID, child_name: str, currency: str, payments,
                   locale: str = "en") -> MenuResponse:
    """Recent payments (shared with the v2 MENU engine): the receipts
    card, plus one list row per payment that has a receipt. Reversed
    payments are listed in the text but get no row."""
    from app.services.wa_bot import cards

    body = cards.receipts_card(child_name, currency, payments, locale)
    rows = [
        {
            "id": receipt_row_id(child_id, p.payment_id),
            "title": f"{n}. {cards.fmt_date(p.date, locale)}"[:24],
            "description": f"{cards.money(currency, p.amount)} · {p.method}"[:72],
        }
        for n, p in enumerate(payments, start=1) if not p.reversed
    ][:10]
    if not rows:
        if payments:
            body = f"{body}\n\n{cards.t('back', locale)}"
        return TextReply(body=body)
    body = f"{body}\n\n{cards.t('receipts_pick', locale)}"
    return ListReply(
        body=body[:1024],
        button_text="Get a receipt",
        sections=[{"title": "Payments", "rows": rows}],
        footer="Reply with anything to go back",
    )


def receipt_unavailable_reply(reason: str, locale: str = "en") -> MenuResponse:
    """A receipt that can't be sent (shared with v2): reversed, or gone."""
    from app.services.wa_bot import cards

    key = "receipt_reversed" if reason == "reversed" else "receipt_missing"
    return TextReply(body=f"{cards.t(key, locale)}\n\n{cards.t('back', locale)}")


async def _send_receipt(
    db: AsyncSession, user: User, child_id: uuid.UUID, payment_id: uuid.UUID
) -> MenuResponse:
    from app.services.parent_fee_answers import ReceiptUnavailable

    try:
        doc = await tools.get_child_receipt_pdf(db, user.id, child_id, payment_id=payment_id)
    except ForbiddenException:
        logger.warning("Parent %s asked for a receipt of a child they don't own", user.id)
        return await _main_menu(db, user)
    except ReceiptUnavailable as exc:
        return receipt_unavailable_reply(exc.reason)
    return DocumentReply(file_bytes=doc.file_bytes, mime_type=doc.mime_type,
                         filename=doc.filename, caption=doc.caption)


async def _child_first_name(
    db: AsyncSession, parent_id: uuid.UUID, child_id: uuid.UUID
) -> str:
    """Fetch the child's first name for a friendlier empty-state message.

    Returns "your child" if lookup fails — never leaks a ForbiddenException
    here because we're only calling this when the parent has already been
    verified via the tool boundary a moment earlier.
    """
    from app.models import Student
    student = await db.get(Student, child_id)
    return student.first_name if student else "your child"


async def _announcements(db: AsyncSession, user: User) -> MenuResponse:
    from app.services.wa_bot import cards

    items = await tools.get_recent_announcements(db, user.id, limit=5)
    return TextReply(body=cards.announcements_card([
        cards.AnnouncementLine(title=a.title, body=a.body, is_pinned=a.is_pinned,
                               created_at=a.created_at, class_name=a.class_name)
        for a in items
    ]))


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _format_balance(info: tools.BalanceInfo) -> MenuResponse:
    from app.services.wa_bot import cards
    return TextReply(body=cards.balance_card(
        info.child_name, info.currency, info.total_outstanding,
        [cards.InvoiceLine(number=inv["number"], due_date=inv.get("due_date"),
                           balance=inv["balance"], status=inv["status"])
         for inv in info.unpaid_invoices],
    ))


def _format_attendance(info: tools.AttendanceSummary) -> MenuResponse:
    from app.services.wa_bot import cards
    return TextReply(body=cards.attendance_card(
        info.child_name, info.days_shown,
        [cards.AttendanceLine(date=r.date, status=r.status, check_in_time=r.check_in_time,
                              notes=r.notes)
         for r in info.records],
    ))


def _format_report(info: tools.ReportSummary) -> MenuResponse:
    from app.services.wa_bot import cards
    return TextReply(body=cards.report_card(info.child_name, info.report_date, info.url))


def _format_teacher(info: tools.TeacherInfo) -> MenuResponse:
    from app.config import get_settings
    from app.services.wa_bot import cards
    return TextReply(body=cards.teacher_card(
        info.child_name, info.teacher_name, info.class_name,
        get_settings().app_base_url.rstrip("/"),
    ))
