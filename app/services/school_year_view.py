"""Where the school year is, in parents' words: term or holidays, when
the next term opens, the next break, and the year at a glance.

Dates come from the same places as the absence flow
(``absence_service.load_school_calendar``): the country's calendar
(``calendar_service``, super-admin maintained), and only where a year has
none, the school's own terms (``tenant.settings.academic_terms``).
Public holidays and half-term breaks exist only in the country calendar.

``build_view`` is pure (no I/O) so every state is unit-tested;
``load_view`` reads the calendars and the school's date.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

# How far ahead the card looks for a break inside a term.
BREAK_LOOKAHEAD_DAYS = 45
# How many upcoming holidays the card lists.
UPCOMING_LIMIT = 3

HOLIDAY_WORDS = {
    "PUBLIC": "Public holiday",
    "SCHOOL_HOLIDAY": "School holiday",
    "HALF_TERM": "Half-term break",
}


@dataclass(frozen=True)
class TermSpan:
    name: str
    start: date
    end: date


@dataclass(frozen=True)
class DayOff:
    name: str
    start: date
    end: date
    kind: str  # PUBLIC | SCHOOL_HOLIDAY | HALF_TERM

    @property
    def kind_label(self) -> str:
        return HOLIDAY_WORDS.get(self.kind, "Holiday")

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


@dataclass(frozen=True)
class YearRow:
    """One line of the year at a glance (terms, holidays between terms,
    and days off inside terms), in date order."""
    kind: str        # TERM | BREAK | DAY_OFF
    name: str
    start: date
    end: date
    is_now: bool = False
    is_past: bool = False


@dataclass
class SchoolYearView:
    today: date
    # IN_TERM | HOLIDAYS | BEFORE_YEAR (no term has started yet this year
    # and the first one is known) | AFTER_LAST (last known term is over,
    # next not published yet)
    state: str
    current_term: TermSpan | None = None
    next_term: TermSpan | None = None
    last_term: TermSpan | None = None          # the term that just ended (holidays)
    day_off_today: DayOff | None = None        # public holiday / half term today
    next_break: DayOff | None = None           # next day(s) off inside this term
    upcoming: list[DayOff] = field(default_factory=list)
    school_days_left: int | None = None        # in the current term, today included
    year_rows: list[YearRow] = field(default_factory=list)
    source: str = ""                           # COUNTRY | SCHOOL

    @property
    def on_holiday(self) -> bool:
        return self.state in ("HOLIDAYS", "BEFORE_YEAR", "AFTER_LAST")

    @property
    def days_until_open(self) -> int | None:
        return (self.next_term.start - self.today).days if self.next_term else None


def _is_school_day(d: date, offs: list[DayOff]) -> bool:
    return d.weekday() < 5 and not any(o.start <= d <= o.end for o in offs)


def build_view(today: date, terms: list[TermSpan], days_off: list[DayOff], *,
               source: str = "COUNTRY") -> SchoolYearView | None:
    """None when the school has no term dates at all."""
    terms = sorted(terms, key=lambda t: t.start)
    offs = sorted(days_off, key=lambda o: o.start)
    if not terms:
        return None

    current = next((t for t in terms if t.start <= today <= t.end), None)
    nxt = next((t for t in terms if t.start > today), None)
    last = next((t for t in reversed(terms) if t.end < today), None)

    if current:
        state = "IN_TERM"
    elif nxt and not last:
        state = "BEFORE_YEAR"
    elif nxt:
        state = "HOLIDAYS"
    else:
        state = "AFTER_LAST"

    view = SchoolYearView(today=today, state=state, current_term=current,
                          next_term=nxt, last_term=None if current else last, source=source)

    # Only days off that fall on weekdays matter to a family.
    view.day_off_today = next((o for o in offs if o.start <= today <= o.end and today.weekday() < 5), None)
    if current:
        horizon = min(current.end, today + timedelta(days=BREAK_LOOKAHEAD_DAYS))
        view.next_break = next(
            (o for o in offs if today < o.start <= horizon and o.start.weekday() < 5), None)
        d, left = today, 0
        while d <= current.end:
            if _is_school_day(d, offs):
                left += 1
            d += timedelta(days=1)
        view.school_days_left = left

    view.upcoming = [o for o in offs if o.start > today and o.start.weekday() < 5][:UPCOMING_LIMIT]
    view.year_rows = _year_rows(today, terms, offs)
    return view


def _year_rows(today: date, terms: list[TermSpan], offs: list[DayOff]) -> list[YearRow]:
    """This calendar year; from November on, next year's dates too (they
    matter for "when does school open")."""
    years = {today.year} | ({today.year + 1} if today.month >= 11 else set())
    rows: list[YearRow] = []

    def add(kind, name, start, end):
        if start.year in years or end.year in years:
            rows.append(YearRow(kind, name, start, end,
                                is_now=start <= today <= end, is_past=end < today))

    for i, t in enumerate(terms):
        add("TERM", t.name, t.start, t.end)
        if i + 1 < len(terms):
            gap_start = t.end + timedelta(days=1)
            gap_end = terms[i + 1].start - timedelta(days=1)
            if gap_end >= gap_start:
                add("BREAK", "School holidays", gap_start, gap_end)
    for o in offs:
        inside = any(t.start <= o.start <= t.end for t in terms)
        if inside and (o.start.weekday() < 5 or o.days > 1):
            add("DAY_OFF", o.name or o.kind_label, o.start, o.end)
    rows.sort(key=lambda r: (r.start, 0 if r.kind != "DAY_OFF" else 1))
    return rows


async def load_view(db: AsyncSession, tenant, today: date | None = None) -> SchoolYearView | None:
    """The view for one school, on the school's own date (or ``today``)."""
    from app.services import calendar_service
    from app.services.academic_terms import AcademicTerm
    from app.utils.tenant_dates import tenant_today

    today = today or tenant_today(tenant)
    settings = (tenant.settings if tenant else None) or {}
    country = str(settings.get("country") or "ZA").upper()
    years = [today.year - 1, today.year, today.year + 1]
    # get_calendar is cached process-wide (60 s): the dashboard reads no
    # settings row on a repeat render.
    calendars = {}
    for y in years:
        try:
            calendars[y] = await calendar_service.get_calendar(db, country, y)
        except Exception:
            calendars[y] = None

    terms: list[TermSpan] = []
    offs: list[DayOff] = []
    covered: set[int] = set()
    for year, cal in sorted(calendars.items()):
        if cal is None:
            continue
        covered.add(year)
        terms += [TermSpan(t.name, t.start, t.end) for t in cal.terms]
        offs += [DayOff(h.name, h.start, h.end, h.type) for h in cal.holidays]

    # The school's own terms fill only the years the country calendar lacks.
    for raw in settings.get("academic_terms") or []:
        if not isinstance(raw, dict):
            continue
        t = AcademicTerm.from_dict(raw)
        if t.start and t.end and t.start.year not in covered:
            name = f"Term {t.number}" if t.number else t.label
            terms.append(TermSpan(name, t.start, t.end))

    source = "COUNTRY" if covered else "SCHOOL"
    return build_view(today, terms, offs, source=source)


# ---------------------------------------------------------------------------
# Words (dashboard card, API, later WhatsApp)
# ---------------------------------------------------------------------------

def fmt_date(d: date, today: date) -> str:
    """"Tue 13 Jan", with the year when it isn't this year."""
    text = f"{d:%a} {d.day} {d:%b}"
    return text if d.year == today.year else f"{text} {d.year}"


def fmt_span(start: date, end: date, today: date) -> str:
    if start == end:
        return fmt_date(start, today)
    return f"{fmt_date(start, today)} – {fmt_date(end, today)}"


def when(d: date, today: date) -> str:
    """"today", "tomorrow", "on Monday", "in 12 days"."""
    n = (d - today).days
    if n <= 0:
        return "today"
    if n == 1:
        return "tomorrow"
    if n < 7:
        return f"on {d:%A}"
    return f"in {n} days"


@dataclass(frozen=True)
class Summary:
    tone: str            # HOLIDAYS | DAY_OFF | TERM
    headline: str
    lines: tuple[str, ...]


def _next_school_day(view: SchoolYearView, offs: list[DayOff], d: date) -> date:
    for _ in range(40):
        d += timedelta(days=1)
        if _is_school_day(d, offs):
            return d
    return d


def summarise(view: SchoolYearView) -> Summary:
    today = view.today
    lines: list[str] = []
    if view.on_holiday:
        nxt = view.next_term
        if nxt:
            lines.append(f"{nxt.name} opens {fmt_date(nxt.start, today)} ({when(nxt.start, today)})")
        else:
            lines.append("The next term's dates haven't been published yet.")
        if view.last_term:
            lines.append(f"{view.last_term.name} ended {fmt_date(view.last_term.end, today)}")
        return Summary("HOLIDAYS", "School holidays", tuple(lines))

    term = view.current_term
    assert term is not None
    if view.day_off_today:
        off = view.day_off_today
        back = _next_school_day(view, [off] + view.upcoming, off.end if off.end >= today else today)
        lines.append(f"Back to school {fmt_date(back, today)}" if back <= term.end
                     else f"{term.name} ends {fmt_date(term.end, today)}")
        return Summary("DAY_OFF", f"No school today: {off.name or off.kind_label}", tuple(lines))

    left = view.school_days_left or 0
    days = "1 school day left" if left == 1 else f"{left} school days left"
    lines.append(f"Ends {fmt_date(term.end, today)} · {days}")
    if view.next_break:
        b = view.next_break
        lines.append(f"Next break: {b.name or b.kind_label}, {fmt_span(b.start, b.end, today)}")
    if view.next_term and (term.end - today).days <= 21:
        lines.append(f"{view.next_term.name} opens {fmt_date(view.next_term.start, today)}")
    return Summary("TERM", term.name, tuple(lines))
