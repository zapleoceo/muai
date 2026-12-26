"""Long-running background loops started once from main_loop():
watchdog (recover stuck 'processing' events); retry-with-backoff lives in retry_loop.py."""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import text
from vera_shared.db.engine import get_session

from brain_triage.config import STUCK_AFTER_S
from brain_triage.facts_loop import facts_loop
from brain_triage.knowledge_loop import knowledge_loop
from brain_triage.links_loop import links_loop
from brain_triage.pair_roles_loop import pair_roles_loop
from brain_triage.pair_stats_loop import pair_stats_loop
from brain_triage.reembed import reembed_loop
from brain_triage.relations_loop import relations_loop
from brain_triage.retry_loop import _retry_failed_loop

log = logging.getLogger(__name__)

# Держим ссылки на фоновые задачи, иначе GC может их выбросить.
_bg_tasks: set[asyncio.Task] = set()


def track(task: asyncio.Task) -> asyncio.Task:
    """Взять фоновую задачу под ссылку и снять её по завершении.

    Событийный цикл держит на задачу только СЛАБУЮ ссылку — без сильной её
    может собрать GC на полпути. Приём применялся в пяти местах копипастой;
    здесь он один, чтобы следующий вызов create_task не забыл про него.
    """
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


def start_background_loops() -> list[asyncio.Task]:
    """Поднять watchdog, retry-, reembed- и pair-stats-циклы ПОД ССЫЛКАМИ. Зовётся из main_loop().

    Раньше обе задачи создавались голым `asyncio.create_task(...)` с
    отброшенным результатом — единственные два таких места во всём vera3
    (ruff RUF006), и притом самые важные: если watchdog исчезнет, события,
    застрявшие в `processing`, не вернутся в `pending` никогда — другого
    механизма восстановления нет, а монитор считает только очередь
    `pending` и такой сбой скорее занизит видимый бэклог, чем покажет его.
    """
    return [track(asyncio.create_task(_watchdog_loop(), name="triage-watchdog")),
            track(asyncio.create_task(_retry_failed_loop(), name="triage-retry")),
            track(asyncio.create_task(reembed_loop(), name="triage-reembed")),
            track(asyncio.create_task(pair_stats_loop(), name="triage-pair-stats")),
            track(asyncio.create_task(links_loop(), name="triage-links")),
            track(asyncio.create_task(pair_roles_loop(), name="triage-pair-roles")),
            track(asyncio.create_task(knowledge_loop(), name="triage-knowledge")),
            track(asyncio.create_task(facts_loop(), name="triage-facts")),
            track(asyncio.create_task(relations_loop(), name="triage-relations"))]


async def _watchdog_loop() -> None:
    """Возвращает 'processing' события в 'pending' если воркер крашнулся.

    Использует `triage_started_at` (когда захвачено), НЕ `received_at`.
    Это исправляет баг: старое pending событие (received_at месячной давности)
    мгновенно реверится сразу после claim'a.
    """
    sql = (
        "UPDATE events SET "
        "  triage_status='pending', "
        "  triage_started_at=NULL "
        "WHERE triage_status='processing' "
        f"  AND triage_started_at < NOW() - INTERVAL '{STUCK_AFTER_S} seconds' "
        "RETURNING id"
    )
    while True:
        await asyncio.sleep(60)
        try:
            async with get_session() as s:
                rs = await s.execute(text(sql))
                stuck = list(rs.scalars().all())
            if stuck:
                log.warning("Watchdog: %d stuck events returned to pending: %s",
                            len(stuck), stuck[:5])
        except Exception as e:
            log.warning("Watchdog error: %s", e)
