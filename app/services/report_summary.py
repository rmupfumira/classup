"""Report card maths and the term-to-term trend (P-ACAD-05).

Pure functions only: no database, no request. The report card view
renders its marks table from :func:`summarise_academic`, and the parent
trend (reports list chart, "vs last term" line on the card) is built from
the same summaries, so the card and the trend can never disagree.

Card rules (unchanged from the old Jinja maths unless noted):

* Subjects: the totals snapshot taken at finalisation
  (``report_data["_academic_snapshot"]``) when present, else the class's
  current ``class_subjects``, else the subjects embedded in the template.
* Total per subject: snapshot / class_subjects total, else the template
  total, else 100. A subject whose total is 0 or below is skipped (it
  used to crash the page).
* Missing marks ('' / None / not a number) count for nothing: left out of
  both the marks and the total.
* Subject grade: band match on the percentage rounded to a whole number
  (as before). Overall grade: band match on the percentage rounded to
  1 dp; when that falls in a gap between bands (79.5 against 0-79 /
  80-100) the band below the gap is used (it used to get no grade).

Trend rules (owner rulings Q-T1..Q-T4):

* Term report cards only (REPORT_CARD templates, finalised); the caller
  filters.
* A term is a point only when at least 3 subjects have marks.
* One point per term label; two cards in the same term → the latest
  finalised one wins (then the later report date).
* "vs last term" compares like for like: the overall change is worked
  out over the subjects marked in both cards. When those are fewer than
  60% of this term's marked subjects, no change is shown ("Different
  subjects from last term").
* Subjects are matched by id; a template-embedded subject (no database
  id) falls back to a case-insensitive name match.
* Within ±3 points (inclusive, on the change rounded to 1 dp) is
  "steady"; more is up / down.
* The change shows from the 2nd point, the chart from the 3rd.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable

SNAPSHOT_KEY = "_academic_snapshot"
STEADY_BAND = 3.0
MIN_SUBJECTS_FOR_POINT = 3
LIKE_FOR_LIKE_MIN_SHARE = 0.6
CHART_MIN_POINTS = 3
CHART_MAX_POINTS = 9
DEFAULT_TOTAL = 100


# ---------------------------------------------------------------------------
# Small parsers
# ---------------------------------------------------------------------------

def _num(value: Any) -> float | None:
    """A mark or total as a float; None for '', None, NaN or text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return None if (isinstance(value, float) and math.isnan(value)) else float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        out = float(text)
    except ValueError:
        return None
    return None if math.isnan(out) else out


def _bands(grades: Iterable[Any] | None) -> list[tuple[float, float, str]]:
    out = []
    for g in grades or []:
        get = g.get if isinstance(g, dict) else (lambda k, _g=g: getattr(_g, k, None))
        lo, hi, grade = _num(get("min")), _num(get("max")), get("grade")
        if lo is None or hi is None or grade in (None, ""):
            continue
        out.append((lo, hi, str(grade)))
    return out


def grade_for(pct: float | None, grades: Iterable[Any] | None) -> str:
    """The band ``pct`` falls in (inclusive; the last match wins, as the
    card always did). A value in a gap between bands takes the band
    below the gap. '' when there is no scale or no value."""
    if pct is None:
        return ""
    bands = _bands(grades)
    hit = ""
    for lo, hi, grade in bands:
        if lo <= pct <= hi:
            hit = grade
    if hit or not bands:
        return hit
    lowest = min(lo for lo, _, _ in bands)
    highest = max(hi for _, hi, _ in bands)
    if pct < lowest or pct > highest:
        return ""
    below = [b for b in bands if b[1] < pct]
    return max(below, key=lambda b: b[1])[2] if below else ""


def subject_grade(pct: float | None, grades) -> str:
    """Per-subject grade: whole-number percentage (Jinja's round)."""
    return "" if pct is None else grade_for(float(round(pct)), grades)


def overall_grade(pct: float | None, grades) -> str:
    """Overall grade: percentage rounded to 1 dp."""
    return "" if pct is None else grade_for(round(pct, 1), grades)


# ---------------------------------------------------------------------------
# Subjects for a section
# ---------------------------------------------------------------------------

def class_subject_rows(class_subjects: Iterable[Any] | None) -> list[dict]:
    """ClassSubject rows (ORM objects or dicts) → plain subject dicts.

    Reads only attributes already loaded (``subject``, ``total_marks``,
    ``effective_total_marks``)."""
    rows: list[dict] = []
    for cs in class_subjects or []:
        if isinstance(cs, dict):
            rows.append({
                "id": str(cs.get("id") or cs.get("subject_id")), "name": cs.get("name") or "",
                "total_marks": cs.get("total_marks"), "source": cs.get("source", "class"),
            })
            continue
        subject = getattr(cs, "subject", None)
        if subject is None:
            continue
        total = getattr(cs, "total_marks", None)
        if total is None:
            total = getattr(subject, "default_total_marks", None)
        rows.append({"id": str(subject.id), "name": subject.name or "",
                     "total_marks": total, "source": "class"})
    return rows


def _template_subject_rows(section: dict) -> list[dict]:
    rows = []
    for s in section.get("subjects") or []:
        if not isinstance(s, dict):
            continue
        rows.append({"id": str(s.get("id") or ""), "name": s.get("name") or "",
                     "total_marks": s.get("total_marks"), "source": "template"})
    return rows


def snapshot_subjects(report_data: dict | None, section_id: str) -> list[dict] | None:
    snap = (report_data or {}).get(SNAPSHOT_KEY)
    if not isinstance(snap, dict):
        return None
    sections = snap.get("sections")
    if not isinstance(sections, dict):
        return None
    rows = sections.get(section_id)
    if not isinstance(rows, list) or not rows:
        return None
    out = []
    for s in rows:
        if isinstance(s, dict) and s.get("id") is not None:
            out.append({"id": str(s["id"]), "name": s.get("name") or "",
                        "total_marks": s.get("total_marks"),
                        "source": s.get("source") or "class"})
    return out or None


def section_subjects(section: dict, class_rows: list[dict] | None,
                     report_data: dict | None = None) -> tuple[list[dict], bool]:
    """(subjects, from_snapshot) for one ACADEMIC_GRADES section."""
    snap = snapshot_subjects(report_data, str(section.get("id")))
    if snap is not None:
        return snap, True
    if class_rows:
        return class_rows, False
    return _template_subject_rows(section), False


def build_academic_snapshot(
    template_sections: Iterable[dict] | None,
    class_rows: list[dict] | None,
    taken_at: datetime | None = None,
) -> dict | None:
    """What finalisation stores under ``report_data[SNAPSHOT_KEY]``: each
    ACADEMIC_GRADES section's subjects with the total they were marked
    out of, so later changes to class subjects don't re-score the card."""
    sections: dict[str, list[dict]] = {}
    for section in template_sections or []:
        if not isinstance(section, dict) or section.get("type") != "ACADEMIC_GRADES":
            continue
        rows = class_rows or _template_subject_rows(section)
        sections[str(section.get("id"))] = [
            {"id": r["id"], "name": r["name"], "total_marks": r["total_marks"],
             "source": r.get("source", "class")}
            for r in rows
        ]
    if not sections:
        return None
    return {
        "version": 1,
        "taken_at": (taken_at or datetime.now(timezone.utc)).isoformat(),
        "sections": sections,
    }


# ---------------------------------------------------------------------------
# One card
# ---------------------------------------------------------------------------

@dataclass
class SubjectResult:
    key: str            # id, or "name:<lower>" for a template subject
    id: str
    name: str
    source: str         # class | template
    total: float | None  # None → skipped (total 0 / below)
    marks: float | None  # parsed mark; None → not marked
    raw_marks: Any      # what the teacher entered (displayed as is)
    remarks: str = ""
    papers: Any = None
    grade: str = ""

    @property
    def counted(self) -> bool:
        return self.marks is not None and self.total is not None and self.total > 0

    @property
    def pct(self) -> float | None:
        return (self.marks / self.total * 100) if self.counted else None

    @property
    def total_display(self):
        if self.total is None:
            return "-"
        return int(self.total) if float(self.total).is_integer() else self.total

    @property
    def marks_display(self):
        if self.raw_marks is None or self.raw_marks == "":
            return ""
        return self.raw_marks


@dataclass
class SectionSummary:
    section_id: str
    title: str
    subjects: list[SubjectResult]
    grades: list
    from_snapshot: bool = False

    @property
    def counted(self) -> list[SubjectResult]:
        return [s for s in self.subjects if s.counted]

    @property
    def total_marks(self) -> float:
        return sum(s.total for s in self.counted)

    @property
    def total_obtained(self) -> float:
        return sum(s.marks for s in self.counted)

    @property
    def overall_pct(self) -> float | None:
        t = self.total_marks
        return (self.total_obtained / t * 100) if t > 0 else None

    @property
    def overall_grade(self) -> str:
        return overall_grade(self.overall_pct, self.grades)

    @property
    def total_marks_display(self):
        t = self.total_marks
        return int(t) if float(t).is_integer() else round(t, 1)


def _subject_key(row: dict) -> str:
    if row.get("source") == "template":
        return "name:" + (row.get("name") or "").strip().lower()
    return str(row.get("id"))


def summarise_section(
    section: dict,
    section_data: dict | None,
    subjects: list[dict],
    grades: Iterable[Any] | None,
    subject_grades: dict[str, Any] | None = None,
    from_snapshot: bool = False,
) -> SectionSummary:
    section_data = section_data if isinstance(section_data, dict) else {}
    subject_grades = subject_grades or {}
    grades = list(grades or [])
    results = []
    for row in subjects:
        sid = str(row.get("id"))
        total = _num(row.get("total_marks"))
        if total is None:
            total = float(DEFAULT_TOTAL)
        if total <= 0:
            total = None
        entry = section_data.get(sid)
        entry = entry if isinstance(entry, dict) else {}
        raw = entry.get("marks_obtained", "")
        res = SubjectResult(
            key=_subject_key(row), id=sid, name=row.get("name") or "",
            source=row.get("source") or "class", total=total,
            marks=_num(raw), raw_marks=raw, remarks=entry.get("remarks", "") or "",
            papers=entry.get("papers"),
        )
        res.grade = subject_grade(res.pct, subject_grades.get(sid, grades))
        results.append(res)
    return SectionSummary(
        section_id=str(section.get("id")), title=section.get("title") or "",
        subjects=results, grades=grades, from_snapshot=from_snapshot,
    )


def summarise_academic(
    report_data: dict | None,
    template_sections: Iterable[dict] | None,
    class_subjects: Iterable[Any] | None,
    grades: Iterable[Any] | None,
    subject_grades: dict[str, Any] | None = None,
) -> dict[str, SectionSummary]:
    """{section_id: SectionSummary} for every ACADEMIC_GRADES section.

    ``grades`` is the resolved scale (grading system) or None, in which
    case each section's own template ``grading_system`` is used, exactly
    as the card did. ``subject_grades`` ({subject_id: bands}) overrides
    the scale per subject (combined-curriculum classes)."""
    class_rows = class_subject_rows(class_subjects)
    sections_data = (report_data or {}).get("sections") or {}
    out: dict[str, SectionSummary] = {}
    for section in template_sections or []:
        if not isinstance(section, dict) or section.get("type") != "ACADEMIC_GRADES":
            continue
        subjects, from_snap = section_subjects(section, class_rows, report_data)
        scale = grades if grades is not None else (section.get("grading_system") or [])
        out[str(section.get("id"))] = summarise_section(
            section, sections_data.get(section.get("id")), subjects, scale,
            subject_grades, from_snap,
        )
    return out


# ---------------------------------------------------------------------------
# Trend
# ---------------------------------------------------------------------------

@dataclass
class CardPoint:
    """One report card reduced to what the trend needs."""
    report_id: Any
    report_date: date | None
    finalized_at: datetime | None
    term_key: str
    term_title: str
    term_short: tuple[str, str]
    subjects: list[SubjectResult]
    grades: list
    created_at: datetime | None = None

    @property
    def counted(self) -> list[SubjectResult]:
        return [s for s in self.subjects if s.counted]

    @property
    def is_point(self) -> bool:
        return len(self.counted) >= MIN_SUBJECTS_FOR_POINT

    @property
    def overall_pct(self) -> float | None:
        c = self.counted
        t = sum(s.total for s in c)
        return (sum(s.marks for s in c) / t * 100) if t > 0 else None

    @property
    def pct_1dp(self) -> float | None:
        p = self.overall_pct
        return None if p is None else round(p, 1)

    @property
    def grade(self) -> str:
        return overall_grade(self.overall_pct, self.grades)


def card_point(report_id, report_date, finalized_at, summaries: dict[str, SectionSummary],
               term_key: str, term_title: str, term_short=("", ""),
               created_at=None) -> CardPoint:
    """Merge a card's ACADEMIC_GRADES sections into one point (a card
    with two academic sections counts all their subjects)."""
    subjects: list[SubjectResult] = []
    grades: list = []
    for s in summaries.values():
        subjects.extend(s.subjects)
        grades = grades or s.grades
    return CardPoint(report_id, report_date, finalized_at, term_key, term_title,
                     tuple(term_short), subjects, grades, created_at)


def direction(delta: float | None) -> str | None:
    """up / down / steady for a change (already rounded to 1 dp)."""
    if delta is None:
        return None
    if delta > STEADY_BAND:
        return "up"
    if delta < -STEADY_BAND:
        return "down"
    return "steady"


@dataclass
class SubjectChange:
    delta: float
    direction: str

    @property
    def text(self) -> str:
        """'▲ 5' / '▼ 4.5' / 'Steady'."""
        if self.direction == "steady":
            return "Steady"
        arrow = "▲" if self.direction == "up" else "▼"
        return f"{arrow} {_fmt(abs(self.delta))}"

    def sr(self, since: str) -> str:
        if self.direction == "steady":
            return f"steady since {since}"
        word = "up" if self.direction == "up" else "down"
        n = abs(self.delta)
        return f"{word} {_fmt(n)} point{'' if n == 1 else 's'} since {since}"


@dataclass
class Change:
    previous: CardPoint
    delta: float | None          # None → not like for like
    direction: str | None
    shared: int
    reason: str | None = None    # "different_subjects"
    subjects: dict[str, SubjectChange] = field(default_factory=dict)  # by current key

    @property
    def text(self) -> str:
        """'Up 2.1 points' / 'Down 4 points' / 'Steady' (neutral copy)."""
        if self.delta is None:
            return "Different subjects from last term"
        if self.direction == "steady":
            return "Steady"
        n = abs(self.delta)
        word = "Up" if self.direction == "up" else "Down"
        return f"{word} {_fmt(n)} point{'' if n == 1 else 's'}"


def _fmt(n: float) -> str:
    n = round(n, 1)
    return str(int(n)) if float(n).is_integer() else f"{n:.1f}"


def match_subjects(prev: list[SubjectResult], cur: list[SubjectResult]) -> list[tuple[SubjectResult, SubjectResult]]:
    """Pairs (prev, cur): by id first; then, for template-embedded
    subjects on either side, by case-insensitive name."""
    pairs = []
    prev_by_id = {s.id: s for s in prev if s.source != "template" and s.id}
    used_prev: set[int] = set()
    unmatched = []
    for c in cur:
        p = prev_by_id.get(c.id) if c.source != "template" else None
        if p is not None and id(p) not in used_prev:
            pairs.append((p, c))
            used_prev.add(id(p))
        else:
            unmatched.append(c)
    for c in unmatched:
        name = c.name.strip().lower()
        if not name:
            continue
        for p in prev:
            if id(p) in used_prev:
                continue
            if "template" not in (p.source, c.source):
                continue
            if p.name.strip().lower() == name:
                pairs.append((p, c))
                used_prev.add(id(p))
                break
    return pairs


def compare(prev: CardPoint, cur: CardPoint) -> Change:
    pairs = [(p, c) for p, c in match_subjects(prev.subjects, cur.subjects)
             if p.counted and c.counted]
    subj = {}
    for p, c in pairs:
        d = round(c.pct - p.pct, 1)
        subj[c.key] = SubjectChange(d, direction(d))
    need = LIKE_FOR_LIKE_MIN_SHARE * len(cur.counted)
    if not pairs or len(pairs) < need:
        return Change(prev, None, None, len(pairs), "different_subjects", subj)
    pt = sum(p.total for p, _ in pairs)
    ct = sum(c.total for _, c in pairs)
    prev_pct = sum(p.marks for p, _ in pairs) / pt * 100
    cur_pct = sum(c.marks for _, c in pairs) / ct * 100
    delta = round(cur_pct - prev_pct, 1)
    return Change(prev, delta, direction(delta), len(pairs), None, subj)


def _rank(p: CardPoint):
    """Latest finalised first, then later report date, then created."""
    floor = datetime.min.replace(tzinfo=timezone.utc)

    def aware(dt):
        if dt is None:
            return floor
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return (aware(p.finalized_at), p.report_date or date.min, aware(p.created_at))


def build_series(cards: Iterable[CardPoint]) -> list[CardPoint]:
    """One point per term label (latest finalised wins), oldest first.
    Cards with fewer than 3 marked subjects are not points."""
    best: dict[str, CardPoint] = {}
    for c in cards:
        if not c.is_point:
            continue
        cur = best.get(c.term_key)
        if cur is None or _rank(c) > _rank(cur):
            best[c.term_key] = c
    return sorted(best.values(), key=lambda p: (p.report_date or date.min, _rank(p)))


def previous_point(series: list[CardPoint], card: CardPoint) -> CardPoint | None:
    """The latest point from an earlier term than ``card``."""
    before = [p for p in series
              if p.term_key != card.term_key
              and (p.report_date or date.min) < (card.report_date or date.min)]
    return before[-1] if before else None


def change_for(series: list[CardPoint], card: CardPoint) -> Change | None:
    """'vs last term' for one card (shown from the 2nd point on)."""
    if not card.is_point:
        return None
    prev = previous_point(series, card)
    return compare(prev, card) if prev is not None else None


def _same_scale(points: list[CardPoint]) -> list[tuple[float, float, str]] | None:
    scales = {tuple(_bands(p.grades)) for p in points}
    if len(scales) != 1:
        return None
    only = next(iter(scales))
    return list(only) or None


@dataclass
class Trend:
    points: list[CardPoint]
    latest: CardPoint | None
    latest_change: Change | None
    show_chart: bool
    chart: dict | None


def build_trend(cards: Iterable[CardPoint]) -> Trend:
    """The parent "Progress" card: latest point + change (from 2 points),
    chart data (from 3 points, last 9 terms). Grade bands are drawn only
    when every charted term used the same scale."""
    series = build_series(cards)
    latest = series[-1] if series else None
    change = compare(series[-2], latest) if len(series) >= 2 else None
    shown = series[-CHART_MAX_POINTS:]
    chart = None
    if len(series) >= CHART_MIN_POINTS:
        bands = _same_scale(shown)
        chart = {
            "points": [
                {"label": p.term_title, "short": list(p.term_short),
                 "pct": p.pct_1dp, "grade": p.grade}
                for p in shown
            ],
            "bands": [{"min": lo, "max": hi, "grade": g} for lo, hi, g in (bands or [])],
        }
    return Trend(series, latest, change, chart is not None, chart)
