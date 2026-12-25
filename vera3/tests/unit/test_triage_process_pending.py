"""Оркестрация process_pending() на настоящей БД: claim → embed → dispatch → write.

Ядро триажа до сих пор не исполнялось ни одним тестом — только соседние
чистые функции. Здесь LLM-часть и Postgres-специфичные запросы (claim,
project-override) подменены, а записи статусов и эмбеддингов идут в
настоящую сессию, поэтому проверяются реальные UPDATE'ы, fence и то, что
rel-extract запускается ПОД ССЫЛКОЙ, а не голым create_task.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from brain_triage import background_loops as bl
from brain_triage import worker
from brain_triage.config import REL_EXTRACT_MIN_IMPORTANCE
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now


async def _seed(get_session, **over) -> EventRow:
    spec = {
        "source": "telegram", "source_event_id": "tg:1", "account": "userbot",
        # chat_kind=private → одиночный путь. Групповые telegram-события
        # уходят в батч-ветку (см. group_ids в process_pending) и разбираются
        # другим вызовом — для проверки записи статусов это лишний слой.
        "category": "private", "content_text": "Игорь работает в Sintegrum тимлидом с весны",
        "occurred_at": datetime(2026, 9, 1, 10, 0), "triage_status": "processing",
        "triage_started_at": datetime(2026, 9, 1, 10, 0, 5),
        "metadata_": {"chat_kind": "private", "owner_participates": True},
    }
    spec.update(over)
    async with get_session() as s:
        row = EventRow(**spec)
        s.add(row)
        await s.flush()
        await s.refresh(row)
        s.expunge(row)
    return row


def _wire(monkeypatch, row: EventRow, *, result, vectors=None):
    """Подменить всё, что ходит наружу: claim (Postgres-only SQL), брокер и
    project-override. Запись статуса/эмбеддинга остаётся настоящей."""
    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "reserve_backfill_allowance", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_claim_batch", AsyncMock(return_value=[row]))
    monkeypatch.setattr(worker, "_embed_batch",
                        AsyncMock(return_value=vectors if vectors is not None else [[0.1, 0.2]]))
    monkeypatch.setattr(worker, "apply_project_override", AsyncMock())
    monkeypatch.setattr(worker, "try_wake", AsyncMock())
    monkeypatch.setattr(worker, "_process_one_with_sem",
                        AsyncMock(return_value=[result]))
    monkeypatch.setattr(worker, "PACE_BETWEEN_S", 0)


@pytest.mark.asyncio
async def test_done_result_writes_status_and_clears_fence(sqlite_db, monkeypatch):
    row = await _seed(sqlite_db)
    meta = {"importance": 80, "nature": "world_event", "project": "itstep"}
    _wire(monkeypatch, row, result=(row.id, "done", meta, None))
    monkeypatch.setattr(worker, "_safe_rel_extract", AsyncMock())

    assert await worker.process_pending() == 1

    async with sqlite_db() as s:
        got = (await s.execute(select(EventRow).where(EventRow.id == row.id))).scalar_one()
    assert got.triage_status == "done"
    assert got.importance == 80
    assert got.project == "itstep"
    assert got.triage_started_at is None
    assert got.triage_error is None


@pytest.mark.asyncio
async def test_rel_extract_task_is_tracked_not_dangling(sqlite_db, monkeypatch):
    """Ссылка на фоновую задачу — единственное, что не даёт GC её собрать."""
    row = await _seed(sqlite_db)
    _wire(monkeypatch, row,
          result=(row.id, "done", {"importance": 80, "nature": "world_event"}, None))

    started = asyncio.Event()

    async def _slow(eid: int, body: str) -> None:
        started.set()
        await asyncio.sleep(0.05)

    monkeypatch.setattr(worker, "_safe_rel_extract", _slow)
    bl._bg_tasks.clear()

    await worker.process_pending()

    assert len(bl._bg_tasks) == 1, "rel-extract запущен без ссылки"
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.gather(*list(bl._bg_tasks), return_exceptions=True)
    await asyncio.sleep(0)
    assert not bl._bg_tasks, "ссылка не снята после завершения"


@pytest.mark.parametrize(("importance", "spawns"), [
    (0, False),
    (3, False),    # старый порог: пропускал ~весь поток
    (59, False),
    (60, True),    # ровно порог — включительно
    (95, True),
])
@pytest.mark.asyncio
async def test_rel_extract_respects_importance_threshold(
    sqlite_db, monkeypatch, importance, spawns,
):
    """Порог importance — единственный фильтр между триажем и LLM-вызовом
    rel-extract. Шкала 0-100 (brain_triage/schemas.py, prompts.py)."""
    assert REL_EXTRACT_MIN_IMPORTANCE == 60
    row = await _seed(sqlite_db)
    _wire(monkeypatch, row,
          result=(row.id, "done", {"importance": importance, "nature": "world_event"}, None))
    monkeypatch.setattr(worker, "_safe_rel_extract", AsyncMock())
    bl._bg_tasks.clear()

    await worker.process_pending()

    assert bool(bl._bg_tasks) is spawns
    for t in list(bl._bg_tasks):
        t.cancel()


@pytest.mark.asyncio
async def test_channel_post_never_reaches_rel_extract(sqlite_db, monkeypatch):
    """Второй фильтр: посты вещательных каналов графу не нужны, даже если
    LLM выставила высокую важность (should_extract_relations)."""
    row = await _seed(sqlite_db, metadata_={"chat_kind": "channel"})
    _wire(monkeypatch, row,
          result=(row.id, "done", {"importance": 95, "nature": "world_event"}, None))
    monkeypatch.setattr(worker, "_safe_rel_extract", AsyncMock())
    bl._bg_tasks.clear()

    await worker.process_pending()

    assert not bl._bg_tasks


@pytest.mark.parametrize("over", [
    # Транскрипт разговора с ассистентом: 3776 кандидатов за 30 дней → 10
    # событий со связями, все выдуманные («Дима works_at GitHub»).
    {"source": "claude_chat", "source_event_id": "cc:1", "metadata_": {}},
    # Нет ни одного слова про отношения — модель возвращала [] (замер 2026-09-13).
    {"content_text": "Киев под атакой БПЛА, оставайтесь в укрытиях до отбоя"},
    # Уведомление JIRA: «Ольга Смячко (JIRA) works_at Artem Klenov».
    {"source": "gmail", "source_event_id": "gm:1",
     "metadata_": {"from": '"Olga Smyachko (JIRA)" <jira@itstep.atlassian.net>'}},
])
@pytest.mark.asyncio
async def test_rel_gate_skips_events_without_relations(sqlite_db, monkeypatch, caplog, over):
    """Гейт до LLM: такие события раньше жгли ~855 вызовов в неделю впустую,
    и отсев виден в логе счётчиком, а не молча."""
    row = await _seed(sqlite_db, **over)
    _wire(monkeypatch, row,
          result=(row.id, "done", {"importance": 95, "nature": "world_event"}, None))
    monkeypatch.setattr(worker, "_safe_rel_extract", AsyncMock())
    bl._bg_tasks.clear()

    with caplog.at_level("INFO"):
        await worker.process_pending()

    assert not bl._bg_tasks
    assert "отсеяно гейтом" in caplog.text


@pytest.mark.parametrize(("source", "nature"), [
    ("telegram", "world_event"),                # нет в таблице → фолбэк
    ("voice", "conversation_with_me"),          # есть в таблице
])
@pytest.mark.asyncio
async def test_error_result_gets_nature_from_source(sqlite_db, monkeypatch, source, nature):
    """nature детерминируема по источнику даже когда LLM не ответила."""
    row = await _seed(sqlite_db, source=source, source_event_id=f"{source}:1")
    _wire(monkeypatch, row, result=(row.id, "error", None, "boom"))
    monkeypatch.setattr(worker, "_safe_rel_extract", AsyncMock())

    assert await worker.process_pending() == 0

    async with sqlite_db() as s:
        got = (await s.execute(select(EventRow).where(EventRow.id == row.id))).scalar_one()
    assert got.triage_status == "error"
    assert got.triage_error == "boom"
    assert got.nature == nature
    assert got.nature == worker.NATURE_BY_SOURCE.get(source, "world_event")
    assert got.triage_started_at is None


@pytest.mark.parametrize("status", ["done", "pending", "error"])
@pytest.mark.asyncio
async def test_stale_result_is_fenced_out(sqlite_db, monkeypatch, status):
    """Watchdog вернул событие в pending, пока мы его считали. Наш результат
    не должен затирать новый claim: фенс матчит triage_started_at из RETURNING."""
    row = await _seed(sqlite_db)
    async with sqlite_db() as s:
        fresh = (await s.execute(select(EventRow).where(EventRow.id == row.id))).scalar_one()
        fresh.triage_started_at = datetime(2026, 9, 1, 11, 0, 0)   # чужой claim
        fresh.triage_status = "processing"

    _wire(monkeypatch, row, result=(row.id, status, {"importance": 80}, None))
    for name in ("_safe_rel_extract", "write_embeddings", "embed_event_chunks"):
        monkeypatch.setattr(worker, name, AsyncMock())

    assert await worker.process_pending() == 0
    worker.write_embeddings.assert_not_awaited()
    worker.embed_event_chunks.assert_not_awaited()
    worker.apply_project_override.assert_not_awaited()
    worker._safe_rel_extract.assert_not_called()

    async with sqlite_db() as s:
        got = (await s.execute(select(EventRow).where(EventRow.id == row.id))).scalar_one()
    assert got.triage_status == "processing", "стейл-результат затёр чужой claim"
    assert got.importance is None


@pytest.mark.asyncio
async def test_paused_backfill_claims_nothing(sqlite_db, monkeypatch):
    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=True))
    claim = AsyncMock()
    monkeypatch.setattr(worker, "_claim_batch", claim)

    assert await worker.process_pending() == 0
    claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_mixed_batch_only_publishes_owned_vectors(sqlite_db, monkeypatch):
    stale = await _seed(sqlite_db)
    current = await _seed(sqlite_db, source_event_id="tg:2")
    stale.triage_started_at = datetime(2026, 9, 1, 9, 0, 0)
    _wire(monkeypatch, stale, result=None, vectors=[[0.1], [0.2]])
    worker._claim_batch.return_value = [stale, current]
    worker._process_one_with_sem.side_effect = [
        [(stale.id, "done", {"importance": 1}, None)],
        [(current.id, "done", {"importance": 1}, None)],
    ]
    monkeypatch.setattr(worker, "write_embeddings", AsyncMock())
    monkeypatch.setattr(worker, "embed_event_chunks", AsyncMock())

    assert await worker.process_pending() == 1
    worker.write_embeddings.assert_awaited_once_with([(current.id, [0.2])])
    worker.embed_event_chunks.assert_awaited_once_with([(current.id, current.content_text)])
    worker.apply_project_override.assert_awaited_once_with([current.id])


@pytest.mark.asyncio
@pytest.mark.parametrize("status,woken", [("done", 1), ("pending", 0), ("error", 0)])
async def test_only_a_finished_triage_wakes_the_dispatcher(sqlite_db, monkeypatch, status, woken):
    row = await _seed(sqlite_db)
    _wire(monkeypatch, row, result=(row.id, status, {"importance": 10}, None))
    order = []
    worker.apply_project_override.side_effect = lambda ids: order.append("project")
    worker.try_wake.side_effect = lambda *args: order.append(args)

    await worker.process_pending()

    assert order == ["project"] + [(row.id, worker.TRIAGE)] * woken


@pytest.mark.parametrize("bad", ['"high"', "null", "true", "70.5", '"70.5"', '"101"', '""', "NaN", "1e99", "99999999999"])
@pytest.mark.asyncio
async def test_bad_importance_costs_one_event_not_the_batch(sqlite_db, monkeypatch, bad):
    """Два одиночных события в одной пачке: у первого негодная важность, второе записано."""
    from brain_triage import triage_calls
    rows = [await _seed(sqlite_db, source_event_id=f"tg:{n}", content_text=f"событие {n}") for n in (1, 2)]
    single = worker._process_one_with_sem
    _wire(monkeypatch, rows[0], result=None, vectors=[[0.1], [0.1]])
    monkeypatch.setattr(worker, "_process_one_with_sem", single)
    monkeypatch.setattr(worker, "_claim_batch", AsyncMock(return_value=rows))
    monkeypatch.setattr(worker, "_safe_rel_extract", AsyncMock())
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast"))

    async def chat(**kw):
        value = bad if kw["event_id"] == rows[0].id else "10"
        return f'{{"importance": {value}, "nature": "world_event"}}', {}

    monkeypatch.setattr(triage_calls, "chat_async", chat)
    assert await worker.process_pending() == 1
    async with sqlite_db() as s:
        got = {r.source_event_id: r.triage_status for r in await s.scalars(select(EventRow))}
    assert got == {"tg:1": "error", "tg:2": "done"}


@pytest.mark.parametrize("answer", ["75", '"75"', '" 75 "', "75.0"])
@pytest.mark.asyncio
async def test_whole_importance_in_another_form_is_accepted(monkeypatch, answer):
    """Поодиночке и пачкой в событие попадает целое число."""
    from brain_triage import triage_calls
    row = EventRow(id=7, source="telegram", content_text="событие", metadata_={}, occurred_at=utc_naive_now())
    record = f'{{"event_id": 7, "importance": {answer}, "nature": "world_event"}}'
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast"))
    monkeypatch.setattr(triage_calls, "chat_async", AsyncMock(side_effect=[
        (record, {}), (f'{{"results": [{record}]}}', {})]))
    got = [await triage_calls.triage_one(row), (await triage_calls.triage_group_batch([row]))[7]]
    assert [(g["importance"], type(g["importance"])) for g in got] == [(75, int)] * 2
