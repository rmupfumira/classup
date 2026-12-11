"""Academic calculations — pure, deterministic, Decimal (no floats).

docs/assessment-reporting-design.md §4.2. One module for every number a
term report shows, so the mark sheet, the report card, the PDF, MIS and
ranking can never disagree:

* :func:`band_for` / :func:`grade_for` — the ONE grade-band rule.
* :func:`subject_result` — a subject's papers / components → raw marks,
  aggregate, percentage; absent / exempt / missing handled explicitly.
* :func:`units_for` — grade points ("units", 1 = best in Zimbabwe).
* :func:`grand_total` — the summary line (sum of subject %s, or raw marks).
* :func:`outcome` — Pass / Fail by the school's rule (no hardcoded threshold).

Vocabulary: **raw** marks are what a teacher enters per component;
**weighted** marks are a component's contribution after its weight; the
**aggregate** is the subject total; the **percentage** is the subject's
final %. Rounding is half-up and only where the school says (``dp``).

Nothing here touches the database.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable

# Component statuses (``exam_results.status``).
ENTERED = "ENTERED"
ABSENT = "ABSENT"
EXEMPT = "EXEMPT"
MISSING = "MISSING"          # no row / no mark yet (never stored)
STATUSES = (ENTERED, ABSENT, EXEMPT)

# Aggregation methods.
SUM = "SUM"                  # Σ obtained ÷ Σ possible (a paper's possible marks are its weight)
WEIGHTED = "WEIGHTED"        # Σ (obtained/possible × w) ÷ Σ w
METHODS = (SUM, WEIGHTED)

# What an absent component counts as.
ABSENT_ZERO = "ZERO"
ABSENT_INCOMPLETE = "INCOMPLETE"

HUNDRED = Decimal(100)


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------

def dec(value: Any) -> Decimal | None:
    """A mark / total as Decimal; None for '', None, NaN, bools or text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return None if value.is_nan() else value
    if isinstance(value, float):
        return None if math.isnan(value) else Decimal(repr(value))
    if isinstance(value, int):
        return Decimal(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        out = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return None if out.is_nan() or out.is_infinite() else out


def round_half_up(value: Decimal | None, dp: int = 0) -> Decimal | None:
    """Round half away from zero (school arithmetic, not banker's)."""
    if value is None:
        return None
    q = Decimal(1).scaleb(-dp)
    return value.quantize(q, rounding=ROUND_HALF_UP)


def effective_weight(component: "Component", method: str) -> Decimal:
    """What a paper counts for within its subject: its possible marks when
    the papers are added up (SUM), else its weight (default possible)."""
    if method == SUM or dec(component.weight) is None:
        return dec(component.possible) or Decimal(0)
    return dec(component.weight)


def weight_shares(components, method: str) -> list[Decimal | None]:
    """Each paper's share of the subject in % (the same weights the subject
    result uses) — for showing papers, never for computing a result."""
    ws = [effective_weight(c, method) for c in components]
    total = sum(ws, Decimal(0))
    return [w * HUNDRED / total if total > 0 else None for w in ws]


def percent(obtained: Decimal | None, possible: Decimal | None) -> Decimal | None:
    if obtained is None or possible is None or possible <= 0:
        return None
    return obtained / possible * HUNDRED


# ---------------------------------------------------------------------------
# Grade bands — the one rule
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Band:
    min: Decimal
    max: Decimal
    grade: str
    description: str = ""
    points: Decimal | None = None


def bands(grades: Iterable[Any] | None) -> list[Band]:
    """Grading-system ``grades`` (dicts or objects) → valid bands, in order."""
    out: list[Band] = []
    for g in grades or []:
        get = g.get if isinstance(g, dict) else (lambda k, _g=g: getattr(_g, k, None))
        lo, hi, grade = dec(get("min")), dec(get("max")), get("grade")
        if lo is None or hi is None or grade in (None, ""):
            continue
        out.append(Band(lo, hi, str(grade), str(get("description") or ""), dec(get("points"))))
    return out


def band_for(pct: Any, grades: Iterable[Any] | None) -> Band | None:
    """The band a percentage falls in.

    * Bands are inclusive at both ends; when bands overlap the LAST match
      wins (the report card's long-standing rule).
    * A value in a gap between bands (69.5 with 60–69 and 70–100) takes
      the band BELOW the gap — the learner has not reached the next band.
    * Outside the whole scale, or no value / no scale → None.
    """
    p = dec(pct)
    scale = bands(grades)
    if p is None or not scale:
        return None
    hit = None
    for b in scale:
        if b.min <= p <= b.max:
            hit = b
    if hit is not None:
        return hit
    if p < min(b.min for b in scale) or p > max(b.max for b in scale):
        return None
    below = [b for b in scale if b.max < p]
    return max(below, key=lambda b: b.max) if below else None


def grade_for(pct: Any, grades: Iterable[Any] | None) -> str:
    """Grade letter for a percentage; '' when there is none."""
    b = band_for(pct, grades)
    return b.grade if b else ""


def is_units_scale(grades: Iterable[Any] | None) -> bool:
    """A Units scale: whole-number grades where the top band has the lowest
    number (Zimbabwe primary: 1 best … 9). South Africa's NSC levels are
    numbers too, but 7 is best — that is not units."""
    scale = bands(grades)
    if not scale or not all(b.grade.strip().isdigit() for b in scale):
        return False
    top = max(scale, key=lambda b: b.max)
    return int(top.grade) == min(int(b.grade) for b in scale)


def units_for(pct: Any, grades: Iterable[Any] | None) -> Decimal | None:
    """Grade points ("units") of the band, when the scale defines them."""
    b = band_for(pct, grades)
    return b.points if b else None


# ---------------------------------------------------------------------------
# Subjects
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Component:
    """One paper / practical / coursework mark of a subject."""
    possible: Any
    obtained: Any = None
    status: str | None = None      # ENTERED | ABSENT | EXEMPT | None (= missing)
    weight: Any = None             # WEIGHTED only; defaults to possible marks
    name: str = ""


@dataclass(frozen=True)
class SubjectResult:
    obtained: Decimal | None       # aggregate raw marks (SUM) or weighted marks out of `possible`
    possible: Decimal | None
    percentage: Decimal | None     # unrounded
    rounded: Decimal | None        # rounded to the school's dp
    complete: bool                 # every component has a mark, absence or exemption
    exempt: bool                   # every component exempt → subject not reported / ranked
    missing: int                   # components with no entry yet
    absent: int
    components: tuple = field(default_factory=tuple)

    @property
    def counts(self) -> bool:
        """Contributes to totals and ranking."""
        return self.complete and not self.exempt and self.percentage is not None


def _status(c: Component) -> str:
    if c.status in (ABSENT, EXEMPT):
        return c.status
    return ENTERED if dec(c.obtained) is not None else MISSING


def validate_component(c: Component) -> None:
    """Raise ValueError for an impossible mark (callers turn it into a 422)."""
    possible = dec(c.possible)
    if possible is None or possible <= 0:
        raise ValueError("Possible marks must be more than 0.")
    obtained = dec(c.obtained)
    if _status(c) == ENTERED and (obtained < 0 or obtained > possible):
        raise ValueError(f"Marks must be between 0 and {possible.normalize():f}.")


def subject_result(
    components: Iterable[Component],
    *,
    method: str = SUM,
    absent_counts_as: str = ABSENT_ZERO,
    dp: int = 0,
) -> SubjectResult:
    """Aggregate a subject's components.

    EXEMPT components leave both numerator and denominator. ABSENT counts
    as 0 (``ABSENT_ZERO``) or makes the subject incomplete. A MISSING
    component always makes the subject incomplete — it is never silently
    re-weighted away (that inflated subject marks).
    """
    if method not in METHODS:
        raise ValueError(f"Unknown aggregation method {method!r}.")
    comps = tuple(components)
    for c in comps:
        validate_component(c)
    statuses = [_status(c) for c in comps]
    missing = statuses.count(MISSING)
    absent = statuses.count(ABSENT)
    live = [(c, s) for c, s in zip(comps, statuses) if s != EXEMPT]
    exempt = bool(comps) and not live
    complete = missing == 0 and not (absent and absent_counts_as == ABSENT_INCOMPLETE)
    if not live or not complete:
        return SubjectResult(None, None, None, None, complete and bool(comps), exempt,
                             missing, absent, comps)

    def got(c: Component, s: str) -> Decimal:
        return Decimal(0) if s == ABSENT else dec(c.obtained)

    if method == SUM:
        obtained = sum((got(c, s) for c, s in live), Decimal(0))
        possible = sum((dec(c.possible) for c, _ in live), Decimal(0))
        pct = percent(obtained, possible)
    else:
        weights = [effective_weight(c, method) for c, _ in live]
        if any(w < 0 for w in weights) or sum(weights) <= 0:
            raise ValueError("Weights must be positive.")
        total_w = sum(weights, Decimal(0))
        pct = sum((got(c, s) / dec(c.possible) * HUNDRED * w
                   for (c, s), w in zip(live, weights)), Decimal(0)) / total_w
        possible = HUNDRED
        obtained = pct
    return SubjectResult(obtained, possible, pct, round_half_up(pct, dp), True, False,
                         missing, absent, comps)


# ---------------------------------------------------------------------------
# Summary line + outcome
# ---------------------------------------------------------------------------

SUM_OF_PERCENTAGES = "SUM_OF_PERCENTAGES"   # Zimbabwe card: 6 subjects → /600
SUM_OF_RAW = "SUM_OF_RAW"                   # Σ raw obtained / Σ raw possible


@dataclass(frozen=True)
class GrandTotal:
    obtained: Decimal | None
    possible: Decimal | None
    percentage: Decimal | None
    units: Decimal | None
    subjects_counted: int
    subjects_incomplete: int


def grand_total(
    results: Iterable[SubjectResult],
    *,
    mode: str = SUM_OF_PERCENTAGES,
    grades: Iterable[Any] | None = None,
    dp: int = 0,
    weights: Iterable[Any] | None = None,
) -> GrandTotal:
    """Totals over the subjects that count (complete, not exempt).

    SUM_OF_PERCENTAGES adds each subject's ROUNDED % out of 100 (what the
    card prints, so the printed column adds up). ``weights`` (one per
    result) make some subjects count more in the overall %."""
    rs = list(results)
    ws = list(weights) if weights is not None else [None] * len(rs)
    counted = [(r, dec(w) if dec(w) is not None else Decimal(1)) for r, w in zip(rs, ws) if r.counts]
    incomplete = sum(1 for r in rs if not r.exempt and not r.counts)
    if not counted:
        return GrandTotal(None, None, None, None, 0, incomplete)
    if mode == SUM_OF_PERCENTAGES:
        obtained = sum((r.rounded for r, _ in counted), Decimal(0))
        possible = HUNDRED * len(counted)
        total_w = sum((w for _, w in counted), Decimal(0))
        pct = (sum((r.percentage * w for r, w in counted), Decimal(0)) / total_w) if total_w > 0 else None
    elif mode == SUM_OF_RAW:
        obtained = sum((r.obtained for r, _ in counted), Decimal(0))
        possible = sum((r.possible for r, _ in counted), Decimal(0))
        pct = percent(obtained, possible)
    else:
        raise ValueError(f"Unknown total mode {mode!r}.")
    units = None
    if grades is not None:
        pts = [units_for(r.rounded, grades) for r, _ in counted]
        units = sum(pts, Decimal(0)) if pts and all(p is not None for p in pts) else None
    return GrandTotal(obtained, possible, round_half_up(pct, dp + 1) if pct is not None else None,
                      units, len(counted), incomplete)


@dataclass(frozen=True)
class OutcomeRule:
    """The school's pass rule; every part is optional (all given must hold)."""
    min_overall_pct: Any = None
    max_total_units: Any = None
    min_subjects_passed: int | None = None
    subject_pass_pct: Any = 50
    required_subjects: tuple = ()      # subject keys that must be passed
    pass_word: str = "Pass"
    fail_word: str = "Fail"

    @classmethod
    def from_settings(cls, data: dict | None) -> "OutcomeRule | None":
        if not data:
            return None
        return cls(
            min_overall_pct=data.get("min_overall_pct"),
            max_total_units=data.get("max_total_units"),
            min_subjects_passed=data.get("min_subjects_passed"),
            subject_pass_pct=data.get("subject_pass_pct", 50),
            required_subjects=tuple(data.get("required_subjects") or ()),
            pass_word=data.get("pass_word") or "Pass",
            fail_word=data.get("fail_word") or "Fail",
        )


def outcome(total: GrandTotal, subjects: dict[Any, SubjectResult], rule: OutcomeRule | None) -> str:
    """'' when the school has no rule or the learner's results are incomplete."""
    if rule is None or total.subjects_incomplete or total.subjects_counted == 0:
        return ""
    checks: list[bool] = []
    if dec(rule.min_overall_pct) is not None:
        checks.append(total.percentage is not None and total.percentage >= dec(rule.min_overall_pct))
    if dec(rule.max_total_units) is not None:
        checks.append(total.units is not None and total.units <= dec(rule.max_total_units))
    pass_pct = dec(rule.subject_pass_pct) or Decimal(50)
    passed = {k for k, r in subjects.items() if r.counts and r.rounded >= pass_pct}
    if rule.min_subjects_passed:
        checks.append(len(passed) >= int(rule.min_subjects_passed))
    if rule.required_subjects:
        checks.append(all(k in passed for k in rule.required_subjects))
    if not checks:
        return ""
    return rule.pass_word if all(checks) else rule.fail_word


# ---------------------------------------------------------------------------
# Ranking (design §5) — pure and deterministic
# ---------------------------------------------------------------------------

TIES_STANDARD = "STANDARD"      # 1, 1, 3
TIES_DENSE = "DENSE"            # 1, 1, 2
TIES_MODIFIED = "MODIFIED"      # 1, 2, 2, 4
TIE_METHODS = (TIES_STANDARD, TIES_DENSE, TIES_MODIFIED)


def rank(scores: dict[Any, Any], *, ties: str = TIES_STANDARD) -> dict[Any, int | None]:
    """Positions for ``scores`` (key → sort key, smaller is better; None =
    not ranked). Sort keys may be tuples (tie-breaks). Equal keys share a
    position by ``ties``. Order among equals never depends on the input."""
    if ties not in TIE_METHODS:
        raise ValueError(f"Unknown tie method {ties!r}.")
    ranked = [(k, v) for k, v in scores.items() if v is not None]
    out: dict[Any, int | None] = {k: None for k, v in scores.items() if v is None}
    groups: list[list[Any]] = []
    last = object()
    for k, v in sorted(ranked, key=lambda kv: (kv[1], str(kv[0]))):
        if groups and v == last:
            groups[-1].append(k)
        else:
            groups.append([k])
        last = v
    done = 0
    for i, group in enumerate(groups, start=1):
        if ties == TIES_STANDARD:
            pos = done + 1
        elif ties == TIES_DENSE:
            pos = i
        else:
            pos = done + len(group)
        for k in group:
            out[k] = pos
        done += len(group)
    return out


BASIS_OVERALL = "OVERALL_PCT"
BASIS_TOTAL = "GRAND_TOTAL"
BASIS_UNITS = "UNITS"
BASES = (BASIS_OVERALL, BASIS_TOTAL, BASIS_UNITS)
SUBJECTS_ALL = "ALL"
SUBJECTS_COMPULSORY = "COMPULSORY"
SUBJECTS_BEST_N = "BEST_N"
INCOMPLETE_NOT_RANKED = "NOT_RANKED"
INCOMPLETE_LAST = "LAST"
INCOMPLETE_ZERO = "ZERO"


@dataclass(frozen=True)
class RankingPolicy:
    basis: str = BASIS_OVERALL
    subjects: str = SUBJECTS_ALL
    best_n: int | None = None
    ties: str = TIES_STANDARD
    incomplete: str = INCOMPLETE_NOT_RANKED
    rank_absent_all: bool = False
    total_mode: str = SUM_OF_PERCENTAGES
    dp: int = 0

    @classmethod
    def from_settings(cls, data: dict | None, *, total_mode: str = SUM_OF_PERCENTAGES, dp: int = 0) -> "RankingPolicy":
        d = data or {}
        return cls(
            basis=d.get("basis") if d.get("basis") in BASES else BASIS_OVERALL,
            subjects=d.get("subjects") if d.get("subjects") in (SUBJECTS_ALL, SUBJECTS_COMPULSORY, SUBJECTS_BEST_N) else SUBJECTS_ALL,
            best_n=int(d["best_n"]) if d.get("best_n") else None,
            ties=d.get("ties") if d.get("ties") in TIE_METHODS else TIES_STANDARD,
            incomplete=d.get("incomplete") if d.get("incomplete") in (INCOMPLETE_NOT_RANKED, INCOMPLETE_LAST, INCOMPLETE_ZERO) else INCOMPLETE_NOT_RANKED,
            rank_absent_all=bool(d.get("rank_absent_all", False)),
            total_mode=total_mode,
            dp=dp,
        )


@dataclass(frozen=True)
class LearnerSubject:
    key: Any
    result: SubjectResult
    compulsory: bool = True


@dataclass(frozen=True)
class RankingEntry:
    basis: Decimal | None       # the value ranked on (None = not ranked)
    complete: bool
    absent_all: bool
    sort_key: tuple | None


def _zero_result(r: SubjectResult) -> SubjectResult:
    return SubjectResult(Decimal(0), r.possible or HUNDRED, Decimal(0), Decimal(0), True, False,
                         r.missing, r.absent, r.components)


def ranking_entry(subjects: Iterable[LearnerSubject], policy: RankingPolicy,
                  grades: Iterable[Any] | None = None) -> RankingEntry:
    """What one learner is ranked on, by the school's policy."""
    subs = [s for s in subjects if not s.result.exempt]
    if policy.subjects == SUBJECTS_COMPULSORY:
        subs = [s for s in subs if s.compulsory]
    comps = [c for s in subs for c in s.result.components]
    absent_all = bool(comps) and all(_status(c) == ABSENT for c in comps)
    counted = [s for s in subs if s.result.counts]
    if policy.subjects == SUBJECTS_BEST_N and policy.best_n:
        complete = len(counted) >= policy.best_n
        counted = sorted(counted, key=lambda s: (-s.result.percentage, str(s.key)))[:policy.best_n]
        chosen = [s.result for s in counted]
    else:
        complete = len(counted) == len(subs) and bool(subs)
        chosen = [s.result for s in subs]
        if not complete and policy.incomplete == INCOMPLETE_ZERO:
            chosen = [r if r.counts else _zero_result(r) for r in chosen]
            complete_for_value = True
        else:
            complete_for_value = complete
        if not complete_for_value:
            chosen = [r for r in chosen if r.counts]
    if absent_all and not policy.rank_absent_all:
        return RankingEntry(None, complete, True, None)
    total = grand_total(chosen, mode=policy.total_mode, grades=grades, dp=policy.dp)
    if total.subjects_counted == 0:
        return RankingEntry(None, False, absent_all, None)
    if policy.basis == BASIS_UNITS:
        if total.units is None:
            return RankingEntry(None, complete, absent_all, None)
        basis, key = total.units, (total.units, -(total.percentage or Decimal(0)))
    elif policy.basis == BASIS_TOTAL:
        basis, key = total.obtained, (-total.obtained,)
    else:
        basis, key = total.percentage, (-total.percentage,)
    if not complete:
        if policy.incomplete == INCOMPLETE_NOT_RANKED:
            return RankingEntry(basis, False, absent_all, None)
        if policy.incomplete == INCOMPLETE_LAST:
            return RankingEntry(basis, False, absent_all, (1,))
    return RankingEntry(basis, complete, absent_all, (0, *key))


def rank_learners(entries: dict[Any, RankingEntry], ties: str = TIES_STANDARD) -> dict[Any, int | None]:
    return rank({k: e.sort_key for k, e in entries.items()}, ties=ties)
