"""Очередь извлечения связей: кандидат записан вместе с итогом разбора, перезапуск его не теряет.

Строка `console_studio_items` вида `rel_extract` на событие, без текста: срок `due`, метка выдачи `lease`,
попытки и номер задания Брокера. Удачный разбор строку удаляет, неудачный оставляет её с причиной.
Простой модели попытку не тратит (docs/brain.md, «rel-extract queue»).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.control import is_backfill_paused
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.graph import rel_extract
from vera_shared.llm.circuit import llm_cooldown_remaining_s
from vera_shared.llm.client import LLMJobPending
from vera_shared.timeutil import utc_naive_now

from brain_triage.concurrency import _no_capacity
from brain_triage.config import REL_EXTRACT_CONCURRENCY, REL_EXTRACT_TIMEOUT_S

log = logging.getLogger(__name__)

KIND = "rel_extract"
INTERVAL_S = 10
MAX_ATTEMPTS = 3
#: После сбоя: первая и вторая пауза.
BACKOFF = (timedelta(minutes=5), timedelta(minutes=30))
#: Простой модели: пауза растёт с возрастом кандидата, чтобы вечный отказ не стоил вызова каждые полчаса.
OUTAGE_PAUSE_MIN = timedelta(minutes=1)
OUTAGE_PAUSE_MAX = timedelta(hours=6)
#: Дольше, чем идёт одна попытка: иначе её взяла бы вторая реплика.
LEASE = timedelta(seconds=REL_EXTRACT_TIMEOUT_S + 120)
# Ровно это выражение стоит в частичном индексе ix_studio_inbox_due.
_DUE = literal_column("body->>'due'")


@dataclass(frozen=True)
class Claimed:
    event_id: int
    lease: str
    job_id: int | str | None


def _stamp(at: datetime) -> str:
    return at.isoformat(timespec="microseconds")


async def enqueue(s: AsyncSession, event_id: int) -> None:
    """В транзакции итога разбора. Новый разбор события начинает отсчёт заново."""
    now = _stamp(utc_naive_now())
    body = {"state": "waiting", "at": now, "due": now, "attempts": 0}
    item = await s.get(Item, (KIND, str(event_id)), with_for_update=True)
    if item is None:
        s.add(Item(kind=KIND, id=str(event_id), body=body))
    else:
        item.body = body


def _fail(item: Item, reason: str, now: datetime) -> None:
    kept = {k: v for k, v in item.body.items() if k not in ("due", "lease")}
    item.body = {**kept, "state": "failed", "reason": reason, "failed_at": _stamp(now)}
    log.warning("rel-extract event=%s: не удалось за %d попытки, %s", item.id, kept["attempts"], reason)


async def claim(limit: int) -> list[Claimed]:
    """Попытка считается при выдаче: событие, на котором падает процесс, тоже упрётся в предел."""
    now, taken = utc_naive_now(), []
    async with get_session() as s:
        items = await s.scalars(
            select(Item).where(Item.kind == KIND, _stamp(now) >= _DUE).order_by(_DUE, Item.id)
            .limit(limit).with_for_update(skip_locked=True))
        for item in items.all():
            if item.body["attempts"] >= MAX_ATTEMPTS:
                _fail(item, "worker_lost", now)
                continue
            lease = uuid4().hex
            item.body = {**item.body, "state": "running", "lease": lease, "due": _stamp(now + LEASE),
                         "attempts": item.body["attempts"] + 1}
            taken.append(Claimed(int(item.id), lease, item.body.get("job_id")))
    return taken


async def _change(one: Claimed, change: Callable[[AsyncSession, Item], Awaitable[None]]) -> None:
    """Только держатель выдачи: событие могли разобрать заново."""
    async with get_session() as s:
        item = await s.get(Item, (KIND, str(one.event_id)), with_for_update=True)
        if item is not None and item.body.get("lease") == one.lease:
            await change(s, item)


async def _remember_job(one: Claimed, job_id: int | str) -> None:
    """Повтор заберёт ответ этого задания, а не закажет второй."""
    async def change(_: AsyncSession, item: Item) -> None:
        item.body = {**item.body, "job_id": job_id}

    await _change(one, change)


async def _done(one: Claimed) -> None:
    async def change(s: AsyncSession, item: Item) -> None:
        await s.delete(item)

    await _change(one, change)


async def _again(one: Claimed, reason: str, *, spent: bool, keep_job: bool) -> None:
    async def change(_: AsyncSession, item: Item) -> None:
        now, attempts = utc_naive_now(), item.body["attempts"]
        if spent and attempts >= MAX_ATTEMPTS:
            _fail(item, reason, now)
            return
        if spent:
            pause = BACKOFF[attempts - 1]
        else:
            waited = now - datetime.fromisoformat(item.body["at"])
            pause = min(OUTAGE_PAUSE_MAX, max(OUTAGE_PAUSE_MIN, waited / 2))
        dropped = ("lease",) if keep_job else ("lease", "job_id")
        body: dict[str, Any] = {k: v for k, v in item.body.items() if k not in dropped}
        item.body = {**body, "state": "waiting", "reason": reason, "due": _stamp(now + pause),
                     "attempts": attempts if spent else attempts - 1}

    await _change(one, change)


async def _text(event_id: int) -> str | None:
    """None: события нет, его скрыли или разбирают заново."""
    async with get_session() as s:
        return await s.scalar(select(EventRow.content_text).where(
            EventRow.id == event_id, EventRow.triage_status == "done"))


async def process(one: Claimed) -> None:
    async def submitted(job_id: int | str, _version: str) -> None:
        await _remember_job(one, job_id)

    try:
        async with asyncio.timeout(REL_EXTRACT_TIMEOUT_S):
            if not (body := await _text(one.event_id)):
                await _done(one)
                return
            out = await rel_extract.extract_and_store(
                one.event_id, body, resume_job_id=one.job_id, on_submitted=submitted)
    except TimeoutError:
        await _again(one, "timeout", spent=True, keep_job=True)
        return
    except Exception as e:
        # Текст ошибки базы содержит параметры запроса, то есть факты из переписки.
        log.warning("rel-extract event=%s: %s", one.event_id, type(e).__name__)
        await _again(one, f"error:{type(e).__name__}", spent=True, keep_job=True)
        return
    failures = [out.error] if out.llm_failed else out.unjudged
    if not failures:
        await _done(one)
        return
    # Задание с годным ответом остаётся: повтор переспросит только проверку связей.
    keep_job = not out.llm_failed or isinstance(out.error, LLMJobPending)
    if any(e is not None and _no_capacity(e) for e in failures):
        await _again(one, "no_model", spent=False, keep_job=keep_job)
        return
    reason = "judge_failed" if not out.llm_failed else "refused" if out.error else "bad_answer"
    await _again(one, reason, spent=True, keep_job=keep_job)


async def run_once() -> int:
    """Одна порция. На паузе конвейера и при закрытой модели строки не берутся."""
    if await is_backfill_paused() or await llm_cooldown_remaining_s("structured") > 0:
        return 0
    taken = await claim(REL_EXTRACT_CONCURRENCY)
    await asyncio.gather(*(process(one) for one in taken))
    return len(taken)


async def relations_loop() -> None:
    while True:
        try:
            done = await run_once()
        except Exception as e:
            log.error("rel-extract: проход не удался, %s", type(e).__name__)
            done = 0
        if not done:
            await asyncio.sleep(INTERVAL_S)
