"""Журнал обращений к шагам очереди Брокера при разборе входящего (inbox_attempts)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.timeutil import utc_naive_now

FIELDS = ("n", "queue", "step", "provider", "model", "ms", "outcome", "error_kind", "at")


async def add_attempt(
    item_id: int,
    *,
    queue: str | None,
    step: int | None,
    provider: str | None,
    model: str | None,
    ms: int | None,
    outcome: str,
    error_kind: str | None = None,
) -> int:
    """Номер выдаётся под блокировкой строки входящего: параллельные шаги не сталкиваются."""
    async with get_session() as s:
        if await s.get(Item, item_id, with_for_update=True) is None:
            raise LookupError(f"inbox item {item_id} not found")
        last = await s.scalar(select(func.max(Attempt.n)).where(Attempt.item_id == item_id))
        n = (last or 0) + 1
        s.add(
            Attempt(
                item_id=item_id,
                n=n,
                queue=queue,
                step=step,
                provider=provider,
                model=model,
                ms=ms,
                outcome=outcome,
                error_kind=error_kind,
                at=utc_naive_now(),
            )
        )
        await s.commit()
    return n


async def attempts(item_id: int) -> list[dict[str, Any]]:
    async with get_session() as s:
        rows = await s.scalars(
            select(Attempt).where(Attempt.item_id == item_id).order_by(Attempt.n)
        )
        return [{name: getattr(r, name) for name in FIELDS} for r in rows]


async def attempts_for(item_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Обращения к очереди сразу для пачки входящих (лента дашборда): один запрос."""
    if not item_ids:
        return {}
    async with get_session() as s:
        rows = await s.scalars(
            select(Attempt).where(Attempt.item_id.in_(item_ids)).order_by(Attempt.item_id, Attempt.n)
        )
        out: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(r.item_id, []).append({name: getattr(r, name) for name in FIELDS})
        return out
