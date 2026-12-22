"""PostgreSQL: the real project override, the real mirror of receipts and the proof for the common pool."""
from __future__ import annotations

import os
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow  # noqa: F401 - the table must be known before the reset.
from vera_shared.inbox import pool_evidence
from vera_shared.timeutil import utc_naive_now

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
pytestmark = pytest.mark.asyncio


def _sql(name: str) -> str:
    text = (MIGRATIONS / name).read_text(encoding="utf8")
    return "\n".join(line for line in text.splitlines() if not line.startswith("\\"))


@pytest_asyncio.fixture
async def pg_url(pg_schema_reset):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield url
    await close_engine()


async def test_private_message_in_a_work_chat_stays_closed_after_the_override(pg_url):
    from brain_triage.project_override import apply_project_override

    answers = ("other", "personal", "family", "itstep", "news", None)
    async with get_session() as db:
        db.add(ProjectMembershipRow(project="vera", kind="chat", key="22", source="folder:Vera"))
        rows = [EventRow(source="telegram", source_event_id=f"pool-{answer}", account="fixture", project=answer,
                         content_text="synthetic", metadata_={"chat_id": "-1000000000022"},
                         triage_metadata={"project": answer} if answer else {}, triage_status="done",
                         occurred_at=utc_naive_now()) for answer in answers]
        db.add_all(rows)
        await db.flush()
        idents = [row.id for row in rows]
        db.add_all(Item(kind="inbox_receipt", id=str(ident), body={
            "decision": "action", "reaction": "ops", "project": "vera"}) for ident in idents)
    await apply_project_override(idents)
    async with get_session() as db:
        projects = await db.scalars(select(EventRow.project).where(EventRow.id.in_(idents)))
        assert set(projects) == {"vera"}
        proof = [await pool_evidence.verified(db, ident, "vera") for ident in idents]
    assert proof == [["chat:vera"], None, None, None, None, None]


async def test_receipt_link_is_found_through_the_mirror(pg_url):
    conn = await asyncpg.connect(pg_url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        await conn.execute(_sql("090_inbox_items.sql"))
        await conn.execute(_sql("091_inbox_items_mirror.sql"))
        async with get_session() as db:
            db.add(Item(kind="inbox_receipt", id="8", body={"decision": "action", "task_id": "work"}))
            await db.flush()
            # The same transaction already sees the link.
            assert await pool_evidence.linked(db, "main", "work", ()) == {8}
        assert await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname='ix_inbox_items_task'")
    finally:
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        for name in ("ins", "upd", "del"):
            await conn.execute(f"DROP TRIGGER IF EXISTS inbox_items_mirror_{name} ON console_studio_items")
        await conn.close()
