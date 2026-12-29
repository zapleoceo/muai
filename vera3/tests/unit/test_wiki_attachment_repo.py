from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from vera_shared.knowledge.attachment_repo import attach, detach


class TestSessionAdapter:
    __test__ = False

    def __init__(self, session: Session) -> None:
        self.session = session

    async def execute(self, *args, **kwargs):
        return self.session.execute(*args, **kwargs)


@pytest.mark.asyncio
async def test_section_references_preserve_source_and_first_caption() -> None:
    migration = (
        Path(__file__).resolve().parents[2]
        / "infra/migrations/154_wiki_attachments.sql"
    )
    ddl = migration.read_text().split("CREATE TABLE", 1)[1].split(";", 1)[0]
    engine = create_engine("sqlite://")
    try:
        with Session(engine) as db:
            adapter = TestSessionAdapter(db)
            db.execute(text("PRAGMA foreign_keys=ON"))
            db.execute(text("CREATE TABLE wiki_sections (id INTEGER PRIMARY KEY)"))
            db.execute(text("INSERT INTO wiki_sections VALUES (1), (2)"))
            db.execute(text("CREATE TABLE synthetic_assets (id TEXT, content TEXT)"))
            db.execute(
                text("INSERT INTO synthetic_assets VALUES ('mock:1', 'original')")
            )
            db.execute(text("CREATE TABLE" + ddl))
            db.execute(text("ALTER TABLE wiki_attachments ADD COLUMN revision TEXT"))
            await attach(adapter, 1, "mock:1", "first", "reference")
            await attach(adapter, 1, "mock:1", "repeat", "other")
            await attach(adapter, 2, "mock:1", "second", "")
            assert (
                db.scalar(
                    text("SELECT caption FROM wiki_attachments WHERE section_id=1")
                )
                == "first"
            )
            await detach(adapter, 1, "mock:1")
            await detach(adapter, 1, "mock:1")
            db.commit()
            assert db.scalar(text("SELECT section_id FROM wiki_attachments")) == 2
            assert db.scalar(text("SELECT content FROM synthetic_assets")) == "original"
    finally:
        engine.dispose()
