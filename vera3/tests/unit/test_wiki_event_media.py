"""The production media source of Wiki: files and links of stored events, for agents and for the owner's pages."""
from __future__ import annotations

from base64 import b64decode, b64encode
from datetime import datetime

import httpx
import pytest
import pytest_asyncio
from console_kit import client, console_app
from sqlalchemy import text, update
from test_wiki_hub import call, payload, refused, seed, wiki_app
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import TelegramSessionRow
from vera_shared.inbox.media_source import File
from vera_shared.knowledge.attachments import PHOTO_SECTION
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.event_media import EventMedia
from vera_shared.knowledge.notes import Actor
from vera_shared.knowledge.scope import Reader
from wiki_kit import add_owner_person, knowledge_tables

pytestmark = pytest.mark.asyncio
PHOTO = b"\xff\xd8\xffsynthetic"
URL = "/console/api/vera/"
OWNER = Actor("owner", Reader.OWNER)
META = {"chat_id": 14, "chat_type": "user", "media_kind": "photo"}
PHONE = "+10000000000"


@pytest_asyncio.fixture(autouse=True)
async def connected(sqlite_db, monkeypatch):
    """The owner's Telegram account is connected: a file of a disconnected one stays closed."""
    monkeypatch.setenv("TELEGRAM_PHONE", PHONE)
    async with get_session() as s:
        s.add(TelegramSessionRow(phone=PHONE, session_string_enc="x"))


async def message(ident: int = 7, *, source: str = "telegram", body: str = "[photo]", status: str = "done",
                  account: str = "userbot", extra: dict | None = None, **meta) -> int:
    if source == "telegram":
        meta = {**META, "msg_id": 46 + ident, **meta}
    async with get_session() as s:
        s.add(EventRow(id=ident, source=source, source_event_id=f"tg:14:{meta.get('msg_id', ident)}", account=account,
                       category="generic", content_text=body, occurred_at=datetime(2026, 12, 20), triage_status=status,
                       metadata_=meta, content_extra=extra))
    return ident


def telegram(monkeypatch, data: bytes = PHOTO) -> list[str]:
    """The receiver's media endpoint; returns the paths that were asked for."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        assert request.url.host == "ingestor-telegram" and request.headers["X-Internal-Secret"]
        return httpx.Response(200, json={"mime": "image/jpeg", "b64": b64encode(data).decode()})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda: httpx.MockTransport(answer))
    return asked


async def test_the_production_server_attaches_a_stored_photo(monkeypatch, sqlite_db):
    async with wiki_app(monkeypatch) as app:
        asked = telegram(monkeypatch)
        await seed("dot", "worker")
        topic = entity_key(await add_owner_person(monkeypatch))
        await message()
        section = payload(await call(app, "wiki_photo_section", owner_topic=topic, confirmed=True))["section_id"]
        attach = {"section_id": section, "reference": "event:7", "confirmed": True}
        assert refused(await call(app, "wiki_attachment_attach", agent="worker", **attach))
        assert payload(await call(app, "wiki_attachment_attach", **attach)) == {"asset_id": "event:7:0"}
        nav = payload(await call(app, "wiki_topic", key=topic))["sections"][0]["attachments"]
        [item] = payload(await call(app, nav["tool"], **nav["arguments"]))["attachments"]
        assert (item["kind"], item["mime"], item["source"], item["origin"]) == (
            "image", "image/jpeg", "telegram", "original")
        assert asked == []  # metadata needs no download
        file = {"section_id": section, "asset_id": "event:7:0", "action": "download"}
        got = payload(await call(app, "wiki_attachment_file", **file))
        assert b64decode(got["data"]) == PHOTO and got["mime"] == "image/jpeg" and asked == ["/media/download"]
        assert refused(await call(app, "wiki_attachment_file", agent="worker", **file))
        async with get_session() as s:
            await s.execute(update(EventRow).values(triage_status="hidden"))
        assert refused(await call(app, "wiki_attachment_file", **file)) and asked == ["/media/download"]
        page = payload(await call(app, "wiki_attachment_list", section_id=section))
        assert page["attachments"] == [] and page["closed"] == 1


async def test_a_file_needs_its_own_open_source(sqlite_db):
    await message(1, account="telegram:unknown")
    await message(2, status="hidden")
    await message(3, source="gmail", account="closed@example.invalid", attachments=["a.pdf"])
    await message(4)
    source = EventMedia()
    for reference in ("event:1", "event:2", "event:3", "event:9", "event:4:1", "event:0", "https://example.invalid/a"):
        assert await source.resolve(OWNER, reference, "attach") is None, reference
    assert await source.resolve(Actor("x", Reader.WORK), "event:4", "attach") is None
    assert (await source.resolve(OWNER, "event:4", "attach")).asset_id == "event:4:0"


@pytest.mark.parametrize("change", [{"triage_status": "hidden"}, {"metadata_": {**META, "msg_id": 53, "media_meta": "new"}}])
async def test_a_source_closed_or_replaced_during_the_read_gives_nothing(sqlite_db, change):
    await message()

    async def files(row, index):
        async with get_session() as s:
            await s.execute(update(EventRow).where(EventRow.id == 7).values(**change))
        return [File("photo.jpg", "image/jpeg")], PHOTO if index is not None else None

    before = await EventMedia(files=_photo).resolve(OWNER, "event:7", "download")
    assert await EventMedia(files=_photo).read(OWNER, "event:7:0", before.revision, "download", 100) == PHOTO
    assert await EventMedia(files).read(OWNER, "event:7:0", before.revision, "download", 100) is None


@pytest.mark.parametrize("change", ["UPDATE events SET triage_status='hidden' WHERE id=7",
                                    "DELETE FROM wiki_attachments WHERE asset_id='event:7:0'"])
async def test_a_list_drops_what_closed_while_later_files_answered(monkeypatch, sqlite_db, change):
    async with wiki_app(monkeypatch) as app:
        telegram(monkeypatch)
        await seed("dot")
        topic = entity_key(await add_owner_person(monkeypatch))
        await message()
        await message(8)
        section = payload(await call(app, "wiki_photo_section", owner_topic=topic, confirmed=True))["section_id"]
        for ident in (7, 8):
            payload(await call(app, "wiki_attachment_attach", section_id=section, reference=f"event:{ident}", confirmed=True))
        real = EventMedia.resolve

        async def resolve(self, actor, reference, action):
            if reference == "event:8:0":
                async with get_session() as s:
                    await s.execute(text(change))
            return await real(self, actor, reference, action)

        monkeypatch.setattr(EventMedia, "resolve", resolve)
        page = payload(await call(app, "wiki_attachment_list", section_id=section))
        assert [item["asset_id"] for item in page["attachments"]] == ["event:8:0"] and page["closed"] == 1


async def _photo(row, index):
    return [File("photo.jpg", "image/jpeg")], PHOTO if index is not None else None


async def test_recognized_text_keeps_the_reference_and_another_file_does_not(sqlite_db):
    await message()
    source = EventMedia()
    first = (await source.resolve(OWNER, "event:7", "attach")).revision
    async with get_session() as s:
        await s.execute(update(EventRow).values(transcript_text="распознано", content_text="[photo] новое"))
    assert (await source.resolve(OWNER, "event:7:0", "list")).revision == first
    async with get_session() as s:
        await s.execute(update(EventRow).values(metadata_={**META, "msg_id": 53, "media_meta": {"size": 9}}))
    assert (await source.resolve(OWNER, "event:7:0", "list")).revision != first


async def test_documents_and_links_of_an_event(sqlite_db):
    stored = {"attachments": [{"name": "План.pdf", "mime": "application/pdf", "b64": b64encode(b"%PDF").decode()}]}
    await message(source="vera_chat", account="me", body="см. https://example.invalid/a?b=1, и http://[", extra=stored)
    source = EventMedia()
    media = await source.resolve(OWNER, "event:7", "attach")
    assert (media.kind, media.name) == ("document", "План.pdf")
    assert await source.read(OWNER, media.asset_id, media.revision, "download", 10) == b"%PDF"
    assert await source.read(OWNER, media.asset_id, media.revision, "download", 3) is None
    assert await source.read(OWNER, media.asset_id, "other", "download", 10) is None
    link = await source.resolve(OWNER, "event:7:link:0", "attach")
    assert (link.kind, link.name) == ("link", "example.invalid")
    assert await source.read(OWNER, link.asset_id, link.revision, "preview", 99) == b"https://example.invalid/a?b=1"
    for missing in ("event:7:link:1", "event:7:link:2"):
        assert await source.resolve(OWNER, missing, "attach") is None


async def test_the_owner_page_creates_shows_opens_and_detaches(monkeypatch, sqlite_db):
    await knowledge_tables()
    person = await add_owner_person(monkeypatch)
    monkeypatch.setattr("dashboard.console.vera.gate.OWNER_ID", 123456789)
    telegram(monkeypatch)
    await message(body="[photo] https://example.invalid/look")
    app = console_app()
    async with client(app) as owner:
        section = (await owner.post(URL + "wiki-photo-section", json={})).json()["id"]
        assert (await owner.post(URL + "wiki-photo-section", json={})).json()["id"] == section
        page = (await owner.get(URL + "wiki/owner")).json()
        assert page["key"] == entity_key(person)
        assert [(s["title"], s["personal"]) for s in page["sections"]] == [(PHOTO_SECTION, True)]
        files = f"{URL}wiki-sections/{section}/"
        for reference, asset in (("event:7:0", "event:7:0"), ("event:7:link:0", "event:7:link:0")):
            sent = {"reference": reference, "caption": "Образец"}
            assert (await owner.post(files + "attachments", json=sent)).json() == {"asset_id": asset}
        assert (await owner.post(files + "attachments", json={"reference": "event:8"})).status_code == 404
        listed = (await owner.get(files + "attachments")).json()["attachments"]
        assert [(i["asset_id"], i["kind"], i["caption"], i["source"]) for i in listed] == [
            ("event:7:0", "image", "Образец", "Telegram"), ("event:7:link:0", "link", "Образец", "Telegram")]
        photo = await owner.get(files + "file", params={"asset": "event:7:0"})
        assert photo.content == PHOTO and photo.headers["content-type"] == "image/jpeg"
        assert "no-store" in photo.headers["cache-control"]
        link = await owner.get(files + "file", params={"asset": "event:7:link:0"}, follow_redirects=False)
        assert link.status_code == 303 and link.headers["location"] == "https://example.invalid/look"
        for path in (f"{URL}wiki-sections/{section + 1}/attachments", files + "file?asset=event:9:0"):
            assert (await owner.get(path)).status_code == 404
        assert (await owner.post(files + "detach", json={"asset_id": "event:7:0"})).json() == {"ok": True}
        assert (await owner.get(files + "file", params={"asset": "event:7:0"})).status_code == 404
    async with client(app, signed_in=False) as stranger:
        for path in (files + "attachments", files + "file?asset=event:7:link:0"):
            assert (await stranger.get(path)).status_code == 401
    async with get_session() as s:
        assert (await s.execute(text("SELECT count(*) FROM events"))).scalar() == 1
