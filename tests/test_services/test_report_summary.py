"""P-ACAD-05: pure report-card maths and the term-to-term trend.

No database: everything here goes through app.services.report_summary.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from app.services import report_summary as rs

BANDS = [
    {"min": 0, "max": 39, "grade": "F"},
    {"min": 40, "max": 49, "grade": "E"},
    {"min": 50, "max": 59, "grade": "D"},
    {"min": 60, "max": 69, "grade": "C"},
    {"min": 70, "max": 79, "grade": "B"},
    {"min": 80, "max": 100, "grade": "A"},
]
SECTION = {"id": "sec-grades", "type": "ACADEMIC_GRADES", "title": "Academic performance"}
IDS = [str(uuid.UUID(int=i + 1)) for i in range(12)]
NAMES = ["Maths", "English", "Science", "History", "Geography", "Art",
         "Music", "Shona", "French", "PE", "ICT", "Biology"]


def subjects(n=5, total=100, start=0, source="class"):
    return [{"id": IDS[i], "name": NAMES[i], "total_marks": total, "source": source}
            for i in range(start, start + n)]


def data(marks: dict, section_id="sec-grades", **extra):
    return {"sections": {section_id: {k: {"marks_obtained": v, "remarks": ""}
                                      for k, v in marks.items()}}, **extra}


def card(marks: dict, *, subj=None, key="Term 1 2026", d=date(2026, 3, 1),
         fin=None, grades=BANDS, rid=None, report_data=None):
    rd = report_data if report_data is not None else data(marks)
    summ = rs.summarise_academic(rd, [SECTION], subj if subj is not None else subjects(len(marks) or 5),
                                 grades)
    return rs.card_point(rid or uuid.uuid4(), d, fin or datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc),
                         summ, key, key.replace(" 20", " · 20"), ("T1", "2026"))


def marks_for(*values, start=0):
    return {IDS[start + i]: v for i, v in enumerate(values)}


# ---------------------------------------------------------------------------
# Card maths (the old Jinja behaviour, kept)
# ---------------------------------------------------------------------------

class TestCardMaths:
    def test_overall_is_weighted_by_totals(self):
        subj = [{"id": IDS[0], "name": "A", "total_marks": 50, "source": "class"},
                {"id": IDS[1], "name": "B", "total_marks": 150, "source": "class"}]
        s = rs.summarise_section(SECTION, data(marks_for(25, 150))["sections"]["sec-grades"], subj, BANDS)
        assert s.total_marks == 200 and s.total_obtained == 175
        assert s.overall_pct == pytest.approx(87.5)
        assert s.overall_grade == "A"
        assert [x.grade for x in s.subjects] == ["D", "A"]

    def test_missing_marks_left_out_of_both_sides(self):
        s = rs.summarise_section(
            SECTION, data(marks_for(80, "", None, "Abs"))["sections"]["sec-grades"],
            subjects(4), BANDS)
        assert [x.counted for x in s.subjects] == [True, False, False, False]
        assert s.total_marks == 100 and s.overall_pct == 80
        assert s.subjects[3].marks_display == "Abs"  # shown as entered
        assert s.subjects[1].grade == ""

    def test_subject_with_no_marks_entry_at_all(self):
        s = rs.summarise_section(SECTION, {}, subjects(3), BANDS)
        assert s.counted == [] and s.overall_pct is None and s.overall_grade == ""

    def test_zero_total_is_skipped_not_a_crash(self):
        subj = subjects(2)
        subj[1]["total_marks"] = 0
        s = rs.summarise_section(SECTION, data(marks_for(70, 5))["sections"]["sec-grades"], subj, BANDS)
        assert s.subjects[1].total is None and not s.subjects[1].counted
        assert s.overall_pct == 70

    def test_missing_template_total_defaults_to_100(self):
        subj = [{"id": "math", "name": "Maths", "source": "template"}]
        s = rs.summarise_section(SECTION, {"math": {"marks_obtained": 45}}, subj, BANDS)
        assert s.subjects[0].total == 100 and s.overall_pct == 45

    def test_string_marks_are_parsed(self):
        s = rs.summarise_section(SECTION, {IDS[0]: {"marks_obtained": "64.5"}}, subjects(1), BANDS)
        assert s.subjects[0].marks == 64.5

    def test_subject_grade_uses_whole_number_rounding(self):
        # 69.6% → 70 → B, as the Jinja card did (round half to even).
        s = rs.summarise_section(SECTION, {IDS[0]: {"marks_obtained": 69.6}}, subjects(1), BANDS)
        assert s.subjects[0].grade == "B"
        assert rs.subject_grade(69.5, BANDS) == "B"   # round(69.5) == 70
        assert rs.subject_grade(68.5, BANDS) == "C"   # round(68.5) == 68

    def test_overall_grade_in_a_gap_takes_band_below(self):
        assert rs.overall_grade(79.5, BANDS) == "B"   # used to get no grade
        assert rs.overall_grade(79.94, BANDS) == "B"
        assert rs.overall_grade(79.96, BANDS) == "A"  # rounds to 80.0
        assert rs.overall_grade(80, BANDS) == "A"

    def test_grade_outside_scale_or_no_scale(self):
        assert rs.grade_for(120, BANDS) == ""
        assert rs.grade_for(50, []) == ""
        assert rs.grade_for(None, BANDS) == ""

    def test_last_matching_band_wins_like_the_card(self):
        overlapping = [{"min": 0, "max": 60, "grade": "X"}, {"min": 50, "max": 100, "grade": "Y"}]
        assert rs.grade_for(55, overlapping) == "Y"

    def test_per_subject_scale_override(self):
        cambridge = [{"min": 0, "max": 89, "grade": "B"}, {"min": 90, "max": 100, "grade": "A*"}]
        summ = rs.summarise_academic(data(marks_for(92, 92)), [SECTION], subjects(2), BANDS,
                                     subject_grades={IDS[1]: cambridge})
        assert [s.grade for s in summ["sec-grades"].subjects] == ["A", "A*"]

    def test_class_subjects_win_over_template_subjects(self):
        section = {**SECTION, "subjects": [{"id": "x", "name": "Old", "total_marks": 50}]}
        summ = rs.summarise_academic(data(marks_for(60)), [section], subjects(1), BANDS)
        assert [s.name for s in summ["sec-grades"].subjects] == ["Maths"]

    def test_template_subjects_used_when_no_class_subjects(self):
        section = {**SECTION, "subjects": [{"id": "x", "name": "Old", "total_marks": 50}],
                   "grading_system": BANDS}
        summ = rs.summarise_academic({"sections": {"sec-grades": {"x": {"marks_obtained": 40}}}},
                                     [section], [], None)
        s = summ["sec-grades"]
        assert s.subjects[0].source == "template" and s.overall_pct == 80 and s.overall_grade == "A"

    def test_resolved_scale_wins_over_template_scale(self):
        section = {**SECTION, "grading_system": [{"min": 0, "max": 100, "grade": "Z"}]}
        summ = rs.summarise_academic(data(marks_for(85)), [section], subjects(1), BANDS)
        assert summ["sec-grades"].overall_grade == "A"

    def test_orm_class_subjects_are_read(self):
        subj = SimpleNamespace(id=uuid.UUID(IDS[0]), name="Maths", default_total_marks=80)
        rows = rs.class_subject_rows([SimpleNamespace(subject=subj, total_marks=None),
                                      SimpleNamespace(subject=subj, total_marks=40)])
        assert [r["total_marks"] for r in rows] == [80, 40]
        assert rows[0]["id"] == IDS[0]

    def test_non_academic_sections_ignored(self):
        assert rs.summarise_academic(data({}), [{"id": "n", "type": "NARRATIVE"}], [], BANDS) == {}


# ---------------------------------------------------------------------------
# Q-T3: totals snapshot
# ---------------------------------------------------------------------------

class TestSnapshot:
    def test_build_snapshot_from_class_subjects(self):
        snap = rs.build_academic_snapshot(
            [SECTION, {"id": "n", "type": "NARRATIVE"}], subjects(2, total=80),
            datetime(2026, 4, 1, tzinfo=timezone.utc))
        assert snap["version"] == 1
        assert snap["sections"] == {"sec-grades": [
            {"id": IDS[0], "name": "Maths", "total_marks": 80, "source": "class"},
            {"id": IDS[1], "name": "English", "total_marks": 80, "source": "class"},
        ]}

    def test_build_snapshot_falls_back_to_template_subjects(self):
        section = {**SECTION, "subjects": [{"id": "m", "name": "Maths", "total_marks": 60}]}
        snap = rs.build_academic_snapshot([section], [])
        assert snap["sections"]["sec-grades"][0] == {
            "id": "m", "name": "Maths", "total_marks": 60, "source": "template"}

    def test_no_academic_section_no_snapshot(self):
        assert rs.build_academic_snapshot([{"id": "n", "type": "NARRATIVE"}], subjects(2)) is None

    def test_snapshot_preferred_over_current_config(self):
        snap = rs.build_academic_snapshot([SECTION], subjects(2, total=50))
        rd = data(marks_for(40, 40), _academic_snapshot=snap)
        # The school later changed both totals to 100.
        summ = rs.summarise_academic(rd, [SECTION], subjects(2, total=100), BANDS)["sec-grades"]
        assert summ.from_snapshot
        assert summ.total_marks == 100 and summ.overall_pct == 80

    def test_snapshot_keeps_a_subject_removed_from_the_class(self):
        snap = rs.build_academic_snapshot([SECTION], subjects(3))
        rd = data(marks_for(50, 60, 70), _academic_snapshot=snap)
        summ = rs.summarise_academic(rd, [SECTION], subjects(2), BANDS)["sec-grades"]
        assert len(summ.counted) == 3

    def test_without_snapshot_current_config_rescoring(self):
        summ = rs.summarise_academic(data(marks_for(40, 40)), [SECTION], subjects(2, total=100), BANDS)
        assert summ["sec-grades"].overall_pct == 40 and not summ["sec-grades"].from_snapshot

    def test_malformed_snapshot_ignored(self):
        rd = data(marks_for(40), _academic_snapshot={"sections": {"sec-grades": "oops"}})
        summ = rs.summarise_academic(rd, [SECTION], subjects(1, total=50), BANDS)["sec-grades"]
        assert not summ.from_snapshot and summ.overall_pct == 80


# ---------------------------------------------------------------------------
# Change rules
# ---------------------------------------------------------------------------

class TestDirection:
    @pytest.mark.parametrize("delta,expected", [
        (3.0, "steady"), (-3.0, "steady"), (0.0, "steady"), (2.9, "steady"),
        (3.1, "up"), (-3.1, "down"), (10, "up"), (-25.5, "down"), (None, None),
    ])
    def test_steady_band_is_plus_minus_three_inclusive(self, delta, expected):
        assert rs.direction(delta) == expected

    def test_band_is_applied_after_rounding_to_1dp(self):
        prev = card(marks_for(50, 50, 50))
        cur = card(marks_for(53.04, 53.04, 53.04), key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        assert ch.delta == 3.0 and ch.direction == "steady" and ch.text == "Steady"
        cur2 = card(marks_for(53.06, 53.06, 53.06), key="Term 2 2026", d=date(2026, 6, 1))
        ch2 = rs.compare(prev, cur2)
        assert ch2.delta == 3.1 and ch2.direction == "up" and ch2.text == "Up 3.1 points"

    def test_down_copy_is_neutral(self):
        prev = card(marks_for(70, 70, 70))
        cur = card(marks_for(66, 66, 66), key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        assert ch.text == "Down 4 points"


class TestCompare:
    def test_per_subject_deltas(self):
        prev = card(marks_for(60, 70, 80))
        cur = card(marks_for(65, 70, 74), key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        got = {k: (v.delta, v.direction, v.text) for k, v in ch.subjects.items()}
        assert got == {IDS[0]: (5.0, "up", "▲ 5"), IDS[1]: (0.0, "steady", "Steady"),
                       IDS[2]: (-6.0, "down", "▼ 6")}
        assert ch.subjects[IDS[0]].sr("Term 1 · 2026") == "up 5 points since Term 1 · 2026"
        assert ch.subjects[IDS[1]].sr("Term 1 · 2026") == "steady since Term 1 · 2026"

    def test_subject_percentages_compare_across_different_totals(self):
        # Child moved class: Maths out of 50 last term, out of 100 now.
        prev_subj = subjects(3, total=50)
        prev = card(marks_for(25, 25, 25), subj=prev_subj)
        cur = card(marks_for(60, 50, 50), key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        assert ch.subjects[IDS[0]].delta == 10.0
        assert ch.delta == pytest.approx(3.3, abs=0.05)

    def test_overall_change_is_like_for_like(self):
        # Last term 4 subjects, this term 5: the new subject (90%) must
        # not inflate the change.
        prev = card(marks_for(50, 50, 50, 50), subj=subjects(4))
        cur = card(marks_for(50, 50, 50, 50, 90), subj=subjects(5), key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        assert ch.delta == 0.0 and ch.shared == 4 and ch.direction == "steady"
        assert cur.pct_1dp == 58.0   # the plotted overall still counts it

    def test_less_than_60_percent_shared_shows_no_change(self):
        prev = card(marks_for(50, 50, 50, 50, 50), subj=subjects(5))
        cur = card(marks_for(60, 60, 60, 60, 60, start=3), subj=subjects(5, start=3),
                   key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)   # 2 of 5 shared = 40%
        assert ch.delta is None and ch.reason == "different_subjects"
        assert ch.text == "Different subjects from last term"
        assert set(ch.subjects) == {IDS[3], IDS[4]}   # arrows still like for like

    def test_exactly_60_percent_shared_is_enough(self):
        prev = card(marks_for(50, 50, 50, 50, 50), subj=subjects(5))
        cur = card(marks_for(60, 60, 60, 60, 60, start=2), subj=subjects(5, start=2),
                   key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)   # 3 of 5 shared
        assert ch.shared == 3 and ch.delta == 10.0

    def test_missing_mark_on_either_side_is_not_compared(self):
        prev = card(marks_for(50, 50, 50, ""), subj=subjects(4))
        cur = card(marks_for(60, 60, 60, 70), subj=subjects(4), key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        assert IDS[3] not in ch.subjects and ch.shared == 3 and ch.delta == 10.0

    def test_template_subjects_match_by_name_case_insensitive(self):
        prev = card({"m": 50, "e": 50, "s": 50}, subj=[
            {"id": "m", "name": "Maths", "total_marks": 100, "source": "template"},
            {"id": "e", "name": "English", "total_marks": 100, "source": "template"},
            {"id": "s", "name": "Science", "total_marks": 100, "source": "template"}])
        cur = card(marks_for(60, 60, 60), subj=[
            {"id": IDS[0], "name": "MATHS ", "total_marks": 100, "source": "class"},
            {"id": IDS[1], "name": "english", "total_marks": 100, "source": "class"},
            {"id": IDS[2], "name": "Science", "total_marks": 100, "source": "class"}],
            key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        assert ch.shared == 3 and ch.delta == 10.0

    def test_db_subjects_never_match_by_name(self):
        other = [{"id": IDS[5 + i], "name": NAMES[i], "total_marks": 100, "source": "class"} for i in range(3)]
        prev = card(marks_for(50, 50, 50, start=5), subj=other)
        cur = card(marks_for(60, 60, 60), key="Term 2 2026", d=date(2026, 6, 1))
        ch = rs.compare(prev, cur)
        assert ch.shared == 0 and ch.delta is None


# ---------------------------------------------------------------------------
# Series / trend
# ---------------------------------------------------------------------------

def term(n, year=2026, pct=50, nsub=4, fin=None, d=None):
    d = d or date(year, n * 3, 15)
    return card(marks_for(*([pct] * nsub)), subj=subjects(nsub), key=f"Term {n} {year}", d=d, fin=fin)


class TestSeries:
    def test_needs_three_marked_subjects(self):
        assert not term(1, nsub=2).is_point
        assert term(1, nsub=3).is_point
        partial = card(marks_for(50, 50, "", ""), subj=subjects(4))
        assert not partial.is_point
        assert rs.build_series([partial]) == []

    def test_duplicate_term_label_latest_finalised_wins(self):
        may = term(2, pct=50, d=date(2026, 5, 15), fin=datetime(2026, 5, 15, 13, tzinfo=timezone.utc))
        aug = term(2, pct=60, d=date(2026, 8, 15), fin=datetime(2026, 8, 15, 13, tzinfo=timezone.utc))
        series = rs.build_series([aug, may])
        assert series == [aug]

    def test_duplicate_term_label_uses_finalised_time_not_report_date(self):
        early_date_late_publish = term(2, pct=50, d=date(2026, 5, 15),
                                       fin=datetime(2026, 9, 1, tzinfo=timezone.utc))
        late_date = term(2, pct=60, d=date(2026, 8, 15), fin=datetime(2026, 8, 16, tzinfo=timezone.utc))
        assert rs.build_series([late_date, early_date_late_publish]) == [early_date_late_publish]

    def test_duplicate_with_too_few_subjects_does_not_win(self):
        good = term(2, pct=50, d=date(2026, 5, 15))
        thin = term(2, pct=90, nsub=2, d=date(2026, 8, 15))
        assert rs.build_series([good, thin]) == [good]

    def test_series_sorted_oldest_first(self):
        t3, t1, t2 = term(3), term(1), term(2)
        assert rs.build_series([t3, t1, t2]) == [t1, t2, t3]

    def test_change_for_superseded_card_compares_with_previous_term(self):
        t1 = term(1, pct=40)
        may = term(2, pct=50, d=date(2026, 5, 15))
        aug = term(2, pct=60, d=date(2026, 8, 15))
        series = rs.build_series([t1, may, aug])
        assert series == [t1, aug]
        assert rs.change_for(series, may).previous is t1
        assert rs.change_for(series, aug).previous is t1
        assert rs.change_for(series, aug).delta == 20.0

    def test_first_card_has_no_change(self):
        t1 = term(1)
        assert rs.change_for(rs.build_series([t1]), t1) is None

    def test_card_with_too_few_subjects_has_no_change(self):
        t1, thin = term(1), term(2, nsub=2)
        assert rs.change_for(rs.build_series([t1, thin]), thin) is None


class TestTrend:
    def test_no_reports(self):
        t = rs.build_trend([])
        assert t.latest is None and t.latest_change is None and not t.show_chart

    def test_one_report_no_change_no_chart(self):
        t = rs.build_trend([term(1)])
        assert t.latest is not None and t.latest_change is None and not t.show_chart

    def test_two_reports_change_but_no_chart(self):
        t = rs.build_trend([term(1, pct=50), term(2, pct=56)])
        assert t.latest_change.delta == 6.0 and t.latest_change.direction == "up"
        assert not t.show_chart and t.chart is None

    def test_three_reports_chart(self):
        t = rs.build_trend([term(1, pct=50), term(2, pct=56), term(3, pct=55)])
        assert t.show_chart
        assert [p["pct"] for p in t.chart["points"]] == [50.0, 56.0, 55.0]
        assert t.chart["points"][0]["label"] == "Term 1 · 2026"
        assert t.chart["points"][0]["grade"] == "D"
        assert [b["grade"] for b in t.chart["bands"]] == ["F", "E", "D", "C", "B", "A"]
        assert t.latest_change.direction == "steady"

    def test_chart_keeps_the_last_nine_terms(self):
        cards = [term(n, year=y, pct=40 + n + (y - 2024) * 3)
                 for y in (2024, 2025, 2026) for n in (1, 2, 3)]
        cards.append(term(4, year=2026, pct=70, d=date(2026, 11, 20)))
        t = rs.build_trend(cards)
        assert len(t.points) == 10 and len(t.chart["points"]) == 9
        assert t.chart["points"][-1]["pct"] == 70.0
        assert t.chart["points"][0]["label"] == "Term 2 · 2024"

    def test_no_bands_when_grading_scales_differ(self):
        other = [{"min": 0, "max": 100, "grade": "P"}]
        a = term(1)
        b = term(2)
        c = card(marks_for(50, 50, 50, 50), subj=subjects(4), key="Term 3 2026",
                 d=date(2026, 9, 15), grades=other)
        t = rs.build_trend([a, b, c])
        assert t.show_chart and t.chart["bands"] == []
        assert t.chart["points"][2]["grade"] == "P"   # each term keeps its own scale

    def test_chart_never_carries_other_children_or_rank(self):
        t = rs.build_trend([term(1), term(2), term(3)])
        flat = repr(t.chart).lower()
        for word in ("rank", "position", "average", "class"):
            assert word not in flat
