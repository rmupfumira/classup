"""Deterministic cards (design §10.2).

Generalised from the MENU bot's ``_format_balance`` / ``_format_attendance``
/ ``_format_report`` / ``_format_teacher`` and announcement list. The MENU
bot (legacy and v2) and the AI composer render the same card for the same
data, so the parent sees identical wording whichever mode answers.

Cards take typed values straight from the capability results (the same
values the turn's facts are built from) and never from model output.

English output is byte-for-byte what the MENU bot sent before this
module existed (pinned by tests). ``af`` has Afrikaans labels; any other
locale gets English.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Final

SUPPORTED_LOCALES: Final = ("en", "af")


def norm_locale(locale: str | None) -> str:
    loc = (locale or "en").split("-")[0].split("_")[0].lower()
    return loc if loc in SUPPORTED_LOCALES else "en"


_TEXT: Final[dict[str, dict[str, str]]] = {
    "back": {"en": "Reply *menu* to go back.", "af": "Antwoord *menu* om terug te gaan."},
    "paid_up": {
        "en": "✅ *{child}* is fully paid up — nothing outstanding.",
        "af": "✅ *{child}* se rekening is ten volle betaal — niks uitstaande nie.",
    },
    "in_credit_card": {
        "en": "✅ *{child}* is {amount} in credit — nothing to pay.",
        "af": "✅ *{child}* is {amount} in krediet — niks om te betaal nie.",
    },
    "in_credit": {"en": "{amount} in credit", "af": "{amount} in krediet"},
    "no_fees": {
        "en": "No fees have been billed for *{child}* yet.",
        "af": "Geen fooie is nog vir *{child}* gehef nie.",
    },
    "family_title": {"en": "*Fees — all your children*", "af": "*Fooie — al jou kinders*"},
    "family_paid_up": {"en": "paid up", "af": "ten volle betaal"},
    "family_no_fees": {"en": "no fees billed yet", "af": "nog geen fooie gehef nie"},
    "family_to_pay": {"en": "Total to pay: *{amount}*", "af": "Totaal om te betaal: *{amount}*"},
    "family_net": {"en": "After credits: *{amount}*", "af": "Na krediete: *{amount}*"},
    "family_nothing": {
        "en": "✅ Nothing outstanding for any of your children.",
        "af": "✅ Niks uitstaande vir enige van jou kinders nie.",
    },
    "family_none": {
        "en": "No fees have been billed for your children yet.",
        "af": "Geen fooie is nog vir jou kinders gehef nie.",
    },
    "balance_title": {"en": "*{child} — balance*", "af": "*{child} — saldo*"},
    "outstanding": {"en": "Total outstanding: *{amount}*", "af": "Totaal uitstaande: *{amount}*"},
    "no_due": {"en": "no due date", "af": "geen vervaldatum"},
    "due": {"en": "due {due}", "af": "betaalbaar {due}"},
    "overdue": {"en": "  ⚠️ *overdue*", "af": "  ⚠️ *agterstallig*"},
    "more": {"en": "…and {n} more.", "af": "…en nog {n}."},
    "no_attendance": {
        "en": "No attendance records for *{child}* in the last {days} days.",
        "af": "Geen bywoningsrekords vir *{child}* in die afgelope {days} dae nie.",
    },
    "attendance_title": {"en": "*{child} — last {days} days*", "af": "*{child} — afgelope {days} dae*"},
    "checked_in": {"en": "in", "af": "in"},
    "report_title": {"en": "📄 *Latest report for {child}*", "af": "📄 *Nuutste verslag vir {child}*"},
    "report_for": {"en": "For: {when}", "af": "Vir: {when}"},
    "report_view": {"en": "View it here:", "af": "Kyk hier:"},
    "no_report": {
        "en": "There aren't any finalised reports for {child} yet.",
        "af": "Daar is nog geen gefinaliseerde verslae vir {child} nie.",
    },
    "no_class": {
        "en": "*{child}* isn't assigned to a class yet. Please contact the school for details.",
        "af": "*{child}* is nog nie in 'n klas geplaas nie. Kontak asseblief die skool.",
    },
    "no_teacher": {
        "en": "*{child}* is in *{klass}*, but no teacher has been assigned yet.",
        "af": "*{child}* is in *{klass}*, maar daar is nog nie 'n onderwyser toegeken nie.",
    },
    "teacher_title": {"en": "👩‍🏫 *{child}'s teacher*", "af": "👩‍🏫 *{child} se onderwyser*"},
    "class_label": {"en": "Class: {klass}", "af": "Klas: {klass}"},
    "unassigned": {"en": "(unassigned)", "af": "(nie toegeken nie)"},
    "teacher_message": {
        "en": "To message the teacher directly, log in at {url} and open Messages.",
        "af": "Om die onderwyser direk te kontak, meld aan by {url} en maak Boodskappe oop.",
    },
    "announcements_title": {"en": "*Recent announcements*", "af": "*Onlangse aankondigings*"},
    "school_wide": {"en": "school-wide", "af": "hele skool"},
    "no_announcements": {
        "en": "No recent announcements from the school.",
        "af": "Geen onlangse aankondigings van die skool nie.",
    },
    "events_title": {"en": "*Upcoming school events*", "af": "*Komende skoolgeleenthede*"},
    "no_events": {
        "en": "There are no upcoming school events.",
        "af": "Daar is geen komende skoolgeleenthede nie.",
    },
    "rsvp": {"en": "RSVP requested", "af": "Antwoord asseblief"},
    "payments_title": {"en": "*{child} — payments*", "af": "*{child} — betalings*"},
    "no_payments": {
        "en": "No payments are recorded for *{child}* yet.",
        "af": "Geen betalings is al vir *{child}* aangeteken nie.",
    },
    "balance_now": {"en": "Balance now: *{amount}*", "af": "Saldo nou: *{amount}*"},
    "info_title": {"en": "*{school}*", "af": "*{school}*"},
    "phone": {"en": "Phone: {v}", "af": "Telefoon: {v}"},
    "email": {"en": "Email: {v}", "af": "E-pos: {v}"},
    "address": {"en": "Address: {v}", "af": "Adres: {v}"},
    "hours": {"en": "Office hours: {v}", "af": "Kantoorure: {v}"},
    "emergency": {"en": "Emergency: {v}", "af": "Noodgeval: {v}"},
    # Phase 8: next payment due, payment arrangement, receipts.
    "next_title": {"en": "*{child} — next payment*", "af": "*{child} — volgende betaling*"},
    "next_overdue": {
        "en": "⚠️ Overdue: *{amount}* (since {since})",
        "af": "⚠️ Agterstallig: *{amount}* (sedert {since})",
    },
    "next_due": {
        "en": "Next payment due: *{amount}* on {due}",
        "af": "Volgende betaling: *{amount}* op {due}",
    },
    "next_nothing_more": {
        "en": "Nothing else is due after that yet.",
        "af": "Niks anders is daarna nog betaalbaar nie.",
    },
    "next_nothing": {
        "en": "✅ Nothing is due for *{child}* right now.",
        "af": "✅ Niks is nou vir *{child}* betaalbaar nie.",
    },
    "next_invoice": {"en": "Invoice {label}", "af": "Faktuur {label}"},
    "next_instalment": {
        "en": "Instalment {label} of {of} (payment arrangement)",
        "af": "Paaiement {label} van {of} (betalingsreëling)",
    },
    "next_credit": {
        "en": "Account in credit: {amount}. It goes towards the next invoice.",
        "af": "Rekening in krediet: {amount}. Dit gaan na die volgende faktuur.",
    },
    "plan_title": {"en": "*{child} — payment arrangement*",
                   "af": "*{child} — betalingsreëling*"},
    "plan_none": {
        "en": ("There is no payment arrangement for *{child}*. If you would like to pay in "
               "instalments, please contact the school office."),
        "af": ("Daar is geen betalingsreëling vir *{child}* nie. As jy in paaiemente wil "
               "betaal, kontak asseblief die skoolkantoor."),
    },
    "plan_agreed": {
        "en": "Agreed: {total} in {count} instalments ({frequency}), from {start}",
        "af": "Ooreengekom: {total} in {count} paaiemente ({frequency}), vanaf {start}",
    },
    "plan_agreed_one": {
        "en": "Agreed: {total} in one payment on {start}",
        "af": "Ooreengekom: {total} in een betaling op {start}",
    },
    "plan_paid": {
        "en": "Paid so far: {paid} · Still to pay: {remaining}",
        "af": "Reeds betaal: {paid} · Nog om te betaal: {remaining}",
    },
    "plan_next": {
        "en": "Next instalment: *{amount}* due {due}",
        "af": "Volgende paaiement: *{amount}* betaalbaar {due}",
    },
    "plan_late": {
        "en": "⚠️ Instalment {n} ({amount}) was due {due} and is still unpaid.",
        "af": "⚠️ Paaiement {n} ({amount}) was betaalbaar {due} en is nog nie betaal nie.",
    },
    "plan_status": {"en": "Status: {words}", "af": "Status: {words}"},
    "plan_ACTIVE": {"en": "On track", "af": "Op koers"},
    "plan_ACTIVE_LATE": {
        "en": "An instalment is late. Please pay it as soon as you can.",
        "af": "'n Paaiement is laat. Betaal dit asseblief so gou as moontlik.",
    },
    "plan_BROKEN": {
        "en": "An instalment was missed. Please contact the school office.",
        "af": "'n Paaiement is gemis. Kontak asseblief die skoolkantoor.",
    },
    "plan_COMPLETED": {
        "en": "Completed: nothing more to pay. Thank you.",
        "af": "Voltooi: niks meer om te betaal nie. Dankie.",
    },
    "plan_CANCELLED": {
        "en": "Ended. The invoices are payable as normal.",
        "af": "Beëindig. Die fakture is soos gewoonlik betaalbaar.",
    },
    "plan_instalments": {"en": "Instalments:", "af": "Paaiemente:"},
    "inst_PAID": {"en": "paid", "af": "betaal"},
    "inst_SETTLED": {"en": "nothing more to pay", "af": "niks meer om te betaal nie"},
    "inst_PART_PAID": {"en": "part-paid, {amount} still to pay",
                       "af": "gedeeltelik betaal, {amount} nog om te betaal"},
    "inst_OVERDUE": {"en": "overdue, {amount} still to pay",
                     "af": "agterstallig, {amount} nog om te betaal"},
    "inst_DUE_TODAY": {"en": "due today", "af": "vandag betaalbaar"},
    "inst_UPCOMING": {"en": "to pay", "af": "om te betaal"},
    "receipts_title": {"en": "*{child} — payments and receipts*",
                       "af": "*{child} — betalings en kwitansies*"},
    "receipts_reversed": {"en": "reversed, no receipt", "af": "teruggedraai, geen kwitansie"},
    "receipts_pick": {
        "en": "Choose a payment to get its receipt as a PDF.",
        "af": "Kies 'n betaling om die kwitansie as 'n PDF te kry.",
    },
    "receipt_caption": {
        "en": "Receipt for {child}: {amount} paid on {when}",
        "af": "Kwitansie vir {child}: {amount} betaal op {when}",
    },
    "receipt_reversed": {
        "en": ("That payment was reversed, so it no longer counts towards the school fees and "
               "there is no receipt for it."),
        "af": ("Daardie betaling is teruggedraai, so dit tel nie meer vir die skoolfooie nie en "
               "daar is geen kwitansie daarvoor nie."),
    },
    "receipt_missing": {
        "en": "I couldn't find that payment. Please choose it again from the list.",
        "af": "Ek kon nie daardie betaling vind nie. Kies dit asseblief weer uit die lys.",
    },
}

_STATUS: Final[dict[str, dict[str, str]]] = {
    "PRESENT": {"en": "Present", "af": "Teenwoordig"},
    "LATE": {"en": "Late", "af": "Laat"},
    "ABSENT": {"en": "Absent", "af": "Afwesig"},
    "EXCUSED": {"en": "Excused", "af": "Verskoon"},
    "SENT": {"en": "Sent", "af": "Gestuur"},
    "PARTIALLY_PAID": {"en": "Partially paid", "af": "Gedeeltelik betaal"},
    "PAID": {"en": "Paid", "af": "Betaal"},
    "OVERDUE": {"en": "Overdue", "af": "Agterstallig"},
}

_AF_MONTHS: Final = ("Jan", "Feb", "Mrt", "Apr", "Mei", "Jun", "Jul", "Aug", "Sep", "Okt",
                     "Nov", "Des")
_AF_MONTHS_LONG: Final = ("Januarie", "Februarie", "Maart", "April", "Mei", "Junie", "Julie",
                          "Augustus", "September", "Oktober", "November", "Desember")
_AF_DAYS: Final = ("Ma", "Di", "Wo", "Do", "Vr", "Sa", "So")
_AF_DAYS_LONG: Final = ("Maandag", "Dinsdag", "Woensdag", "Donderdag", "Vrydag", "Saterdag",
                        "Sondag")

ATTENDANCE_ICONS: Final = {"PRESENT": "✅", "LATE": "⏰", "ABSENT": "❌", "EXCUSED": "📝"}


def t(key: str, locale: str, **kw) -> str:
    return _TEXT[key][norm_locale(locale)].format(**kw)


def status_label(status: str, locale: str) -> str:
    """Translated label for a service status (attendance / invoice)."""
    labels = _STATUS.get(str(status).upper())
    if labels is None:
        return str(status).replace("_", " ").title()
    return labels[norm_locale(locale)]


def money(currency: str, amount: Decimal) -> str:
    return f"{currency} {amount:,.2f}"


def balance_money(currency: str, amount: Decimal, locale: str = "en") -> str:
    """A family's balance: "ZAR 1,234.00" when owed, "ZAR 500.00 in
    credit" below zero, never a minus sign (the portal's wording)."""
    amount = Decimal(amount)
    if amount < 0:
        return t("in_credit", locale, amount=money(currency, -amount))
    return money(currency, amount)


def fmt_date(value: date, locale: str, style: str = "short") -> str:
    """``short``: 05 Mar 2026; ``day``: Thu 05 Mar; ``long``: Thursday 05
    March 2026; ``daymonth``: 05 Mar."""
    loc = norm_locale(locale)
    if loc == "af":
        m, ml = _AF_MONTHS[value.month - 1], _AF_MONTHS_LONG[value.month - 1]
        d, dl = _AF_DAYS[value.weekday()], _AF_DAYS_LONG[value.weekday()]
        return {
            "short": f"{value.day:02d} {m} {value.year}",
            "day": f"{d} {value.day:02d} {m}",
            "long": f"{dl} {value.day:02d} {ml} {value.year}",
            "daymonth": f"{value.day:02d} {m}",
        }[style]
    return value.strftime({
        "short": "%d %b %Y", "day": "%a %d %b", "long": "%A %d %B %Y", "daymonth": "%d %b",
    }[style])


# ---------------------------------------------------------------------------
# Card data
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class InvoiceLine:
    number: str
    due_date: date | None
    balance: Decimal
    status: str


@dataclass(frozen=True, slots=True)
class AttendanceLine:
    date: date
    status: str
    check_in_time: datetime | None
    # Register notes are staff-only (Q-N05); the capabilities never pass
    # them. Kept so the legacy formatter renders exactly as before.
    notes: str | None = None


@dataclass(frozen=True, slots=True)
class AnnouncementLine:
    title: str
    body: str
    is_pinned: bool
    created_at: datetime
    class_name: str | None


@dataclass(frozen=True, slots=True)
class EventLine:
    title: str
    starts_at: datetime        # in the school's timezone
    location: str | None
    rsvp_required: bool


@dataclass(frozen=True, slots=True)
class PaymentLine:
    date: date
    amount: Decimal
    method: str
    reference: str | None


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class FamilyLine:
    child_name: str
    balance: Decimal
    has_activity: bool


def balance_card(child_name: str, currency: str, total_outstanding: Decimal,
                 invoices: Sequence[InvoiceLine], locale: str = "en", *,
                 has_activity: bool = True) -> str:
    if not has_activity:
        return f"{t('no_fees', locale, child=child_name)}\n\n{t('back', locale)}"
    if total_outstanding < Decimal("0"):
        amount = money(currency, -total_outstanding)
        return (f"{t('in_credit_card', locale, child=child_name, amount=amount)}\n\n"
                f"{t('back', locale)}")
    if total_outstanding == Decimal("0"):
        return f"{t('paid_up', locale, child=child_name)}\n\n{t('back', locale)}"
    lines = [
        t("balance_title", locale, child=child_name),
        t("outstanding", locale, amount=money(currency, total_outstanding)),
        "",
    ]
    for inv in invoices[:5]:
        due = fmt_date(inv.due_date, locale) if inv.due_date else t("no_due", locale)
        overdue = t("overdue", locale) if inv.status == "OVERDUE" else ""
        lines.append(
            f"• *{inv.number}* — {money(currency, inv.balance)}  "
            f"_({t('due', locale, due=due)}){overdue}_"
        )
    if len(invoices) > 5:
        lines.append(t("more", locale, n=len(invoices) - 5))
    lines.append("")
    lines.append(t("back", locale))
    return "\n".join(lines)


def attendance_card(child_name: str, days_shown: int, records: Sequence[AttendanceLine],
                    locale: str = "en") -> str:
    if not records:
        return (f"{t('no_attendance', locale, child=child_name, days=days_shown)}\n\n"
                f"{t('back', locale)}")
    lines = [t("attendance_title", locale, child=child_name, days=days_shown), ""]
    # Most recent first, as the service returns them.
    for r in records:
        icon = ATTENDANCE_ICONS.get(r.status, "•")
        line = (f"{icon} {fmt_date(r.date, locale, 'day')} — "
                f"*{status_label(r.status, locale)}*")
        if r.check_in_time:
            line += f"  _(in {r.check_in_time.strftime('%H:%M')})_"
        lines.append(line)
        if r.notes:
            note = r.notes.strip().replace("\n", " ")[:120]
            lines.append(f"   _{note}_")
    lines.append("")
    lines.append(t("back", locale))
    return "\n".join(lines)


def report_card(child_name: str, report_date: date, url: str, locale: str = "en") -> str:
    when = fmt_date(report_date, locale, "long")
    return (
        f"{t('report_title', locale, child=child_name)}\n"
        f"{t('report_for', locale, when=when)}\n\n"
        f"{t('report_view', locale)}\n{url}\n\n"
        f"{t('back', locale)}"
    )


def no_report_card(child_first_name: str, locale: str = "en") -> str:
    return f"{t('no_report', locale, child=child_first_name)} {t('back', locale)}"


def teacher_card(child_name: str, teacher_name: str | None, class_name: str | None,
                 base_url: str, locale: str = "en") -> str:
    if teacher_name is None and class_name is None:
        return f"{t('no_class', locale, child=child_name)}\n\n{t('back', locale)}"
    if teacher_name is None:
        return f"{t('no_teacher', locale, child=child_name, klass=class_name)}\n\n{t('back', locale)}"
    return (
        f"{t('teacher_title', locale, child=child_name)}\n"
        f"*{teacher_name}*\n"
        f"{t('class_label', locale, klass=class_name or t('unassigned', locale))}\n\n"
        f"{t('teacher_message', locale, url=base_url)}\n\n"
        f"{t('back', locale)}"
    )


def announcements_card(items: Sequence[AnnouncementLine], locale: str = "en") -> str:
    if not items:
        return f"{t('no_announcements', locale)} {t('back', locale)}"
    lines = [t("announcements_title", locale) + "\n"]
    for a in items:
        prefix = "📌 " if a.is_pinned else "• "
        scope = f" · {a.class_name}" if a.class_name else f" · {t('school_wide', locale)}"
        lines.append(f"{prefix}*{a.title}*  _{fmt_date(a.created_at, locale, 'daymonth')}{scope}_")
        # Keep it terse for a WhatsApp reply — first 240 chars of body.
        snippet = (a.body or "").strip().replace("\n", " ")
        if snippet:
            lines.append(snippet[:240] + ("…" if len(snippet) > 240 else ""))
        lines.append("")
    lines.append(t("back", locale))
    return "\n".join(lines)


def events_card(events: Sequence[EventLine], locale: str = "en") -> str:
    if not events:
        return t("no_events", locale)
    lines = [t("events_title", locale), ""]
    for e in events[:10]:
        when = f"{fmt_date(e.starts_at, locale, 'day')} {e.starts_at.strftime('%H:%M')}"
        line = f"• *{e.title}* — {when}"
        if e.location:
            line += f" · {e.location}"
        if e.rsvp_required:
            line += f"  _({t('rsvp', locale)})_"
        lines.append(line)
    return "\n".join(lines)


def payment_history_card(child_name: str, currency: str, payments: Sequence[PaymentLine],
                         balance: Decimal, locale: str = "en") -> str:
    if not payments:
        return t("no_payments", locale, child=child_name)
    lines = [t("payments_title", locale, child=child_name), ""]
    for p in payments[:10]:
        ref = f" ({p.reference})" if p.reference else ""
        lines.append(f"• {fmt_date(p.date, locale)} — {money(currency, p.amount)} · "
                     f"{p.method.replace('_', ' ').title()}{ref}")
    lines.append("")
    lines.append(t("balance_now", locale, amount=balance_money(currency, balance, locale)))
    return "\n".join(lines)


def family_balance_card(currency: str, children: Sequence[FamilyLine], total_to_pay: Decimal,
                        net_balance: Decimal, locale: str = "en") -> str:
    """Every child's balance plus the family figures, all computed by
    ``billing_service.get_family_balance`` (this only formats them)."""
    if not any(c.has_activity for c in children):
        return f"{t('family_none', locale)}\n\n{t('back', locale)}"
    lines = [t("family_title", locale), ""]
    for c in children:
        if not c.has_activity:
            value = t("family_no_fees", locale)
        elif c.balance == 0:
            value = t("family_paid_up", locale)
        else:
            value = balance_money(currency, c.balance, locale)
        lines.append(f"• {c.child_name} — {value}")
    lines.append("")
    if total_to_pay > 0:
        lines.append(t("family_to_pay", locale, amount=money(currency, total_to_pay)))
    else:
        lines.append(t("family_nothing", locale))
    if any(c.balance < 0 for c in children):
        lines.append(t("family_net", locale, amount=balance_money(currency, net_balance, locale)))
    lines.append("")
    lines.append(t("back", locale))
    return "\n".join(lines)


def school_info_card(school: str, *, phone: str | None, email: str | None,
                     address: str | None, office_hours: str | None,
                     emergency_phone: str | None, reply_expectation: str | None,
                     locale: str = "en") -> str:
    lines = [t("info_title", locale, school=school)]
    for key, value in (("phone", phone), ("email", email), ("address", address),
                       ("hours", office_hours), ("emergency", emergency_phone)):
        if value:
            lines.append(t(key, locale, v=value))
    if reply_expectation:
        lines.append("")
        lines.append(reply_expectation)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Phase 8: next payment due, payment arrangement, receipts. The data comes
# from ``app.services.parent_fee_answers`` (duck-typed here so this module
# keeps no service imports).
# ---------------------------------------------------------------------------

def _due_item_text(item, currency: str, locale: str) -> str:
    key = "next_invoice" if item.kind == "INVOICE" else "next_instalment"
    when = f", {t('due', locale, due=fmt_date(item.due_date, locale))}" if item.due_date else ""
    what = t(key, locale, label=item.label, of=getattr(item, "of", 0))
    return f"• {what} — {money(currency, item.amount)}{when}"


_AF_FREQUENCY = {"monthly": "maandeliks", "every two weeks": "elke twee weke",
                 "weekly": "weekliks", "on agreed dates": "op ooreengekome datums"}


def _frequency(words: str, locale: str) -> str:
    return _AF_FREQUENCY.get(words, words) if norm_locale(locale) == "af" else words


def next_payment_card(info, locale: str = "en") -> str:
    """When the next payment is due: what is late first, then the next
    date from today, then any account credit."""
    if not info.has_activity:
        return f"{t('no_fees', locale, child=info.child_name)}\n\n{t('back', locale)}"
    credit = (t("next_credit", locale, amount=money(info.currency, info.account_credit))
              if info.account_credit > 0 else None)
    if not info.overdue_items and not info.due_items:
        lines = [t("next_nothing", locale, child=info.child_name)]
        if credit:
            lines.append(credit)
        lines += ["", t("back", locale)]
        return "\n".join(lines)
    lines = [t("next_title", locale, child=info.child_name), ""]
    if info.overdue_items:
        since = fmt_date(info.overdue_since, locale) if info.overdue_since else ""
        lines.append(t("next_overdue", locale, amount=money(info.currency, info.overdue_amount),
                       since=since))
        lines += [_due_item_text(i, info.currency, locale) for i in info.overdue_items[:5]]
        if len(info.overdue_items) > 5:
            lines.append(t("more", locale, n=len(info.overdue_items) - 5))
        lines.append("")
    if info.due_items:
        lines.append(t("next_due", locale, amount=money(info.currency, info.due_amount),
                       due=fmt_date(info.due_date, locale, "long")))
        lines += [_due_item_text(i, info.currency, locale) for i in info.due_items]
    else:
        lines.append(t("next_nothing_more", locale))
    if credit:
        lines += ["", credit]
    lines += ["", t("back", locale)]
    return "\n".join(lines)


def _instalment_words(i, currency: str, locale: str) -> str:
    left = money(currency, i.remaining)
    return t(f"inst_{i.state}", locale, amount=left)


def arrangement_card(info, child_name: str | None = None, locale: str = "en") -> str:
    """A payment arrangement in plain words: what was agreed, paid so far,
    the next instalment and the status. ``info`` None: there is none."""
    if info is None:
        return f"{t('plan_none', locale, child=child_name or '')}\n\n{t('back', locale)}"
    cur = info.currency
    status_key = f"plan_{info.status}"
    if info.status == "ACTIVE" and info.late_instalments:
        status_key = "plan_ACTIVE_LATE"
    lines = [t("plan_title", locale, child=info.child_name),
             t("plan_status", locale, words=t(status_key, locale)), ""]
    start = fmt_date(info.start_date, locale)
    if info.count == 1:
        lines.append(t("plan_agreed_one", locale, total=money(cur, info.total), start=start))
    else:
        lines.append(t("plan_agreed", locale, total=money(cur, info.total), count=info.count,
                       frequency=_frequency(info.frequency_words, locale), start=start))
    lines.append(t("plan_paid", locale, paid=money(cur, info.paid),
                   remaining=money(cur, info.remaining)))
    if info.status in ("ACTIVE", "BROKEN"):
        for late in info.late_instalments[:3]:
            lines.append(t("plan_late", locale, n=late.number, amount=money(cur, late.remaining),
                           due=fmt_date(late.due_date, locale)))
        nxt = info.next_instalment
        if nxt is not None and nxt.state != "OVERDUE":
            lines.append(t("plan_next", locale, amount=money(cur, nxt.remaining),
                           due=fmt_date(nxt.due_date, locale, "long")))
    lines += ["", t("plan_instalments", locale)]
    for i in info.instalments[:12]:
        icon = "✅" if i.state in ("PAID", "SETTLED") else ("⚠️" if i.state == "OVERDUE" else "•")
        lines.append(f"{icon} {i.number}. {fmt_date(i.due_date, locale)} — "
                     f"{money(cur, i.amount)} ({_instalment_words(i, cur, locale)})")
    if len(info.instalments) > 12:
        lines.append(t("more", locale, n=len(info.instalments) - 12))
    lines += ["", t("back", locale)]
    return "\n".join(lines)


def receipts_card(child_name: str, currency: str, payments, locale: str = "en") -> str:
    """Recent payments, numbered newest first (the number a parent can ask
    a receipt for). Reversed payments are shown as reversed."""
    if not payments:
        return f"{t('no_payments', locale, child=child_name)}\n\n{t('back', locale)}"
    lines = [t("receipts_title", locale, child=child_name), ""]
    for n, p in enumerate(payments, start=1):
        ref = f" ({p.reference})" if p.reference else ""
        line = f"{n}. {fmt_date(p.date, locale)} — {money(currency, p.amount)} · {p.method}{ref}"
        if p.reversed:
            line += f" — _{t('receipts_reversed', locale)}_"
        lines.append(line)
    return "\n".join(lines)


def receipt_caption(child_name: str, currency: str, amount: Decimal, when: date,
                    locale: str = "en") -> str:
    return t("receipt_caption", locale, child=child_name, amount=money(currency, amount),
             when=fmt_date(when, locale))
