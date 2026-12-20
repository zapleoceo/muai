"""Решение Сервера-диспетчера по входящему (inbox_items) для экрана: реакция, время, SLA, «ждёт меня»."""
from __future__ import annotations

from datetime import timedelta
from statistics import median

from sqlalchemy import case, func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.timeutil import utc_naive_now

REACTIONS = ("assign", "reply_needed", "no_action", "spam", "expected", "security_alert", "to_finance", "needs_owner")
WAITING = ("needs_owner", "reply_needed", "security_alert")
_EVENT_REACTION = case(
    (Item.reaction.in_(("expected", "security_alert")), Item.reaction),
    (Item.source_kind == "event",
     func.coalesce(func.nullif(Item.kv_receipt["dispatcher_reaction"].as_string(), ""), Item.reaction)),
    else_=Item.reaction,
)
_EVENT_AUTHOR = case(
    (Item.decided_by.startswith("owner:"), Item.decided_by),
    else_=func.coalesce(func.nullif(Item.kv_receipt["dispatcher_by"].as_string(), ""), Item.decided_by),
)


def waits_for_owner(mark: dict | None) -> bool:
    return bool(mark) and mark["reaction"] in WAITING and mark["status"] != "closed"


def matches_filters(mark: dict | None, reaction: str, waiting: bool) -> bool:
    if reaction and (mark or {}).get("reaction") != reaction:
        return False
    return not waiting or waits_for_owner(mark)


async def marks(event_ids: list[int]) -> dict[int, dict]:
    """Отметки по событиям; события без строки в inbox_items в ответ не попадают."""
    if not event_ids:
        return {}
    refs = [str(i) for i in event_ids]
    async with get_session() as s:
        rows = await s.execute(select(Item.source_ref, Item.id, Item.source, Item.account, _EVENT_REACTION,
                                      Item.status, Item.decision_ms, Item.sla_state, _EVENT_AUTHOR,
                                      Item.tx_id, Item.owner_action_id)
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
                                 .where(_EVENT_REACTION.in_(WAITING), Item.status != "closed", Item.received_at >= since))
    times = [ms for ms, _ in rows]
    late = sum(1 for ms, state in rows if (state or "") != "in_time" or ms > DECISION_SLA_MS)
    return {"target_ms": DECISION_SLA_MS, "decided": len(rows), "late": late,
            "in_time_share": round(1 - late / len(rows), 3) if rows else None,
            "median_ms": int(median(times)) if times else None, "waiting": waiting or 0}
