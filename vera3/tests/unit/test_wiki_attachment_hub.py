"""Synthetic transport acceptance for a Wiki server with a private media provider."""
from __future__ import annotations

from base64 import b64decode

import pytest
import telegram_duet_support
from sqlalchemy import text, update
from test_wiki_hub import call, payload, refused, seed, wiki_app
from vera_mcp.server import build_app
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.knowledge.entity_keys import entity_key
from wiki_kit import add_owner_person
from wiki_media_fixture import SyntheticMedia


@pytest.mark.parametrize("tool,extra", [
    ("wiki_attachment_attach", {"reference": "mock-alias", "confirmed": True}), ("wiki_attachment_list", {}),
    ("wiki_attachment_file", {"asset_id": "mock:1", "action": "download"})])
@pytest.mark.asyncio
async def test_an_agent_switched_off_during_the_wait_gets_nothing(monkeypatch, sqlite_db, tool, extra):
    source = SyntheticMedia()
    monkeypatch.setattr(telegram_duet_support, "build_app", lambda: build_app(wiki_media=source))
    async with wiki_app(monkeypatch) as app:
        await seed("dot")
        topic_key = entity_key(await add_owner_person(monkeypatch))
        section = payload(await call(app, "wiki_photo_section", owner_topic=topic_key, confirmed=True))["section_id"]
        if tool != "wiki_attachment_attach":
            payload(await call(app, "wiki_attachment_attach", section_id=section, reference="mock-alias", confirmed=True))
        real = source.resolve

        async def resolve(*args):
            async with get_session() as s:
                await s.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(enabled=False))
            return await real(*args)

        source.resolve = resolve
        assert refused(await call(app, tool, section_id=section, **extra))
        async with get_session() as s:
            assert await s.scalar(text("SELECT count(*) FROM wiki_attachments")) == (tool != "wiki_attachment_attach")


@pytest.mark.asyncio
async def test_photo_navigation_and_protected_content(monkeypatch, sqlite_db):
    source = SyntheticMedia()
    monkeypatch.setattr(telegram_duet_support, "build_app", lambda: build_app(wiki_media=source))
    async with wiki_app(monkeypatch) as app:
        await seed("dot", "worker")
        person = await add_owner_person(monkeypatch)
        topic_key = entity_key(person)
        section = payload(await call(app, "wiki_photo_section", owner_topic=topic_key, confirmed=True))
        assert section["personal"] and section["title"] == "Фото и визуальные референсы"
        args = {"section_id": section["section_id"]}
        attached = payload(await call(app, "wiki_attachment_attach", **args, reference="mock-alias",
                                      confirmed=True))
        assert attached == {"asset_id": "mock:1"}
        page = payload(await call(app, "wiki_topic", key=topic_key))
        nav = page["sections"][0]["attachments"]
        listed = payload(await call(app, nav["tool"], **nav["arguments"]))
        assert [row["asset_id"] for row in listed["attachments"]] == ["mock:1"]
        for action, expected in (("preview", b"thumbnail"), ("download", b"original")):
            result = payload(await call(app, "wiki_attachment_file", **args, **attached, action=action))
            assert b64decode(result["data"]) == expected
            assert refused(await call(app, "wiki_attachment_file", agent="worker", **args, **attached, action=action))
        source.allowed.clear()
        assert refused(await call(app, "wiki_attachment_file", **args, **attached, action="preview"))
        assert payload(await call(app, "wiki_attachment_list", **args))["attachments"] == []
        payload(await call(app, "wiki_attachment_detach", **args, **attached, confirmed=True))
        assert source.original == b"original"
