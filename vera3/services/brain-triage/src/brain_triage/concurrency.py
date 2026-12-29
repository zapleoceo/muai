"""Semaphore-bounded wrappers around triage_one/triage_group_batch.

Both normalize to the same [(event_id, status, metadata, error)] shape
so process_pending() can flatten single-event and group-batch results
and handle them with one code path. The Semaphore instance itself is
owned by process_pending() (shared across both single and group-chunk
tasks in the same asyncio.gather) — these functions only borrow it.
"""
from __future__ import annotations

import asyncio
import logging

from vera_shared.db.models import EventRow
from vera_shared.llm.circuit import classify_broker_error
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown, LLMJobPending
from vera_shared.llm.outage import is_outage_error, is_server_error

from brain_triage.triage_calls import triage_group_batch, triage_one
from brain_triage.work_memory import ScopedJobStopped, pending_job

log = logging.getLogger(__name__)

# Маркер «LLM не вернула событие в групповом ответе». Такое событие ретраится
# ОДИНОЧНО (worker исключает его из групповых батчей по triage_error) — иначе
# batch-путь мог опускать его вечно: pending → снова в батч → снова мимо.
BATCH_MISS_ERROR = "missing from batch LLM response"
# Исходы без вины события: попытка не тратится (retry_policy.after_outage). В базе это `pending`.
NO_CAPACITY = "no_capacity"
JOB_RUNNING = "job_running"
SCOPED_JOB_STOPPED = "scoped_job_stopped"
_SCOPED_UNUSABLE = "Задание триажа IT STEP не дало пригодного результата"
# Брокер ответил 5xx: простой это или вина события, решает server_fault.settle.
SERVER_FAULT = "server_fault"


def _unanswered(row: EventRow, scoped: set[int], status: str,
                error: str) -> tuple[int, str, dict | None, str | None]:
    if scoped:
        return row.id, SCOPED_JOB_STOPPED, None, _SCOPED_UNUSABLE
    return row.id, status, None, error


async def _process_one_with_sem(
    sem: asyncio.Semaphore, row: EventRow,
) -> list[tuple[int, str, dict | None, str | None]]:
    """Triage под семафором. Возвращает [(event_id, status, metadata, error)] —
    список из ОДНОГО элемента, чтобы форма результата совпадала с
    _process_group_chunk_with_sem() и обе ветки flatten'ились одним кодом
    в process_pending().

    Пропущенное пачкой событие остаётся одиночным, пока не получит ответ: иначе ждущее задание
    на него бросили бы и отправили событие снова в составе пачки."""
    missed = BATCH_MISS_ERROR if row.triage_error == BATCH_MISS_ERROR else None
    job, scoped = pending_job([row])
    async with sem:
        try:
            # Дольше, чем опрос Брокера (120 с): номер ждущего задания приходит с его ошибкой.
            metadata = await asyncio.wait_for(triage_one(row, request_scope=scoped), timeout=180)
            return [(row.id, "done", metadata, None)]
        except asyncio.TimeoutError:
            if job is not None and scoped:
                return [(row.id, JOB_RUNNING, None, row.triage_error)]
            return [_unanswered(row, scoped, "pending", missed or "timeout")]
        except ScopedJobStopped as e:
            return [(row.id, SCOPED_JOB_STOPPED, None, str(e))]
        except LLMCallFailed as e:
            status, error = _returned(e), missed or str(e)[:200]
            if isinstance(e, (LLMJobPending, LLMCoolingDown)):
                if scoped and isinstance(e, LLMJobPending):
                    error = str(e)[:200]
                return [(row.id, status, None, error)]
            return [(row.id, status, None, error)]  # задания нет: сбой Брокера повторяется как обычно
        except Exception as e:
            if not scoped:
                log.warning("Triage failed for event %s: %s", row.id, e)
            return [_unanswered(row, scoped, "error", str(e)[:500])]


def _no_capacity(e: LLMCallFailed) -> bool:
    """Сейчас некому ответить. Тогда пачка повторяется целиком: поодиночке вызовов было бы вдесятеро больше."""
    return (isinstance(e, (LLMJobPending, LLMCoolingDown)) or is_outage_error(str(e)) or "broker 429" in str(e)
            or classify_broker_error(str(e)) != "other")


def _returned(e: LLMCallFailed) -> str:
    """Куда вернуть событие: сбой модели на нём (`pending`, попытка потрачена) или простой."""
    if isinstance(e, LLMJobPending):
        return JOB_RUNNING
    if not _no_capacity(e):
        return "pending"
    ours = not isinstance(e, LLMCoolingDown) and classify_broker_error(str(e)) == "other"
    return SERVER_FAULT if ours and is_server_error(str(e)) else NO_CAPACITY


async def _process_group_chunk_with_sem(
    sem: asyncio.Semaphore, chunk: list[EventRow],
) -> list[tuple[int, str, dict | None, str | None]]:
    """Один групповой batch (≤TRIAGE_GROUP_BATCH_SIZE событий) под семафором —
    ОДИН LLM-вызов на весь chunk. Возвращает список результатов, по одному
    на событие — событие которое LLM не вернула (partial response) идёт
    обратно в pending на одиночный ретрай. Негодный ответ на всю пачку — то же
    самое для каждого её события, кроме пачки с подсказкой IT STEP."""
    job, scoped = pending_job(chunk)
    async with sem:
        try:
            by_id = await asyncio.wait_for(
                triage_group_batch(chunk, request_scope=scoped), timeout=180,
            )
            out = []
            for row in chunk:
                metadata = by_id.get(row.id)
                if metadata is None:
                    out.append(_unanswered(row, scoped, "pending", BATCH_MISS_ERROR))
                else:
                    out.append((row.id, "done", metadata, None))
            return out
        except asyncio.TimeoutError:
            if job is not None and scoped:
                return [(row.id, JOB_RUNNING, None, row.triage_error) for row in chunk]
            return [_unanswered(row, scoped, "pending", "timeout") for row in chunk]
        except ScopedJobStopped as e:
            return [(row.id, SCOPED_JOB_STOPPED, None, str(e)) for row in chunk]
        except LLMCallFailed as e:
            error = str(e)[:200] if _no_capacity(e) else BATCH_MISS_ERROR
            status = _returned(e)
            if isinstance(e, (LLMJobPending, LLMCoolingDown)):
                return [(row.id, status, None, error) for row in chunk]
            return [(row.id, status, None, error) for row in chunk]
        except ValueError as e:   # не JSON или не та форма
            if not scoped:
                log.warning("Group batch answer unusable (%d events, retry one by one): %s", len(chunk), e)
            return [_unanswered(row, scoped, "pending", BATCH_MISS_ERROR) for row in chunk]
        except Exception as e:
            if not scoped:
                log.warning("Group batch triage failed (%d events): %s", len(chunk), e)
            return [_unanswered(row, scoped, "error", str(e)[:500]) for row in chunk]
