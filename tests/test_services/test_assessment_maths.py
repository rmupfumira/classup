"""Pure academic maths (docs/assessment-reporting-design.md §4.2)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from app.services import assessment_maths as m
from app.services.assessment_maths import Component as C

ZW = [  # a Zimbabwean junior-school scale with units (1 = best)
    {"min": 80, "max": 100, "grade": "A", "points": 1},
    {"min": 70, "max": 79, "grade": "B", "points": 2},
    {"min": 60, "max": 69, "grade": "C", "points": 3},
    {"min": 50, "max": 59, "grade": "D", "points": 4},
    {"min": 0, "max": 49, "grade": "U", "points": 9},
]


class TestBands:
    def test_inclusive_edges_and_gaps(self):
        assert m.grade_for(80, ZW) == "A"
        assert m.grade_for(79, ZW) == "B"
        assert m.grade_for("79.5", ZW) == "B"      # gap → band below
        assert m.grade_for(69.99, ZW) == "C"
        assert m.grade_for(0, ZW) == "U"
        assert m.grade_for(101, ZW) == ""          # outside the scale
        assert m.grade_for(None, ZW) == ""
        assert m.grade_for(55, []) == ""
        assert m.units_for(86, ZW) == 1

    def test_overlap_last_match_wins_and_bad_rows_ignored(self):
        scale = [{"min": 0, "max": 60, "grade": "X"}, {"min": 50, "max": 100, "grade": "Y"},
                 {"min": "a", "max": 1, "grade": "bad"}, {"min": 0, "max": 1}]
        assert m.grade_for(55, scale) == "Y"
        assert len(m.bands(scale)) == 2


class TestSubject:
    def test_single_paper(self):
        r = m.subject_result([C(100, 73)])
        assert (r.obtained, r.possible, r.rounded, r.complete) == (73, 100, 73, True)

    def test_two_papers_sum(self):
        # English on the reference card: 54/60 + 32/40 = 86/100.
        r = m.subject_result([C(60, 54), C(40, 32)])
        assert r.obtained == 86 and r.possible == 100 and r.rounded == 86

    def test_weighted(self):
        # Paper 1 out of 50 counts 70 %, paper 2 out of 80 counts 30 %.
        r = m.subject_result([C(50, 40, weight=70), C(80, 40, weight=30)], method=m.WEIGHTED)
        assert r.percentage == D("71")             # 80*0.7 + 50*0.3
        assert r.rounded == 71
        # Without weights WEIGHTED falls back to possible marks = SUM.
        r2 = m.subject_result([C(60, 54), C(40, 32)], method=m.WEIGHTED)
        assert r2.rounded == 86
        with pytest.raises(ValueError):
            m.subject_result([C(50, 1, weight=0)], method=m.WEIGHTED)

    def test_missing_never_reweighted(self):
        r = m.subject_result([C(60, 54), C(40, None)])
        assert r.complete is False and r.percentage is None and r.missing == 1
        assert r.counts is False

    def test_absent(self):
        zero = m.subject_result([C(60, 54), C(40, None, status=m.ABSENT)])
        assert zero.rounded == 54 and zero.absent == 1 and zero.counts
        inc = m.subject_result([C(60, 54), C(40, None, status=m.ABSENT)],
                               absent_counts_as=m.ABSENT_INCOMPLETE)
        assert inc.complete is False and inc.percentage is None

    def test_exempt(self):
        one = m.subject_result([C(60, 54), C(40, None, status=m.EXEMPT)])
        assert one.possible == 60 and one.rounded == 90
        allx = m.subject_result([C(60, None, status=m.EXEMPT)])
        assert allx.exempt and not allx.counts

    def test_rounding_half_up(self):
        assert m.subject_result([C(200, 171)]).rounded == 86        # 85.5 → 86 (not banker's 86/… )
        assert m.subject_result([C(200, 169)]).rounded == 85        # 84.5 → 85
        assert m.subject_result([C(3, 2)], dp=1).rounded == D("66.7")

    def test_impossible_marks(self):
        for bad in (C(60, 61), C(60, -1), C(0, 0)):
            with pytest.raises(ValueError):
                m.subject_result([bad])


class TestReferenceCard:
    """Washington Hill Junior School, Grade 4, Term 3 2026."""

    PAPERS = {
        "English": [C(60, 54), C(40, 32)],
        "Indigenous Language": [C(40, 27), C(60, 54)],
        "Maths": [C(60, 57), C(40, 39)],
        "Agriculture, Science & Technology": [C(50, 46), C(50, 48)],
        "Social Science": [C(50, 48), C(50, 48)],
        "Physical Education & Arts": [C(50, 41), C(50, 47)],
    }

    def test_card(self):
        rs = {k: m.subject_result(v) for k, v in self.PAPERS.items()}
        assert [int(r.rounded) for r in rs.values()] == [86, 81, 96, 94, 96, 88]
        total = m.grand_total(rs.values(), grades=ZW)
        assert total.possible == 600
        # The hand-written card says 547 because Indigenous Language was
        # written as 87; the marks add up to 81 → 541.
        assert total.obtained == 541
        assert total.units == 6
        rule = m.OutcomeRule(min_overall_pct=50)
        assert m.outcome(total, rs, rule) == "Pass"

    def test_raw_mode_and_incomplete(self):
        rs = {k: m.subject_result(v) for k, v in self.PAPERS.items()}
        raw = m.grand_total(rs.values(), mode=m.SUM_OF_RAW)
        assert raw.obtained == 541 and raw.possible == 600
        rs["Maths"] = m.subject_result([C(60, 57), C(40, None)])
        t = m.grand_total(rs.values(), grades=ZW)
        assert t.subjects_counted == 5 and t.subjects_incomplete == 1
        assert m.outcome(t, rs, m.OutcomeRule(min_overall_pct=50)) == ""   # never on incomplete


class TestOutcome:
    def _rs(self, *pcts):
        return {i: m.subject_result([C(100, p)]) for i, p in enumerate(pcts)}

    def test_rules(self):
        rs = self._rs(80, 45, 70)
        t = m.grand_total(rs.values(), grades=ZW)
        assert m.outcome(t, rs, None) == ""
        assert m.outcome(t, rs, m.OutcomeRule(min_subjects_passed=3)) == "Fail"
        assert m.outcome(t, rs, m.OutcomeRule(min_subjects_passed=2)) == "Pass"
        assert m.outcome(t, rs, m.OutcomeRule(required_subjects=(0, 1))) == "Fail"
        assert m.outcome(t, rs, m.OutcomeRule(max_total_units=12)) == "Pass"     # 1 + 9 + 2
        assert m.outcome(t, rs, m.OutcomeRule(max_total_units=11, fail_word="Repeat")) == "Repeat"
        rule = m.OutcomeRule.from_settings({"min_overall_pct": 70, "pass_word": "Promoted"})
        assert m.outcome(t, rs, rule) == "Fail"                                   # 65 %
        assert m.OutcomeRule.from_settings({}) is None

    def test_subject_weights_in_overall(self):
        rs = self._rs(100, 50)
        assert m.grand_total(rs.values()).percentage == 75
        assert m.grand_total(rs.values(), weights=[3, 1]).percentage == D("87.5")
