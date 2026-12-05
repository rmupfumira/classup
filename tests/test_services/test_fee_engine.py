"""Fee rules (app/services/fee_engine.py): pure, no database."""

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS

from app.services import fee_engine as fe

GRADE7, GRADE1 = uuid.uuid4(), uuid.uuid4()
CLASS7A = uuid.uuid4()
PERIOD = fe.Period(start=date(2027, 2, 1), end=date(2027, 2, 28))


def fee(name, amount, **kw):
    base = dict(id=uuid.uuid4(), name=name, amount=Decimal(amount), frequency="MONTHLY",
                applies_to="ALL", class_id=None, grade_level_id=None, category_id=None,
                is_active=True, is_optional=False, effective_from=None, effective_to=None,
                overrides_fee_item_id=None, applies_to_term=None, display_order=0)
    base.update(kw)
    return NS(**base)


def adj(kind, method, value, **kw):
    base = dict(id=uuid.uuid4(), name=None, kind=kind, method=method, value=Decimal(value),
                scope="ALL", grade_level_id=None, class_id=None, student_id=None,
                fee_item_id=None, category_id=None, sibling_position=None,
                effective_from=None, effective_to=None, is_active=True)
    base.update(kw)
    return NS(**base)


def assign(kind, amount=None, **kw):
    return NS(kind=kind, amount=Decimal(amount) if amount else None,
              effective_from=kw.get("effective_from"), effective_to=kw.get("effective_to"))


def learner(**kw):
    base = dict(id=uuid.uuid4(), class_id=CLASS7A, grade_level_id=GRADE7)
    base.update(kw)
    return fe.Learner(**base)


def amounts(charges):
    return [(c.description, c.amount) for c in charges]


def test_grade_version_replaces_the_school_wide_fee():
    school = fee("Tuition", "3000.00")
    g7 = fee("Tuition", "3500.00", applies_to="GRADE", grade_level_id=GRADE7,
             overrides_fee_item_id=school.id)
    got = fe.charges_for(learner(), [school, g7], PERIOD)
    assert amounts(got) == [("Tuition", Decimal("3500.00"))]
    got1 = fe.charges_for(learner(grade_level_id=GRADE1, class_id=None), [school, g7], PERIOD)
    assert amounts(got1) == [("Tuition", Decimal("3000.00"))]


def test_class_version_beats_grade_version():
    school = fee("Tuition", "3000.00")
    g7 = fee("Tuition", "3500.00", applies_to="GRADE", grade_level_id=GRADE7,
             overrides_fee_item_id=school.id)
    c7a = fee("Tuition", "3600.00", applies_to="CLASS", class_id=CLASS7A,
              overrides_fee_item_id=g7.id)
    assert amounts(fe.charges_for(learner(), [school, g7, c7a], PERIOD)) == [
        ("Tuition", Decimal("3600.00"))]


def test_unrelated_fees_both_charged():
    got = fe.charges_for(learner(), [fee("Tuition", "3000"), fee("Stationery", "250")], PERIOD)
    assert len(got) == 2


def test_learner_exempt_and_override():
    t = fee("Tuition", "3000.00")
    assert fe.charges_for(learner(), [t], PERIOD, assignments={t.id: assign("EXEMPT")}) == []
    got = fe.charges_for(learner(), [t], PERIOD, assignments={t.id: assign("OVERRIDE", "1200")})
    assert got[0].amount == Decimal("1200.00")


def test_optional_fee_needs_opt_in():
    aftercare = fee("Aftercare", "900.00", is_optional=True)
    assert fe.charges_for(learner(), [aftercare], PERIOD) == []
    got = fe.charges_for(learner(), [aftercare], PERIOD,
                         assignments={aftercare.id: assign("OPT_IN")})
    assert got[0].amount == Decimal("900.00")


def test_effective_dates():
    old = fee("Tuition", "3000", effective_to=date(2027, 1, 31))
    new = fee("Tuition", "3300", effective_from=date(2027, 2, 1))
    assert amounts(fe.charges_for(learner(), [old, new], PERIOD)) == [
        ("Tuition", Decimal("3300.00"))]


def test_term_pinned_fee():
    trip = fee("Camp", "800", frequency="TERMLY", applies_to_term=2)
    t1 = fe.Period(start=date(2027, 2, 1), term_number=1, term_label="Term 1 2027")
    t2 = fe.Period(start=date(2027, 4, 7), term_number=2, term_label="Term 2 2027",
                   term_year=2027)
    assert fe.charges_for(learner(), [trip], t1) == []
    [c] = fe.charges_for(learner(), [trip], t2)
    assert c.description == "Camp — Term 2 2027" and c.period_key == "T2-2027"


def test_prorata_for_mid_month_joiner():
    t = fee("Tuition", "2800.00")
    joiner = learner(enrollment_date=date(2027, 2, 15))
    [c] = fe.charges_for(joiner, [t], PERIOD, prorate=True)
    assert c.amount == Decimal("1400.00")      # 14 of 28 days
    assert "(from 15 Feb 2027)" in c.description
    [full] = fe.charges_for(joiner, [t], PERIOD, prorate=False)
    assert full.amount == Decimal("2800.00")


def test_sibling_discount_from_second_child():
    t = fee("Tuition", "3000.00")
    rule = adj("SIBLING", "PERCENT", "10", sibling_position=2)
    [eldest] = fe.charges_for(learner(sibling_position=1), [t], PERIOD, adjustments=[rule])
    assert eldest.adjustments == []
    [second] = fe.charges_for(learner(sibling_position=2), [t], PERIOD, adjustments=[rule])
    assert [a.amount for a in second.adjustments] == [Decimal("-300.00")]
    assert second.adjustments[0].line_type == "ADJUSTMENT"


def test_most_specific_rule_per_kind_and_kinds_stack_but_never_exceed_fee():
    t = fee("Tuition", "1000.00")
    me = learner()
    school_bursary = adj("BURSARY", "PERCENT", "20")
    my_bursary = adj("BURSARY", "PERCENT", "50", scope="STUDENT", student_id=me.id)
    staff = adj("STAFF", "FIXED", "700")
    [c] = fe.charges_for(me, [t], PERIOD, adjustments=[school_bursary, my_bursary, staff])
    offs = [a.amount for a in c.adjustments]
    assert offs == [Decimal("-500.00"), Decimal("-500.00")]   # 50% bursary, staff capped
    assert c.amount + sum(offs) == Decimal("0.00")


def test_adjustment_limited_to_one_fee():
    t, s = fee("Tuition", "1000"), fee("Stationery", "200")
    rule = adj("SCHOLARSHIP", "PERCENT", "100", fee_item_id=t.id)
    got = {c.description: c for c in fe.charges_for(learner(), [t, s], PERIOD, adjustments=[rule])}
    assert got["Tuition"].adjustments[0].amount == Decimal("-1000.00")
    assert got["Stationery"].adjustments == []


def test_period_keys():
    p = fe.Period(start=date(2027, 3, 3))
    assert fe.period_key("MONTHLY", p) == "M2027-03"
    assert fe.period_key("WEEKLY", p) == "W2027-09"
    assert fe.period_key("ANNUALLY", p) == "Y2027"
    assert fe.period_key("ONCE_OFF", p) == "ONCE"


def test_sibling_positions_oldest_first():
    a = NS(id=uuid.uuid4(), date_of_birth=date(2015, 1, 1), enrollment_date=None)
    b = NS(id=uuid.uuid4(), date_of_birth=date(2018, 1, 1), enrollment_date=None)
    c = NS(id=uuid.uuid4(), date_of_birth=None, enrollment_date=None)
    pos = fe.sibling_positions([[b, c, a]])
    assert (pos[a.id], pos[b.id], pos[c.id]) == (1, 2, 3)
