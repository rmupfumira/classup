"""Which fees a learner is charged for a billing period, and at what amount.

Pure functions (no database): ``billing_service`` loads the rows and calls
``charges_for``. One rule set for manual and automatic invoicing
(docs/school-finance/enhancement-plan.md §4 "Precedence").

Precedence, per learner, per fee, per period:

1. The fee must be in effect on the period start (effective_from/to).
2. A learner assignment wins over everything:
   - EXEMPT: no charge;
   - OVERRIDE: this learner's own amount;
   - OPT_IN: the learner takes an optional fee (and qualifies whatever
     the fee's scope).
3. An optional fee is only charged with an OPT_IN (or OVERRIDE).
4. Scope must match: ALL, GRADE, CLASS, DAY_SCHOLARS, BOARDERS.
5. A narrower fee that ``overrides`` a wider one replaces it: the learner
   pays the most specific matching version, never two (learner >
   class > grade > residence > all).
6. Term-pinned fees only in that term.
7. New learners joining mid-period pay pro rata when the school turns it
   on (weekly, monthly and termly fees).
8. Then adjustments: per kind the most specific rule applies (learner >
   class > grade > school); different kinds stack, funding first
   (bursary, scholarship, exemption) then discounts (sibling, staff,
   early payment); the total never exceeds the fee.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

_SCOPE_RANK = {"STUDENT": 4, "CLASS": 3, "GRADE": 2, "DAY_SCHOLARS": 1, "BOARDERS": 1, "ALL": 0}
_PRORATE = {"WEEKLY", "MONTHLY", "TERMLY"}
_BOARDERS = ("FULL_BOARDER", "WEEKLY_BOARDER")


@dataclass(frozen=True)
class Learner:
    id: uuid.UUID
    class_id: uuid.UUID | None
    grade_level_id: uuid.UUID | None
    residence: str | None = None          # DAY / FULL_BOARDER / WEEKLY_BOARDER
    enrollment_date: date | None = None
    sibling_position: int = 1            # 1 = eldest at the school


@dataclass(frozen=True)
class Period:
    start: date
    end: date | None = None
    term_number: int | None = None
    term_label: str | None = None        # e.g. "Term 2 2027"
    term_year: int | None = None


@dataclass
class Charge:
    fee_item_id: uuid.UUID | None
    description: str
    amount: Decimal
    line_type: str = "FEE"               # FEE / ADJUSTMENT
    period_key: str | None = None
    adjustment_id: uuid.UUID | None = None
    adjustments: list["Charge"] = field(default_factory=list)


def money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _in_effect(row: Any, on: date) -> bool:
    start = getattr(row, "effective_from", None)
    end = getattr(row, "effective_to", None)
    return (start is None or start <= on) and (end is None or end >= on)


def period_key(frequency: str, period: Period) -> str:
    """The billing period a charge belongs to (the duplicate guard)."""
    d = period.start
    if frequency == "WEEKLY":
        iso = d.isocalendar()
        return f"W{iso[0]}-{iso[1]:02d}"
    if frequency == "MONTHLY":
        return f"M{d.year}-{d.month:02d}"
    if frequency == "TERMLY":
        if period.term_number is not None:
            return f"T{period.term_number}-{period.term_year or d.year}"
        return f"D{d.isoformat()}"
    if frequency == "ANNUALLY":
        return f"Y{d.year}"
    if frequency == "ONCE_OFF":
        return "ONCE"
    return f"D{d.isoformat()}"


def _scope_matches(fee: Any, learner: Learner) -> bool:
    scope = fee.applies_to
    if scope == "ALL":
        return True
    if scope == "GRADE":
        return fee.grade_level_id is not None and fee.grade_level_id == learner.grade_level_id
    if scope == "CLASS":
        return fee.class_id is not None and fee.class_id == learner.class_id
    if scope == "DAY_SCHOLARS":
        return (learner.residence or "DAY") == "DAY"
    if scope == "BOARDERS":
        return learner.residence in _BOARDERS
    return False


def _root(fee: Any, by_id: dict) -> uuid.UUID:
    seen = set()
    while fee.overrides_fee_item_id and fee.overrides_fee_item_id in by_id and fee.id not in seen:
        seen.add(fee.id)
        fee = by_id[fee.overrides_fee_item_id]
    return fee.id


def _prorated(amount: Decimal, frequency: str, learner: Learner, period: Period,
              prorate: bool) -> tuple[Decimal, date | None]:
    if not prorate or frequency not in _PRORATE or period.end is None:
        return amount, None
    joined = learner.enrollment_date
    if joined is None or joined <= period.start or joined > period.end:
        return amount, None
    total = (period.end - period.start).days + 1
    remaining = (period.end - joined).days + 1
    return money(amount * Decimal(remaining) / Decimal(total)), joined


def _adjustment_matches(adj: Any, learner: Learner, fee: Any, on: date) -> bool:
    if not getattr(adj, "is_active", True) or not _in_effect(adj, on):
        return False
    scope = adj.scope
    if scope == "STUDENT" and adj.student_id != learner.id:
        return False
    if scope == "CLASS" and (adj.class_id is None or adj.class_id != learner.class_id):
        return False
    if scope == "GRADE" and (adj.grade_level_id is None
                             or adj.grade_level_id != learner.grade_level_id):
        return False
    if adj.fee_item_id is not None and adj.fee_item_id != fee.id:
        return False
    if adj.category_id is not None and adj.category_id != getattr(fee, "category_id", None):
        return False
    if adj.kind == "SIBLING":
        if learner.sibling_position < (adj.sibling_position or 2):
            return False
    return True


# Applied in this order: funding first (bursary, scholarship, exemption),
# then discounts. The last rule is capped so the fee never goes below zero.
_KIND_LABEL = {
    "BURSARY": "Bursary",
    "SCHOLARSHIP": "Scholarship",
    "EXEMPTION": "Fee exemption",
    "SIBLING": "Sibling discount",
    "STAFF": "Staff discount",
    "EARLY_PAYMENT": "Early-payment discount",
    "OTHER": "Discount",
}


def _adjustment_lines(fee: Any, charge: Charge, learner: Learner, period: Period,
                      adjustments: Iterable[Any]) -> list[Charge]:
    best: dict[str, Any] = {}
    for adj in adjustments:
        if not _adjustment_matches(adj, learner, fee, period.start):
            continue
        current = best.get(adj.kind)
        rank = _SCOPE_RANK.get(adj.scope, 0)
        if current is None or rank > _SCOPE_RANK.get(current.scope, 0):
            best[adj.kind] = adj
    lines: list[Charge] = []
    remaining = charge.amount
    for kind in sorted(best, key=lambda k: list(_KIND_LABEL).index(k) if k in _KIND_LABEL else 99):
        adj = best[kind]
        if remaining <= ZERO:
            break
        if adj.method == "PERCENT":
            off = money(charge.amount * Decimal(adj.value) / Decimal(100))
            label = f"{adj.name or _KIND_LABEL.get(kind, 'Discount')} ({money(adj.value).normalize():f}%)"
        else:
            off = money(adj.value)
            label = adj.name or _KIND_LABEL.get(kind, "Discount")
        off = min(off, remaining)
        if off <= ZERO:
            continue
        remaining -= off
        lines.append(Charge(
            fee_item_id=fee.id, description=f"{label} — {fee.name}", amount=-off,
            line_type="ADJUSTMENT", adjustment_id=adj.id,
        ))
    return lines


def charges_for(
    learner: Learner,
    fees: Iterable[Any],
    period: Period,
    *,
    assignments: dict[uuid.UUID, Any] | None = None,
    adjustments: Iterable[Any] = (),
    prorate: bool = False,
) -> list[Charge]:
    """The fee charges (each with its adjustment lines) for one learner."""
    fees = list(fees)
    by_id = {f.id: f for f in fees}
    assignments = assignments or {}
    adjustments = list(adjustments)

    # 1-4, 6: which fees qualify, and at what base amount.
    qualifying: list[tuple[int, Any, Decimal]] = []
    for fee in fees:
        if not getattr(fee, "is_active", True) or not _in_effect(fee, period.start):
            continue
        if fee.applies_to_term is not None and fee.applies_to_term != period.term_number:
            continue
        a = assignments.get(fee.id)
        if a is not None and not _in_effect(a, period.start):
            a = None
        if a is not None and a.kind == "EXEMPT":
            continue
        amount = Decimal(fee.amount)
        if a is not None and a.kind == "OVERRIDE" and a.amount is not None:
            amount = Decimal(a.amount)
        if a is not None:
            rank = _SCOPE_RANK["STUDENT"]
        else:
            if getattr(fee, "is_optional", False):
                continue
            if not _scope_matches(fee, learner):
                continue
            rank = _SCOPE_RANK.get(fee.applies_to, 0)
        qualifying.append((rank, fee, amount))

    # 5: one version per fee family, the most specific.
    chosen: dict[uuid.UUID, tuple[int, Any, Decimal]] = {}
    for rank, fee, amount in qualifying:
        root = _root(fee, by_id)
        current = chosen.get(root)
        if current is None or rank > current[0]:
            chosen[root] = (rank, fee, amount)

    out: list[Charge] = []
    for _rank, fee, amount in sorted(
        chosen.values(), key=lambda c: (getattr(c[1], "display_order", 0), c[1].name),
    ):
        amount, joined = _prorated(amount, fee.frequency, learner, period, prorate)
        description = fee.name
        if fee.frequency == "TERMLY" and period.term_label:
            description = f"{fee.name} — {period.term_label}"
        if joined is not None:
            description = f"{description} (from {joined.strftime('%d %b %Y').lstrip('0')})"
        charge = Charge(
            fee_item_id=fee.id, description=description, amount=money(amount),
            period_key=period_key(fee.frequency, period),
        )
        charge.adjustments = _adjustment_lines(fee, charge, learner, period, adjustments)
        out.append(charge)
    return out


def sibling_positions(families: Iterable[Iterable[Any]]) -> dict[uuid.UUID, int]:
    """Birth order within each family (oldest = 1): date of birth, then
    enrolment date, then id. ``families`` = groups of Student rows."""
    out: dict[uuid.UUID, int] = {}
    for family in families:
        ordered = sorted(
            family,
            key=lambda s: (
                s.date_of_birth or date.max,
                getattr(s, "enrollment_date", None) or date.max,
                str(s.id),
            ),
        )
        for i, s in enumerate(ordered, start=1):
            out[s.id] = min(out.get(s.id, i), i)
    return out
