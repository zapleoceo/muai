"""Wiki attachments on Postgres: migrations 153 and 154 as shipped, a stored event as the source."""
from __future__ import annotations

import os

import pytest
import pytest_asyncio
from knowledge_pg_kit import add_event, knowledge_base, run_sql
from vera_shared.db.engine import get_session
from vera_shared.knowledge import notes_repo
from vera_shared.knowledge.attachments import Attachments
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.event_media import EventMedia
from vera_shared.knowledge.notes import Actor
from vera_shared.knowledge.scope import Reader
from wiki_kit import add_entity

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
OWNER = Actor("owner", Reader.OWNER)
DOWN = ("rollback/154_wiki_attachments.down.sql", "rollback/153_wiki_notes.down.sql")


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        for name in (*DOWN, "153_wiki_notes.sql", "154_wiki_attachments.sql"):
            await run_sql(conn, name)
        yield conn
        for name in DOWN:
            await run_sql(conn, name)


async def test_a_file_is_attached_read_and_detached_without_touching_the_event(db):
    topic = entity_key(await add_entity("Анна Примерова"))
    event = await add_event(db, "a", metadata={"files": [{"name": "a.pdf", "mime": "application/pdf", "b64": "JVBERg=="}]})
    async with get_session() as s:
        section = (await notes_repo.create_section(s, OWNER, topic, "Файлы", personal=False, confirmed=True))[0].id

    async def run(name, *args):
        async with get_session() as s:
            return await getattr(Attachments(s, OWNER, EventMedia()), name)(section, *args)

    for caption in ("первая", "вторая"):
        assert await run("attach", f"event:{event}", caption, "", True) == f"event:{event}:0"
    page = await run("listing", 0, 10)
    assert [(i["name"], i["caption"]) for i in page["attachments"]] == [("a.pdf", "первая")]
    assert (await run("content", f"event:{event}:0", "download"))[1] == b"%PDF"
    await db.execute("UPDATE events SET triage_status = 'hidden'")
    assert (await run("listing", 0, 10))["closed"] == 1
    await run("detach", f"event:{event}:0", True)
    assert await db.fetchval("SELECT count(*) FROM wiki_attachments") == 0
    assert await db.fetchval("SELECT count(*) FROM events") == 1
