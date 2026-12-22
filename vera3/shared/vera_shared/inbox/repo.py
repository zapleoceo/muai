"""Репозиторий inbox_items / inbox_attempts — единственный путь к таблицам Входящих (T1 §11)."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox.contracts import InboxCandidate, InboxItem
from vera_shared.inbox.routing import RuleHit, sla_state
from vera_shared.timeutil import utc_naive_now

STEP_LIMIT = 20
MAX_DECISION_MS = 2**31 - 1  # inbox_items.decision_ms is a PostgreSQL integer.
# Запись, начатая раньше, может закоммититься позже соседней: changes() перечитывает
# это окно до курсора. Транзакции зеркала и шагов короткие (доли секунды).
LATE_COMMIT = timedelta(seconds=5)
Cursor = tuple[datetime, int]


def event_task_links():
    """Unique event reference and its current card. No messages or source accounts."""
    return select(Item.source_ref, Item.task_id).where(
        Item.source_kind == "event", Item.task_id.is_not(None)).subquery()


def _item(row: Item) -> InboxItem:
    receipt = row.kv_receipt if isinstance(row.kv_receipt, dict) else {}
    reaction = row.reaction
    if reaction not in ("expected", "security_alert"):
        reaction = receipt.get("dispatcher_reaction") or reaction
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
        reaction=reaction,
        decision=row.decision,
        summary=row.summary,
        reason=row.reason,
        thread_key=row.thread_key,
        task_id=row.task_id,
        decided_at=row.decided_at,
        decided_by=(row.decided_by if (row.decided_by or "").startswith("owner:")
                    else receipt.get("dispatcher_by") or row.decided_by),
        model_served=receipt.get("dispatcher_model_served"),
        decision_ms=row.decision_ms,
        sla_state=row.sla_state,
        job_state=row.job_state,
        updated_at=row.updated_at,
        steps=list(row.steps or []),
        tx_id=row.tx_id,
    )


def _initial_decision(row: Item, hit: RuleHit) -> None:
    if row.status != "new" or row.decided_at or row.reaction or row.owner_action_id:
        return
    now = utc_naive_now()
    received = row.received_at or row.occurred_at or now
    ms = max(0, int((now - received).total_seconds() * 1000))
    row.status = "decided"
    row.reaction = hit.reaction
    row.decided_at = now
    row.decided_by = f"rule:{hit.rule}"
    row.decision_ms = min(ms, MAX_DECISION_MS)
    row.sla_state = sla_state(ms, None)
    step = {"step": "dispatch", "state": "done", "at": now.isoformat(timespec="milliseconds") + "Z",
            "ms": ms, "detail": hit.rule}
    row.steps = [*(row.steps or []), step][-STEP_LIMIT:]
    row.updated_at = now


async def admit(candidate: InboxCandidate, *, initial_rule: RuleHit | None = None) -> int:
    """Одна запись на источник. Известное решение сохраняется в той же транзакции."""
    values = {
        "source_kind": candidate.source_kind,
        "source_ref": candidate.source_ref,
        "source": candidate.source,
        "account": candidate.account,
        "received_at": candidate.received_at,
        "occurred_at": candidate.occurred_at,
        "thread_key": candidate.thread_key,
        "kind": candidate.kind,
        "summary": candidate.summary,
        "tx_id": candidate.tx_id,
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
        match = (Item.source_kind == candidate.source_kind, Item.source_ref == candidate.source_ref)
        if initial_rule is None:
            ident = await s.scalar(select(Item.id).where(*match))
        else:
            row = await s.scalar(select(Item).where(*match).with_for_update())
            ident = row.id if row else None
            if row:
                _initial_decision(row, initial_rule)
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


async def recent(*, limit: int = 50, statuses: tuple[str, ...] = (), kind: str | None = None) -> list[InboxItem]:
    """Первая страница ленты: новые входящие сверху."""
    stmt = select(Item)
    if kind:
        stmt = stmt.where(Item.source_kind == kind)
    if statuses:
        stmt = stmt.where(Item.status.in_(statuses))
    stmt = stmt.order_by(Item.received_at.desc().nulls_last(), Item.id.desc()).limit(limit)
    async with get_session() as s:
        return [_item(r) for r in await s.scalars(stmt)]


async def after(after_id: int, *, since: datetime, limit: int = 50) -> list[InboxItem]:
    """Новые элементы по возрастанию id, полученные не раньше `since` (Сервер-диспетчер D1)."""
    stmt = (
        select(Item)
        .where(Item.id > after_id, Item.received_at >= since)
        .order_by(Item.id)
        .limit(limit)
    )
    async with get_session() as s:
        return [_item(r) for r in await s.scalars(stmt)]


async def changes(after: Cursor | None, limit: int = 200) -> tuple[list[InboxItem], Cursor | None]:
    """Изменения после курсора (updated_at, id) для живой ленты; доставка «хотя бы раз»."""
    # Кроме страницы после курсора отдаём окно LATE_COMMIT до него: запись, закоммиченная
    # позже соседней, не теряется. Потребитель обновляет элемент по id, повтор безвреден.
    # Сдвигается только по странице, поэтому пачка больше limit дочитывается до конца.
    order = (Item.updated_at, Item.id)
    page = select(Item).order_by(*order).limit(limit)
    if after:
        at, key = after
        page = page.where(or_(Item.updated_at > at, and_(Item.updated_at == at, Item.id > key)))
    async with get_session() as s:
        rows = list(await s.scalars(page))
        late = []
        if after:
            late = list(
                await s.scalars(
                    select(Item)
                    .where(
                        Item.updated_at >= after[0] - LATE_COMMIT,
                        or_(
                            Item.updated_at < after[0],
                            and_(Item.updated_at == after[0], Item.id <= after[1]),
                        ),
                    )
                    .order_by(*order)
                )
            )
    cursor = (rows[-1].updated_at, rows[-1].id) if rows else after
    return [_item(r) for r in late + rows], cursor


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


async def forget_kind(source_kind: str) -> int:
    """Откат источника: убирает только его строки; остальные входящие не затрагиваются."""
    async with get_session() as s:
        result = await s.execute(delete(Item).where(Item.source_kind == source_kind))
        await s.commit()
    return result.rowcount or 0
