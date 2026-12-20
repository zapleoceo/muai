"""Приём операций Финансов во Входящие: FinanceSource → inbox_items. Финансовые таблицы не пишутся."""

from __future__ import annotations

import logging

from vera_shared.inbox import repo
from vera_shared.inbox.finance_source import FinanceSource
from vera_shared.inbox.routing import TRANSACTION_RULE

log = logging.getLogger(__name__)
KIND = "transaction"


async def run_once(source: FinanceSource, limit: int = 100) -> int:
    """Одним атомарным приёмом передать операцию Финансисту."""
    found = await source.pending(limit)
    remaining = limit - len(found)
    if remaining > 0:
        found += await source.pull(0, remaining)
    for candidate in found:
        await repo.admit(candidate, initial_rule=TRANSACTION_RULE)
    if found:
        log.info("finance inbox: admitted %d", len(found))  # только число: суммы и счета в журнал не идут
    return len(found)


async def rollback() -> int:
    """Точный откат F4: удаляет только входящие-операции; fin_* и остальные входящие не трогает."""
    return await repo.forget_kind(KIND)
