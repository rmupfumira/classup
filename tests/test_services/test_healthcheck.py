"""Docker HEALTHCHECK script and Railway health config (audit F-26)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _mod():
    spec = importlib.util.spec_from_file_location("classup_healthcheck",
                                                  ROOT / "scripts" / "healthcheck.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dockerfile_has_a_healthcheck_using_the_script():
    text = (ROOT / "Dockerfile").read_text()
    assert "HEALTHCHECK" in text and "scripts/healthcheck.py" in text


def _iac_service(name: str) -> str:
    """The ``service("<name>", {...})`` block of .railway/railway.ts."""
    text = (ROOT / ".railway" / "railway.ts").read_text()
    start = text.index(f'service("{name}"')
    return text[start:text.index("});", start)]


def test_railway_web_uses_readiness_and_worker_has_none():
    assert 'healthcheck: "/health/ready"' in _iac_service("classup")
    assert "healthcheck" not in _iac_service("classup-worker")


@pytest.mark.parametrize("env,cmdline,worker", [
    ({"WORKER_MODE": "true"}, "", True),
    ({}, "/opt/venv/bin/python /opt/venv/bin/arq app.worker.WorkerSettings", True),
    ({}, "/opt/venv/bin/python /opt/venv/bin/uvicorn app.main:app", False),
    ({"WORKER_MODE": "false"}, "", False),
])
def test_worker_detection(monkeypatch, env, cmdline, worker):
    mod = _mod()
    monkeypatch.delenv("WORKER_MODE", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(mod, "_pid1_cmdline", lambda: cmdline)
    assert mod.is_worker_container() is worker


def test_web_probe(monkeypatch):
    mod = _mod()
    monkeypatch.setattr(mod, "is_worker_container", lambda: False)

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    urls = []

    def fake_open(url, timeout):
        urls.append(url)
        return Resp()

    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_open)
    assert mod.main() == 0 and urls == ["http://127.0.0.1:8123/health"]

    def down(url, timeout):
        raise ConnectionRefusedError()

    monkeypatch.setattr(mod.urllib.request, "urlopen", down)
    assert mod.main() == 1
