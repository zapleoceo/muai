"""Карточка Сервер-диспетчера на уже существующих данных: inbox_items и inbox_attempts (только чтение)."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Item

from dashboard.console.agents_contracts import AgentError, DispatcherCard
from dashboard.console.sla import TARGET_S, percentile

WINDOW_H = 24
ERRORS = 5
OK_OUTCOMES = ("ok", "success")


def _reason(failed: dict[int, str | None], item_id: int, decided: bool) -> str:
    """Причина срыва: вид первой ошибки попытки; ошибка без вида — failed; без ошибок — slow/undecided."""
    if item_id in failed:
        return failed[item_id] or "failed"
    return "slow" if decided else "undecided"


async def dispatcher_card(s: AsyncSession, now: datetime) -> DispatcherCard:
    since = now - timedelta(hours=WINDOW_H)
    queue = await s.scalar(select(func.count()).select_from(Item)
                           .where(Item.status.in_(("new", "deciding")))) or 0
    items = (await s.execute(select(Item.id, Item.received_at, Item.decided_at)
                             .where(Item.received_at >= since))).all()
    failed: dict[int, str | None] = {}
    for item_id, kind in (await s.execute(
            select(Attempt.item_id, Attempt.error_kind)
            .where(Attempt.at >= since, Attempt.outcome.notin_(OK_OUTCOMES))
            .order_by(Attempt.item_id, Attempt.n))).all():
        failed.setdefault(item_id, kind)  # первая неудачная попытка по номеру n
    waits: list[float] = []
    misses: Counter[str] = Counter()
    due = 0
    for item_id, received, decided in items:
        if received is None:
            continue
        late = (now - received).total_seconds() > TARGET_S
        if decided is None and not late:
            continue
        due += 1
        wait = max((decided - received).total_seconds(), 0.0) if decided else None
        if wait is not None:
            waits.append(wait)
        if wait is None or wait > TARGET_S:
            misses[_reason(failed, item_id, decided is not None)] += 1
    waits.sort()
    within = sum(1 for w in waits if w <= TARGET_S)
    last_ok = (await s.execute(select(Attempt.model, Attempt.at).where(Attempt.outcome.in_(OK_OUTCOMES))
                               .order_by(Attempt.at.desc()).limit(1))).first()
    pulse = await s.scalar(select(func.max(Attempt.at)))
    errors = [AgentError(item_id=r.item_id, at=r.at, queue=r.queue, provider=r.provider, model=r.model,
                         error_kind=r.error_kind)
              for r in (await s.execute(select(Attempt).where(Attempt.outcome.notin_(OK_OUTCOMES))
                                        .order_by(Attempt.at.desc()).limit(ERRORS))).scalars()]
    return DispatcherCard(
        alive=None, pulse_at=pulse, pulse_source="inbox_attempts" if pulse else "none",
        model=last_ok[0] if last_ok else None, queue=queue, window_h=WINDOW_H, total=due,
        within=within, share_pct=round(100 * within / due, 1) if due else None,
        p50_s=percentile(waits, 50), p90_s=percentile(waits, 90), target_s=TARGET_S,
        misses=dict(misses), errors=errors)
