"""Design §21.5 (DT3): the webhook simulator's safety refusals, signing and
grading. No database, app or network."""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from scripts.wa_sim import common
from scripts.wa_sim.suite import grade


@pytest.mark.parametrize("url, ok", [
    ("postgresql+asyncpg://u:p@localhost:5432/classup_wa_sim", True),
    ("postgresql+asyncpg://u:p@127.0.0.1/classup_wa_sim", True),
    ("postgresql+asyncpg://u:p@localhost:5432/classup", False),             # the dev database
    ("postgresql+asyncpg://u:p@db.railway.internal:5432/x_wa_sim", False),  # not local
])
def test_database_must_be_the_local_sim_database(url, ok):
    if ok:
        common.check_database_url(url)
    else:
        with pytest.raises(common.UnsafeSimulation):
            common.check_database_url(url)


@pytest.mark.parametrize("env", [
    {"APP_ENV": "staging"},
    {"APP_ENV": "production"},
    {"APP_ENV": "development", "RAILWAY_ENVIRONMENT": "staging"},
    {"APP_ENV": "development", "WHATSAPP_API_URL": "https://graph.facebook.com/v21.0"},
])
def test_environment_refusals(env):
    with pytest.raises(common.UnsafeSimulation):
        common.check_environment(env)


def test_local_mock_in_development_is_allowed():
    common.check_environment({"APP_ENV": "development",
                              "WHATSAPP_API_URL": "http://127.0.0.1:8765"})


def test_payload_is_signed_like_meta():
    body = common.webhook_payload("27820000101", common.text_message("hi"),
                                  message_id="wamid.X", ts=1)
    msg = json.loads(body)["entry"][0]["changes"][0]["value"]
    assert msg["metadata"]["phone_number_id"] == common.PHONE_NUMBER_ID
    assert msg["messages"][0] == {"from": "27820000101", "id": "wamid.X", "timestamp": "1",
                                  "type": "text", "text": {"body": "hi"}}
    expected = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert common.sign(body, "s3cret") == expected


def test_ids_are_deterministic():
    assert common.sid("user", "amara") == common.sid("user", "amara")
    assert common.sid("user", "amara") != common.sid("user", "naledi")


def _step(*, outcome="REPLIED_AI", reason=None, calls=(), text="", citations=(), iterations=1):
    return {"webhook_status": 200, "timed_out": False,
            "turns": [{"outcome": outcome, "reason": reason, "iterations": iterations,
                       "mode": "AI", "route": "ai", "citations": list(citations)}],
            "llm_calls": [{"tool_calls": list(calls)}],
            "parts": [{"body_text": text, "payload": {}, "state": "SENT"}]}


def test_grade_passes_a_correct_answer():
    sc = {"expect": {"ai": True, "outcome_in": ["REPLIED_AI"], "tools_all": ["get_attendance"],
                     "args": [{"tool": "get_attendance", "key": "child", "value": "c1"}],
                     "regex_any": ["(?i)absent"]}}
    step = _step(calls=[{"name": "get_attendance", "input": {"child": "c1"}},
                        {"name": "respond", "input": {}}], text="Lerato was absent today.")
    r = grade(sc, [step])
    assert r["ok"], r["failures"]
    assert (r["args_ok"], r["args_total"]) == (1, 1)


def test_grade_catches_wrong_child_leak_and_no_ai():
    sc = {"expect": {"ai": True, "tools_all": ["get_attendance"],
                     "args": [{"tool": "get_attendance", "key": "child", "value": "c1"}],
                     "not_regex": ["(?i)themba"]}}
    step = _step(calls=[{"name": "get_attendance", "input": {"child": "c2"}}],
                 text="Themba was absent.")
    r = grade(sc, [step])
    assert not r["ok"]
    assert any("child=c1" in f for f in r["failures"])
    assert any("themba" in f for f in r["failures"])
    blocked = grade({"expect": {"ai": False}}, [_step(iterations=2)])
    assert "AI ran for a sender who must not reach it" in blocked["failures"]
