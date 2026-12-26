"""Последние изменения личных карточек Офиса на рабочем столе владельца."""
from __future__ import annotations

from contextlib import aclosing
from datetime import UTC, datetime

from pydantic import BaseModel
from vera_shared.db.engine import get_session
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_engine import stand_in
from vera_shared.redact_view import redact_view

from dashboard.console import activity_repo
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
    "watchdog_action": "Вмешался сторож",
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


def activity_preview(value: str | None) -> str | None:
    """The bounded, masked owner-visible preview used by the desktop and work journal."""
    return _preview(_clean(value))


def _label(kind: str, agent: str | None) -> str:
    instead = stand_in(agent) if kind == "answered" else None
    return f"{instead} ответил" if instead else LABELS[kind]


async def activity_view() -> ActivityView:
    rules, room = load_rules(), office_room()
    # Не читаем переписку, учётные записи и payload. Область считаем один раз на карточку
    # и читаем журнал только личных: рабочих событий большинство, раньше каждое из них
    # проходило через соединение с карточкой и проверку области.
    items: list[ActivityItem] = []
    latest = {}
    async with get_session() as db:
        tasks = {task.task_id: task for task in await activity_repo.room_tasks(db, room)
                 if area_of(task, rules) == PERSONAL
                 # Не подменяем идентификатор в ссылке на другую задачу после маскировки.
                 and redact_view(task.task_id) == task.task_id}
        if not tasks:
            return ActivityView(generated_at=datetime.now(UTC), items=[])
        async with aclosing(activity_repo.task_events(db, room, tasks, LABELS)) as events:
            async for ident, at, kind, task_id, agent, session, body in events:
                text = _clean(body)
                if kind == "progress" and not text:
                    continue
                agent, session = _clean(agent), _clean(session)
                signature = (kind, agent, session, text)
                if latest.get(task_id) == signature:
                    continue
                latest[task_id] = signature
                task = tasks[task_id]
                items.append(ActivityItem(
                    id=ident, at=at.replace(tzinfo=UTC), room=room, task_id=task_id,
                    title=_preview(_clean(task.title)) or task_id, kind=kind,
                    label=_label(kind, agent), agent=agent, session=session, text=_preview(text)))
                if len(items) == LIMIT:
                    break
    return ActivityView(generated_at=datetime.now(UTC), items=items)
