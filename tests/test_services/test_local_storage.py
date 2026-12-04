"""Local-disk file storage for development without R2 (FILE_STORAGE=auto/local).

- when it is active (development only, R2 missing or placeholder);
- files saved under the storage folder, never outside it;
- signed, expiring download links and the /dev-files route;
- FileService uses disk instead of R2 when active;
- deployed services refuse FILE_STORAGE=local and never serve from disk.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings, UnsafeConfigError, settings
from app.services import local_storage

GOOD_APP = "4f9a2c7e1b8d3f6a0c5e9b2d7f1a4c8e3b6d0f9a2c5e8b1d4f7a0c3e6b9d2f5a"
GOOD_JWT = "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d9c8b7a6f"
GOOD_KEY = "AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA="


def make(**kw) -> Settings:
    kw.setdefault("database_url", "postgresql+asyncpg://u:p@localhost:5432/x")
    kw.setdefault("app_secret_key", GOOD_APP)
    kw.setdefault("settings_encryption_key", GOOD_KEY)
    return Settings(_env_file=None, **kw)


@pytest.fixture
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "local_file_dir", str(tmp_path))
    monkeypatch.setattr(settings, "file_storage", "local")
    return tmp_path


# --- when it is active -------------------------------------------------------

@pytest.mark.parametrize("kw, local", [
    ({}, True),                                                   # no R2 at all
    ({"r2_account_id": "your-cloudflare-account-id", "r2_access_key_id": "x"}, True),
    ({"r2_account_id": "abc123", "r2_access_key_id": "key"}, False),
    ({"r2_account_id": "abc123", "r2_access_key_id": "key", "file_storage": "local"}, True),
    ({"file_storage": "r2"}, False),
])
def test_active_in_development_only_without_r2(monkeypatch, kw, local):
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "FILE_STORAGE", "APP_ENV",
                 "RAILWAY_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    assert make(**kw).local_file_storage is local


def test_deployed_never_uses_disk_and_refuses_local(monkeypatch):
    for name in ("R2_ACCOUNT_ID", "FILE_STORAGE", "APP_ENV", "RAILWAY_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    assert make(app_env="staging", jwt_secret_key=GOOD_JWT).local_file_storage is False
    with pytest.raises(UnsafeConfigError, match="FILE_STORAGE=local"):
        make(app_env="production", jwt_secret_key=GOOD_JWT, file_storage="local")


# --- files and links -------------------------------------------------------------

def test_relative_folder_is_under_the_project(monkeypatch):
    monkeypatch.setattr(settings, "local_file_dir", ".local-files")
    assert local_storage.base_dir() == (local_storage.PROJECT_ROOT / ".local-files").resolve()
    assert (local_storage.PROJECT_ROOT / "app").is_dir()


def test_put_and_get_round_trip(disk):
    local_storage.put("t1/DOCUMENT/knowledge/a.docx", b"hello")
    assert (disk / "t1" / "DOCUMENT" / "knowledge" / "a.docx").read_bytes() == b"hello"
    assert local_storage.get("t1/DOCUMENT/knowledge/a.docx") == b"hello"


@pytest.mark.parametrize("key", ["../outside.txt", "t1/../../outside.txt"])
def test_keys_cannot_escape_the_folder(disk, key):
    with pytest.raises(ValueError):
        local_storage.put(key, b"x")


def test_links_are_signed_and_expire(disk):
    link = local_storage.url("t1/a.pdf", 'inline; filename="a.pdf"', 60, now=1000)
    token = link.removeprefix(local_storage.URL_PREFIX)
    assert local_storage.verify(token, now=1030) == ("t1/a.pdf", 'inline; filename="a.pdf"')
    assert local_storage.verify(token, now=1061) is None                # expired
    body, sig = token.rsplit(".", 1)
    assert local_storage.verify(body + ".AAAA" + sig[4:], now=1030) is None   # tampered
    assert local_storage.verify("garbage", now=1030) is None


# --- the route and FileService ------------------------------------------------------

@pytest.mark.asyncio
async def test_dev_files_route_serves_a_valid_link(disk):
    from app.main import app

    local_storage.put("t1/DOCUMENT/a.pdf", b"%PDF-1.4 test")
    link = local_storage.url("t1/DOCUMENT/a.pdf", 'attachment; filename="a.pdf"')
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        ok = await client.get(link)
        bad = await client.get(local_storage.URL_PREFIX + "nope.nope")
    assert ok.status_code == 200 and ok.content == b"%PDF-1.4 test"
    assert ok.headers["content-type"] == "application/pdf"
    assert ok.headers["content-disposition"] == 'attachment; filename="a.pdf"'
    assert bad.status_code == 404


@pytest.mark.asyncio
async def test_dev_files_route_is_404_when_disk_storage_is_off(disk, monkeypatch):
    from app.main import app

    local_storage.put("t1/a.pdf", b"x")
    link = local_storage.url("t1/a.pdf", "inline")
    monkeypatch.setattr(settings, "file_storage", "r2")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r = await client.get(link)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_file_service_uses_disk_instead_of_r2(disk):
    from types import SimpleNamespace

    from app.services.file_service import FileService

    svc = FileService()
    svc._client = SimpleNamespace()        # any R2 call would raise AttributeError
    await svc.put_object("t1/DOCUMENT/b.docx", b"doc", "application/octet-stream")
    entity = SimpleNamespace(storage_path="t1/DOCUMENT/b.docx", original_name="b.docx")
    assert await svc.read_bytes(entity) == b"doc"
    assert svc.generate_presigned_url(entity).startswith(local_storage.URL_PREFIX)
