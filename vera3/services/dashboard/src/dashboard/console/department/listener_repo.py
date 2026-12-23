"""Small read-only projections of Vera's own event journals. No external clients."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models import EventRow, UsageLogRow
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.office.intake_common import office_room
from vera_shared.room.owner_block import SNOOZE_ACTION

from dashboard.console.studio_broker import SOURCE

TABLES = {"office": RoomTaskEventRow, "vera": EventRow, "broker": UsageLogRow}
PREVIEW = 480
# Offers go round until somebody accepts, and only the acceptance changes the card.
_NOISE = ("heartbeat", "watchdog_action", "offer_sent", "offer_declined", "offer_expired", "offer_withdrawn")


async def head(s: AsyncSession, source: str) -> int:
    return (await s.scalar(select(func.max(TABLES[source].id)))) or 0


async def writers(s: AsyncSession, source: str) -> set[str]:
    """A smaller BIGSERIAL may still commit behind max(id). Do not pass such a writer.

    Sample after reading max(id), re-read rows at READ COMMITTED. Track only the
    transactions present at this boundary so continuous new writes cannot starve it.
    """
    if s.get_bind().dialect.name != "postgresql":
        return set()
    rows = await s.scalars(text("""
        SELECT DISTINCT virtualtransaction FROM pg_locks
        WHERE locktype = 'relation' AND granted AND relation = to_regclass(:name)
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND mode IN ('RowExclusiveLock', 'ShareRowExclusiveLock', 'ExclusiveLock', 'AccessExclusiveLock')
    """), {"name": TABLES[source].__tablename__})
    return set(rows)


async def office_revision(s: AsyncSession) -> str:
    """Grows with every new fact in the append-only task journal, whatever time the fact is dated.

    The count covers a smaller id that was committed after a bigger one.
    """
    from dashboard.console.department.adapters import TASK_PREFIX

    row = RoomTaskEventRow
    fact = or_(row.kind.not_in(_NOISE),
               and_(row.kind == "heartbeat", row.data["metadata_changed"].as_boolean().is_(True)),
               and_(row.kind == "watchdog_action", row.data["action"].as_string() == SNOOZE_ACTION))
    own = and_(row.kind == "created", row.task_id.startswith(TASK_PREFIX))
    last, count = (await s.execute(select(func.max(row.id), func.count()).where(
        fact, ~own, or_(row.source_kind.is_(None), row.source_kind != "test")))).one()
    return f"{last or 0}:{count}"


def _projection(source: str, kind: str):
    if source == "office":
        from dashboard.console.department.adapters import TASK_PREFIX

        row = RoomTaskEventRow
        match = row.kind == kind
        if kind in ("blocked", "cancelled"):
            match = or_(match, and_(row.kind == "released", row.data["status"].as_string() == kind))
        stmt = select(row.id, row.at, row.room, row.task_id, row.agent, row.session,
                      func.substr(row.text, 1, PREVIEW * 4).label("text")).where(
            row.room == office_room(), match, ~row.task_id.startswith(TASK_PREFIX),
            or_(row.source_kind.is_(None), row.source_kind != "test"))
        return stmt, row.at, row.id
    if source == "vera":
        e = EventRow
        stmt = select(
            e.id, e.received_at.label("at"), e.source, e.category, e.occurred_at,
            func.substr(e.content_text, 1, PREVIEW * 4).label("content_text"),
            *(e.metadata_[key].as_string().label(key) for key in
              ("sender_username", "chat_username", "chat_title", "channel_name", "channel_kind")),
        ).where(e.source == kind, e.triage_status != HIDDEN_STATUS)
        return stmt, e.received_at, e.id
    u = UsageLogRow
    stmt = select(u.id, u.created_at.label("at"), u.provider, u.model, u.workflow, u.capability,
                  u.success, u.tokens_in, u.tokens_out, u.cost_usd).where(
        or_(u.workflow.is_(None), u.workflow != SOURCE))
    return stmt, u.created_at, u.id


async def page(s: AsyncSession, source: str, kind: str, cursor: dict[str, Any],
               limit: int) -> list[dict[str, Any]]:
    stmt, at, ident = _projection(source, kind)
    stmt = stmt.where(ident > cursor["last"], ident <= cursor["high"])
    if after := cursor.get("after"):
        when = datetime.fromisoformat(after[0])
        stmt = stmt.where(or_(at > when, and_(at == when, ident > after[1])))
    rows = await s.execute(stmt.order_by(at, ident).limit(limit))
    return [dict(row) for row in rows.mappings()]
