"""Очередь связей на PostgreSQL: две реплики не берут одно событие, выборка идёт по индексу 087."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from sqlalchemy import select, text
from test_triage_group_batch_pg import pg_db, pytestmark  # noqa: F401
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

INBOX = Path(__file__).resolve().parents[2] / "infra" / "migrations" / "087_inbox_dispatch.sql"


@pytest.mark.asyncio
async def test_two_replicas_never_take_one_event(pg_db):  # noqa: F811
    from brain_triage import relations_queue as rl

    async with pg_db() as s:
        for event_id in range(1, 21):
            await rl.enqueue(s, event_id)
    taken = [one.event_id for part in await asyncio.gather(*(rl.claim(3) for _ in range(8))) for one in part]
    assert len(taken) == len(set(taken)) >= 3


@pytest.mark.asyncio
async def test_a_row_taken_by_the_other_replica_is_skipped_not_waited_for(pg_db):  # noqa: F811
    from brain_triage import relations_queue as rl

    async with pg_db() as s:
        await rl.enqueue(s, 1)
        await rl.enqueue(s, 2)
    async with pg_db() as s:
        await s.execute(select(Item).where(Item.id == "1").with_for_update())
        assert [one.event_id for one in await asyncio.wait_for(rl.claim(3), 5)] == [2]


@pytest.mark.asyncio
async def test_the_queue_is_read_by_the_index_of_due_jobs(pg_db):  # noqa: F811
    from brain_triage import relations_queue as rl

    index = re.search(r"CREATE INDEX IF NOT EXISTS ix_studio_inbox_due.*?;", INBOX.read_text(encoding="utf-8"), re.S)
    async with pg_db() as s:
        await s.execute(text(index[0]))
        # Неудачные строки остаются в таблице: выборка не должна их перебирать.
        await s.execute(text("""INSERT INTO console_studio_items (kind, id, body)
            SELECT 'rel_extract', n::text, CASE WHEN n > 20000 THEN '{"due": "2026-01-01"}' ELSE '{}' END::jsonb
            FROM generate_series(1, 20010) n"""))
        await s.execute(text("ANALYZE console_studio_items"))
        query = select(Item.id).where(Item.kind == rl.KIND, rl.DUE <= "2026-12-26T00:00:00.000000").order_by(
            rl.DUE, Item.id).limit(3)
        plan = await s.scalars(text("EXPLAIN " + str(query.compile(
            dialect=s.get_bind().dialect, compile_kwargs={"literal_binds": True}))))
        assert "ix_studio_inbox_due" in "\n".join(plan.all())


@pytest.mark.asyncio
async def test_only_old_failures_are_removed(pg_db):  # noqa: F811
    from brain_triage import relations_queue as rl

    async with pg_db() as s:
        for name, at in (("old", "2020-01-01"), ("new", "2999-01-01")):
            s.add(Item(kind=rl.KIND, id=name, body={"state": "failed", "failed_at": at}))
        await rl.enqueue(s, 1)
    await rl.sweep()
    async with pg_db() as s:
        assert sorted(await s.scalars(select(Item.id).where(Item.kind == rl.KIND))) == ["1", "new"]
