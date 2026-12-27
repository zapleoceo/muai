"""Решение Сервера-диспетчера по входящему (inbox_items) для экрана: реакция, время, SLA, «ждёт меня»."""
from __future__ import annotations

from datetime import timedelta
from statistics import median

from sqlalchemy import case, func, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.routing import sla_state
from vera_shared.inbox.sla import DECISION_SLA_MS
from vera_shared.inbox.wake import FAILED
from vera_shared.timeutil import utc_naive_now

REACTIONS = ("assign", "reply_needed", "no_action", "spam", "expected", "security_alert", "to_finance", "needs_owner")
WAITING = ("needs_owner", "reply_needed", "security_alert")
UNDECIDED_LIMIT = 1000
# A pending receipt already carries a clock, but nobody has decided yet. After the owner's answer the first
# decision stands, and only its follow-up is pending.
_PROVISIONAL = (Item.kv_receipt["decision"].as_string() == "pending") & (
    Item.kv_receipt["clarification"].as_boolean().is_not(True))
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
    return bool(mark) and mark["reaction"] in WAITING and mark["status"] != "closed" and not mark.get("finished")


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
    found = {int(ref): {"item_id": item, "system": source, "account": account, "reaction": reaction, "status": status, "decision_ms": ms, "sla_state": sla,
                       "decided_by": by, "tx_id": tx, "expected": action is not None}
            for ref, item, source, account, reaction, status, ms, sla, by, tx, action in rows}
    for ident in await repo.finished([ident for ident, mark in found.items() if waits_for_owner(mark)]):
        found[ident]["finished"] = True
    return found


async def undecided_ids(asked: set[int]) -> tuple[set[int], set[int], bool]:
    """Сообщения без окончательного решения: разбор не завершён либо решение за владельцем.

    `asked` — события с открытым вопросом или из остатка разбора: им достаточно не быть закрытыми.
    Закрытое и связанное с карточкой сообщение решено всегда. Отдельно возвращаются входящие
    в очереди разбора без решения и признак, что есть записи за пределом отбора.
    """
    event = Item.source_kind == "event"
    outcome = Item.kv_receipt["decision"].as_string()
    linked = func.coalesce(Item.task_id, Item.kv_receipt["task_id"].as_string(), "") != ""
    settled = or_(Item.status == "closed", linked)
    without_outcome = outcome.is_(None) & Item.status.in_(("new", "deciding"))
    dispatching = without_outcome & func.coalesce(Item.job_state, "").not_in(
        (FAILED, "manual", "excluded", "decided", "existing"))
    waiting = or_(outcome == "pending", without_outcome, _EVENT_REACTION.in_(WAITING))
    async with get_session() as s:
        rows = (await s.execute(select(Item.source_ref, dispatching, _EVENT_REACTION)
                                .where(event, ~settled, waiting)
                                .order_by(Item.id.desc()).limit(UNDECIDED_LIMIT + 1))).all()
        selected = rows[:UNDECIDED_LIMIT]
        found = {int(ref) for ref, _, _ in selected}
        processing = {int(ref) for ref, active, reaction in selected if active and reaction not in WAITING}
        if asked:
            done = await s.scalars(select(Item.source_ref).where(
                event, settled, Item.source_ref.in_([str(i) for i in asked])))
            found |= asked - {int(ref) for ref in done}
    return found, processing, len(rows) > UNDECIDED_LIMIT


async def decision_samples(s, since, now):
    """One cohort and one clock for the dashboard, inbox and dispatcher passport."""
    rows = await s.execute(select(Item.id, Item.received_at, Item.decided_at, Item.decision_ms,
                                  Item.sla_state, Item.status, _PROVISIONAL)
                           .where(Item.source_kind != "transaction",
                                  or_(Item.received_at.between(since, now),
                                      Item.received_at.is_(None) & Item.decided_at.between(since, now))))
    result = []
    for ident, received, decided, ms, state, status, provisional in rows:
        if provisional:
            ms = decided = None
        if ms is None and decided is not None and received is not None:
            ms = max(0, int((decided - received).total_seconds() * 1000))
        if ms is None:
            if (not received or status == "closed" or
                    (now - received).total_seconds() * 1000 <= DECISION_SLA_MS):
                continue
            result.append((ident, None, False))
        else:
            result.append((ident, ms, sla_state(ms, state) == "in_time"))
    return result


async def sla_summary() -> dict:
    now = utc_naive_now()
    since = now - timedelta(days=1)
    async with get_session() as s:
        rows = await decision_samples(s, since, now)
    times = [ms for _, ms, _ in rows if ms is not None]
    late = sum(not ok for _, _, ok in rows)
    return {"target_ms": DECISION_SLA_MS, "decided": len(times), "total": len(rows), "late": late,
            "pending_late": len(rows) - len(times),
            "in_time_share": round(1 - late / len(rows), 3) if rows else None,
            "median_ms": int(median(times)) if times else None}
