"""Приём операций Финансов во Входящие: FinanceSource → inbox_items. Финансовые таблицы не пишутся."""

from __future__ import annotations

import logging

from vera_shared.inbox import repo
from vera_shared.inbox.contracts import InboxSource
from vera_shared.inbox.finance_source import FinanceSource

log = logging.getLogger(__name__)
KIND = "transaction"


async def run_once(source: InboxSource | None = None, limit: int = 100) -> int:
    """Идемпотентно: повтор не создаёт второго входящего. Возвращает число обработанных операций."""
    source = source or FinanceSource()
    found = await source.pull(await repo.last_cursor(KIND), limit)
    for candidate in found:
        await repo.admit(candidate)
    if found:
        log.info("finance inbox: admitted %d", len(found))  # только число: суммы и счета в журнал не идут
    return len(found)


async def rollback() -> int:
    """Точный откат F4: удаляет только входящие-операции; fin_* и остальные входящие не трогает."""
    return await repo.forget_kind(KIND)
