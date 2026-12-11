"""Assessment phase 5: ranking (pure), the school's assessment policy and
ranking runs. docs/assessment-reporting-design.md §5, decisions D1 / D5."""

from __future__ import annotations

import uuid
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.exceptions import ForbiddenException, ValidationException
from app.models.assessment import RankingRun
from app.models.student import Student
from app.services import assessment_maths as maths
from app.services import assessment_policy
from app.services import staff_responsibility_service as resp
from app.services.assessment_results import class_results
from app.services.ranking_service import get_ranking_service
from tests.test_services.test_access_scope import _user, as_user, world  # noqa: F401
from tests.test_services.test_assessment_phase4 import (  # noqa: F401
    _client,
    _exam_for,
    _series,
    _who,
    marking,
    school,
)

ranking = get_ranking_service()


def _sr(pct, *, exempt=False, absent=False, missing=False):
    if exempt:
        comps = [maths.Component(possible=100, status=maths.EXEMPT)]
    elif absent:
        comps = [maths.Component(possible=100, status=maths.ABSENT)]
    elif missing:
        comps = [maths.Component(possible=100)]
    else:
        comps = [maths.Component(possible=100, obtained=pct)]
    return maths.subject_result(comps)


def _subs(*pcts, compulsory=None):
    out = []
    for i, p in enumerate(pcts):
        r = p if isinstance(p, maths.SubjectResult) else _sr(p)
        out.append(maths.LearnerSubject(f"s{i}", r, True if compulsory is None else compulsory[i]))
    return out


BANDS = [{"min": 0, "max": 39, "grade": "U", "points": 9}, {"min": 40, "max": 59, "grade": "C", "points": 6},
         {"min": 60, "max": 79, "grade": "B", "points": 3}, {"min": 80, "max": 100, "grade": "A", "points": 1}]


class TestRank:
    def test_tie_methods(self):
        s = {"a": (1,), "b": (1,), "c": (2,), "d": (3,)}
        assert maths.rank(s) == {"a": 1, "b": 1, "c": 3, "d": 4}
        assert maths.rank(s, ties=maths.TIES_DENSE) == {"a": 1, "b": 1, "c": 2, "d": 3}
        s2 = {"a": (1,), "b": (2,), "c": (2,), "d": (3,)}
        assert maths.rank(s2, ties=maths.TIES_MODIFIED) == {"a": 1, "b": 3, "c": 3, "d": 4}

    def test_unranked_and_empty(self):
        assert maths.rank({"a": None, "b": (5,)}) == {"a": None, "b": 1}
        assert maths.rank({}) == {}
        with pytest.raises(ValueError):
            maths.rank({"a": (1,)}, ties="ODD")

    def test_deterministic_whatever_the_input_order(self):
        a = maths.rank({"x": (1,), "y": (1,), "z": (0,)})
        b = maths.rank({"z": (0,), "y": (1,), "x": (1,)})
        assert a == b == {"z": 1, "x": 2, "y": 2}


class TestRankingEntry:
    pol = maths.RankingPolicy()

    def test_overall_pct_and_order(self):
        e1 = maths.ranking_entry(_subs(80, 70), self.pol)
        e2 = maths.ranking_entry(_subs(90, 50), self.pol)
        assert e1.basis == D("75.0") and e1.complete
        assert maths.rank_learners({"one": e1, "two": e2}) == {"one": 1, "two": 2}

    def test_units_lower_is_better_with_pct_tie_break(self):
        pol = maths.RankingPolicy(basis=maths.BASIS_UNITS)
        a = maths.ranking_entry(_subs(85, 65), pol, grades=BANDS)    # 1 + 3 = 4 units, 75 %
        b = maths.ranking_entry(_subs(95, 61), pol, grades=BANDS)    # 4 units, 78 %
        c = maths.ranking_entry(_subs(50, 50), pol, grades=BANDS)    # 12 units
        assert a.basis == 4
        assert maths.rank_learners({"a": a, "b": b, "c": c}) == {"b": 1, "a": 2, "c": 3}

    def test_grand_total_basis(self):
        pol = maths.RankingPolicy(basis=maths.BASIS_TOTAL)
        e = maths.ranking_entry(_subs(86, 81, 96, 94, 96, 88), pol)
        assert e.basis == 541   # the reference card's real total

    def test_exempt_subject_left_out(self):
        e = maths.ranking_entry(_subs(80, _sr(None, exempt=True)), self.pol)
        assert e.complete and e.basis == D("80.0")

    def test_incomplete_policies(self):
        subs = _subs(80, _sr(None, missing=True))
        assert maths.ranking_entry(subs, self.pol).sort_key is None
        last = maths.ranking_entry(subs, maths.RankingPolicy(incomplete=maths.INCOMPLETE_LAST))
        full = maths.ranking_entry(_subs(10, 10), self.pol)
        assert maths.rank_learners({"last": last, "full": full}) == {"full": 1, "last": 2}
        zero = maths.ranking_entry(subs, maths.RankingPolicy(incomplete=maths.INCOMPLETE_ZERO))
        assert zero.basis == D("40.0") and zero.sort_key is not None

    def test_compulsory_and_best_n(self):
        subs = _subs(90, 30, 70, compulsory=[True, False, True])
        comp = maths.ranking_entry(subs, maths.RankingPolicy(subjects=maths.SUBJECTS_COMPULSORY))
        assert comp.basis == D("80.0")
        best = maths.ranking_entry(subs, maths.RankingPolicy(subjects=maths.SUBJECTS_BEST_N, best_n=2))
        assert best.basis == D("80.0")
        short = maths.ranking_entry(_subs(90, _sr(None, missing=True)),
                                    maths.RankingPolicy(subjects=maths.SUBJECTS_BEST_N, best_n=2))
        assert short.sort_key is None

    def test_absent_from_everything(self):
        subs = _subs(_sr(None, absent=True), _sr(None, absent=True))
        assert maths.ranking_entry(subs, self.pol).sort_key is None
        ranked = maths.ranking_entry(subs, maths.RankingPolicy(rank_absent_all=True))
        assert ranked.absent_all and ranked.basis == 0


class TestPolicy:
    def test_defaults_and_d1_zimbabwe(self):
        assert assessment_policy.policy({})["ranking"]["class_positions"] is False
        zw = assessment_policy.policy({"country": "ZW"})
        assert zw["ranking"]["class_positions"] is True and zw["ranking"]["grade_positions"] is False
        assert zw["report"]["show_fees_owing"] is True       # D4
        assert zw["class_teacher_accepts"] is False          # D5
        saved = assessment_policy.policy({"country": "ZW", "academics": {"ranking": {"class_positions": False}}})
        assert saved["ranking"]["class_positions"] is False and saved["ranking"]["ties"] == "STANDARD"

    def test_clean(self):
        out = assessment_policy.clean({"subject_dp": 1, "ranking": {"ties": "DENSE", "best_n": "3"},
                                       "outcome": {"min_overall_pct": "50"},
                                       "report": {"extras": [" Sport ", "", "Clubs"]}})
        assert out["subject_dp"] == 1 and out["ranking"]["ties"] == "DENSE" and out["ranking"]["best_n"] == 3
        assert out["outcome"]["min_overall_pct"] == 50 and out["report"]["extras"] == ["Sport", "Clubs"]
        assert assessment_policy.clean({"outcome": {"pass_word": "Promoted"}})["outcome"] == {}
        for bad in ({"subject_dp": 3}, {"absent_counts_as": "x"}, {"total_mode": "AVG"},
                    {"ranking": {"basis": "x"}}, {"ranking": {"subjects": "BEST_N"}},
                    {"ranking": {"ties": "x"}}, {"ranking": {"population": "x"}},
                    {"outcome": {"min_overall_pct": 150}}, {"report": {"extras": list("abcdefghi")}}):
            with pytest.raises(ValidationException):
                assessment_policy.clean(bad)


async def _learner(db, school, first, klass):
    s = Student(id=uuid.uuid4(), tenant_id=school["admin"].tenant_id, first_name=first, last_name="Test",
                class_id=klass.id, is_active=True)
    db.add(s)
    await db.flush()
    return s


async def _mark(db, school, exam, subject_id, marks: dict):
    admin = school["admin"]
    with as_user(admin):
        sheet = await marking.sheet(db, exam_id=exam.id, subject_id=subject_id, **_who(admin))
        paper = sheet["papers"][0]["id"]
        cells = [{"student_id": str(sid), "exam_subject_id": paper,
                  **({"status": "ABSENT"} if m == "A" else {"marks": m})} for sid, m in marks.items()]
        await marking.save(db, exam_id=exam.id, subject_id=subject_id, **_who(admin), cells=cells)
    await db.commit()


@pytest_asyncio.fixture
async def ranked(db, school, test_tenant):
    test_tenant.settings = {**(test_tenant.settings or {}),
                            "academics": {"ranking": {"class_positions": True, "grade_positions": True}}}
    cat = await _learner(db, school, "Cat", school["class_a"])
    dan = await _learner(db, school, "Dan", school["class_a"])
    await db.commit()
    s = await _series(db, school)
    exam_a, exam_b = await _exam_for(db, s, school["class_a"]), await _exam_for(db, s, school["class_b"])
    ann, ben = school["child_a"].id, school["child_b"].id
    await _mark(db, school, exam_a, school["maths"], {ann: 80, cat.id: 70, dan.id: 60})
    await _mark(db, school, exam_a, school["english"], {ann: 70, cat.id: 80})        # Dan: English missing
    await _mark(db, school, exam_b, school["maths"], {ben: 90})
    await _mark(db, school, exam_b, school["english"], {ben: 90})
    return {"series": s, "exam_a": exam_a, "exam_b": exam_b, "ann": ann, "ben": ben, "cat": cat.id, "dan": dan.id}


def _by(run, key):
    return {r["student_id"]: r[key] for r in run["results"]}


class TestRankingRuns:
    async def test_class_results(self, db, school, ranked):
        cr = await class_results(db, ranked["exam_a"])
        ann = cr.learner(ranked["ann"])
        assert len(cr.subjects) == 2
        assert ann.total.percentage == D("75.0") and ann.entry.complete
        assert not cr.learner(ranked["dan"]).entry.complete

    async def test_provisional_positions(self, db, school, ranked):
        with as_user(school["admin"]):
            out = await ranking.run(db, ranked["series"], kind="PROVISIONAL", **_who(school["admin"]))
        await db.commit()
        runs = {(r["scope"], r["class_id"]): r for r in out["runs"]}
        a = runs[("CLASS", str(school["class_a"].id))]
        pos = _by(a, "position")
        assert pos[str(ranked["ann"])] == 1 and pos[str(ranked["cat"])] == 1 and pos[str(ranked["dan"])] is None
        assert set(_by(a, "population").values()) == {3}
        grade = next(r for r in out["runs"] if r["scope"] == "GRADE")
        gpos = _by(grade, "position")
        assert gpos[str(ranked["ben"])] == 1 and gpos[str(ranked["ann"])] == 2 and gpos[str(ranked["cat"])] == 2
        assert set(_by(grade, "population").values()) == {4}
        # Same inputs → same hash; a changed mark → a new hash.
        with as_user(school["admin"]):
            again = await ranking.compute(db, ranked["series"], store=False)
        assert {r["inputs_hash"] for r in again["runs"]} == {r["inputs_hash"] for r in out["runs"]}
        await _mark(db, school, ranked["exam_a"], school["maths"], {ranked["cat"]: 71})
        with as_user(school["admin"]):
            changed = await ranking.compute(db, ranked["series"], store=False)
        new_a = next(r for r in changed["runs"] if r["class_id"] == str(school["class_a"].id))
        assert new_a["inputs_hash"] != a["inputs_hash"] and _by(new_a, "position")[str(ranked["cat"])] == 1
        positions = await ranking.positions_for(db, ranked["series"], class_id=school["class_a"].id)
        assert positions[str(ranked["ann"])]["class_position"] == 1
        assert positions[str(ranked["ann"])]["grade_position"] == 2

    async def test_final_uses_accepted_subjects_only(self, db, school, ranked):
        with as_user(school["admin"]):
            out = await ranking.compute(db, ranked["series"], kind="FINAL", store=False)
        assert all(r["position"] is None for run in out["runs"] for r in run["results"])
        admin = school["admin"]
        with as_user(admin):
            for subject in (school["maths"], school["english"]):
                await marking.submit(db, exam_id=ranked["exam_b"].id, subject_id=subject, **_who(admin))
        await db.commit()
        with as_user(admin):
            out = await ranking.run(db, ranked["series"], kind="FINAL", **_who(admin))
        await db.commit()
        b = next(r for r in out["runs"] if r["class_id"] == str(school["class_b"].id))
        assert _by(b, "position")[str(ranked["ben"])] == 1
        latest = await ranking.latest(db, ranked["series"])
        assert {r.kind for r in latest} == {"FINAL"}
        assert (await db.execute(select(RankingRun).where(RankingRun.series_id == ranked["series"].id))).scalars().all()

    async def test_positions_off(self, db, school, test_tenant):
        s = await _series(db, school)
        with as_user(school["admin"]):
            out = await ranking.compute(db, s, store=False)
        assert out["runs"] == []

    async def test_who_may_run(self, db, school, ranked):
        teacher = school["teacher"]
        with as_user(teacher), pytest.raises(ForbiddenException):
            await ranking.run(db, ranked["series"], kind="PROVISIONAL", **_who(teacher))
        with as_user(school["admin"]):
            await resp.assign(db, user_id=teacher.id, responsibility="HEAD", assigned_by=school["admin"].id)
        await db.commit()
        with as_user(teacher):
            out = await ranking.run(db, ranked["series"], kind="PROVISIONAL", **_who(teacher))
        assert out["runs"]


class TestApiAndPages:
    async def test_settings_api(self, db, school):
        async with _client(school["admin"]) as c:
            r = await c.put("/api/v1/assessment-settings", json={"ranking": {"class_positions": True, "ties": "DENSE"}})
            assert r.status_code == 200, r.text
            got = (await c.get("/api/v1/assessment-settings")).json()["data"]
            assert got["ranking"]["ties"] == "DENSE" and got["ranking"]["class_positions"] is True
            assert (await c.put("/api/v1/assessment-settings", json={"subject_dp": 5})).status_code == 422
            assert (await c.get("/assessment/settings")).status_code == 200
        async with _client(school["teacher"]) as c:
            assert (await c.get("/api/v1/assessment-settings")).status_code == 403
            assert (await c.get("/assessment/settings")).status_code == 302

    async def test_rankings_api_and_page(self, db, school, ranked):
        sid = ranked["series"].id
        async with _client(school["admin"]) as c:
            r = await c.post(f"/api/v1/assessment-series/{sid}/rankings", json={"kind": "PROVISIONAL"})
            assert r.status_code == 200, r.text
            assert len((await c.get(f"/api/v1/assessment-series/{sid}/rankings")).json()["data"]) == 3
            page = await c.get(f"/assessment/series/{sid}/positions")
            assert page.status_code == 200 and "Ann" in page.text and "of 3" in page.text
        async with _client(school["teacher"]) as c:
            assert (await c.post(f"/api/v1/assessment-series/{sid}/rankings", json={})).status_code == 403
            assert (await c.get(f"/assessment/series/{sid}/positions")).status_code == 302
