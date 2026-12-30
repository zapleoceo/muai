"""Очередь извлечения связей: строка `console_studio_items` вида `rel_extract` на событие, без текста.

В строке срок `due`, метка выдачи `lease`, попытки и номера заданий Брокера. Удачный разбор строку удаляет,
неудачный оставляет её с причиной на FAILED_KEPT (docs/brain.md, «rel-extract queue»).
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.knowledge.queue import rollback_delay
from vera_shared.timeutil import utc_naive_now

from brain_triage.config import REL_EXTRACT_TIMEOUT_S

log = logging.getLogger(__name__)

KIND = "rel_extract"
MAX_ATTEMPTS = 3
#: После сбоя: первая и вторая пауза.
BACKOFF = (timedelta(minutes=5), timedelta(minutes=30))
#: Простой модели: пауза растёт с его длиной, а после OUTAGE_LIMIT строка получает итог.
OUTAGE_PAUSE_MIN = timedelta(minutes=1)
OUTAGE_PAUSE_MAX = timedelta(minutes=15)
OUTAGE_LIMIT = timedelta(days=3)
FAILED_KEPT = timedelta(days=30)
#: Дольше, чем идёт одна попытка: иначе её взяла бы вторая реплика.
LEASE = timedelta(seconds=REL_EXTRACT_TIMEOUT_S + 120)
# Ровно эти выражения стоят в частичных индексах ix_studio_inbox_due и ix_studio_failed.
DUE = literal_column("body->>'due'")
FAILED = literal_column("body->>'state' = 'failed'")
FAILED_AT = literal_column("body->>'failed_at'")


@dataclass(frozen=True)
class Claimed:
    event_id: int
    lease: str
    job_id: int | str | None = None
    judge_jobs: dict[str, int | str] = field(default_factory=dict)
    fault_at: str | None = None   # прошлый ответ 5xx, причина которого ещё не ясна


def stamp(at: datetime) -> str:
    return at.isoformat(timespec="microseconds")


async def enqueue(s: AsyncSession, event_id: int) -> None:
    """В транзакции итога разбора. Новый разбор события начинает отсчёт заново."""
    now = stamp(utc_naive_now())
    body = {"state": "waiting", "at": now, "due": now, "attempts": 0}
    item = await s.get(Item, (KIND, str(event_id)), with_for_update=True)
    if item is None:
        s.add(Item(kind=KIND, id=str(event_id), body=body))
    else:
        item.body = body


def _fail(item: Item, reason: str, now: datetime) -> None:
    kept = {k: v for k, v in item.body.items() if k not in ("due", "lease")}
    item.body = {**kept, "state": "failed", "reason": reason, "failed_at": stamp(now)}
    log.warning("rel-extract event=%s: не удалось, %s, попыток %d", item.id, reason, kept["attempts"])


async def claim(limit: int) -> list[Claimed]:
    """Попытка считается при выдаче: событие, на котором падает процесс, тоже упрётся в предел."""
    now, taken = utc_naive_now(), []
    async with get_session() as s:
        items = await s.scalars(
            select(Item).where(Item.kind == KIND, stamp(now) >= DUE).order_by(DUE, Item.id)
            .limit(limit).with_for_update(skip_locked=True))
        for item in items.all():
            if item.body["attempts"] >= MAX_ATTEMPTS:
                _fail(item, "worker_lost", now)
                continue
            lease = uuid4().hex
            item.body = {**item.body, "state": "running", "lease": lease, "due": stamp(now + LEASE),
                         "attempts": item.body["attempts"] + 1}
            taken.append(Claimed(int(item.id), lease, item.body.get("job_id"),
                                 item.body.get("judge_jobs") or {}, item.body.get("fault_at")))
    return taken


async def _change(one: Claimed, change: Callable[[AsyncSession, Item], Awaitable[None]]) -> None:
    """Только держатель выдачи: событие могли разобрать заново."""
    async with get_session() as s:
        item = await s.get(Item, (KIND, str(one.event_id)), with_for_update=True)
        if item is not None and item.body.get("lease") == one.lease:
            await change(s, item)


async def remember_job(one: Claimed, job_id: int | str) -> None:
    """Повтор заберёт ответ этого задания, а не закажет второй."""
    async def change(_: AsyncSession, item: Item) -> None:
        item.body = {**item.body, "job_id": job_id}

    await _change(one, change)


async def remember_judge_job(one: Claimed, edge: str, job_id: int | str | None) -> None:
    """То же для проверки связи; None — ответ негодный, спросить заново."""
    async def change(_: AsyncSession, item: Item) -> None:
        jobs = {k: v for k, v in (item.body.get("judge_jobs") or {}).items() if k != edge}
        item.body = {**item.body, "judge_jobs": jobs if job_id is None else {**jobs, edge: job_id}}

    await _change(one, change)


async def done(one: Claimed) -> None:
    async def change(s: AsyncSession, item: Item) -> None:
        await s.delete(item)

    await _change(one, change)


async def retry(one: Claimed, reason: str, *, keep_job: bool = True) -> None:
    """Повтор после отката БД не тратит попытку только при сохранённом задании."""
    async def change(_: AsyncSession, item: Item) -> None:
        now, attempts = utc_naive_now(), item.body["attempts"]
        count = item.body.get("rollbacks", 0) + 1
        if keep_job and item.body.get("job_id") is not None and (pause := rollback_delay(reason, count)):
            rolled = {k: v for k, v in item.body.items() if k != "lease"}
            item.body = {**rolled, "state": "waiting", "reason": reason, "rollbacks": count,
                         "attempts": attempts - 1, "due": stamp(now + pause)}
            return
        if attempts >= MAX_ATTEMPTS:
            _fail(item, reason, now)
            return
        body: dict[str, Any] = {k: v for k, v in item.body.items() if k != "lease" and (keep_job or k != "job_id")}
        item.body = {**body, "state": "waiting", "reason": reason, "due": stamp(now + BACKOFF[attempts - 1])}

    await _change(one, change)


async def postpone(one: Claimed, *, fault: bool = False) -> None:
    """Модель не ответила: попытка возвращается. Срок простоя считается с первого такого раза."""
    async def change(_: AsyncSession, item: Item) -> None:
        now = utc_naive_now()
        since = item.body.get("silent_since") or stamp(now)
        waited = now - datetime.fromisoformat(since)
        body = {k: v for k, v in item.body.items() if k not in ("lease", "fault_at")}
        item.body = {**body, "state": "waiting", "reason": "no_model", "silent_since": since,
                     "attempts": body["attempts"] - 1, **({"fault_at": stamp(now)} if fault else {}),
                     "due": stamp(now + min(OUTAGE_PAUSE_MAX, max(OUTAGE_PAUSE_MIN, waited / 2)))}
        if waited >= OUTAGE_LIMIT:
            _fail(item, "no_model", now)

    await _change(one, change)


async def give_back(one: Claimed) -> None:
    """Плановая остановка службы: строку сразу возьмёт следующий процесс."""
    async def change(_: AsyncSession, item: Item) -> None:
        body = {k: v for k, v in item.body.items() if k != "lease"}
        item.body = {**body, "state": "waiting", "attempts": body["attempts"] - 1, "due": stamp(utc_naive_now())}

    await _change(one, change)


async def sweep() -> None:
    """Неудачи старше FAILED_KEPT."""
    async with get_session() as s:
        await s.execute(delete(Item).where(
            Item.kind == KIND, FAILED, stamp(utc_naive_now() - FAILED_KEPT) > FAILED_AT)
            .execution_options(synchronize_session=False))
