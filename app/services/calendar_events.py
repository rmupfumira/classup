"""Calendar lifecycle events: which dated milestones a school's calendar
produces (pure; docs/school-calendar-automation-design.md §2.2).

A *milestone* is one dated happening with a stable key ("term:2027:2",
"item:<uuid>", "break:term:2027:1", "year:2027"). An *event* is what
happens at it ("term.ended"). Automations trigger on an event, offset in
days ("14 days before term.ended"), so there are no separate "ending" /
"starting" events. ``occurrence_key = <event>@<milestone key>`` names one
occurrence; it survives date edits, so moving a term's end moves its
planned runs instead of creating new ones.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable

from app.services.academic_calendar import Item, all_terms, term_identity


@dataclass(frozen=True)
class EventType:
    key: str
    label: str           # "A term ends"
    noun: str            # what a milestone of it is called: "term"
    group: str           # for the picker


EVENTS: dict[str, EventType] = {e.key: e for e in (
    EventType("year.started", "The school year starts", "school year", "Year"),
    EventType("year.ended", "The school year ends", "school year", "Year"),
    EventType("term.started", "A term starts", "term", "Terms"),
    EventType("term.ended", "A term ends", "term", "Terms"),
    EventType("holiday.started", "A school holiday starts", "holiday", "Holidays"),
    EventType("holiday.ended", "A school holiday ends", "holiday", "Holidays"),
    EventType("exam_period.started", "Exams start", "exam period", "Exams and assessments"),
    EventType("exam_period.ended", "Exams end", "exam period", "Exams and assessments"),
    EventType("assessment_period.started", "An assessment period starts", "assessment period",
              "Exams and assessments"),
    EventType("assessment_period.ended", "An assessment period ends", "assessment period",
              "Exams and assessments"),
    EventType("registration.opened", "Registration opens", "registration period", "Registration"),
    EventType("registration.closed", "Registration closes", "registration period", "Registration"),
    EventType("fee_deadline.due", "A fee deadline", "fee deadline", "Fees"),
    EventType("event.starting", "A school event or meeting", "event", "Events"),
)}

# Calendar item kind → (event at its first day, event at its last day).
_ITEM_EVENTS = {
    "HOLIDAY": ("holiday.started", "holiday.ended"),
    "EXAM_PERIOD": ("exam_period.started", "exam_period.ended"),
    "ASSESSMENT_PERIOD": ("assessment_period.started", "assessment_period.ended"),
    "REGISTRATION": ("registration.opened", "registration.closed"),
    "FEE_DEADLINE": ("fee_deadline.due", None),
    "EVENT": ("event.starting", None),
    "MEETING": ("event.starting", None),
}


@dataclass(frozen=True)
class Milestone:
    key: str             # "term:2027:2"
    event: str           # "term.ended"
    on: date             # the day the event happens
    title: str           # "Term 2 2027"
    start: date          # the whole span (term / item / break)
    end: date
    term_number: int | None = None
    item_kind: str | None = None

    @property
    def occurrence_key(self) -> str:
        return f"{self.event}@{self.key}"

    def snapshot(self) -> dict:
        return {
            "key": self.key, "event": self.event, "on": self.on.isoformat(), "title": self.title,
            "start": self.start.isoformat(), "end": self.end.isoformat(),
            "term_number": self.term_number, "item_kind": self.item_kind,
        }


def milestones(calendars: dict, items: Iterable[Item] = ()) -> list[Milestone]:
    """Every milestone of the loaded years, sorted by date."""
    out: list[Milestone] = []
    terms = all_terms(calendars)
    for t in terms:
        key = term_identity(t)
        title = f"{t.name} {t.start.year}"
        out.append(Milestone(key, "term.started", t.start, title, t.start, t.end, t.number))
        out.append(Milestone(key, "term.ended", t.end, title, t.start, t.end, t.number))

    # The school year: first term start to last term end, per year.
    by_year: dict[int, list] = {}
    for t in terms:
        by_year.setdefault(t.start.year, []).append(t)
    for year, ts in by_year.items():
        start, end = min(t.start for t in ts), max(t.end for t in ts)
        out.append(Milestone(f"year:{year}", "year.started", start, f"School year {year}", start, end))
        out.append(Milestone(f"year:{year}", "year.ended", end, f"School year {year}", start, end))

    # Breaks: the gap between one term and the next (whatever the source).
    for prev, nxt in zip(terms, terms[1:]):
        first, last = prev.end + timedelta(days=1), nxt.start - timedelta(days=1)
        if last < first:
            continue
        key = f"break:{term_identity(prev)}"
        title = f"Holidays after {prev.name} {prev.start.year}"
        out.append(Milestone(key, "holiday.started", first, title, first, last, prev.number))
        out.append(Milestone(key, "holiday.ended", last, title, first, last, prev.number))

    for i in items:
        start_event, end_event = _ITEM_EVENTS.get(i.kind, (None, None))
        key = f"item:{i.id}"
        if start_event:
            out.append(Milestone(key, start_event, i.start, i.title, i.start, i.end, item_kind=i.kind))
        if end_event:
            out.append(Milestone(key, end_event, i.end, i.title, i.start, i.end, item_kind=i.kind))
    return sorted(out, key=lambda m: (m.on, m.event, m.key))


def matches(m: Milestone, milestone_filter: dict | None) -> bool:
    """Does a milestone pass an automation's filter?

    ``term_numbers``: only these terms (term and break events; a break is
    numbered by the term before it). ``item_kinds``: only these calendar
    item kinds (e.g. MEETING vs EVENT for ``event.starting``).
    """
    f = milestone_filter or {}
    numbers = f.get("term_numbers")
    if numbers and m.term_number not in {int(n) for n in numbers}:
        return False
    kinds = f.get("item_kinds")
    if kinds and m.item_kind not in {str(k).upper() for k in kinds}:
        return False
    return True
