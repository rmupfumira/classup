"""The bilingual evaluation set behind scripts/eval_knowledge_search.py is
well formed (design §13.3: ~25 articles and ~60 questions per language,
answerable, paraphrased, misspelt, cross-language and unanswerable)."""

import json
from collections import Counter
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "knowledge_eval.json"


def test_fixture_shape():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    articles = {a["key"]: a for a in data["articles"]}
    assert len(articles) == len(data["articles"])  # unique keys
    per_lang = Counter((a["tenant"], a["language"]) for a in data["articles"])
    assert per_lang[("A", "en")] >= 25 and per_lang[("A", "af")] >= 25
    assert per_lang[("B", "en")] >= 5 and per_lang[("B", "af")] >= 5
    for a in data["articles"]:
        assert a["title"] and a["body"] and len(a["body"]) <= 8000

    questions = data["questions"]
    for lang in ("en", "af"):
        mine = [q for q in questions if q["language"] == lang]
        assert len(mine) >= 60
        types = Counter(q["type"] for q in mine)
        assert set(types) == {"direct", "paraphrase", "misspelt", "cross_language", "unanswerable"}
        assert types["unanswerable"] >= 10
    for q in questions:
        for key in q["expect"]:
            # Expected answers exist and belong to the asking school.
            assert key in articles and articles[key]["tenant"] == q["tenant"], q
        if q["type"] == "cross_language":
            assert all(articles[k]["language"] != q["language"] for k in q["expect"][:1]), q
