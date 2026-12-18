"""Репозиторий inbox_items / inbox_attempts — единственный путь к таблицам Входящих (T1 §11)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox.contracts import InboxCandidate, InboxItem
from vera_shared.timeutil import utc_naive_now

KV_KINDS = {"inbox_receipt": Item.kv_receipt, "inbox_job": Item.kv_job}
STEP_LIMIT = 20


def _item(row: Item) -> InboxItem:
    return InboxItem(
        id=row.id,
        source_kind=row.source_kind,
        source_ref=row.source_ref,
        source=row.source,
        account=row.account,
        received_at=row.received_at,
        occurred_at=row.occurred_at,
        kind=row.kind,
        status=row.status,
        reaction=row.reaction,
        decision=row.decision,
        summary=row.summary,
        reason=row.reason,
        thread_key=row.thread_key,
        task_id=row.task_id,
        decided_at=row.decided_at,
        decided_by=row.decided_by,
        decision_ms=row.decision_ms,
        sla_state=row.sla_state,
        job_state=row.job_state,
        updated_at=row.updated_at,
        steps=list(row.steps or []),
    )


async def admit(candidate: InboxCandidate) -> int:
    """Идемпотентно: повтор того же источника возвращает уже существующий элемент."""
    values = {
        "source_kind": candidate.source_kind,
        "source_ref": candidate.source_ref,
        "source": candidate.source,
        "account": candidate.account,
        "received_at": candidate.received_at,
        "occurred_at": candidate.occurred_at,
        "thread_key": candidate.thread_key,
        "status": "new",
        "steps": [],
        "updated_at": utc_naive_now(),
    }
    async with get_session() as s:
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        await s.execute(
            insert(Item)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[Item.source_kind, Item.source_ref])
        )
        ident = await s.scalar(
            select(Item.id).where(
                Item.source_kind == candidate.source_kind, Item.source_ref == candidate.source_ref
            )
        )
        await s.commit()
    if ident is None:
        raise LookupError(f"inbox item {candidate.source_kind}:{candidate.source_ref} not admitted")
    return ident


async def get(source_kind: str, source_ref: str) -> InboxItem | None:
    async with get_session() as s:
        row = await s.scalar(
            select(Item).where(Item.source_kind == source_kind, Item.source_ref == source_ref)
        )
        return _item(row) if row else None


async def recent(
    *, limit: int = 50, changed_after: datetime | None = None, statuses: tuple[str, ...] = ()
) -> list[InboxItem]:
    """Новые сверху; changed_after — для живой ленты (K4) без перечитывания всего списка."""
    stmt = select(Item)
    if changed_after:
        stmt = stmt.where(Item.updated_at > changed_after)
    if statuses:
        stmt = stmt.where(Item.status.in_(statuses))
    stmt = stmt.order_by(Item.received_at.desc().nulls_last(), Item.id.desc()).limit(limit)
    async with get_session() as s:
        return [_item(r) for r in await s.scalars(stmt)]


async def add_step(item_id: int, step: str, state: str, ms: int | None = None) -> None:
    """Шаг разбора для ленты дашборда; храним последние STEP_LIMIT, чтобы строка не росла."""
    now = utc_naive_now()
    async with get_session() as s:
        row = await s.get(Item, item_id, with_for_update=True)
        if row is None:
            raise LookupError(f"inbox item {item_id} not found")
        entry = {
            "step": step,
            "state": state,
            "at": now.isoformat(timespec="milliseconds") + "Z",
            "ms": ms,
        }
        row.steps = [*(row.steps or []), entry][-STEP_LIMIT:]
        row.updated_at = now
        await s.commit()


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
    async with get_session() as s:
        n = (
            await s.scalar(
                select(func.coalesce(func.max(Attempt.n), 0)).where(Attempt.item_id == item_id)
            )
        ) + 1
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
        return [
            {
                "n": r.n,
                "queue": r.queue,
                "step": r.step,
                "provider": r.provider,
                "model": r.model,
                "ms": r.ms,
                "outcome": r.outcome,
                "error_kind": r.error_kind,
                "at": r.at,
            }
            for r in rows
        ]


async def parity() -> dict[str, dict[str, int]]:
    """Сверка двойной записи: число документов KV и их копий в таблице по каждому виду."""
    out: dict[str, dict[str, int]] = {}
    async with get_session() as s:
        for kind, column in KV_KINDS.items():
            kv = await s.scalar(select(func.count()).select_from(Kv).where(Kv.kind == kind))
            copied = await s.scalar(select(func.count(column)))
            same = await s.scalar(
                select(func.count())
                .select_from(Kv)
                .join(Item, Item.source_ref == Kv.id)
                .where(Kv.kind == kind, column.is_not(None))
            )
            out[kind] = {"kv": kv or 0, "tables": copied or 0, "matched": same or 0}
    return out
