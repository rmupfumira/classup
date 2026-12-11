"""Zimbabwe: primary schools grade in Units, high schools in letters.

- ``assessment_maths.is_units_scale`` spots a Units scale (1 best … 9),
  and not South Africa's NSC levels (numbers, but 7 is best).
- ``assessment_policy.defaults_for``: a Zimbabwean high school shows no
  Units column by default; a primary school keeps it; a saved choice wins.
- The report card (page, PDF template, fallback PDF): with a Units scale
  the grade column is headed "Units" and the total row shows the
  aggregate units, with no second Units column.
"""

from __future__ import annotations

from app.services import assessment_maths as maths
from app.services import assessment_policy, report_card_pdf
from app.utils.curriculum_packs import ZIMSEC_O_LEVEL, ZIMSEC_PRIMARY_UNITS, is_primary_level, zimsec_scales_for


def _grades(scale):
    return [{"min": b.min, "max": b.max, "grade": b.grade, "points": b.points} for b in scale.bands]


NSC = [{"min": 80, "max": 100, "grade": "7"}, {"min": 70, "max": 79, "grade": "6"},
       {"min": 0, "max": 69, "grade": "1"}]


class TestUnitsScale:
    def test_zimsec_primary_units_is_a_units_scale(self):
        assert maths.is_units_scale(_grades(ZIMSEC_PRIMARY_UNITS))

    def test_letters_are_not(self):
        assert not maths.is_units_scale(_grades(ZIMSEC_O_LEVEL))

    def test_nsc_levels_are_not_units(self):
        assert not maths.is_units_scale(NSC)

    def test_empty_scale_is_not(self):
        assert not maths.is_units_scale([])

    def test_units_for_primary_scale(self):
        assert maths.grade_for(85, _grades(ZIMSEC_PRIMARY_UNITS)) == "2"
        assert maths.units_for(85, _grades(ZIMSEC_PRIMARY_UNITS)) == 2


class TestLevelsAndPacks:
    def test_primary_levels(self):
        assert is_primary_level("GRADE_4", "Grade 4")
        assert is_primary_level("ECD_A", None)
        assert is_primary_level(None, "Grade 7")
        assert not is_primary_level("FORM_2", "Form 2")
        assert not is_primary_level(None, "Form 3")

    def test_scales_by_school_type(self):
        assert zimsec_scales_for("ZW_ZIMSEC", "PRIMARY_SCHOOL") == [ZIMSEC_PRIMARY_UNITS]
        assert zimsec_scales_for("ZW_ZIMSEC", "HIGH_SCHOOL") == [ZIMSEC_O_LEVEL]
        assert zimsec_scales_for("ZW_ZIMSEC", "K12") == [ZIMSEC_O_LEVEL, ZIMSEC_PRIMARY_UNITS]
        assert zimsec_scales_for("ZW_COMBINED", "PRIMARY_SCHOOL") == [ZIMSEC_PRIMARY_UNITS]
        assert zimsec_scales_for("ZW_CAMBRIDGE", "PRIMARY_SCHOOL") == []


class TestPolicyDefaults:
    def test_zw_high_school_hides_units(self):
        p = assessment_policy.policy({"country": "ZW", "education_type": "HIGH_SCHOOL"})
        assert p["report"]["show_units"] is False

    def test_zw_primary_keeps_units(self):
        p = assessment_policy.policy({"country": "ZW", "education_type": "PRIMARY_SCHOOL"})
        assert p["report"]["show_units"] is True

    def test_saved_choice_wins(self):
        p = assessment_policy.policy({"country": "ZW", "education_type": "HIGH_SCHOOL",
                                      "academics": {"report": {"show_units": True}}})
        assert p["report"]["show_units"] is True

    def test_other_countries_unchanged(self):
        assert assessment_policy.policy({"country": "ZA", "education_type": "HIGH_SCHOOL"})["report"]["show_units"]


def _snap(layout, grade="2", units=2):
    return {"school": {"name": "Test School"}, "series": {"name": "End of Term", "term": 1, "academic_year": "2027"},
            "learner": {"first_name": "Ann", "last_name": "Test"}, "class": {"name": "4 Gold"}, "grade": "Grade 4",
            "subjects": [{"name": "Maths", "state": "DONE", "percentage": 85, "grade": grade, "units": units,
                          "components": [{"name": "P1", "possible": 100, "obtained": 85, "status": "ENTERED"}],
                          "comment": None, "comment_by": None}],
            "totals": {"obtained": 85, "possible": 100, "percentage": 85, "units": units},
            "outcome": "", "positions": None, "attendance": None, "extras": [],
            "class_remark": {"text": None}, "head_comment": {"text": None}, "approved": {"by": None, "at": None},
            "fees": None, "layout": layout}


def _html(snap):
    return report_card_pdf._jinja().get_template("report_cards/pdf.html").render(
        **report_card_pdf.view_context(snap, include_fees=False), logo_uri=None)


class TestCardLayout:
    def test_units_scale_heads_grade_column_units(self):
        html = _html(_snap({"show_units": False, "units_scale": True}, grade="2", units=2))
        assert "<th>Units</th>" in html and "<th>Grade</th>" not in html
        assert html.count(">Units<") == 1           # no second Units column

    def test_letters_without_units_column(self):
        html = _html(_snap({"show_units": False, "units_scale": False}, grade="A", units=1))
        assert "<th>Grade</th>" in html and "Units" not in html

    def test_letters_with_units_column_when_school_chooses(self):
        html = _html(_snap({"show_units": True, "units_scale": False}, grade="A", units=1))
        assert "<th>Grade</th>" in html and ">Units<" in html

    def test_old_snapshot_without_flag_still_renders(self):
        html = _html(_snap({"show_units": True}, grade="A", units=1))
        assert "<th>Grade</th>" in html

    def test_fallback_pdf_renders_each_layout(self):
        for layout in ({"show_units": False, "units_scale": True}, {"show_units": False},
                       {"show_units": True}):
            assert report_card_pdf._render_fpdf(_snap(layout), False, None)[:4] == b"%PDF"


class TestPaperLabels:
    def test_two_papers_are_labelled(self):
        snap = _snap({"show_units": False})
        snap["subjects"][0]["components"] = [
            {"name": "Paper 1", "possible": 50, "obtained": 46, "status": "ENTERED"},
            {"name": "Paper 2", "possible": 50, "obtained": 41, "status": "ABSENT"}]
        html = _html(snap)
        assert "Paper 1: 46/50" in html and "Paper 2: Absent" in html and " + " not in html

    def test_one_paper_is_just_the_mark(self):
        html = _html(_snap({"show_units": False}))
        assert "85/100" in html and "P1:" not in html and "Paper 1:" not in html


class TestPaperDrillDown:
    def test_paper_rows_percent_and_weight(self):
        from app.services.report_card_service import _paper_rows

        rows = _paper_rows([maths.Component(possible=50, obtained=46, status="ENTERED", weight=50, name="Paper 1"),
                            maths.Component(possible=50, obtained=41, status="ENTERED", weight=50, name="Paper 2")])
        assert [(r["name"], r["obtained"], r["percentage"], r["weight"]) for r in rows] == [
            ("Paper 1", 46, 92, 50), ("Paper 2", 41, 82, 50)]

    def test_added_up_papers_count_by_possible_marks(self):
        from app.services.report_card_service import _paper_rows

        rows = _paper_rows([maths.Component(possible=40, obtained=30, status="ENTERED"),
                            maths.Component(possible=60, obtained=None, status="ABSENT")])
        assert [r["weight"] for r in rows] == [40, 60]
        assert rows[0]["name"] == "Paper 1" and rows[1]["percentage"] is None

    def test_shares_follow_the_subject_method(self):
        from app.services.report_card_service import _paper_rows

        comps = [maths.Component(possible=60, obtained=54, status="ENTERED", weight=50),
                 maths.Component(possible=40, obtained=32, status="ENTERED", weight=50)]
        assert [r["weight"] for r in _paper_rows(comps, maths.SUM)] == [60, 40]
        assert [r["weight"] for r in _paper_rows(comps, maths.WEIGHTED)] == [50, 50]
        # The shares are the weights the subject result itself uses.
        res = maths.subject_result(comps, method=maths.WEIGHTED)
        assert res.rounded == 85     # 90% × 50 + 80% × 50
