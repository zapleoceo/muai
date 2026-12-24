"""Гонки очереди знаний на Postgres: событие сменило источник, поздний коммит, занятая строка."""
from __future__ import annotations

import asyncio
import os
from typing import Any

import asyncpg
import pytest
import pytest_asyncio
from knowledge_pg_kit import DSN, MAILBOX, add_event, knowledge_base, queue_rows
from vera_shared.db.engine import get_session
from vera_shared.knowledge import intake_repo
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.processing import claim_items

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        yield conn


class _Racing:
    """Сессия, у которой между первым и вторым запросом событие меняет кто-то другой."""

    def __init__(self, session: Any, db: Any, change: str) -> None:
        self.session, self.db, self.change, self.calls = session, db, change, 0

    async def execute(self, statement: Any) -> Any:
        self.calls += 1
        if self.calls == 2:
            await self.db.execute(f"UPDATE events SET {self.change}")
        return await self.session.execute(statement)


def _is_open(source: str, scope: str) -> bool:
    return (source, scope) in {("gmail", MAILBOX), ("trello", "on")}


@pytest.mark.parametrize(("source", "change"), [
    ("gmail", "account = 'closed@example.org'"), ("gmail", "account = NULL"), ("gmail", "source = 'whatsapp'"),
    ("gmail", "triage_status = 'hidden'"), ("trello", """metadata = '{"board_id": "off"}'"""),
    ("trello", "metadata = '{}'")])
async def test_an_event_moved_between_the_queries_gives_no_text(db, source, change):
    await add_event(db, "a", source=source, account=MAILBOX, metadata={"board_id": "on"})
    row = await db.fetchval("SELECT id FROM events")
    async with get_session() as s:
        assert isinstance((await load_views(s, [row], _is_open))[0], EventView)
        racing = _Racing(s, db, change)
        views = await load_views(racing, [row], _is_open)
        assert racing.calls == 2 and len(views) == 1
        assert not isinstance(views[0], EventView)
        assert not isinstance((await load_views(s, [row], _is_open))[0], EventView)
    assert await db.fetchval("SELECT count(*) FROM knowledge_changes") == 2, "перенос записан в журнал"


async def test_a_new_transcript_is_a_change(db):
    row = await add_event(db, "a")
    await run_pass(10)
    await db.execute("UPDATE events SET transcript_text = 'Дословная запись' WHERE id = $1", row)
    assert (await run_pass(10)).changes == 1
    assert [item[:3] for item in await queue_rows(db)] == [("a", 1, "new"), ("a", 2, "changed")]


async def test_a_record_committed_while_the_journal_is_read_survives(db, monkeypatch):
    """Удалять по наибольшему номеру нельзя: меньший номер мог стать виден уже после чтения."""
    ids = {key: await add_event(db, key) for key in "ab"}
    await run_pass(10)
    drop, slow = intake_repo.drop_changes, await asyncpg.connect(DSN)
    try:
        tr = slow.transaction()
        await tr.start()
        await slow.execute("UPDATE events SET content_text = 'Решили позже' WHERE id = $1", ids["a"])
        await db.execute("UPDATE events SET content_text = 'Решили сразу' WHERE id = $1", ids["b"])

        async def commit_and_drop(s: Any, change_ids: list[int]) -> None:
            await tr.commit()
            await drop(s, change_ids)

        with monkeypatch.context() as patch:
            patch.setattr(intake_repo, "drop_changes", commit_and_drop)
            assert (await run_pass(10)).changes == 1
    finally:
        await slow.close()
    assert (await run_pass(10)).changes == 1
    assert [item[:2] for item in await queue_rows(db)] == [("a", 1), ("a", 2), ("b", 1), ("b", 2)]


async def test_a_row_held_by_another_worker_is_skipped_not_awaited(db):
    for key in "abc":
        await add_event(db, key)
    await run_pass(10)
    other = await asyncpg.connect(DSN)
    try:
        async with other.transaction():
            held = await other.fetchval("SELECT queue_key FROM knowledge_queue ORDER BY queue_key LIMIT 1 FOR UPDATE")
            items = await asyncio.wait_for(claim_items(10), timeout=10)
    finally:
        await other.close()
    assert len(items) == 2 and held not in {item.key for item in items}
