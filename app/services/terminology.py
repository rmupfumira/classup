"""School wording: the one place that turns a concept into the words a
school uses (docs/school-finance/terminology.md §4).

Every school shares one data model and one API; only the labels differ.
They live in ``tenant.settings.terminology`` (seeded per school type and
country by ``Tenant.default_settings``, editable in Settings →
Terminology). This module fills in anything a school hasn't set, so a key
added later works for existing schools too.

Templates call the ``term()`` Jinja global::

    {{ term('student') }}          -> learner
    {{ term('student', cap=True) }} -> Learner
    {{ term('school_fees', cap=True) }} -> School fees

Python code (emails, PDFs, WhatsApp text) calls ``term_for(tenant, key)``.
"""

from __future__ import annotations

from typing import Any

# Defaults when a school hasn't chosen a word (singular, plural pairs).
DEFAULT_TERMS: dict[str, str] = {
    "student": "learner",
    "students": "learners",
    "teacher": "teacher",
    "teachers": "teachers",
    "class": "class",
    "classes": "classes",
    "parent": "parent",
    "parents": "parents",
    "principal": "principal",
    "principals": "principals",
    "bursar": "bursar",
    "bursars": "bursars",
    "school_fees": "school fees",
    "campus": "campus",
    "campuses": "campuses",
    "term": "term",
    "terms": "terms",
}

# Shown on Settings → Terminology, in this order: (key, plural key, label).
EDITABLE_TERMS: tuple[tuple[str, str | None, str], ...] = (
    ("student", "students", "Learner / student / child"),
    ("teacher", "teachers", "Teacher"),
    ("class", "classes", "Class / grade / room"),
    ("parent", "parents", "Parent / guardian"),
    ("principal", "principals", "Principal / headmaster"),
    ("bursar", "bursars", "Bursar / finance administrator"),
    ("school_fees", None, "School fees / tuition fees"),
    ("campus", "campuses", "Campus / branch"),
    ("term", "terms", "Term / semester"),
)

MAX_TERM_LENGTH = 40


def terms_for(tenant: Any | None) -> dict[str, str]:
    """All of the school's words, defaults filled in."""
    saved = {}
    if tenant is not None:
        saved = (getattr(tenant, "settings", None) or {}).get("terminology") or {}
    out = dict(DEFAULT_TERMS)
    for key, value in saved.items():
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    return out


def _shape(word: str, cap: bool) -> str:
    """Sentence start (cap) or mid-sentence. Schools often saved their
    words capitalised ("Parents"); mid-sentence that reads as a heading,
    so the first letter is lowered, except for acronyms ("SGB")."""
    if not word:
        return word
    if cap:
        return word[0].upper() + word[1:]
    if word[0].isupper() and not word[:2].isupper():
        return word[0].lower() + word[1:]
    return word


def term_for(tenant: Any | None, key: str, cap: bool = False) -> str:
    """One word for the school, e.g. ``term_for(t, "student", cap=True)``."""
    word = terms_for(tenant).get(key)
    if word is None:
        word = key.replace("_", " ")
    return _shape(word, cap)


def clean_terms(form: dict[str, str]) -> dict[str, str]:
    """Settings input → stored terminology: trimmed, length-capped, blanks
    dropped (a blank falls back to the default)."""
    out: dict[str, str] = {}
    for key, plural, _label in EDITABLE_TERMS:
        for k in (key, plural):
            if not k:
                continue
            value = (form.get(k) or "").strip()[:MAX_TERM_LENGTH]
            if value:
                out[k] = value
    return out


def jinja_term(context, key: str, cap: bool = False) -> str:
    """The ``term()`` template global. Uses the page's ``tenant`` if it has
    one, else the school the request's middleware loaded (no SQL)."""
    tenant = context.get("tenant")
    if tenant is None:
        request = context.get("request")
        tenant = getattr(getattr(request, "state", None), "tenant", None) if request else None
    return term_for(tenant, key, cap=cap)
