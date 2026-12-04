"""Jurisdiction language rule (owner ruling 2026-12-04): Afrikaans only for
South African schools; every other country is English only.

Covers the rule itself, school knowledge (authoring, PDF upload, approval,
search), the WhatsApp bot's reply language, and the language settings."""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy.orm.attributes import flag_modified

from app.exceptions import ValidationException
from app.models import Tenant, User
from app.models.user import Role
from app.services import whatsapp_ai_bot
from app.services.jurisdiction_service import (
    COUNTRY_REGISTRY,
    resolve_jurisdiction,
    restrict_language,
    tenant_languages,
)
from app.services.knowledge_service import get_knowledge_service
from app.services.wa_bot.engines.ai import _language_rule
from app.utils.security import hash_password

svc = get_knowledge_service()


async def _set_country(db, tenant_id, country: str | None, **extra) -> Tenant:
    tenant = await db.get(Tenant, tenant_id)
    settings = dict(tenant.settings or {})
    if country is None:
        settings.pop("country", None)
    else:
        settings["country"] = country
    settings.update(extra)
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()
    return tenant


@pytest_asyncio.fixture
async def zw_school(db, test_tenant, test_admin):
    """The test school moved to Zimbabwe (English only)."""
    await _set_country(db, test_tenant.id, "ZW")
    return test_tenant


@pytest_asyncio.fixture
async def za_school(db, test_tenant, test_admin):
    await _set_country(db, test_tenant.id, "ZA")
    return test_tenant


# ---------------------------------------------------------------- the rule

def test_only_south_africa_offers_afrikaans():
    assert COUNTRY_REGISTRY["ZA"].languages == ("en", "af")
    for code, country in COUNTRY_REGISTRY.items():
        if code != "ZA":
            assert country.languages == ("en",), code


@pytest.mark.parametrize("value,allowed,expected", [
    ("af", ("en", "af"), "af"),
    ("AF", ("en", "af"), "af"),
    ("af-ZA", ("en", "af"), "af"),
    ("af", ("en",), "en"),
    ("en", ("en",), "en"),
    (None, ("en", "af"), "en"),
    ("", ("en",), "en"),
    ("fr", ("en", "af"), "en"),
])
def test_restrict_language(value, allowed, expected):
    assert restrict_language(value, allowed) == expected


def test_jurisdiction_language_falls_back_to_english_outside_za():
    class T:
        id = None
        settings = {"country": "ZW", "language": "af"}
    jur = resolve_jurisdiction(T())
    assert jur.languages == ("en",) and jur.language == "en"
    T.settings = {"country": "ZA", "language": "af"}
    jur = resolve_jurisdiction(T())
    assert jur.languages == ("en", "af") and jur.language == "af"


async def test_tenant_languages(db, test_tenant):
    tenant = await _set_country(db, test_tenant.id, "KE")
    assert await tenant_languages(db, tenant) == ("en",)
    tenant = await _set_country(db, test_tenant.id, "ZA")
    assert await tenant_languages(db, tenant) == ("en", "af")


# --------------------------------------------------------------- knowledge

async def test_knowledge_languages_follow_country(db, zw_school, za_school):
    # za_school ran last, so the school is in South Africa now.
    tenant = await db.get(Tenant, za_school.id)
    assert await svc.languages_for(db, tenant) == ("en", "af")
    tenant = await _set_country(db, za_school.id, "ZW")
    assert await svc.languages_for(db, tenant) == ("en",)


async def _search(db, tenant_id, query, language):
    from app.services.wa_bot import retrieval

    languages, today = await retrieval.school_scope(db, tenant_id)
    return await retrieval.get_retriever().retrieve(
        db, tenant_id=tenant_id, query=query, language=language, languages=languages,
        today=today)


async def test_afrikaans_document_refused_outside_za(db, zw_school):
    with pytest.raises(ValidationException) as exc:
        await svc.create_authored(db, title="Skooldrag", body="Leerders dra swart skoene.",
                                  language="af")
    assert "South Africa" in str(exc.value.errors)
    version = await svc.create_authored(db, title="Uniform", body="Learners wear black shoes.",
                                        language="en")
    # A document's language is fixed; editing its text still works.
    [section] = await svc.sections(db, version.id)
    edited = await svc.edit_section(db, version.id, section.id,
                                    body="Learners wear black school shoes.")
    assert "school shoes" in edited.body


async def test_afrikaans_pdf_upload_refused_outside_za(db, zw_school):
    with pytest.raises(ValidationException) as exc:
        await svc.upload(db, content=b"%PDF-1.4 not parsed", filename="beleid.pdf",
                         language="af")
    assert any(e["field"] == "language" for e in exc.value.errors)


async def test_afrikaans_document_allowed_in_za(db, za_school):
    version = await svc.create_authored(db, title="Skooldrag", body="Leerders dra swart skoene.",
                                        language="af")
    doc = await svc.get_document(db, version.document_id)
    assert doc.language == "af"


async def test_existing_afrikaans_documents_stop_serving_after_move(db, za_school):
    """An Afrikaans document published while the school was South African
    is neither approved, published nor served once the school is elsewhere."""
    from app.models.knowledge import KnowledgeDocumentVersion

    version = await svc.create_authored(db, title="Eisteddfod", language="af",
                                        body="Alle leerders neem deel aan die eisteddfod.")
    await svc.submit(db, version.id)
    pending = await svc.create_authored(db, title="Sportdag", language="af",
                                        body="Sportdag is in die derde kwartaal.")
    await svc.submit(db, pending.id)
    await svc.approve(db, version.id)
    await svc.publish(db, version.id)
    found = await _search(db, za_school.id, "When is the eisteddfod?", "en")
    assert len(found.hits) == 1 and found.searched_languages == ("en", "af")

    await _set_country(db, za_school.id, "ZW")
    gone = await _search(db, za_school.id, "When is the eisteddfod?", "en")
    assert gone.no_answer and gone.searched_languages == ("en",)
    # A parent whose profile says Afrikaans is searched in English only.
    as_af = await _search(db, za_school.id, "eisteddfod", "af")
    assert as_af.query_language == "en" and as_af.searched_languages == ("en",)
    assert not await svc.has_servable_documents(db, za_school.id)
    with pytest.raises(ValidationException):
        await svc.approve(db, pending.id)
    row = await db.get(KnowledgeDocumentVersion, pending.id)
    await db.refresh(row)
    assert row.status == "IN_REVIEW"


async def test_knowledge_api_rejects_afrikaans_outside_za(db, zw_school):
    from tests.test_services.test_knowledge_api import client_for

    tenant = await db.get(Tenant, zw_school.id)
    settings = dict(tenant.settings or {})
    settings["features"] = {**settings.get("features", {}), "whatsapp_ai_enabled": True}
    tenant.settings = settings
    flag_modified(tenant, "settings")
    await db.commit()
    admin = await _admin(db, zw_school.id)
    async with client_for(admin) as c:
        r = await c.post("/api/v1/knowledge/documents",
                         json={"title": "Skooldrag", "body": "Swart skoene.", "language": "af"})
        assert r.status_code == 422
        r = await c.post("/api/v1/knowledge/documents",
                         json={"title": "Uniform", "body": "Black shoes.", "language": "en"})
        assert r.status_code == 200
        page = await c.get("/settings/knowledge/new")
        assert page.status_code == 200
        assert 'value="af"' not in page.text and 'value="en"' in page.text


# ------------------------------------------------------------ WhatsApp bot

def test_ai_language_rule():
    assert "Afrikaans" in _language_rule("af", ("en", "af"))
    assert "Afrikaans" in _language_rule("en", ("en", "af"))
    rule = _language_rule("en", ("en",))
    assert "Always reply in English" in rule and "Afrikaans" not in rule


def test_legacy_ai_prompt_english_only():
    user = User(id=uuid.uuid4(), first_name="Pat", last_name="Parent")
    za = whatsapp_ai_bot._build_system_prompt(user, "School", [])
    zw = whatsapp_ai_bot._build_system_prompt(user, "School", [], english_only=True)
    assert "Afrikaans" in za and "Shona" in za
    assert "always reply in English" in zw and "Afrikaans" not in zw and "Shona" not in zw


# ---------------------------------------------------------------- settings

async def _admin(db, tenant_id) -> User:
    user = User(id=uuid.uuid4(), tenant_id=tenant_id,
                email=f"lang-{uuid.uuid4().hex[:10]}@test.local",
                password_hash=hash_password("x-Password-1"), first_name="Lang",
                last_name="Admin", role=Role.SCHOOL_ADMIN.value, is_active=True, language="en")
    db.add(user)
    await db.commit()
    return user


async def test_parent_language_coerced_outside_za(db, zw_school):
    from app.services.user_service import get_user_service

    parent = User(id=uuid.uuid4(), tenant_id=zw_school.id,
                  email=f"lang-p-{uuid.uuid4().hex[:8]}@test.local",
                  password_hash=hash_password("x-Password-1"), first_name="Pat",
                  last_name="Parent", role=Role.PARENT.value, is_active=True, language="en")
    db.add(parent)
    await db.commit()
    updated = await get_user_service().update_parent(db, parent.id, language="af")
    assert updated.language == "en"
    await _set_country(db, zw_school.id, "ZA")
    updated = await get_user_service().update_parent(db, parent.id, language="af")
    assert updated.language == "af"


async def test_profile_language_coerced_outside_za(db, zw_school):
    from tests.test_services.test_knowledge_api import client_for

    admin = await _admin(db, zw_school.id)
    async with client_for(admin) as c:
        r = await c.put("/api/v1/auth/me", json={"language": "af"})
        assert r.status_code == 200 and r.json()["data"]["language"] == "en"
        page = await c.get("/profile")
        assert page.status_code == 200
        assert '<option value="af"' not in page.text and '<option value="en"' in page.text
