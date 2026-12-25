"""Разбор фактов из очереди знаний (`KNOWLEDGE_FACTS`, docs/knowledge-wiki.md, этап 3).

По умолчанию выключен: цикл сразу завершается и базу не трогает. Реплики делят строки сами
(`SKIP LOCKED`), общий замок им не нужен.
"""
from __future__ import annotations

import asyncio
import logging

from vera_shared.knowledge.facts_worker import run_facts
from vera_shared.knowledge.mode import FactsMode, facts_mode

from brain_triage.config import (
    KNOWLEDGE_FACTS_BATCH,
    KNOWLEDGE_INTERVAL_S,
    KNOWLEDGE_START_DELAY_S,
)

log = logging.getLogger(__name__)


async def facts_loop() -> None:
    mode = facts_mode()
    if mode is FactsMode.OFF:
        log.info("knowledge-facts: выключен (нужны KNOWLEDGE_FACTS, KNOWLEDGE_FACTS_SINCE и KNOWLEDGE_QUEUE)")
        return
    await asyncio.sleep(KNOWLEDGE_START_DELAY_S)
    while True:
        try:
            if done := await run_facts(KNOWLEDGE_FACTS_BATCH):
                log.info("knowledge-facts: %s, %s", mode, dict(done))
        except Exception as e:
            log.error("knowledge-facts: проход не удался, %s", type(e).__name__)
        await asyncio.sleep(KNOWLEDGE_INTERVAL_S)
