"""Secrets in system_settings are encrypted at rest (audit F-15).

* encrypt/decrypt helpers: authenticated (Fernet), idempotent, nested
  paths, legacy plaintext passes through, wrong key reads as empty;
* key rotation via SETTINGS_ENCRYPTION_OLD_KEYS + ``rotate_all``;
* config: deployed instances refuse to start without a valid key,
  development falls back with a warning;
* every config service stores ciphertext and reads plaintext, and the
  admin responses never carry the secret.

Rows of the shared dev database are snapshotted and put back.
"""

from __future__ import annotations

import copy
import logging

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import delete, select

from app.config import Settings, UnsafeConfigError, settings
from app.database import get_db_context
from app.models import SystemSettings
from app.utils import settings_crypto as sc

GOOD_APP = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718"
GOOD_JWT = "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d9c8b7a6f"
DB = "postgresql+asyncpg://u:p@localhost:5432/x"


@pytest.fixture(autouse=True)
def _fresh_keys():
    sc.reset_cache()
    yield
    sc.reset_cache()


@pytest.fixture
def key(monkeypatch):
    k = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "settings_encryption_key", k)
    monkeypatch.setattr(settings, "settings_encryption_old_keys", "")
    sc.reset_cache()
    return k


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def test_round_trip_and_format(key):
    enc = sc.encrypt_str("s3cret")
    assert enc.startswith("enc:v1:") and "s3cret" not in enc
    assert sc.decrypt_str(enc) == "s3cret"
    # Idempotent: already-encrypted values are left alone.
    assert sc.encrypt_str(enc) == enc
    # Fresh IV each time.
    assert sc.encrypt_str("s3cret") != enc


def test_plaintext_passes_through(key):
    assert sc.decrypt_str("legacy-plain") == "legacy-plain"
    assert sc.decrypt_settings("email_config", {"smtp_password": "plain"}) == {
        "smtp_password": "plain"
    }


def test_only_secret_fields_are_touched_and_input_is_not_mutated(key):
    value = {
        "provider_id": "paystack",
        "is_enabled": True,
        "credentials": {"secret_key": "sk_x", "public_key": "pk_x", "webhook_secret": ""},
    }
    original = copy.deepcopy(value)
    enc = sc.encrypt_settings("payment_gateway_config", value)
    assert value == original
    assert enc["credentials"]["secret_key"].startswith("enc:v1:")
    assert enc["credentials"]["public_key"] == "pk_x"
    assert enc["credentials"]["webhook_secret"] == ""  # empty stays empty
    assert enc["provider_id"] == "paystack" and enc["is_enabled"] is True
    assert sc.decrypt_settings("payment_gateway_config", enc) == original
    # Unknown keys are left alone entirely.
    assert sc.encrypt_settings("platform_defaults", {"x": "y"}) == {"x": "y"}


def test_tampered_or_foreign_value_reads_empty_and_logs_no_value(key, caplog):
    enc = sc.encrypt_settings("ai_config", {"api_key": "sk-ant-zzz"})
    other = Fernet(Fernet.generate_key()).encrypt(b"sk-ant-zzz").decode()
    caplog.set_level(logging.ERROR, logger="app.utils.settings_crypto")
    for bad in (enc["api_key"][:-4] + "AAAA", "enc:v1:" + other):
        assert sc.decrypt_settings("ai_config", {"api_key": bad}) == {"api_key": ""}
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "ai_config" in text and "api_key" in text and "sk-ant-zzz" not in text


def test_old_keys_still_decrypt(monkeypatch):
    old = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "settings_encryption_key", old)
    sc.reset_cache()
    enc = sc.encrypt_str("rotate-me")

    new = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "settings_encryption_key", new)
    monkeypatch.setattr(settings, "settings_encryption_old_keys", f" {old} ")
    sc.reset_cache()
    assert sc.decrypt_str(enc) == "rotate-me"

    monkeypatch.setattr(settings, "settings_encryption_old_keys", "")
    sc.reset_cache()
    with pytest.raises(Exception):
        sc.decrypt_str(enc)


def test_dev_fallback_key_is_stable_and_warns(monkeypatch, caplog):
    monkeypatch.setattr(settings, "settings_encryption_key", None)
    monkeypatch.setattr(sc, "_warned_fallback", False)
    sc.reset_cache()
    caplog.set_level(logging.WARNING, logger="app.utils.settings_crypto")
    enc = sc.encrypt_str("dev-value")
    assert any("SETTINGS_ENCRYPTION_KEY is not set" in r.getMessage() for r in caplog.records)
    sc.reset_cache()
    assert sc.decrypt_str(enc) == "dev-value"

    # Setting a real key later in development keeps old dev values readable.
    monkeypatch.setattr(settings, "settings_encryption_key", Fernet.generate_key().decode())
    sc.reset_cache()
    assert sc.decrypt_str(enc) == "dev-value"


def test_every_provider_password_field_is_encrypted():
    from app.services.gateway_service import PROVIDER_REGISTRY

    covered = set(sc.SECRET_FIELDS["payment_gateway_config"])
    for cls in PROVIDER_REGISTRY.values():
        for field in cls.credential_fields:
            if field.get("type") == "password":
                assert f"credentials.{field['key']}" in covered, (cls.provider_id, field["key"])


def test_migration_field_list_matches():
    import importlib.util
    from pathlib import Path

    path = (Path(__file__).resolve().parents[2] / "alembic" / "versions"
            / "20261202_000301_encrypt_settings_secrets.py")
    spec = importlib.util.spec_from_file_location("mig_000301", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SECRET_FIELDS == sc.SECRET_FIELDS
    assert mod.PREFIX == sc.PREFIX


# ---------------------------------------------------------------------------
# Config refusal
# ---------------------------------------------------------------------------

@pytest.fixture
def clean_env(monkeypatch):
    for name in ("APP_ENV", "APP_DEBUG", "APP_SECRET_KEY", "JWT_SECRET_KEY",
                 "RAILWAY_ENVIRONMENT", "DATABASE_URL", "SETTINGS_ENCRYPTION_KEY",
                 "SETTINGS_ENCRYPTION_OLD_KEYS"):
        monkeypatch.delenv(name, raising=False)


def make(**kw) -> Settings:
    kw.setdefault("database_url", DB)
    kw.setdefault("app_secret_key", GOOD_APP)
    return Settings(_env_file=None, **kw)


@pytest.mark.parametrize("env", ["production", "staging"])
def test_deployed_refuses_without_key(clean_env, env):
    with pytest.raises(UnsafeConfigError, match="SETTINGS_ENCRYPTION_KEY is missing"):
        make(app_env=env, jwt_secret_key=GOOD_JWT)
    assert make(app_env=env, jwt_secret_key=GOOD_JWT,
                settings_encryption_key=Fernet.generate_key().decode()).is_deployed


def test_railway_preview_refuses_without_key(clean_env):
    with pytest.raises(UnsafeConfigError, match="SETTINGS_ENCRYPTION_KEY is missing"):
        make(railway_environment="pr-1", app_env="development", jwt_secret_key=GOOD_JWT)


def test_development_starts_without_key(clean_env):
    assert make().settings_encryption_key is None


@pytest.mark.parametrize("kw,needle", [
    ({"settings_encryption_key": "not-a-key"}, "SETTINGS_ENCRYPTION_KEY is not a valid"),
    ({"settings_encryption_key": "QUFBQQ=="}, "SETTINGS_ENCRYPTION_KEY is not a valid"),
    ({"settings_encryption_old_keys": "bad-old-key"}, "SETTINGS_ENCRYPTION_OLD_KEYS entry 1"),
])
def test_malformed_keys_refused_everywhere(clean_env, kw, needle):
    with pytest.raises(UnsafeConfigError) as exc:
        make(**kw)
    assert needle in str(exc.value)
    for value in kw.values():
        assert value not in str(exc.value)


# ---------------------------------------------------------------------------
# Services store ciphertext, read plaintext, never echo secrets
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def snapshot():
    """Save given system_settings rows and put them back afterwards."""
    saved: dict[str, dict | None] = {}

    async def take(*keys: str):
        async with get_db_context() as db:
            for k in keys:
                row = (await db.execute(
                    select(SystemSettings).where(SystemSettings.key == k)
                )).scalar_one_or_none()
                saved[k] = copy.deepcopy(row.value) if row else None
                if row:
                    await db.delete(row)
            await db.commit()

    yield take

    async with get_db_context() as db:
        for k, value in saved.items():
            await db.execute(delete(SystemSettings).where(SystemSettings.key == k))
            if value is not None:
                db.add(SystemSettings(key=k, value=value))
        await db.commit()


async def _raw(key: str) -> dict:
    async with get_db_context() as db:
        row = (await db.execute(select(SystemSettings).where(SystemSettings.key == key))).scalar_one()
        return row.value


async def test_whatsapp_config_encrypted_at_rest(key, snapshot):
    from app.services import whatsapp_service as ws

    await snapshot(ws.WHATSAPP_SETTINGS_KEY)
    async with get_db_context() as db:
        await ws.save_config(db, {"phone_number_id": "155", "access_token": "EAAG_tok",
                                  "verify_token": "verify_abcd", "app_secret": "meta_sec"})
        await db.commit()
    raw = await _raw(ws.WHATSAPP_SETTINGS_KEY)
    for f in ("access_token", "verify_token", "app_secret"):
        assert sc.is_encrypted(raw[f])
    assert raw["phone_number_id"] == "155"

    async with get_db_context() as db:
        cfg = await ws.get_config(db)
        assert (cfg.access_token, cfg.verify_token, cfg.app_secret) == (
            "EAAG_tok", "verify_abcd", "meta_sec")
        masked = cfg.with_masked_secrets()
        assert "EAAG_tok" not in str(masked) and "meta_sec" not in str(masked)
        # MASKED round trip keeps the stored secret.
        await ws.save_config(db, {"phone_number_id": "155", "access_token": ws.MASKED,
                                  "app_secret": ws.MASKED, "verify_token": masked["verify_token"]})
        await db.commit()
        cfg = await ws.get_config(db)
        assert (cfg.access_token, cfg.verify_token, cfg.app_secret) == (
            "EAAG_tok", "verify_abcd", "meta_sec")


async def test_legacy_plaintext_row_still_works_and_is_encrypted_on_save(key, snapshot):
    from app.services import whatsapp_service as ws

    await snapshot(ws.WHATSAPP_SETTINGS_KEY)
    async with get_db_context() as db:
        db.add(SystemSettings(key=ws.WHATSAPP_SETTINGS_KEY,
                              value={"phone_number_id": "1", "access_token": "plain_tok",
                                     "verify_token": "v", "app_secret": "s"}))
        await db.commit()
        assert (await ws.get_config(db)).access_token == "plain_tok"
        await ws.save_config(db, {"display_phone_number": "+27 21 000 0000"})
        await db.commit()
    raw = await _raw(ws.WHATSAPP_SETTINGS_KEY)
    assert sc.is_encrypted(raw["access_token"]) and sc.is_encrypted(raw["app_secret"])


async def test_ai_config_encrypted_at_rest(key, snapshot):
    from app.services import ai_config

    await snapshot(ai_config.AI_SETTINGS_KEY)
    async with get_db_context() as db:
        await ai_config.save_config(db, {"api_key": "sk-ant-test", "model": "claude-x"})
        await db.commit()
        assert (await ai_config.get_config(db)).api_key == "sk-ant-test"
    raw = await _raw(ai_config.AI_SETTINGS_KEY)
    assert sc.is_encrypted(raw["api_key"]) and raw["model"] == "claude-x"


async def test_gateway_credentials_encrypted_at_rest(key, snapshot):
    from app.services import gateway_service as gs

    await snapshot(gs.GATEWAY_SETTINGS_KEY)
    async with get_db_context() as db:
        await gs.save_config(db, provider_id="yoco", is_enabled=True,
                             credentials={"secret_key": "sk_test_1", "public_key": "pk_test_1",
                                          "webhook_secret": "wh_1"})
        await db.commit()
        cfg = await gs.get_config(db)
        assert cfg.credentials["secret_key"] == "sk_test_1"
        assert "sk_test_1" not in str(cfg.with_masked_secrets())
        # MASKED round trip
        await gs.save_config(db, provider_id="yoco", is_enabled=True,
                             credentials={"secret_key": gs.MASKED, "public_key": "pk_test_1",
                                          "webhook_secret": gs.MASKED})
        await db.commit()
        cfg = await gs.get_config(db)
        assert cfg.credentials["secret_key"] == "sk_test_1"
        assert cfg.credentials["webhook_secret"] == "wh_1"
    raw = await _raw(gs.GATEWAY_SETTINGS_KEY)
    assert sc.is_encrypted(raw["credentials"]["secret_key"])
    assert raw["credentials"]["public_key"] == "pk_test_1"


async def test_vapid_private_key_encrypted_at_rest(key, snapshot):
    from app.services import push_service

    await snapshot(push_service.VAPID_SETTINGS_KEY)
    async with get_db_context() as db:
        out = await push_service.generate_and_store_keypair(
            db, subject="mailto:test@example.com", force=True,
        )
        await db.commit()
        cfg = await push_service.get_vapid_config(db)
        assert cfg.private_pem.startswith("-----BEGIN")
        assert "private_pem" not in out
    raw = await _raw(push_service.VAPID_SETTINGS_KEY)
    assert sc.is_encrypted(raw["private_pem"])
    push_service.reset_cache()


async def test_email_settings_api_encrypts_and_masks(key, snapshot, monkeypatch):
    import uuid

    from app.api.v1 import admin as admin_api
    from app.services.email_service import EMAIL_CONFIG_KEY, _load_email_config
    from app.utils.tenant_context import _current_user_id, _current_user_role

    await snapshot(EMAIL_CONFIG_KEY)
    t_role = _current_user_role.set("SUPER_ADMIN")
    t_user = _current_user_id.set(uuid.uuid4())
    try:
        body = admin_api.EmailConfigRequest(
            provider="smtp", enabled=True, from_email="notifications@example.com",
            from_name="ClassUp", smtp_host="smtp.example.com", smtp_port=587,
            smtp_username="u", smtp_password="smtp-pw-1", smtp_use_tls=True,
            resend_api_key="re_key_1",
        )
        async with get_db_context() as db:
            resp = await admin_api.update_email_settings(request=body, db=db)
            await db.commit()
        assert "smtp-pw-1" not in str(resp.data) and "re_key_1" not in str(resp.data)

        raw = await _raw(EMAIL_CONFIG_KEY)
        assert sc.is_encrypted(raw["smtp_password"]) and sc.is_encrypted(raw["resend_api_key"])

        async with get_db_context() as db:
            got = await admin_api.get_email_settings(db=db)
        assert got.data["smtp_password"] == admin_api.MASKED
        assert "enc:v1:" not in str(got.data)  # ciphertext never sent either

        # The sender sees plaintext.
        cfg = await _load_email_config()
        assert cfg["smtp_password"] == "smtp-pw-1" and cfg["resend_api_key"] == "re_key_1"

        # MASKED round trip keeps the secret.
        body2 = body.model_copy(update={"smtp_password": admin_api.MASKED,
                                        "resend_api_key": admin_api.MASKED})
        async with get_db_context() as db:
            await admin_api.update_email_settings(request=body2, db=db)
            await db.commit()
        cfg = await _load_email_config()
        assert cfg["smtp_password"] == "smtp-pw-1"
    finally:
        _current_user_role.reset(t_role)
        _current_user_id.reset(t_user)


async def test_rotate_all_reencrypts_with_new_key(monkeypatch, snapshot):
    from app.services import ai_config

    # rotate_all rewrites EVERY secret row, so set them all aside: the
    # shared dev database's real configs must never be re-encrypted with
    # a throwaway test key.
    await snapshot(*sc.SECRET_FIELDS)
    old = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "settings_encryption_key", old)
    sc.reset_cache()
    async with get_db_context() as db:
        await ai_config.save_config(db, {"api_key": "sk-rotate"})
        await db.commit()
    before = (await _raw(ai_config.AI_SETTINGS_KEY))["api_key"]

    new = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "settings_encryption_key", new)
    monkeypatch.setattr(settings, "settings_encryption_old_keys", old)
    sc.reset_cache()
    async with get_db_context() as db:
        counts = await sc.rotate_all(db)
        await db.commit()
    assert counts == {ai_config.AI_SETTINGS_KEY: 1}
    after = (await _raw(ai_config.AI_SETTINGS_KEY))["api_key"]
    assert after != before

    # The old key can now be dropped.
    monkeypatch.setattr(settings, "settings_encryption_old_keys", "")
    sc.reset_cache()
    async with get_db_context() as db:
        assert (await ai_config.get_config(db)).api_key == "sk-rotate"
