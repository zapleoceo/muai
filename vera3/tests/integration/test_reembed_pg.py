"""reembed в двух копиях на живом Postgres: замок, гибель держателя, место остановки. Модель подменена."""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock

import asyncpg
import pytest
import pytest_asyncio

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def model(monkeypatch, pg_schema_reset):
    """30 событий без вектора; окна маленькие, чтобы хвост шёл в несколько проходов."""
    import vera_shared.db.engine as engine_mod
    from brain_triage import reembed
    from sqlalchemy import text
    from vera_shared.db.engine import close_engine, get_session, init_engine
    from vera_shared.db.models import EventRow
    from vera_shared.timeutil import utc_naive_now

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
        await conn.execute(text("CREATE TABLE IF NOT EXISTS app_control "
                                "(key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMPTZ DEFAULT now())"))
        await conn.execute(text("DELETE FROM app_control"))
    async with get_session() as s:
        for n in range(1, 31):
            s.add(EventRow(id=n, source="gmail", source_event_id=f"e{n}", occurred_at=utc_naive_now(),
                           content_text=f"Письмо номер {n} про оплату счёта", triage_status="done"))
    monkeypatch.setattr(reembed, "HEAD_SPAN", 2)
    monkeypatch.setattr(reembed, "TAIL_SPAN", 10)
    monkeypatch.setattr(reembed, "llm_cooldown_remaining_s", AsyncMock(return_value=0))
    monkeypatch.setattr(reembed, "write_embeddings", AsyncMock(side_effect=len))
    monkeypatch.setattr(reembed, "embed_event_chunks", AsyncMock())
    monkeypatch.setattr(reembed, "_embed_batch", call := AsyncMock(side_effect=lambda texts: [[0.1]] * len(texts)))
    yield call
    await close_engine()


async def test_two_copies_pay_for_a_text_once(model):
    from brain_triage.reembed import run_reembed_cycle

    entered, answer = asyncio.Event(), asyncio.Event()

    async def slow(texts):
        entered.set()
        await answer.wait()
        return [[0.1]] * len(texts)

    model.side_effect = slow
    first = asyncio.create_task(run_reembed_cycle())
    await asyncio.wait_for(entered.wait(), 5)
    assert await run_reembed_cycle() == -1
    answer.set()
    assert await first == 12
    assert model.await_count == 1


async def test_dead_holder_frees_the_lock_and_the_next_copy_goes_on(model):
    from brain_triage.reembed import CURSOR_KEY, REEMBED_LOCK_KEY, run_reembed_cycle
    from vera_shared.control import get_control

    assert await run_reembed_cycle() == 12
    assert await get_control(CURSOR_KEY) == "19"
    holder = await asyncpg.connect(TEST_DB_URL.replace("+asyncpg", ""))
    assert await holder.fetchval("SELECT pg_try_advisory_lock($1::bigint)", REEMBED_LOCK_KEY)
    assert await run_reembed_cycle() == -1
    holder.terminate()   # процесс погиб, замок не снимал
    async with asyncio.timeout(5):
        while await run_reembed_cycle() == -1:
            await asyncio.sleep(0.05)
    tail = model.await_args.args[0][2:]
    assert "номер 18 " in tail[0] and "номер 9 " in tail[-1]
