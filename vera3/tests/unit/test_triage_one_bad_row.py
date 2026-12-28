"""Одна ошибка записи или одной части пачки не отменяет разбор остальных событий.

SQLite: точки сохранения в pysqlite ведут себя не как в Postgres (RELEASE внешней
фиксирует), поэтому здесь только то, что верно в обеих базах. Откат всей
транзакции при простое и отмене на настоящих точках сохранения проверяет
tests/integration/test_triage_one_bad_row_pg.py.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from brain_triage import concurrency, result_write, worker
from brain_triage.result_write import storable_values
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from vera_shared.db.models import EventRow

SECRET = "Игорь переводит 40000 на карту"


async def _seed(get_session, n: int) -> list[EventRow]:
    rows = []
    async with get_session() as s:
        for i in range(n):
            row = EventRow(source="claude", source_event_id=f"c:{i}", account="me", category="generic",
                           content_text=f"{SECRET} #{i}", occurred_at=datetime(2026, 9, 1, 10, 0),
                           triage_status="processing", triage_started_at=datetime(2026, 9, 1, 10, 0, 5),
                           metadata_={})
            s.add(row)
            rows.append(row)
        await s.flush()
        for row in rows:
            await s.refresh(row)
            s.expunge(row)
    return rows


def _wire(monkeypatch, rows, answer):
    """Всё внешнее подменено; разбор одной части — `answer(row)`."""
    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "reserve_backfill_allowance", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_claim_batch", AsyncMock(return_value=rows))
    monkeypatch.setattr(worker, "_embed_batch", AsyncMock(return_value=[]))
    monkeypatch.setattr(worker, "apply_project_override", AsyncMock())
    monkeypatch.setattr(worker, "try_wake", AsyncMock())
    monkeypatch.setattr(worker, "PACE_BETWEEN_S", 0)
    # Гейт rel-extract не предмет этих тестов: событие с важностью от порога идёт в очередь связей.
    monkeypatch.setattr(result_write, "rel_extract_skip_reason", lambda *_: None)

    async def one(_sem, row):
        return [(row.id, "done", await answer(row), None)]

    monkeypatch.setattr(worker, "_process_one_with_sem", one)


async def _states(get_session) -> dict[str, tuple[str, str | None]]:
    async with get_session() as s:
        return {r.source_event_id: (r.triage_status, r.triage_error) for r in await s.scalars(select(EventRow))}


def _refused() -> IntegrityError:
    orig = Exception(f"violates check: {SECRET}")
    orig.sqlstate = "23514"
    return IntegrityError(f"UPDATE events SET triage_metadata = '{SECRET}'", {"p": SECRET}, orig)


def _woken() -> set[int]:
    return {call.args[0] for call in worker.try_wake.await_args_list}


@pytest.mark.asyncio
async def test_refused_write_of_one_of_sixteen_keeps_fifteen(sqlite_db, monkeypatch, caplog):
    rows = await _seed(sqlite_db, 16)
    bad = rows[6]

    async def answer(row):
        return {"importance": 80 if row.id == bad.id else 10, "nature": "world_event"}

    _wire(monkeypatch, rows, answer)

    async def enqueue(_s, event_id):
        raise _refused()

    monkeypatch.setattr(result_write, "enqueue_relations", enqueue)
    with caplog.at_level("INFO"):
        assert await worker.process_pending() == 15

    got = await _states(sqlite_db)
    assert got.pop(bad.source_event_id) == ("error", "result write failed: IntegrityError 23514")
    assert set(got.values()) == {("done", None)}
    assert _woken() == {r.id for r in rows} - {bad.id}, "будим только сохранённые done"
    worker.apply_project_override.assert_awaited_once()
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_unclear_write_failure_returns_the_event_with_an_attempt_spent(sqlite_db, monkeypatch):
    rows = await _seed(sqlite_db, 3)

    async def answer(row):
        return {"importance": 80 if row.id == rows[1].id else 10}

    _wire(monkeypatch, rows, answer)
    monkeypatch.setattr(result_write, "enqueue_relations",
                        AsyncMock(side_effect=DBAPIError("UPDATE", {}, Exception("no code"))))

    assert await worker.process_pending() == 2
    async with sqlite_db() as s:
        row = await s.get(EventRow, rows[1].id)
    assert (row.triage_status, row.triage_retry_count) == ("pending", 1)
    assert row.triage_next_retry_at is not None and row.triage_error == "result write failed: DBAPIError"


@pytest.mark.asyncio
async def test_one_failed_model_call_does_not_cancel_the_others(sqlite_db, monkeypatch):
    """Настоящая обёртка: исключение запроса к модели — error этому событию, остальным их ответы."""
    rows = await _seed(sqlite_db, 4)
    _wire(monkeypatch, rows, None)
    monkeypatch.setattr(worker, "_process_one_with_sem", concurrency._process_one_with_sem)

    async def triage_one(row, *, request_scope=None):
        if row.id == rows[2].id:
            raise RuntimeError("model broke")
        return {"importance": 10}

    monkeypatch.setattr(concurrency, "triage_one", triage_one)
    assert await worker.process_pending() == 3
    got = await _states(sqlite_db)
    assert got.pop("c:2")[0] == "error" and set(got.values()) == {("done", None)}


@pytest.mark.asyncio
async def test_an_escaped_exception_of_one_part_keeps_the_rest(sqlite_db, monkeypatch, caplog):
    """Раньше gather(return_exceptions=False) ронял весь проход: оплаченные ответы терялись."""
    rows = await _seed(sqlite_db, 4)

    async def answer(row):
        if row.id == rows[0].id:
            raise ValueError(SECRET)
        return {"importance": 10}

    _wire(monkeypatch, rows, answer)
    with caplog.at_level("INFO"):
        assert await worker.process_pending() == 3
    got = await _states(sqlite_db)
    assert got.pop("c:0") == ("error", "triage failed: ValueError")
    assert set(got.values()) == {("done", None)}
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_lost_connection_is_not_blamed_on_the_event(sqlite_db, monkeypatch):
    rows = await _seed(sqlite_db, 4)

    async def answer(row):
        return {"importance": 80 if row.id == rows[1].id else 10}

    _wire(monkeypatch, rows, answer)
    lost = DBAPIError("UPDATE", {}, Exception("gone"), connection_invalidated=True)
    monkeypatch.setattr(result_write, "enqueue_relations", AsyncMock(side_effect=lost))

    with pytest.raises(DBAPIError):
        await worker.process_pending()
    got = await _states(sqlite_db)
    assert got["c:1"] == ("processing", None), "событие вернёт watchdog, error ему не ставим"
    assert "error" not in {status for status, _ in got.values()}
    worker.try_wake.assert_not_awaited()
    worker.apply_project_override.assert_not_awaited()


@pytest.mark.parametrize("where", ["model", "write"])
@pytest.mark.asyncio
async def test_cancellation_is_not_swallowed(sqlite_db, monkeypatch, where):
    rows = await _seed(sqlite_db, 4)

    async def answer(row):
        if where == "model" and row.id == rows[1].id:
            raise asyncio.CancelledError
        return {"importance": 80 if row.id == rows[1].id else 10}

    _wire(monkeypatch, rows, answer)
    monkeypatch.setattr(result_write, "enqueue_relations", AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await worker.process_pending()
    got = await _states(sqlite_db)
    assert got["c:1"] == ("processing", None)
    assert "error" not in {status for status, _ in got.values()}
    worker.try_wake.assert_not_awaited()


@pytest.mark.asyncio
async def test_nul_and_overlong_values_are_cleaned_before_the_write(sqlite_db, monkeypatch):
    rows = await _seed(sqlite_db, 1)

    async def answer(row):
        return {"importance": 10, "nature": "n" * 40, "project": "p\x00" * 30, "summary": "a\x00b"}

    _wire(monkeypatch, rows, answer)
    assert await worker.process_pending() == 1
    async with sqlite_db() as s:
        row = await s.get(EventRow, rows[0].id)
    assert row.triage_status == "done"
    assert (row.nature, row.project) == ("n" * 24, "p" * 24)
    assert row.triage_metadata["summary"] == "ab"


def test_storable_values_is_the_one_place():
    got = storable_values({"triage_status": "x" * 30, "triage_error": "e\x00" * 600,
                           "triage_metadata": {"k\x00": ["v\x00"]}, "importance": 5, "triage_started_at": None})
    assert got == {"triage_status": "x" * 20, "triage_error": "e" * 600,   # Text: без потолка
                   "triage_metadata": {"k": ["v"]}, "importance": 5, "triage_started_at": None}
