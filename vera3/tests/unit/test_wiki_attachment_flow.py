from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from test_wiki_attachment_repo import TestSessionAdapter
from vera_shared.knowledge.attachments import MAX_BYTES, Attachments
from vera_shared.knowledge.notes import Actor, NotFound, Refused
from vera_shared.knowledge.scope import Reader
from wiki_media_fixture import SyntheticMedia

DOT = Actor("dot", Reader.PERSONAL_AGENT)


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'fixture.db'}")
    migrations = Path(__file__).resolve().parents[2] / "infra/migrations"
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE wiki_sections (id INTEGER PRIMARY KEY, topic_key TEXT,"
                          " title TEXT, personal BOOLEAN, entity_id INTEGER, created_at TEXT)"))
        conn.execute(text("INSERT INTO wiki_sections VALUES (1,'project:test','Example',0,NULL,'2026-01-01')"))
        ddl = (migrations / "154_wiki_attachments.sql").read_text().split("CREATE TABLE", 1)[1].split(";")[0]
        conn.execute(text("CREATE TABLE" + ddl))
    yield engine
    engine.dispose()


@pytest.mark.asyncio
async def test_live_rights_canonical_identity_and_stale_reference(database):
    src = SyntheticMedia()
    with Session(database) as db:
        adapter = TestSessionAdapter(db)
        api = Attachments(adapter, DOT, src)
        with pytest.raises(Refused):
            await Attachments(adapter, Actor("worker", Reader.WORK), src).listing(1, 0, 10)
        with pytest.raises(NotFound):
            await api.attach(2, "mock-alias", "", "", True)
        with pytest.raises((Refused, ValueError)):
            await api.attach(1, "mock-alias", "", "", False)
        for ref in ("mock-alias", "mock:1"):
            assert await api.attach(1, ref, "sample", "reference", True) == "mock:1"
        [item] = (await api.listing(1, 0, 10))["attachments"]
        assert item["asset_id"] == "mock:1" and item["purpose"] == "reference"
        assert await api.content(1, "mock:1", "preview") == (src.meta, b"thumbnail")
        assert await api.content(1, "mock:1", "download") == (src.meta, b"original")
        src.allowed.remove("download")
        with pytest.raises(NotFound):
            await api.content(1, "mock:1", "download")
        src.allowed.clear()
        assert (await api.listing(1, 0, 10))["attachments"] == []
        with pytest.raises(NotFound):
            await api.content(1, "mock:1", "preview")
        src.allowed.update({"list", "preview"})
        src.meta = replace(src.meta, revision="v2")
        assert (await api.listing(1, 0, 10))["attachments"] == []
        with pytest.raises(NotFound):
            await api.content(1, "mock:1", "preview")
        await api.detach(1, "mock:1", True)
        src.meta = replace(src.meta, revision="v1")
        with pytest.raises(NotFound):
            await api.content(1, "mock:1", "preview")
        assert src.original == b"original"


@pytest.mark.parametrize("operation,waits", [("attach", "resolve"), ("listing", "resolve"), ("preview", "resolve"),
                                             ("preview", "read"), ("download", "resolve"), ("download", "read")])
@pytest.mark.asyncio
async def test_section_closed_while_the_source_answers(database, operation, waits):
    src = SyntheticMedia()
    with database.begin() as conn:
        conn.execute(text("CREATE TABLE entity_aliases (entity_id INTEGER, source TEXT, identifier TEXT)"))
    with Session(database) as db:
        api = Attachments(TestSessionAdapter(db), DOT, src)
        if operation != "attach":
            await api.attach(1, "mock-alias", "", "", True)
            db.commit()
        answer = getattr(src, waits)

        async def closing(*args):
            with database.begin() as other:
                other.execute(text("UPDATE wiki_sections SET personal=1 WHERE id=1"))
            return await answer(*args)

        setattr(src, waits, closing)
        call = {"attach": lambda: api.attach(1, "mock-alias", "", "", True),
                "listing": lambda: api.listing(1, 0, 10)}.get(operation, lambda: api.content(1, "mock:1", operation))
        with pytest.raises(NotFound, match="no such section"):
            await call()
        assert db.scalar(text("SELECT count(*) FROM wiki_attachments")) == (operation != "attach")


@pytest.mark.parametrize("change", ["DELETE FROM wiki_attachments", "UPDATE wiki_attachments SET revision='v2'"])
@pytest.mark.asyncio
async def test_attachment_detached_or_rebound_while_the_source_answers(database, change):
    src = SyntheticMedia()
    with Session(database) as db:
        api = Attachments(TestSessionAdapter(db), DOT, src)
        await api.attach(1, "mock-alias", "", "", True)
        db.commit()
        read = src.read

        async def changing(*args):
            with database.begin() as other:
                other.execute(text(change))
            return await read(*args)

        src.read = changing
        with pytest.raises(NotFound, match="attachment unavailable"):
            await api.content(1, "mock:1", "download")


@pytest.mark.parametrize("kind,size,accept", [("image", MAX_BYTES+1, False), ("script", 1, False),
                                             ("document", 0, True), ("link", 0, True), ("image", None, True)])
@pytest.mark.asyncio
async def test_asset_validation(database, kind, size, accept):
    src = SyntheticMedia()
    src.meta = replace(src.meta, kind=kind, size=size)
    with Session(database) as db:
        api = Attachments(TestSessionAdapter(db), DOT, src)
        if accept:
            assert await api.attach(1, "mock-alias", "", "", True) == "mock:1"
        else:
            with pytest.raises(NotFound):
                await api.attach(1, "mock-alias", "", "", True)


def test_overlapping_reads_and_writes(database):
    src = SyntheticMedia()

    def access(i):
        with Session(database) as db:
            api = Attachments(TestSessionAdapter(db), DOT, src)
            if i % 2:
                asyncio.run(api.attach(1, "mock-alias", "sample", "", True))
            else:
                page = asyncio.run(api.listing(1, 0, 10))
                assert len(page["attachments"]) <= 1
            db.commit()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(access, range(16)))
    with database.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM wiki_attachments")) == 1
