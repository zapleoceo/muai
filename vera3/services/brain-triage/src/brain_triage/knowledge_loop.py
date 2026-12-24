"""Наполнение очереди знаний в тени (`KNOWLEDGE_QUEUE=shadow`, миграция 129, docs/knowledge-wiki.md).

По умолчанию выключено: цикл сразу завершается и базу не трогает. Реплик может быть несколько:
проход идёт под замком, а пауза между проходами у них общая.
"""
from __future__ import annotations

import asyncio
import logging

from vera_shared.knowledge.cleanup import drop_expired
from vera_shared.knowledge.intake import run_pass
from vera_shared.knowledge.mode import QueueMode, queue_mode

from brain_triage.config import (
    KNOWLEDGE_BATCH,
    KNOWLEDGE_INTERVAL_S,
    KNOWLEDGE_START_DELAY_S,
)

log = logging.getLogger(__name__)


async def run_knowledge_cycle() -> None:
    report = await run_pass(KNOWLEDGE_BATCH, KNOWLEDGE_INTERVAL_S)
    if report is None:
        return
    if report.lost:
        log.warning("knowledge-queue: потеряно записей журнала %d, архив будет перечитан", report.lost)
    if not report.journal_ok:
        log.error("knowledge-queue: журнал изменений неисправен, правки и отзывы теряются: чинить или откатить 129")
    if report.busy:
        log.info("knowledge-queue: изменений %d, архив %d, %s", report.changes, report.archive,
                 dict(report.counts))
    await _clean()


async def _clean() -> None:
    """Проход уже зафиксирован: сбой уборки его не отменяет и в логе назван отдельно."""
    try:
        dropped = await drop_expired(KNOWLEDGE_BATCH)
    except Exception as e:
        log.error("knowledge-queue: уборка не удалась, %s", type(e).__name__)
        return
    if dropped:
        log.info("knowledge-queue: убрано строк по сроку %d", dropped)


async def knowledge_loop() -> None:
    if queue_mode() is QueueMode.OFF:
        log.info("knowledge-queue: выключена (KNOWLEDGE_QUEUE=off)")
        return
    await asyncio.sleep(KNOWLEDGE_START_DELAY_S)
    while True:
        try:
            await run_knowledge_cycle()
        except Exception as e:
            # Текст ошибки SQLAlchemy содержит параметры запроса, то есть аккаунты и ключи событий.
            log.error("knowledge-queue: проход не удался, %s (миграция 129 накачена?)", type(e).__name__)
        await asyncio.sleep(KNOWLEDGE_INTERVAL_S)
