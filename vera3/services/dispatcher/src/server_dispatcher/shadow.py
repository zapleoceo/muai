"""Проход тени: новые входящие → решение → запись в `dispatcher_shadow`. Больше ничего не пишет."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxItem

from server_dispatcher import shadow_store
from server_dispatcher.decide import Decision, Ports, decide

log = logging.getLogger(__name__)

IDEM_PREFIX = "d1-shadow"
# Тень меряет живой поток: старое входящее после простоя службы не разбирается задним числом.
WINDOW = timedelta(minutes=10)
BATCH = 50
PARALLEL = 4


def _line(item: InboxItem, d: Decision) -> str:
    """Строка журнала: только коды и числа, без текста и сути сообщения."""
    outcomes = ",".join(str(a.get("outcome")) for a in d.attempts) or "-"
    return (f"shadow item={item.id} kind={item.source_kind} reaction={d.reaction} "
            f"by={d.decided_by} ms={d.decision_ms} sla={d.sla_state} attempts={outcomes}")


async def _one(item: InboxItem, ports: Ports, gate: asyncio.Semaphore) -> None:
    async with gate:
        decision = await decide(item, ports, idem_prefix=IDEM_PREFIX)
    if await shadow_store.record(item, decision):
        log.info(_line(item, decision))


async def pass_once(ports: Ports, cursor: int) -> int:
    """Один проход; возвращает новый курсор (наибольший просмотренный id)."""
    items = await inbox_repo.after(cursor, since=ports.clock() - WINDOW, limit=BATCH)
    if not items:
        return cursor
    done = await shadow_store.seen([i.id for i in items])
    gate = asyncio.Semaphore(PARALLEL)
    results = await asyncio.gather(*(_one(i, ports, gate) for i in items if i.id not in done),
                                   return_exceptions=True)
    for err in results:
        if isinstance(err, Exception):
            log.warning("shadow decision failed: %s", type(err).__name__)
    return max(i.id for i in items)
