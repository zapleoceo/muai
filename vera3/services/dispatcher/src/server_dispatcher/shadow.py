"""Проход тени: новые входящие → решение → запись в `dispatcher_shadow`. Больше ничего не пишет."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxItem

from server_dispatcher import shadow_store
from server_dispatcher.decide import Decision, Ports, decide
from server_dispatcher.rules import FALLBACK
from server_dispatcher.trace import Trace, sla_state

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


def failed_decision(item: InboxItem, ports: Ports, error: Exception) -> Decision:
    """Решение не получилось: строка тени всё равно пишется, чтобы входящее не выпало из замера."""
    received = item.received_at or item.occurred_at or ports.clock()
    trace = Trace(received_at=received, clock=ports.clock)
    trace.add("error", "fail", type(error).__name__)
    ms = trace.elapsed_ms()
    return Decision(item_id=item.id, reaction=FALLBACK.reaction, decided_by="rule:error",
                    decision_ms=ms, sla_state=sla_state(ms, "breach_model"), received_at=received,
                    decided_at=ports.clock(), steps=trace.steps)


async def _one(item: InboxItem, ports: Ports, gate: asyncio.Semaphore) -> bool:
    """True — у входящего есть строка тени (новая или прежняя); False — записать не удалось."""
    try:
        async with gate:
            decision = await decide(item, ports, idem_prefix=IDEM_PREFIX)
    except Exception as e:  # noqa: BLE001 — сбой одного входящего не должен ронять проход
        log.warning("shadow item=%s decision failed: %s", item.id, type(e).__name__)
        decision = failed_decision(item, ports, e)
    try:
        written = await shadow_store.record(item, decision)
    except Exception as e:  # noqa: BLE001 — текст ошибки БД несёт параметры строки
        log.warning("shadow item=%s record failed: %s", item.id, type(e).__name__)
        return False
    if written:
        log.info(_line(item, decision))
    return True


async def pass_once(ports: Ports, cursor: int) -> int:
    """Один проход; новый курсор не уходит дальше первого входящего, которое не записалось."""
    items = await inbox_repo.after(cursor, since=ports.clock() - WINDOW, limit=BATCH)
    if not items:
        return cursor
    done = await shadow_store.seen([i.id for i in items])
    todo = [i for i in items if i.id not in done]
    gate = asyncio.Semaphore(PARALLEL)
    results = await asyncio.gather(*(_one(i, ports, gate) for i in todo))
    failed = [i.id for i, ok in zip(todo, results, strict=True) if not ok]
    return min(failed) - 1 if failed else max(i.id for i in items)
