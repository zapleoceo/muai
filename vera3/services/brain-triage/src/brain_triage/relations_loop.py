"""Извлечение связей из очереди `relations_queue`: перезапуск, срок и сбой модели кандидата не теряют.

Простой модели попытку не тратит, повтор забирает ответы прежних заданий (docs/brain.md, «rel-extract queue»).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time

from sqlalchemy import select
from vera_shared.control import is_backfill_paused
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.graph import rel_extract
from vera_shared.graph.rel_extract_schema import RelExtractOutcome
from vera_shared.graph.rel_verify import JudgeJobs
from vera_shared.llm.circuit import llm_cooldown_remaining_s
from vera_shared.llm.outage import is_server_error
from vera_shared.timeutil import utc_naive_now

from brain_triage import relations_queue as queue
from brain_triage.concurrency import _no_capacity
from brain_triage.config import REL_EXTRACT_CONCURRENCY, REL_EXTRACT_TIMEOUT_S

log = logging.getLogger(__name__)

INTERVAL_S = 10
SWEEP_EVERY_S = 3600
_answered_at = ""   # когда модель последний раз дала годный ответ этому процессу


async def _text(event_id: int) -> str | None:
    """None: события нет, его скрыли или разбирают заново."""
    async with get_session() as s:
        return await s.scalar(select(EventRow.content_text).where(
            EventRow.id == event_id, EventRow.triage_status == "done"))


async def _settle(one: queue.Claimed, out: RelExtractOutcome) -> None:
    global _answered_at
    if not out.llm_failed:
        _answered_at = queue.stamp(utc_naive_now())
    failures = [out.error] if out.llm_failed else out.unjudged
    if not failures:
        await queue.done(one)
        return
    silent = [e for e in failures if e is not None and _no_capacity(e)]
    if silent:
        fault = all(is_server_error(str(e)) for e in silent)
        # 5xx — вина события, только если после прошлого 5xx модель кому-то ответила (как server_fault).
        if fault and (not out.llm_failed or (one.fault_at and _answered_at > one.fault_at)):
            await queue.retry(one, "server_error")
        else:
            await queue.postpone(one, fault=fault)
    elif not out.llm_failed:
        await queue.retry(one, "judge_failed")
    else:
        await queue.retry(one, "refused" if out.error else "bad_answer", keep_job=False)


async def process(one: queue.Claimed) -> None:
    async def submitted(job_id: int | str, _version: str) -> None:
        await queue.remember_job(one, job_id)

    async def judge_submitted(edge: str, job_id: int | str | None) -> None:
        await queue.remember_judge_job(one, edge, job_id)

    try:
        async with asyncio.timeout(REL_EXTRACT_TIMEOUT_S):
            if not (body := await _text(one.event_id)):
                await queue.done(one)
                return
            out = await rel_extract.extract_and_store(
                one.event_id, body, resume_job_id=one.job_id, on_submitted=submitted,
                judge_jobs=JudgeJobs(one.judge_jobs, judge_submitted))
    except asyncio.CancelledError:
        await asyncio.shield(queue.give_back(one))
        raise
    except TimeoutError:
        await queue.retry(one, "timeout")
        return
    except Exception as e:
        # Текст ошибки базы содержит параметры запроса, то есть факты из переписки.
        log.warning("rel-extract event=%s: %s", one.event_id, type(e).__name__)
        await queue.retry(one, f"error:{type(e).__name__}")
        return
    await _settle(one, out)


async def run_once() -> int:
    """Одна порция. На паузе конвейера и при закрытой модели строки не берутся."""
    if await is_backfill_paused() or await llm_cooldown_remaining_s("structured") > 0:
        return 0
    taken = await queue.claim(REL_EXTRACT_CONCURRENCY)
    await asyncio.gather(*(process(one) for one in taken))
    return len(taken)


async def relations_loop() -> None:
    # Процесс с PID 1 не замечает SIGTERM, и выкат обрывал бы попытку на середине.
    task = asyncio.current_task()
    with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):   # Windows, не главный поток
        if task is not None:
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    next_sweep = 0.0
    while True:
        try:
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + SWEEP_EVERY_S
                await queue.sweep()
            taken = await run_once()
        except Exception as e:
            log.error("rel-extract: проход не удался, %s", type(e).__name__)
            taken = 0
        if not taken:
            await asyncio.sleep(INTERVAL_S)
