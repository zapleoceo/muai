"""Решение Сервера-диспетчера по входящему (inbox_items) для экрана: реакция, время, SLA, «ждёт меня»."""
from __future__ import annotations

import importlib.util
import time
from datetime import timedelta
from statistics import median

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.timeutil import utc_naive_now

REACTIONS = ("assign", "reply_needed", "no_action", "spam", "expected", "security_alert", "to_finance", "needs_owner")
WAITING = ("needs_owner", "reply_needed", "security_alert")
SLA_TARGET_MS = 15_000


def waits_for_owner(mark: dict | None) -> bool:
    return bool(mark) and mark["reaction"] in WAITING and mark["status"] != "closed"


async def marks(event_ids: list[int]) -> dict[int, dict]:
    """Отметки по событиям; события без строки в inbox_items в ответ не попадают."""
    if not event_ids:
        return {}
    refs = [str(i) for i in event_ids]
    async with get_session() as s:
        rows = await s.execute(select(Item.source_ref, Item.id, Item.source, Item.account, Item.reaction, Item.status, Item.decision_ms, Item.sla_state,
                                      Item.decided_by, Item.tx_id, Item.owner_action_id)
                               .where(Item.source_kind == "event", Item.source_ref.in_(refs)))
    return {int(ref): {"item_id": item, "system": source, "account": account, "reaction": reaction, "status": status, "decision_ms": ms, "sla_state": sla,
                       "decided_by": by, "tx_id": tx, "expected": action is not None}
            for ref, item, source, account, reaction, status, ms, sla, by, tx, action in rows}


async def sla_summary() -> dict:
    """SLA решения за сутки: доля в срок и медиана — те же `decision_ms`, что в карточке агента."""
    since = utc_naive_now() - timedelta(days=1)
    async with get_session() as s:
        rows = list(await s.execute(select(Item.decision_ms, Item.sla_state)
                                    .where(Item.decided_at >= since, Item.decision_ms.is_not(None))))
        waiting = await s.scalar(select(func.count()).select_from(Item)
                                 .where(Item.reaction.in_(WAITING), Item.status != "closed", Item.received_at >= since))
    times = [ms for ms, _ in rows]
    late = sum(1 for ms, state in rows if (state or "") != "in_time" or ms > SLA_TARGET_MS)
    return {"target_ms": SLA_TARGET_MS, "decided": len(rows), "late": late,
            "in_time_share": round(1 - late / len(rows), 3) if rows else None,
            "median_ms": int(median(times)) if times else None, "waiting": waiting or 0}


_ready: tuple[float, bool] = (0.0, False)


async def expected_ready() -> bool:
    """Действие «Это ожидаемо» доступно, только когда на сервере есть модуль D2 и таблица журнала (миграция 092)."""
    global _ready
    at, value = _ready
    if time.monotonic() - at < 60:
        return value
    value = importlib.util.find_spec("vera_shared.inbox.owner_actions") is not None
    if value:
        try:
            async with get_session() as s:
                await s.execute(text("SELECT 1 FROM owner_actions LIMIT 1"))
        except DBAPIError:  # таблицы нет — миграция не накатана
            value = False
    _ready = (time.monotonic(), value)
    return value


def can_expect(mark: dict | None, ready: bool) -> bool:
    """Только открытое уведомление безопасности, у которого есть строка во Входящих."""
    return ready and bool(mark) and mark["reaction"] == "security_alert" and mark["status"] != "closed"
