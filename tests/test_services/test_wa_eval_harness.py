"""The offline answer evaluation (``scripts/eval_wa_answers.py``, P1):
every golden conversation in ``tests/fixtures/wa_golden`` passes with
answer modes on, no unsupported claim reaches the parent, and the set
covers what P1 asks for. With answer modes off the same cases expose the
gaps the modes close (so the harness discriminates). Fake LLM only; no
database."""

from __future__ import annotations

from collections import Counter

import pytest

from scripts import eval_wa_answers as harness

CASES = harness.load_cases()
REQUIRED_CATEGORIES = {"data", "knowledge", "mixed", "multi_child", "unanswerable", "injection"}


def test_golden_set_size_and_coverage():
    per_language = Counter(lang for lang, _ in CASES)
    assert set(per_language) == {"en", "af"}
    assert all(n >= 20 for n in per_language.values()), per_language
    # Design 10.4 / 15.3 target: 50 per language. English meets it;
    # Afrikaans is on hold (owner decision).
    assert per_language["en"] >= 50, per_language
    for lang in ("en", "af"):
        categories = {c["category"] for la, c in CASES if la == lang}
        assert REQUIRED_CATEGORIES <= categories, (lang, categories)
    ids = [c["id"] for _, c in CASES]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("language, case", CASES, ids=[c["id"] for _, c in CASES])
async def test_golden_case(language, case):
    result = await harness.run_case(case, language=language)
    assert result.ok, result.failures
    assert not result.unsupported


async def test_every_mode_is_exercised_and_bad_answers_are_caught():
    results = await harness.run_all(CASES)
    report = harness.summary(results)
    for lang, s in report.items():
        assert s["passed"] == s["cases"], (lang, s["failed"])
        assert s["unsupported_claims"] == 0
        assert s["bad_responds_caught"] >= 10
        assert {"DATA", "KNOWLEDGE", "MIXED", "CONVERSATIONAL", "NO_ANSWER"} <= set(s["modes"])


async def test_answer_modes_off_lets_the_gaps_through():
    """The previous composer rules: missing citations, over-long and
    status-implying prose and invented policy after an empty search pass,
    so the expectations written for answer modes fail."""
    results = await harness.run_all(CASES, answer_modes=False)
    failed = {r.id for r in results if not r.ok}
    for case_id in ("en-knowledge-missing-citation", "en-data-status-implied",
                    "en-data-long-prose", "en-unanswerable-invented-twice",
                    "af-knowledge-cross-language", "af-data-status-implied",
                    "en-data-in-credit", "en-data-no-fees-billed", "en-data-capability-timeout",
                    "en-injection-announcement-instructions", "en-data-payment-history",
                    "en-knowledge-word-doc-citation", "en-knowledge-close-boundary",
                    "en-mixed-uniform-and-balance"):
        assert case_id in failed
    assert any(r.unsupported for r in results)
