"""SQL живых обновлений: только курсоры тем (номера и отметки), без адресов и текста.

Видимость та же, что у очереди (`tasks_repo.all_tasks` читает `room_tasks`): событие
учитывается, только если его задача есть в `room_tasks`.
"""
from __future__ import annotations

import hashlib
from datetime import datetime

from sqlalchemy import String, and_, cast, func, literal, null, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models import EventRow, JsonType
from vera_shared.db.models_console import ConsolePrefRow
from vera_shared.db.models_hub import HubCategoryRow, HubUpstreamRow
from vera_shared.db.models_inbox import InboxAttemptRow, InboxItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.batch_stages import batch_at, batch_mates

# Лента входящих (`inbox/live_feed.py`) показывает 30 строк из 60 последних: запас сверху
FEED_ITEMS = 64

_VISIBLE = and_(RoomTaskRow.room == RoomTaskEventRow.room,
                RoomTaskRow.task_id == RoomTaskEventRow.task_id)


async def last_event_id(s: AsyncSession) -> int:
    # Keep the visibility join, but stop the backward index scan at its first match.
    q = (select(RoomTaskEventRow.id).join(RoomTaskRow, _VISIBLE)
         .order_by(RoomTaskEventRow.id.desc()).limit(1))
    return int((await s.execute(q)).scalar() or 0)


async def events_after(s: AsyncSession, after: int, limit: int) -> list[tuple[int, str]]:
    """Пары (id, kind): вид нужен потоку, чтобы не будить экран событиями, которых не видно."""
    q = (select(RoomTaskEventRow.id, RoomTaskEventRow.kind, RoomTaskEventRow.data)
         .join(RoomTaskRow, _VISIBLE)
         .where(RoomTaskEventRow.id > after).order_by(RoomTaskEventRow.id).limit(limit))
    # продление аренды с правкой метаданных виден на доске: как в task_changes, это metadata_updated
    return [(int(i), "metadata_updated" if k == "heartbeat" and (d or {}).get("metadata_changed")
             else str(k)) for i, k, d in (await s.execute(q)).all()]


async def last_inbox_event_id(s: AsyncSession) -> int:
    return int((await s.execute(select(func.max(EventRow.id)))).scalar() or 0)


async def inbox_items_version(s: AsyncSession) -> str:
    """Курсор ленты входящих: правка строки двигает updated_at, попытка очереди — число попыток.

    Попытки считаются только у FEED_ITEMS последних входящих: диапазон по первому столбцу
    ключа (item_id, n), а не полный подсчёт таблицы. Лента показывает лишь свежие строки."""
    recent = aliased(InboxItemRow)
    since = func.coalesce(select(recent.id).order_by(recent.id.desc())
                          .offset(FEED_ITEMS - 1).limit(1).scalar_subquery(), 0)
    row = (await s.execute(select(
        func.max(InboxItemRow.updated_at), func.max(InboxItemRow.id),
        select(func.count()).select_from(InboxAttemptRow)
        .where(InboxAttemptRow.item_id >= since).scalar_subquery()))).one()
    return f"{row[0].isoformat() if row[0] else ''}|{row[1] or 0}|{row[2]}"


async def prefs_version(s: AsyncSession) -> str:
    top = (await s.execute(select(func.max(ConsolePrefRow.updated_at)))).scalar()
    return top.isoformat() if top else ""


async def changed_tasks(s: AsyncSession, after: int, limit: int,
                        now: datetime) -> tuple[int, list[tuple[str, str]] | None]:
    """Курсор и задачи с видимыми событиями после `after`; None — событий больше `limit`.

    Событие карточки, выданной вместе с другими, меняет этап и у остальных: они тоже в списке."""
    events = (select(RoomTaskEventRow.id, RoomTaskEventRow.room, RoomTaskEventRow.task_id,
                     RoomTaskEventRow.kind, RoomTaskEventRow.data, batch_at(RoomTaskEventRow, RoomTaskRow).label("batch"))
              .join(RoomTaskRow, _VISIBLE).where(RoomTaskEventRow.id > after)
              .order_by(RoomTaskEventRow.id).limit(limit + 1).cte("changed_events"))
    t = RoomTaskRow
    if s.get_bind().dialect.name == "sqlite":
        deps = func.json_each(t.depends_on).table_valued("value")
        linked = select(1).select_from(deps).where(deps.c.value == events.c.task_id).correlate(t, events).exists()
    else:
        linked = cast(t.depends_on, JSONB).contains(func.jsonb_build_array(events.c.task_id))
    changed_dependency = (select(1).select_from(events).where(
        events.c.room == t.room, linked,
        or_(events.c.kind != "heartbeat", events.c.data["metadata_changed"].as_boolean().is_(True)))
        .correlate(t).exists())
    # Keep the typed, synthetic columns distinct in the outer UNION projection.
    parents = (select(literal(0).label("id"), t.room, t.task_id, literal("dependency_changed").label("kind"),
                      cast(null(), JsonType).label("data"), cast(null(), String).label("batch"))
               .where(t.status.not_in(("done", "cancelled")), changed_dependency).limit(limit + 1).subquery())
    rows = (await s.execute(select(events).union_all(select(parents)))).all()
    top = max((int(r[0]) for r in rows), default=after)
    if sum(row[0] != 0 for row in rows) > limit:
        return top, None
    seen = [row for row in rows if row[3] != "heartbeat" or (row[4] or {}).get("metadata_changed")]
    keys = {(row[1], row[2]) for row in seen}
    if batches := {row[5] for row in seen if row[5]}:
        keys |= await batch_mates(s, batches, now)
    if len(keys) > limit:
        return top, None
    return top, sorted(keys)


async def events_between(s: AsyncSession, low: int, high: int) -> int:
    """Число событий журнала в (low, high]: рост — поздний коммит ниже окна перечитывания."""
    q = select(func.count(RoomTaskEventRow.id)).where(RoomTaskEventRow.id > low,
                                                      RoomTaskEventRow.id <= high)
    return int((await s.execute(q)).scalar() or 0)


async def hub_version(s: AsyncSession) -> str:
    """Отпечаток видимого состояния хаба: ежеминутная проверка без перемен экран не будит."""
    up = HubUpstreamRow
    rows = (await s.execute(select(
        up.id, up.health, up.enabled, up.tool_count, up.category_id, up.title, up.summary,
        up.secret_enc.is_(None)).order_by(up.id))).all()
    cats = (await s.execute(select(HubCategoryRow.id, HubCategoryRow.title, HubCategoryRow.sort)
                            .order_by(HubCategoryRow.id))).all()
    return hashlib.sha1(repr((rows, cats)).encode()).hexdigest()[:16]
