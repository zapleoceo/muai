"""Журнал обращений к шагам очереди Брокера при разборе входящего (inbox_attempts)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.timeutil import utc_naive_now

FIELDS = ("n", "queue", "step", "provider", "model", "ms", "outcome", "error_kind", "at")


def _short(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


async def record_batch(db: AsyncSession, item_id: int, values: list[dict[str, Any]]) -> None:
    """Append the attempts from the same transaction that stores the live decision."""
    if not values or await db.get(Item, item_id, with_for_update=True) is None:
        return
    previous = await db.scalar(select(func.max(Attempt.n)).where(Attempt.item_id == item_id))
    now = utc_naive_now()
    for n, value in enumerate(values[:32], (previous or 0) + 1):
        ms = value.get("ms")
        step = value.get("step")
        db.add(Attempt(item_id=item_id, n=n, queue=_short(value.get("queue"), 128),
                       step=step if type(step) is int and 0 <= step < 32768 else None,
                       provider=_short(value.get("provider"), 64), model=_short(value.get("model"), 128),
                       ms=ms if type(ms) is int and 0 <= ms < 2147483648 else None,
                       outcome=_short(value.get("outcome"), 24) or "unknown",
                       error_kind=_short(value.get("error_kind"), 64), at=now))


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
