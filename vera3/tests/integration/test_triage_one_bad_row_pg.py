"""Точки сохранения записи итогов триажа на живом Postgres.

Продовый claim, продовая запись, настоящие SAVEPOINT. Подменён только вызов
модели (concurrency.triage_one) и то, что к записи отношения не имеет: лимитер
бэкфила, эмбеддинги, оверрайд проекта, побудка (её вызовы проверяются).
"""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from test_triage_group_batch_pg import pg_db, pytestmark  # noqa: F401
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

BAD = "bad-row"
# Postgres сам отвергает итог одного события: как нарушенное ограничение (SQLSTATE 23514).
_REFUSE_FN = """
CREATE OR REPLACE FUNCTION test_refuse_bad_row() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.source_event_id = 'bad-row' AND NEW.triage_status = 'done' THEN
    RAISE EXCEPTION 'refused' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$"""
_REFUSE_TRIGGER = ("CREATE TRIGGER test_refuse_bad_row BEFORE UPDATE ON events "
                   "FOR EACH ROW EXECUTE FUNCTION test_refuse_bad_row()")


async def _add16(db, bad_at: int = 6) -> list[int]:
    ids = []
    async with db() as s:
        for i in range(16):
            row = EventRow(source="claude", source_event_id=BAD if i == bad_at else uuid.uuid4().hex,
                           content_text=f"Текст события {i}", occurred_at=utc_naive_now(),
                           triage_status="pending")
            s.add(row)
            await s.flush()
            ids.append(row.id)
    return ids


async def _states(db) -> dict[int, tuple[str, str | None]]:
    async with db() as s:
        return {r.id: (r.triage_status, r.triage_error) for r in await s.scalars(select(EventRow))}


@pytest.fixture
def model(monkeypatch):
    from brain_triage import concurrency, result_write, worker
    call = AsyncMock(return_value={"importance": 10, "nature": "world_event"})
    monkeypatch.setattr(concurrency, "triage_one", call)
    # Гейт rel-extract не предмет этих тестов: событие с важностью от порога идёт в очередь связей.
    monkeypatch.setattr(result_write, "rel_extract_skip_reason", lambda *_: None)
    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "reserve_backfill_allowance", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_embed_batch", AsyncMock(return_value=[]))
    monkeypatch.setattr(worker, "apply_project_override", AsyncMock())
    monkeypatch.setattr(worker, "try_wake", AsyncMock())
    monkeypatch.setattr(worker, "PACE_BETWEEN_S", 0)
    return call


def _woken() -> set[int]:
    from brain_triage import worker
    return {c.args[0] for c in worker.try_wake.await_args_list}


@pytest.mark.asyncio
async def test_one_refused_row_of_sixteen_and_the_next_pass(pg_db, model):  # noqa: F811
    from brain_triage.worker import process_pending
    ids = await _add16(pg_db)
    async with pg_db() as s:
        await s.execute(text(_REFUSE_FN))
        await s.execute(text(_REFUSE_TRIGGER))

    assert await process_pending() == 15
    got = await _states(pg_db)
    bad = ids[6]
    assert got.pop(bad) == ("error", "result write failed: IntegrityError 23514")
    assert set(got.values()) == {("done", None)}
    assert _woken() == set(ids) - {bad}
    async with pg_db() as s:
        assert await s.scalar(text("SELECT count(*) FROM events WHERE triage_started_at IS NOT NULL")) == 0

    # Повторный проход: сохранённые не разбираются заново, модель не зовётся.
    assert await process_pending() == 0
    assert model.await_count == 16


@pytest.mark.asyncio
async def test_nul_in_jsonb_and_overlong_project_do_not_drop_the_batch(pg_db, model):  # noqa: F811
    from brain_triage.worker import process_pending
    ids = await _add16(pg_db)

    async def answer(row, *, request_scope=None):
        if row.source_event_id == BAD:
            return {"importance": 10, "summary": "a\x00b", "project": "p" * 40}
        return {"importance": 10}

    model.side_effect = answer
    assert await process_pending() == 16
    async with pg_db() as s:
        row = await s.get(EventRow, ids[6])
    assert (row.triage_status, row.project, row.triage_metadata["summary"]) == ("done", "p" * 24, "ab")


@pytest.mark.asyncio
async def test_lost_connection_rolls_back_the_pass_as_before(pg_db, model, monkeypatch):  # noqa: F811
    """Соединение рвётся посреди записи: ни одно событие не получает error, все ждут watchdog."""
    from brain_triage import result_write
    from brain_triage.worker import process_pending
    ids = await _add16(pg_db)
    model.side_effect = lambda row, *, request_scope=None: {"importance": 80 if row.source_event_id == BAD else 10}

    async def enqueue(s, event_id):
        await s.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

    monkeypatch.setattr(result_write, "enqueue_relations", enqueue)
    with pytest.raises(Exception):  # noqa: B017 — драйвер решает, каким классом сообщить об обрыве
        await process_pending()
    got = await _states(pg_db)
    assert set(got) == set(ids) and set(got.values()) == {("processing", None)}
    assert _woken() == set()


@pytest.mark.asyncio
async def test_cancel_mid_write_rolls_back_the_pass(pg_db, model, monkeypatch):  # noqa: F811
    from brain_triage import result_write
    from brain_triage.worker import process_pending
    await _add16(pg_db)
    model.side_effect = lambda row, *, request_scope=None: {"importance": 80 if row.source_event_id == BAD else 10}
    monkeypatch.setattr(result_write, "enqueue_relations", AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await process_pending()
    assert set((await _states(pg_db)).values()) == {("processing", None)}
    assert _woken() == set()
