"""Anonymous and owner paths use the same current register; fixtures only."""
from __future__ import annotations

import base64
import io

import pytest
from console_kit import client, console_app
from dashboard.auth import OWNER_ID
from dashboard.console import family_public
from PIL import Image
from vera_shared import family
from vera_shared.graph import repo
from vera_shared.knowledge.entity_keys import entity_key
from wiki_kit import add_entity, add_event, add_fact, knowledge_tables

pytestmark = pytest.mark.asyncio
PUBLIC = "/console/family-tree"
PREVIEW = "/console/family-tree-preview"
SETTING = "/console/api/family-public"
WIKI = "/console/api/vera/wiki/"


async def test_family_wiki_module_resolves_owner_by_alias_and_requires_owner_session(sqlite_db):
    await knowledge_tables()
    name = "Синтетический тёзка"
    owner = await repo.upsert_entity(type="person", name=name, source="telegram", identifier=f"user:{OWNER_ID}")
    homonym = await add_entity(name)
    await add_fact(entity_key(owner), await add_event("actual-owner"), "Профиль владельца",
                   key="actual-owner", status="confirmed")
    await add_fact(entity_key(homonym), await add_event("homonym"), "Профиль тёзки", key="homonym", status="confirmed")
    app = console_app()
    async with client(app, signed_in=False) as anon, client(app) as authorized:
        assert (await anon.get(WIKI + "owner")).status_code == 401
        assert (await anon.get("/console/api/family")).status_code == 401
        own = (await authorized.get(WIKI + "owner")).json()
        assert own["owner_page"] is True and own["key"] == entity_key(owner)
        assert [item["text"] for item in own["items"]] == ["Профиль владельца"]
        assert (await authorized.get(WIKI + entity_key(owner))).json() == own
        other = (await authorized.get(WIKI + entity_key(homonym))).json()
        assert "owner_page" not in other and [item["text"] for item in other["items"]] == ["Профиль тёзки"]


@pytest.fixture
def flag(monkeypatch):
    stored = {}

    async def get(key, default):
        return stored.get(key, default)

    async def set_value(key, value):
        stored[key] = value

    monkeypatch.setattr(family_public.control, "get_control", get)
    monkeypatch.setattr(family_public.control, "set_control", set_value)
    return stored


def synthetic_photo(color: str = "teal") -> str:
    im = Image.new("RGB", (8, 8), color)
    exif = im.getexif()
    exif[0x010E] = "fixture-private-metadata"
    target = io.BytesIO()
    im.save(target, format="JPEG", exif=exif)
    return base64.b64encode(target.getvalue()).decode("ascii")


async def test_family_public_gate_owner_preview_and_live_updates(sqlite_db, flag):
    app = console_app()
    archive = await family.save("sources", {
        "title": "Публичный архив", "url": "https://uk.wikisource.org/wiki/Архів:Тестове_джерело",
        "notes": "fixture-private-source-notes",
    }, actor="fixture-author")
    private = await family.save("sources", {
        "title": "fixture-private-doc", "url": "https://drive.google.com/secret",
    }, actor="fixture-author")
    hidden_capability = await family.save("sources", {
        "title": "fixture-capability-title",
        "url": "https://private-collection.example.org/entry/4e89d75452ff4987a65b2eb238cc9072",
    }, actor="fixture-author")
    hidden_archive_path = await family.save("sources", {
        "title": "fixture-nonarchive-title", "url": "https://archivzp.gov.ua/private/entry/secret",
    }, actor="fixture-author")
    person = await family.save("people", {
        "name": "Синтетическая карточка", "birth": "1900", "place": "Пример",
        "notes": ("Биография в виде текста <img>\n"
                  "secret=fixture-secret\n"
                  "/_blob/fixture-private-blob\n"
                  "Сырой источник https://example.org/?token=fixture-key\n"
                  "Приглашение без схемы example.org/invite/fixture-raw-private\n"
                  "Фото профиля: data:image/jpeg;base64," + synthetic_photo() +
                  "\nФото профиля: data:image/jpeg;base64," + synthetic_photo("coral")),
        "questions": "fixture-question-PII досье, приглашение example.org/invite/private",
        "source_ids": [archive["id"], private["id"], hidden_capability["id"], hidden_archive_path["id"]],
    }, actor="fixture-author")
    relative = await family.save("people", {
        "name": "Синтетический родственник", "notes": "/_blob/fixture-private-portrait",
    }, actor="fixture")
    revoked = await family.save("people", {
        "name": "fixture-revoked-person", "confidence": "Отозвано владельцем 01.01.2026",
    }, actor="fixture")
    await family.save("relations", {
        "from_id": person["id"], "to_id": relative["id"], "kind": "parent",
        "questions": "fixture-private-relation-question",
    }, actor="fixture")
    await family.save("relations", {
        "from_id": person["id"], "to_id": relative["id"], "kind": "other",
        "confidence": "Отозвано владельцем 01.01.2026",
    }, actor="fixture")
    await family.save("relations", {"from_id": revoked["id"], "to_id": relative["id"], "kind": "parent"},
                      actor="fixture")
    async with client(app, signed_in=False) as anon, client(app) as owner:
        assert (await anon.get(PUBLIC)).status_code == 404
        assert (await anon.get(PUBLIC + "/data")).status_code == 404
        assert (await anon.get(PREVIEW + "/data")).status_code == 401
        assert (await anon.post(SETTING, json={"enabled": True})).status_code == 401
        assert (await owner.post(SETTING, json={"enabled": True})).status_code == 409
        assert (await owner.get(PREVIEW)).headers["cache-control"] == "no-store"
        preview_response = await owner.get(PREVIEW + "/data")
        assert preview_response.headers["cache-control"] == "no-store"
        assert "noindex" in preview_response.headers["x-robots-tag"]
        preview = preview_response.json()
        assert preview["enabled"] is False
        good = {"enabled": True, "confirmed": True, "review": preview["review"]}
        assert (await owner.post(SETTING, json=good, headers={"origin": "https://evil.invalid"})).status_code == 403
        updated = {"name": "Актуальная карточка", "id": person["id"], "rev": person["rev"],
                   "birth": person["birth"], "notes": person["notes"], "questions": person["questions"],
                   "source_ids": person["source_ids"]}
        edited = await family.save("people", updated, actor="fixture")
        assert (await owner.post(SETTING, json=good)).status_code == 409
        latest = (await owner.get(PREVIEW + "/data")).json()
        good["review"] = latest["review"]
        assert (await owner.post(SETTING, json=good)).json() == {"enabled": True}

        html = await anon.get(PUBLIC)
        assert html.status_code == 200
        assert html.headers["cache-control"] == "no-store"
        assert "noindex" in html.headers["x-robots-tag"]
        assert "frame-ancestors 'none'" in html.headers["content-security-policy"]
        assert 'data-preview="0"' in html.text
        api = await anon.get(PUBLIC + "/data")
        assert api.status_code == 200
        assert api.headers["cache-control"] == "no-store"
        assert "noindex" in api.headers["x-robots-tag"]
        assert api.json() == latest["tree"]
        assert "review" not in api.json()
        row = next(row for row in api.json()["people"] if row["id"] == person["id"])
        assert row["notes"] == "Биография в виде текста <img>"
        assert row["name"] == edited["name"]
        assert all(key not in row for key in ("rev", "actor", "updated_at"))
        assert [p["title"] for p in api.json()["sources"]] == ["Публичный архив"]
        assert len(api.json()["people"]) == 2
        assert len(api.json()["relations"]) == 1
        assert "fixture-private" not in api.text
        assert "fixture-secret" not in api.text
        assert "fixture-question-PII" not in api.text
        assert "fixture-capability-title" not in api.text
        assert "fixture-nonarchive-title" not in api.text
        assert "private-collection" not in api.text
        assert "questions" not in row and "questions" not in api.json()["relations"][0]
        assert "Синтетическая карточка" not in api.text
        assert len(row["photos"]) == 2 and len(set(row["photos"])) == 2
        assert all(photo.startswith("data:image/jpeg;base64,") for photo in row["photos"])
        assert not row["photo_unavailable"]
        fallback = next(row for row in api.json()["people"] if row["id"] == relative["id"])
        assert fallback["photo_unavailable"] and not fallback["photos"]
        with Image.open(io.BytesIO(base64.b64decode(row["photos"][1].split(",", 1)[1]))) as safe:
            assert safe.size == (8, 8)
            assert 0x010E not in safe.getexif()

        for path in (PUBLIC, PUBLIC + "/data"):
            assert (await anon.post(path, json={})).status_code == 405
            assert (await anon.put(path, json={})).status_code == 405
        assert (await anon.get("/console/api/family")).status_code == 401
        assert (await anon.post("/console/api/family/people", json={})).status_code == 401
        await family.save("people", {**updated, "name": "Следующее обновление", "rev": edited["rev"]},
                          actor="fixture")
        assert "Следующее обновление" in (await anon.get(PUBLIC + "/data")).text
        assert (await owner.post(SETTING, json={"enabled": False})).json() == {"enabled": False}
        assert (await anon.get(PUBLIC + "/data")).status_code == 404
        assert (await anon.get(PUBLIC)).status_code == 404
