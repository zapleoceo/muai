"""Последние изменения личных карточек Офиса на рабочем столе владельца."""
from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import and_, case, select
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

from dashboard.console.areas import PERSONAL, area_of, load_rules

LIMIT = 35
LABELS = {
    "created": "Задача создана",
    "claimed": "Задача принята",
    "progress": "Отчёт о работе",
    "paused": "Работа приостановлена",
    "resumed": "Работа возобновлена",
    "review": "На проверке",
    "blocked": "Работа заблокирована",
    "unblocked": "Блокировка снята",
    "question": "Вопрос владельцу",
    "answered": "Владелец ответил",
    "ack_answer": "Ответ принят",
    "question_closed": "Вопрос закрыт",
    "handoff_offer": "Предложена передача",
    "handoff_accept": "Передача принята",
    "released": "Исполнитель освободил задачу",
    "done": "Задача выполнена",
    "cancelled": "Задача отменена",
    "lease_expired": "Истёк срок работы исполнителя",
    "watchdog_action": "Вмешался диспетчер",
    "waiting": "Ожидание",
    "metadata_updated": "Обновлена карточка",
    "recovered": "Задача восстановлена",
    "start_approved": "Запуск одобрен",
    "wait_resolved": "Ожидание завершено",
    "rebind": "Исполнитель изменён",
    "run_unverified": "Запуск не подтверждён",
    "offer_sent": "Задача предложена исполнителю",
    "offer_declined": "Исполнитель отказался",
    "offer_expired": "Срок предложения истёк",
    "offer_withdrawn": "Предложение отозвано",
    "offer_accepted": "Исполнитель принял предложение",
    "ci_failed": "Проверки сборки не прошли",
}


class ActivityItem(BaseModel):
    id: int
    at: datetime
    room: str
    task_id: str
    title: str
    kind: str
    label: str
    agent: str | None
    session: str | None
    text: str | None


class ActivityView(BaseModel):
    generated_at: datetime
    items: list[ActivityItem]


def _clean(value: str | None) -> str | None:
    if not value:
        return None
    return " ".join(redact_view(value).split()) or None


def _preview(value: str | None) -> str | None:
    if value and len(value) > 240:
        return value[:239].rstrip() + "…"
    return value


async def activity_view() -> ActivityView:
    rules = load_rules()
    # Не читаем переписку, учётные записи и payload. События удалённых
    # карточек без пары (room, task_id) не должны вести в чужую карточку.
    query = (
        select(Task, Event.id, Event.at, Event.kind, Event.agent, Event.session,
               case((Event.kind == "progress", Event.text)))
        .join(Event, and_(Event.room == Task.room, Event.task_id == Task.task_id))
        .options(load_only(Task.title, Task.project, Task.refs, Task.paths))
        .where(Event.room == office_room(), Event.kind.in_(tuple(LABELS)))
        .order_by(Event.at.desc(), Event.id.desc())
        .execution_options(yield_per=64)
    )
    items: list[ActivityItem] = []
    latest = {}
    async with get_session() as db:
        rows = await db.stream(query)
        try:
            async for task, ident, at, kind, agent, session, body in rows:
                if area_of(task, rules) != PERSONAL:
                    continue
                text = _clean(body)
                if kind == "progress" and not text:
                    continue
                # Не подменяем идентификатор в ссылке на другую задачу после маскировки.
                if redact_view(task.task_id) != task.task_id:
                    continue
                agent, session = _clean(agent), _clean(session)
                signature = (kind, agent, session, text)
                if latest.get(task.task_id) == signature:
                    continue
                latest[task.task_id] = signature
                items.append(ActivityItem(
                    id=ident, at=at.replace(tzinfo=UTC), room=task.room, task_id=task.task_id,
                    title=_preview(_clean(task.title)) or task.task_id, kind=kind,
                    label=LABELS[kind], agent=agent, session=session, text=_preview(text)))
                if len(items) == LIMIT:
                    break
        finally:
            await rows.close()
    return ActivityView(generated_at=datetime.now(UTC), items=items)
