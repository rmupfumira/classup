"""The school's assessment policy: ``tenant.settings.academics``.

One place for the defaults and the validation of everything the report
pipeline reads (design §4.2, §5, §6, owner decisions D1, D4, D5):

- rounding (``subject_dp``), ``absent_counts_as``, ``total_mode``;
- ``outcome`` (pass rule, ``assessment_maths.OutcomeRule``);
- ``class_teacher_accepts`` (D5: False = a submitted subject is accepted
  at once), ``comments_required`` (a subject comment per learner);
- ``ranking`` (D1: class positions on for Zimbabwean schools, grade off);
- ``report`` (which blocks the card shows; D4: fees on by default).
"""

from __future__ import annotations

import copy
from typing import Any

from app.exceptions import ValidationException
from app.services import assessment_maths as maths

RANKING_DEFAULTS: dict[str, Any] = {
    "class_positions": False,          # D1: True by default for ZW (see defaults_for)
    "grade_positions": False,
    "basis": maths.BASIS_OVERALL,
    "subjects": maths.SUBJECTS_ALL,
    "best_n": None,
    "ties": maths.TIES_STANDARD,
    "incomplete": maths.INCOMPLETE_NOT_RANKED,
    "rank_absent_all": False,
    "population": "ROSTER",            # ROSTER | RANKED — the "out of N"
    "show_to_parents": True,
}

REPORT_DEFAULTS: dict[str, Any] = {
    "show_positions": True,
    "show_units": True,
    "show_attendance": True,
    "show_fees_owing": True,           # D4
    "show_next_term_fees": True,       # D4
    "extras": ["Sport", "Hobbies", "Conduct"],
}

DEFAULTS: dict[str, Any] = {
    "subject_dp": 0,
    "absent_counts_as": maths.ABSENT_ZERO,
    "total_mode": maths.SUM_OF_PERCENTAGES,
    "outcome": {},
    "class_teacher_accepts": False,
    "comments_required": False,
    "ranking": RANKING_DEFAULTS,
    "report": REPORT_DEFAULTS,
}


def _country(settings: dict) -> str:
    return str(settings.get("country") or (settings.get("jurisdiction") or {}).get("country") or "").upper()


def defaults_for(settings: dict | None) -> dict:
    d = copy.deepcopy(DEFAULTS)
    if _country(settings or {}) == "ZW":
        d["ranking"]["class_positions"] = True
        # Zimbabwe: high schools grade in letters, so no Units column;
        # primary schools grade in Units (their grade column is the unit).
        if str((settings or {}).get("education_type") or "").upper() == "HIGH_SCHOOL":
            d["report"]["show_units"] = False
    return d


def policy(settings: dict | None) -> dict:
    """The effective policy (defaults merged with what the school saved)."""
    settings = settings or {}
    saved = settings.get("academics") or {}
    out = defaults_for(settings)
    for k, v in saved.items():
        if k in ("ranking", "report") and isinstance(v, dict):
            out[k].update(v)
        elif k in out:
            out[k] = v
    return out


def ranking_policy(p: dict) -> maths.RankingPolicy:
    return maths.RankingPolicy.from_settings(p.get("ranking"), total_mode=p.get("total_mode"),
                                             dp=int(p.get("subject_dp") or 0))


def outcome_rule(p: dict) -> maths.OutcomeRule | None:
    return maths.OutcomeRule.from_settings(p.get("outcome"))


def _err(field: str, message: str):
    raise ValidationException([{"field": field, "message": message}])


def _num(value, field, lo, hi, *, integer=False):
    if value in (None, ""):
        return None
    try:
        n = int(value) if integer else float(value)
    except (TypeError, ValueError):
        _err(field, "Enter a number.")
    if not lo <= n <= hi:
        _err(field, f"Must be between {lo} and {hi}.")
    return n


def clean(data: dict, current: dict | None = None) -> dict:
    """Validate a submitted policy (partial is fine); returns the full policy
    to store under ``settings.academics``."""
    out = copy.deepcopy(current or DEFAULTS)
    if "subject_dp" in data:
        out["subject_dp"] = _num(data["subject_dp"], "subject_dp", 0, 1, integer=True) or 0
    if "absent_counts_as" in data:
        v = str(data["absent_counts_as"] or "").upper()
        if v not in (maths.ABSENT_ZERO, maths.ABSENT_INCOMPLETE):
            _err("absent_counts_as", "Choose zero or incomplete.")
        out["absent_counts_as"] = v
    if "total_mode" in data:
        if data["total_mode"] not in (maths.SUM_OF_PERCENTAGES, maths.SUM_OF_RAW):
            _err("total_mode", "Choose how the grand total adds up.")
        out["total_mode"] = data["total_mode"]
    for flag in ("class_teacher_accepts", "comments_required"):
        if flag in data:
            out[flag] = bool(data[flag])
    if "outcome" in data:
        o = data["outcome"] or {}
        rule = {
            "min_overall_pct": _num(o.get("min_overall_pct"), "outcome.min_overall_pct", 0, 100),
            "max_total_units": _num(o.get("max_total_units"), "outcome.max_total_units", 0, 1000),
            "min_subjects_passed": _num(o.get("min_subjects_passed"), "outcome.min_subjects_passed", 0, 30, integer=True),
            "subject_pass_pct": _num(o.get("subject_pass_pct"), "outcome.subject_pass_pct", 0, 100) or 50,
            "required_subjects": [str(s) for s in (o.get("required_subjects") or [])][:30],
            "pass_word": (str(o.get("pass_word") or "Pass").strip())[:30] or "Pass",
            "fail_word": (str(o.get("fail_word") or "Fail").strip())[:30] or "Fail",
        }
        has_rule = any(rule[k] not in (None, 0) for k in ("min_overall_pct", "max_total_units", "min_subjects_passed")) \
            or rule["required_subjects"]
        out["outcome"] = rule if has_rule else {}
    if "ranking" in data:
        r = {**out["ranking"], **(data["ranking"] or {})}
        for flag in ("class_positions", "grade_positions", "rank_absent_all", "show_to_parents"):
            r[flag] = bool(r.get(flag))
        if r["basis"] not in maths.BASES:
            _err("ranking.basis", "Choose what positions are based on.")
        if r["subjects"] not in (maths.SUBJECTS_ALL, maths.SUBJECTS_COMPULSORY, maths.SUBJECTS_BEST_N):
            _err("ranking.subjects", "Choose which subjects count.")
        r["best_n"] = _num(r.get("best_n"), "ranking.best_n", 1, 30, integer=True)
        if r["subjects"] == maths.SUBJECTS_BEST_N and not r["best_n"]:
            _err("ranking.best_n", "Say how many best subjects count.")
        if r["ties"] not in maths.TIE_METHODS:
            _err("ranking.ties", "Choose how ties are numbered.")
        if r["incomplete"] not in (maths.INCOMPLETE_NOT_RANKED, maths.INCOMPLETE_LAST, maths.INCOMPLETE_ZERO):
            _err("ranking.incomplete", "Choose what happens to incomplete results.")
        if r.get("population") not in ("ROSTER", "RANKED"):
            _err("ranking.population", "Choose who counts in 'out of'.")
        out["ranking"] = {k: r[k] for k in RANKING_DEFAULTS}
    if "report" in data:
        rp = {**out["report"], **(data["report"] or {})}
        for flag in ("show_positions", "show_units", "show_attendance", "show_fees_owing", "show_next_term_fees"):
            rp[flag] = bool(rp.get(flag))
        extras = [str(e).strip()[:40] for e in (rp.get("extras") or []) if str(e).strip()]
        if len(extras) > 8:
            _err("report.extras", "At most 8 extra fields.")
        rp["extras"] = extras
        out["report"] = {k: rp[k] for k in REPORT_DEFAULTS}
    return out


async def load(db, tenant_id) -> dict:
    from sqlalchemy import select

    from app.models.tenant import Tenant
    settings = (await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))).scalar_one_or_none()
    return policy(settings)


async def save(db, tenant_id, data: dict) -> dict:
    from sqlalchemy import select

    from app.models.tenant import Tenant
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update())).scalar_one()
    settings = dict(tenant.settings or {})
    new = clean(data, policy(settings))
    settings["academics"] = new
    tenant.settings = settings
    await db.flush()
    return new
