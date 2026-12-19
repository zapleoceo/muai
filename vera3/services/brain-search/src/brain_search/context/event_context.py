"""POST /context/event: пакет контекста события одним вызовом, без модели.

Части (переписка, автор с недавним общением, карточки) идут параллельно, каждая в
своей сессии и под общим дедлайном (`deadline.Deadline`).
"""
from __future__ import annotations

import asyncio

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.events.neighbours import brief
from vera_shared.graph.repo import author_of, role_to_owner
from vera_shared.links.context_data import owner_entity_id

from brain_search.context import event_repo as repo
from brain_search.context.deadline import Deadline
from brain_search.context.models import (
    Author,
    EventContext,
    EventContextQuery,
    Related,
    ThreadItem,
)

TEXT_CHARS = 600
RELATED_LIMIT = 5
#: с запасом: часть недавнего уже стоит в переписке и из related выпадет
RECENT_FETCH = 15
OWNER_ROLE = "owner"
_owner_id: int | None = None


class EventNotFound(LookupError):
    pass


async def _owner() -> int | None:
    global _owner_id
    if _owner_id is None:
        _owner_id = await owner_entity_id()
    return _owner_id


def _item(row: EventRow) -> ThreadItem:
    b = brief(row, TEXT_CHARS)
    return ThreadItem(event_id=b["event_id"], at=b["occurred_at"], author=b["author"], text=b["text"])


async def _thread(dl: Deadline, hit: EventRow, before: int) -> list[ThreadItem]:
    async with get_session() as s:
        await dl.limit(s)
        rows = await repo.thread_before(s, hit, before)
    return [*map(_item, rows), _item(hit)]


async def _people(dl: Deadline, hit: EventRow) -> tuple[Author | None, list[Related]]:
    owner = await _owner()
    async with get_session() as s:
        await dl.limit(s)
        person = await author_of(s, hit.id)
        if person is None:
            return None, []
        if person.entity_id == owner:
            role = OWNER_ROLE
        else:
            role = await role_to_owner(s, person.entity_id, owner) if owner else None
        recent = await repo.recent_with(s, person.entity_id, hit, RECENT_FETCH)
    author = Author(entity_id=person.entity_id, name=person.name, role=role,
                    last_contact_at=repo.iso(recent[0].occurred_at) if recent else None)
    related = [Related(event_id=r.id, at=r.occurred_at.isoformat(), source=r.source,
                       text=brief(r, TEXT_CHARS)["text"]) for r in recent]
    return author, related


async def _tasks(dl: Deadline, event_id: int) -> list[str]:
    async with get_session() as s:
        await dl.limit(s)
        return await repo.open_tasks(s, event_id)


async def _load(dl: Deadline, event_id: int) -> EventRow | None:
    async with get_session() as s:
        await dl.limit(s)
        return await repo.load_event(s, event_id)


async def event_context(q: EventContextQuery) -> EventContext:
    dl = Deadline(q.budget_ms)
    hit = await dl.run("event", lambda: _load(dl, q.event_id), None)
    if hit is None:
        if dl.degraded:
            return EventContext(event_id=q.event_id, source="", thread=[], author=None,
                                related=[], open_tasks=[], degraded=True)
        raise EventNotFound(q.event_id)
    thread, (author, related), tasks = await asyncio.gather(
        dl.run("thread", lambda: _thread(dl, hit, q.before), [_item(hit)]),
        dl.run("people", lambda: _people(dl, hit), (None, [])),
        dl.run("tasks", lambda: _tasks(dl, hit.id), []))
    shown = {t.event_id for t in thread}
    return EventContext(event_id=hit.id, source=hit.source, thread=thread, author=author,
                        related=[r for r in related if r.event_id not in shown][:RELATED_LIMIT],
                        open_tasks=tasks, degraded=dl.degraded)
