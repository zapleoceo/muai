"""Проекции Веры и связи с карточкой без копирования входящего текста в Офис."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import String, and_, cast, func, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventEmbeddingRow, ProjectMembershipRow
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_graph_entities import EntityRow
from vera_shared.db.models_links import EventEntityRow as Link
from vera_shared.db.models_office_mail import OfficeMailItemRow as Mail
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_voice import VoiceCommandRow as Voice
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

from dashboard.console.inbox.policy import CHANNELS, Row

RECEIPT = "inbox_receipt"


async def work_chats() -> set[str]:
    m = ProjectMembershipRow
    async with get_session() as s:
        return set(await s.scalars(select(m.key).where(m.project == "itstep", m.kind == "chat")))


async def events(*, since: datetime | None = None, before: tuple[datetime, int] | None = None,
                 sources: tuple[str, ...] = CHANNELS, term: str = "", limit: int | None = None,
                 ident: int | None = None, pending_only: bool = False, dispatch: bool = False) -> list[Row]:
    cols = [E.id, E.source, E.account, E.project, E.occurred_at.label("at"), E.nature,
            E.importance, E.metadata_.label("meta"), E.triage_status.label("status"),
            E.triage_metadata.label("triage"), Item.body.label("receipt")]
    cols.append(func.substr(E.content_text, 1, 4000).label("content"))
    stmt = select(*cols).select_from(E).outerjoin(
        Item, and_(Item.kind == RECEIPT, Item.id == cast(E.id, String))
    ).where(E.triage_status != HIDDEN_STATUS, E.source.in_(sources))
    if since:
        stmt = stmt.where(E.occurred_at >= since)
    if before:
        at, key = before
        stmt = stmt.where(or_(E.occurred_at < at, and_(E.occurred_at == at, E.id < key)))
    if term:
        stmt = stmt.where(E.content_text.icontains(term, autoescape=True))
    if ident is not None:
        stmt = stmt.where(E.id == ident)
    if pending_only:
        stmt = stmt.where(E.triage_status.in_(("pending", "processing", "error")))
    if dispatch:
        stmt = stmt.where(Item.id.is_(None), E.triage_status == "done",
                          E.triage_metadata["needs_action"].as_boolean().is_(True))
    async with get_session() as s:
        result = await s.execute(stmt.order_by(E.occurred_at.desc(), E.id.desc()).limit(limit))
        return [dict(r) for r in result.mappings()]


async def details(ids: list[int], keys: list[str]) -> tuple[set[int], dict, dict]:
    indexed, context, tasks = set(), {}, {}
    async with get_session() as s:
        if ids:
            indexed = set(await s.scalars(select(EventEmbeddingRow.event_id).where(
                EventEmbeddingRow.event_id.in_(ids))))
            links = await s.execute(select(Link.event_id, EntityRow.id, EntityRow.name)
                                    .join(EntityRow, EntityRow.id == Link.entity_id)
                                    .where(Link.event_id.in_(ids), Link.scope_ok.is_(True))
                                    .distinct())
            for event, ident, name in links:
                context.setdefault(event, []).append({"id": str(ident), "title": redact_view(name)})
        if keys:
            rows = await s.scalars(select(Task).where(Task.room == office_room(), Task.task_id.in_(keys)))
            tasks = {r.task_id: {"room": r.room, "task_id": r.task_id, "title": redact_view(r.title or r.task_id),
                                 "state": r.status, "responsible": r.responsible, "holder": None} for r in rows}
    return indexed, context, tasks


async def existing(ids: list[int]) -> dict[int, str]:
    if not ids:
        return {}
    async with get_session() as s:
        links = await s.execute(select(Voice.event_id, Voice.task_id).where(
            Voice.event_id.in_(ids), Voice.task_id.is_not(None)))
        linked = dict(links.all())
        for key, tasks in await s.execute(select(Mail.event_id, Mail.task_ids).where(Mail.event_id.in_(ids))):
            if tasks and isinstance(tasks[0], str):
                linked[key] = tasks[0]
    return linked


async def available(now: datetime) -> dict[str, str]:
    """Присутствие подтверждается недавним сообщением самой сессии с маршрутом обратной связи."""
    async with get_session() as s:
        rows = await s.execute(select(Message.from_session, Message.from_agent).where(
            Message.room == office_room(), Message.created_at >= now - timedelta(minutes=15),
            func.lower(Message.from_session).in_(["dot", "pm_astra_cloud"])).order_by(Message.id))
        return {session.casefold(): agent for session, agent in rows}


async def neighbours(rows: list[Row]) -> list[Row]:
    """Только диалоги из текущей пачки, включая ответы владельца и уже разобранные реплики."""
    terms = []
    for r in rows:
        m = r["meta"] or {}
        for key in ("chat_id", "thread_id", "meeting_id", "session_id", "subject"):
            value = m.get(key)
            if not value:
                continue
            field = E.metadata_[key].as_string()
            terms.append(and_(E.source == r["source"], E.account == r["account"], cast(field, String) == str(value)))
            break
    if not terms:
        return []
    start = min(r["at"] for r in rows) - timedelta(days=7)
    stmt = (select(E.id, E.source, E.account, E.occurred_at.label("at"), E.project, E.metadata_.label("meta"),
                   E.triage_metadata.label("triage"), func.substr(E.content_text, 1, 600).label("content"),
                   Item.body.label("receipt"))
            .select_from(E).outerjoin(Item, and_(Item.kind == RECEIPT, Item.id == cast(E.id, String)))
            .where(E.triage_status != HIDDEN_STATUS, E.occurred_at >= start,
                   E.id.not_in([r["id"] for r in rows]), or_(*terms))
            .order_by(E.occurred_at.desc()).limit(1000))
    async with get_session() as s:
        return [dict(r) for r in (await s.execute(stmt)).mappings()]


async def outstanding() -> dict[str, str]:
    async with get_session() as s:
        items = await s.execute(select(Task.task_id, Task.title, Task.project).where(
            Task.room == office_room(), Task.status.in_(("open", "in_progress", "blocked")),
            ~Task.task_id.startswith("vera-inbox-")).order_by(Task.updated_at.desc()).limit(100))
        from dashboard.console.areas import load_rules
        rules = load_rules()
        return {key: redact_view(title or "")[:115] for key, title, project in items
                if not rules.is_work_project(project)}


async def earlier(when: datetime) -> bool:
    async with get_session() as s:
        return (await s.scalar(select(E.id).where(E.occurred_at < when)
                               .order_by(E.occurred_at.desc()).limit(1))) is not None
