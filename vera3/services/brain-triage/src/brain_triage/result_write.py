"""Запись итогов прохода триажа в events: точка сохранения на каждое событие.

Раньше итоги всей пачки писались одной транзакцией, и одна строка, которую
Postgres отверг (NUL в jsonb, значение длиннее колонки, нарушенное
ограничение), откатывала все остальные: оплаченные ответы модели пропадали,
события висели в processing до watchdog и разбирались заново.

Теперь каждое событие пишется в своей точке сохранения (`begin_nested`):
- значения до записи проходят одно общее место, `storable_values` (NUL и
  одиночные суррогаты убирает общий `vera_shared.ingest.writer.storable`,
  короткие строковые колонки режутся по своей длине);
- отказ базы по самой записи (`Fault.RECORD`) ставит событию `error` с
  короткой причиной: имя исключения и SQLSTATE, без текста сообщения и без
  параметров запроса; остальные события пачки сохраняются;
- неясный сбой (`Fault.UNCLEAR`: таймаут запроса, безымянная ошибка драйвера)
  возвращает событие в pending с тратой попытки (`after_failure`);
- простой базы (`Fault.OUTAGE`: обрыв соединения, остановка сервера) и отмена
  (`CancelledError`) пробрасываются как раньше: транзакция откатывается,
  события остаются в processing и возвращаются в очередь watchdog'ом, а не
  получают `error`.
"""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import String, update
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.faults import Fault, fault_of
from vera_shared.db.models import EventRow
from vera_shared.graph.rel_policy import rel_extract_skip_reason
from vera_shared.ingest.writer import storable
from vera_shared.projects.rules import BEER_AI
from vera_shared.projects.telegram_binding import bound_groups, primary_group
from vera_shared.timeutil import utc_naive_now

from brain_triage.concurrency import (
    BATCH_MISS_ERROR,
    JOB_RUNNING,
    NO_CAPACITY,
    SCOPED_JOB_STOPPED,
)
from brain_triage.config import REL_EXTRACT_MIN_IMPORTANCE, WORKER_ID
from brain_triage.postprocess import NATURE_BY_SOURCE
from brain_triage.relations_queue import enqueue as enqueue_relations
from brain_triage.retry_policy import after_failure, after_outage
from brain_triage.work_memory import pending_job

log = logging.getLogger(__name__)

Result = tuple[int, str, dict | None, str | None]
RETURNED = ("pending", NO_CAPACITY, JOB_RUNNING)

_LIMITS = {
    attr.key: attr.columns[0].type.length
    for attr in EventRow.__mapper__.column_attrs
    if isinstance(attr.columns[0].type, String) and attr.columns[0].type.length
}


@dataclass
class Written:
    """Что записал проход. Счётчики и списки — только по строкам, чей UPDATE совпал с нашим claim."""
    processed: int = 0
    llm_exhausted: int = 0
    accepted_ids: list[int] = field(default_factory=list)
    done_ids: list[int] = field(default_factory=list)
    write_failed: int = 0      # запись итога отвергнута: событие получило error или pending
    unsaved: int = 0           # не записалось даже это: событие вернёт watchdog
    fenced_out: int = 0
    emb_writes: list[tuple[int, list[float]]] = field(default_factory=list)
    rel_queued: int = 0
    rel_skipped: Counter[str] = field(default_factory=Counter)


def storable_values(values: dict[str, Any]) -> dict[str, Any]:
    """Одно правило подготовки значений UPDATE events: без NUL и одиночных суррогатов
    (в тексте и внутри jsonb), строки не длиннее своей колонки."""
    out = {}
    for key, value in values.items():
        value = storable(value)
        limit = _LIMITS.get(key)
        if limit and isinstance(value, str) and len(value) > limit:
            value = value[:limit]
        out[key] = value
    return out


def _returned_values(row: EventRow, status: str, error: str | None) -> dict[str, Any]:
    """Статус, счётчик и пауза события, на которое нет ответа."""
    now = utc_naive_now()
    if status != "pending":
        return after_outage(row.received_at, now, job_running=status == JOB_RUNNING)
    failures = row.triage_retry_count or 0
    if error == BATCH_MISS_ERROR and row.triage_error != BATCH_MISS_ERROR and not failures:
        # Самый первый промах пачки: сразу повтор поодиночке. После другого сбоя промах уже попытка,
        # иначе чередование сбоев удваивало бы число вызовов.
        return {"triage_status": "pending"}
    return after_failure(failures, now)


def _fence(row: EventRow) -> tuple[Any, Any]:
    # Fence: UPDATE матчит только НАШ claim (triage_started_at из RETURNING).
    # Если watchdog вернул событие в pending (и его уже забрала другая реплика)
    # — обработка длилась > STUCK_AFTER_S — наш стейл-результат не затирает
    # чужой; 0 строк = молча уступаем.
    return (EventRow.id == row.id, EventRow.triage_started_at == row.triage_started_at)


def _values(row: EventRow, status: str, metadata: dict | None, error: str | None) -> dict[str, Any]:
    if status in RETURNED:
        # LLM пул занят / batch-miss — вернём в pending; ошибку пишем,
        # чтобы batch-miss ретраился одиночно (см. group_ids в worker.py)
        return {**_returned_values(row, status, error), "triage_error": error}
    if status == SCOPED_JOB_STOPPED:
        return {"triage_status": "dead", "triage_next_retry_at": None, "triage_error": error,
                "triage_metadata": None}
    if status == "done":
        meta = metadata or {}
        return {"triage_status": "done", "triage_metadata": metadata,
                "importance": meta.get("importance"), "nature": meta.get("nature"),
                "project": meta.get("project"), "triage_error": None, "triage_retry_count": 0}
    # error: nature детерминируема по source даже без LLM
    return {"triage_status": "error", "triage_error": error,
            "nature": NATURE_BY_SOURCE.get(row.source or "", "world_event")}


async def _store(s: AsyncSession, row: EventRow, status: str,
                 metadata: dict | None, error: str | None) -> tuple[bool, str | None]:
    """UPDATE итога и кандидат на rel-extract. Возвращает (совпал ли fence, исход rel-extract)."""
    values = storable_values({**_values(row, status, metadata, error), "triage_started_at": None})
    res = await s.execute(update(EventRow).where(*_fence(row)).values(**values))
    if not res.rowcount:
        return False, None
    # Кандидат на rel-extract — той же точкой сохранения, что и итог: разберёт
    # relations_loop. Только для high-signal событий (шкала 0-100, порог
    # в config.py) и только если наш результат реально записался.
    importance = values.get("importance")
    if status != "done" or importance is None or importance < REL_EXTRACT_MIN_IMPORTANCE:
        return True, None
    skip = rel_extract_skip_reason(row.source, row.metadata_, row.content_text)
    if skip:
        return True, skip
    await enqueue_relations(s, row.id)
    return True, ""


def _reason(error: Exception) -> str:
    """Причина без текста: str() ошибки базы содержит SQL и параметры, а в них текст события."""
    code = getattr(getattr(error, "orig", None), "sqlstate", None) or getattr(error, "sqlstate", None)
    return f"result write failed: {type(error).__name__}" + (f" {code}" if code else "")


async def _store_failure(s: AsyncSession, row: EventRow, error: Exception) -> str | None:
    """Итог отвергнут. Возвращает записанный вместо него статус; None — не записалось и это."""
    reason = _reason(error)
    _, scoped = pending_job([row])
    if scoped:
        values = _values(row, JOB_RUNNING, None, row.triage_error)
    elif fault_of(error) is Fault.UNCLEAR:   # попытка потрачена; после последней — dead
        values = {**_returned_values(row, "pending", reason), "triage_error": reason}
    else:
        values = _values(row, "error", None, reason)
    status = values["triage_status"]
    log.warning("[%s] event=%s: %s, ставим %s", WORKER_ID, row.id, reason, status)
    try:
        async with s.begin_nested():
            res = await s.execute(update(EventRow).where(*_fence(row)).values(
                **storable_values({**values, "triage_started_at": None})))
    except Exception as again:
        if fault_of(again) is Fault.OUTAGE:
            raise
        log.warning("[%s] event=%s: и статус %s не записан (%s), вернёт watchdog",
                    WORKER_ID, row.id, status, _reason(again))
        return None
    return status if res.rowcount else ""


async def write_results(rows: list[EventRow], results: list[Result],
                        embeddings_by_id: dict[int, list[float] | None]) -> Written:
    """Записать итоги прохода одной транзакцией, каждое событие — в своей точке сохранения.

    Простой базы и отмена пробрасываются: транзакция откатывается целиком, как раньше."""
    row_by_id = {r.id: r for r in rows}
    out = Written()
    async with get_session() as s:
        # The facts worker can read the committed result before the separate override transaction.
        groups = {r.id: key for r in rows if r.source == "telegram"
                  and (key := primary_group(r.account, r.metadata_ or {}))}
        verified = await bound_groups(s, groups.values())
        for event_id, status, metadata, error in results:
            row = row_by_id[event_id]
            if status == "done" and groups.get(event_id) in verified:
                metadata = {**(metadata or {}), "project": BEER_AI}
            rel: str | None = None
            try:
                async with s.begin_nested():
                    matched, rel = await _store(s, row, status, metadata, error)
            except Exception as e:
                if fault_of(e) is Fault.OUTAGE:
                    raise
                out.write_failed += 1
                written = await _store_failure(s, row, e)
                if written is None:
                    out.unsaved += 1
                    continue
                matched, status = bool(written), written
            if not matched:
                out.fenced_out += 1
                continue
            if rel:
                out.rel_skipped[rel] += 1
            elif rel == "":
                out.rel_queued += 1
            # Только победитель UPDATE может менять производные данные и счётчики.
            out.accepted_ids.append(event_id)
            if status in RETURNED:
                out.llm_exhausted += 1
            elif status == "done":
                out.processed += 1
                out.done_ids.append(event_id)
            embedding = embeddings_by_id.get(event_id)
            if embedding is not None and status in ("done", "error"):
                out.emb_writes.append((event_id, embedding))
    if out.fenced_out:
        log.warning("[%s] %d stale results fenced out (watchdog re-pended mid-run)",
                    WORKER_ID, out.fenced_out)
    return out
