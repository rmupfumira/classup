"""School year view (app/services/school_year_view.py): term or holidays,
when school opens, days off, school days left, and the parent wording."""

from __future__ import annotations

from datetime import date

from app.services.school_year_view import (
    DayOff,
    TermSpan,
    build_view,
    fmt_date,
    summarise,
    when,
)

T1 = TermSpan("Term 1", date(2026, 1, 13), date(2026, 4, 2))
T2 = TermSpan("Term 2", date(2026, 4, 28), date(2026, 8, 6))
T3 = TermSpan("Term 3", date(2026, 9, 8), date(2026, 12, 4))
N1 = TermSpan("Term 1", date(2027, 1, 12), date(2027, 4, 1))
TERMS = [T1, T2, T3, N1]
WORKERS = DayOff("Workers' Day", date(2026, 5, 1), date(2026, 5, 1), "PUBLIC")       # Friday
HALF = DayOff("Half term", date(2026, 6, 15), date(2026, 6, 19), "HALF_TERM")         # Mon-Fri
SUNDAY = DayOff("Some Sunday holiday", date(2026, 5, 10), date(2026, 5, 10), "PUBLIC")
OFFS = [WORKERS, HALF, SUNDAY]


def test_no_terms_means_nothing_to_show():
    assert build_view(date(2026, 5, 4), [], OFFS) is None


def test_holidays_between_terms_say_when_school_opens():
    v = build_view(date(2026, 4, 10), TERMS, OFFS)
    assert v.state == "HOLIDAYS" and v.on_holiday
    assert v.next_term == T2 and v.last_term == T2.__class__("Term 1", T1.start, T1.end)
    assert v.days_until_open == 18
    s = summarise(v)
    assert s.tone == "HOLIDAYS" and s.headline == "School holidays"
    assert s.lines[0] == "Term 2 opens Tue 28 Apr (in 18 days)"
    assert s.lines[1] == "Term 1 ended Thu 2 Apr"


def test_end_of_year_holidays_show_next_years_opening_with_the_year():
    v = build_view(date(2026, 12, 10), TERMS, OFFS)
    assert v.state == "HOLIDAYS" and v.next_term == N1
    assert summarise(v).lines[0] == "Term 1 opens Tue 12 Jan 2027 (in 33 days)"


def test_next_years_dates_not_published_yet():
    v = build_view(date(2026, 12, 10), [T1, T2, T3], OFFS)
    assert v.state == "AFTER_LAST" and v.next_term is None
    s = summarise(v)
    assert s.headline == "School holidays"
    assert s.lines[0] == "The next term's dates haven't been published yet."


def test_before_the_first_term():
    v = build_view(date(2026, 1, 5), [T1, T2], [])
    assert v.state == "BEFORE_YEAR" and v.on_holiday and v.last_term is None
    assert summarise(v).lines == ("Term 1 opens Tue 13 Jan (in 8 days)",)


def test_in_term_school_days_left_skip_weekends_and_days_off():
    # Mon 27 Jul -> Thu 6 Aug: 9 weekdays, no days off in between.
    v = build_view(date(2026, 7, 27), TERMS, OFFS)
    assert v.state == "IN_TERM" and v.current_term == T2
    assert v.school_days_left == 9
    # Mon 8 Jun -> Thu 6 Aug: 44 weekdays, minus the half-term week.
    v = build_view(date(2026, 6, 8), TERMS, OFFS)
    assert v.school_days_left == 39


def test_next_break_inside_term_and_wording():
    v = build_view(date(2026, 6, 1), TERMS, OFFS)
    assert v.next_break == HALF
    s = summarise(v)
    assert s.tone == "TERM" and s.headline == "Term 2"
    assert s.lines[0].startswith("Ends Thu 6 Aug · ")
    assert s.lines[1] == "Next break: Half term, Mon 15 Jun – Fri 19 Jun"


def test_weekend_holidays_are_not_breaks():
    v = build_view(date(2026, 5, 4), TERMS, OFFS)
    assert v.next_break == HALF               # not the Sunday one
    assert SUNDAY not in v.upcoming


def test_end_of_term_mentions_next_term_opening():
    v = build_view(date(2026, 11, 20), TERMS, OFFS)
    assert summarise(v).lines[-1] == "Term 1 opens Tue 12 Jan 2027"
    v = build_view(date(2026, 9, 14), TERMS, OFFS)
    assert not any("opens" in line for line in summarise(v).lines)


def test_public_holiday_today():
    v = build_view(date(2026, 5, 1), TERMS, OFFS)
    assert v.day_off_today == WORKERS
    s = summarise(v)
    assert s.tone == "DAY_OFF"
    assert s.headline == "No school today: Workers' Day"
    assert s.lines == ("Back to school Mon 4 May",)


def test_half_term_day_says_when_school_is_back():
    s = summarise(build_view(date(2026, 6, 17), TERMS, OFFS))
    assert s.headline == "No school today: Half term"
    assert s.lines == ("Back to school Mon 22 Jun",)


def test_year_rows_list_terms_holidays_and_days_off_in_order():
    v = build_view(date(2026, 4, 10), TERMS, OFFS)
    kinds = [(r.kind, r.name) for r in v.year_rows]
    assert kinds[:5] == [("TERM", "Term 1"), ("BREAK", "School holidays"), ("TERM", "Term 2"),
                         ("DAY_OFF", "Workers' Day"), ("DAY_OFF", "Half term")]
    assert ("DAY_OFF", "Some Sunday holiday") not in kinds
    now = [r for r in v.year_rows if r.is_now]
    assert [(r.kind, r.start) for r in now] == [("BREAK", date(2026, 4, 3))]
    assert v.year_rows[0].is_past
    # Before November, next year's term isn't in "this year".
    assert all(r.start.year == 2026 for r in v.year_rows)
    assert any(r.start.year == 2027 for r in build_view(date(2026, 11, 2), TERMS, OFFS).year_rows)


def test_word_helpers():
    today = date(2026, 4, 10)  # Friday
    assert when(date(2026, 4, 10), today) == "today"
    assert when(date(2026, 4, 11), today) == "tomorrow"
    assert when(date(2026, 4, 13), today) == "on Monday"
    assert when(date(2026, 4, 30), today) == "in 20 days"
    assert fmt_date(date(2027, 1, 12), today) == "Tue 12 Jan 2027"
