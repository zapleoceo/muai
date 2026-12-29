"""Счётчик попыток, пауза, выход из dead и пустые события на живом Postgres."""
from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from test_triage_group_batch_pg import pg_db, pytestmark  # noqa: F401
from vera_shared.db.models import EventRow
from vera_shared.llm.client import LLMCallFailed
from vera_shared.timeutil import utc_naive_now


async def _add(db, **values) -> int:
    row = EventRow(**{"source": "claude", "source_event_id": uuid.uuid4().hex, "content_text": "Текст события",
                      "occurred_at": utc_naive_now(), "triage_status": "pending", **values})
    async with db() as s:
        s.add(row)
        await s.flush()
        return row.id


async def _get(db, eid) -> EventRow:
    async with db() as s:
        return await s.get(EventRow, eid)


@pytest.fixture
def model(monkeypatch):
    from brain_triage import concurrency, worker
    call = AsyncMock()
    monkeypatch.setattr(concurrency, "triage_one", call)
    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "reserve_backfill_allowance", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_embed_batch", AsyncMock(return_value=[]))
    monkeypatch.setattr(worker, "apply_project_override", AsyncMock())
    monkeypatch.setattr(worker, "PACE_BETWEEN_S", 0)
    return call


@pytest.mark.asyncio
async def test_failing_event_is_paused_counted_and_dies(pg_db, model):  # noqa: F811
    from brain_triage.worker import process_pending
    eid = await _add(pg_db)
    model.side_effect = LLMCallFailed("model refused")
    pauses = []
    for _ in range(6):
        await process_pending()
        row = await _get(pg_db, eid)
        pauses.append(round((row.triage_next_retry_at - utc_naive_now()).total_seconds() / 60))
        calls = model.await_count
        await process_pending()
        assert model.await_count == calls          # до срока событие не берут
        async with pg_db() as s:
            await s.execute(update(EventRow).values(triage_next_retry_at=utc_naive_now() - timedelta(minutes=1)))
    assert pauses == [1, 5, 30, 120, 720, 1440]
    assert (row.triage_status, row.triage_retry_count, row.triage_error) == ("dead", 6, "model refused")


@pytest.mark.asyncio
async def test_outage_spends_no_attempt_and_success_resets(pg_db, model):  # noqa: F811
    from brain_triage.worker import process_pending
    eid = await _add(pg_db, triage_retry_count=3)
    model.side_effect = LLMCallFailed("no provider available")
    await process_pending()
    row = await _get(pg_db, eid)
    assert (row.triage_status, row.triage_retry_count) == ("pending", 3) and row.triage_next_retry_at
    async with pg_db() as s:
        await s.execute(update(EventRow).values(triage_next_retry_at=None))
    model.side_effect, model.return_value = None, {"importance": 1}
    await process_pending()
    row = await _get(pg_db, eid)
    assert (row.triage_status, row.triage_retry_count) == ("done", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [LLMCallFailed("model refused"), RuntimeError("bad answer")], ids=["refusal", "exception"])
async def test_dead_gets_exactly_three_more_tries(pg_db, model, error):  # noqa: F811
    """Настоящий круг: триаж и цикл повторов. Тест двигает только сроки."""
    from brain_triage.retry_loop import release_dead, retry_errors
    from brain_triage.worker import process_pending
    eid = await _add(pg_db)
    model.side_effect = error
    seen = []
    for _ in range(60):
        await process_pending()
        await retry_errors()
        row = await _get(pg_db, eid)
        if model.await_count > len(seen):
            pause = row.triage_next_retry_at
            seen.append(pause and round((pause - utc_naive_now()).total_seconds() / 60))
        async with pg_db() as s:
            await s.execute(update(EventRow).where(EventRow.triage_next_retry_at.is_not(None))
                            .values(triage_next_retry_at=utc_naive_now() - timedelta(minutes=1)))
        await retry_errors()
        await release_dead()
    # Первая попытка, пять повторов, затем по одной в сутки три раза.
    assert seen == [1, 5, 30, 120, 720, 1440, 1440, 1440, None] and model.await_count == 9
    assert (row.triage_status, row.triage_retry_count) == ("dead", 9)


@pytest.mark.asyncio
async def test_old_dead_event_is_not_released(pg_db):  # noqa: F811
    from brain_triage.retry_loop import release_dead
    past = utc_naive_now() - timedelta(minutes=1)
    await _add(pg_db, triage_status="dead", triage_next_retry_at=past, received_at=past - timedelta(days=60))
    assert await release_dead() == 0


@pytest.mark.asyncio
async def test_empty_event_gets_a_final_state(pg_db):  # noqa: F811
    from brain_triage.retry_loop import close_empty
    past = utc_naive_now() - timedelta(hours=1)
    empty = await _add(pg_db, content_text="", received_at=past)
    fresh = await _add(pg_db, content_text="")
    text = await _add(pg_db, received_at=past)
    assert await close_empty(timedelta(days=1)) == 1
    row = await _get(pg_db, empty)
    assert row.triage_status == "done" and row.triage_metadata["empty"]
    assert {(await _get(pg_db, e)).triage_status for e in (fresh, text)} == {"pending"}


@pytest.mark.asyncio
async def test_batch_miss_and_bad_answer_in_turn_do_not_double_the_calls(pg_db, model, monkeypatch):  # noqa: F811
    from brain_triage import concurrency
    from brain_triage.retry_loop import release_dead, retry_errors
    from brain_triage.worker import process_pending
    eid = await _add(pg_db, source="telegram", metadata_={"chat_kind": "group"})
    model.side_effect = ValueError("not JSON")
    batch = AsyncMock(return_value={})
    monkeypatch.setattr(concurrency, "triage_group_batch", batch)
    for _ in range(60):
        await process_pending()
        await retry_errors()
        async with pg_db() as s:
            await s.execute(update(EventRow).where(EventRow.triage_next_retry_at.is_not(None))
                            .values(triage_next_retry_at=utc_naive_now() - timedelta(minutes=1)))
        await retry_errors()
        await release_dead()
    row = await _get(pg_db, eid)
    assert (row.triage_status, row.triage_retry_count) == ("dead", 9)
    # Девять попыток и самый первый промах общей пачки.
    assert batch.await_count > 1 and model.await_count + batch.await_count == 10


@pytest.mark.asyncio
async def test_event_the_broker_always_fails_on_dies(pg_db, model, monkeypatch):  # noqa: F811
    """Остальные события Брокер разбирает, значит это не простой."""
    from brain_triage import server_fault
    from brain_triage.worker import process_pending
    monkeypatch.setattr(server_fault, "_unjudged", {})
    bad = await _add(pg_db)

    async def answer(row, *, request_scope=None):
        if row.id == bad:
            raise LLMCallFailed("broker call failed: broker 500: boom")
        return {"importance": 1}

    model.side_effect = answer
    await process_pending()
    assert (await _get(pg_db, bad)).triage_retry_count == 0      # больше никто не ответил: простой
    for _ in range(6):
        async with pg_db() as s:
            await s.execute(update(EventRow).values(triage_next_retry_at=None))
        await _add(pg_db)
        await process_pending()
    row = await _get(pg_db, bad)
    assert (row.triage_status, row.triage_retry_count) == ("dead", 6)
