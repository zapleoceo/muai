"""Решение Сервера-диспетчера по входящему (inbox_items) для экрана: реакция, время, SLA, «ждёт меня»."""
from __future__ import annotations

import importlib
from datetime import timedelta
from statistics import median

from sqlalchemy import func, select, update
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
        rows = await s.execute(select(Item.source_ref, Item.reaction, Item.status, Item.decision_ms, Item.sla_state,
                                      Item.decided_by, Item.tx_id, Item.owner_action_id)
                               .where(Item.source_kind == "event", Item.source_ref.in_(refs)))
    return {int(ref): {"reaction": reaction, "status": status, "decision_ms": ms, "sla_state": sla,
                       "decided_by": by, "tx_id": tx, "expected": action is not None}
            for ref, reaction, status, ms, sla, by, tx, action in rows}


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


async def _record_owner_action(event_id: int, source: str | None, account: str | None) -> int | None:
    """Журнал действий владельца (D2) может отсутствовать: тогда метка остаётся только во Входящих."""
    try:
        module = importlib.import_module("vera_shared.inbox.owner_actions")
    except ModuleNotFoundError:
        return None
    return await module.record(system=source, account=account, action="expected", params={"event_id": event_id},
                               source="inbox", at=None)


async def mark_expected(event_id: int) -> dict | None:
    """«Это ожидаемо»: реакция expected, входящее закрыто, действие владельца записано задним числом."""
    async with get_session() as s:
        row = await s.scalar(select(Item).where(Item.source_kind == "event", Item.source_ref == str(event_id)))
        if row is None:
            return None
        source, account = row.source, row.account
    action = await _record_owner_action(event_id, source, account)
    async with get_session() as s:
        await s.execute(update(Item).where(Item.source_kind == "event", Item.source_ref == str(event_id))
                        .values(reaction="expected", status="closed", decided_by="owner", owner_action_id=action,
                                updated_at=utc_naive_now()))
        await s.commit()
    return {"reaction": "expected", "status": "closed", "decided_by": "owner", "expected": action is not None}
