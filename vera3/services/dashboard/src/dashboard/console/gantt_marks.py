"""Отметки событий на Ганте: взял, передал, спросил, отдал на проверку, закончил. Отметка не говорит о длительности."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Integer, case, cast, extract, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.llm.employee_roles import ROLE_BY_TOOL, ROLES
from vera_shared.redact_view import redact_view

from dashboard.console.areas import PERSONAL, area_of

#: одинаковые события чаще 1/96 периода считаются одной отметкой с числом
SLOTS = 96
TAKE, HAND, ASK, CHECK, DONE, NOTE = "take", "hand", "ask", "check", "done", "note"
#: служебные отметки (пульс, сторож, правка полей, предложения диспетчера) и ожидания, видимые полосой, сюда не входят
MARKS = {
    "created": (NOTE, "поставил задачу"), "progress": (NOTE, "написал о ходе работы"), "cancelled": (NOTE, "отменил задачу"),
    "claimed": (TAKE, "взял задачу"), "resumed": (TAKE, "продолжил работу"), "handoff_accept": (HAND, "принял переданную задачу"),
    "lease_expired": (NOTE, "перестал отвечать, аренда закончилась"),
    "question": (ASK, "задал вопрос"), "blocked": (ASK, "попросил помощи"), "answered": (ASK, "ответил на вопрос"),
    "review": (CHECK, "отдал на проверку"), "qa_submitted": (CHECK, "отдал на проверку"), "qa_running": (CHECK, "начал проверку"),
    "qa_passed": (CHECK, "принял работу"), "qa_rejected": (CHECK, "вернул на доработку"),
    "done": (DONE, "закончил задачу"),
}
#: у этих событий смысл лежит в data: поле и значения. Передачей считается только принятая
BY_DATA = {
    "handoff_offer": ("action", {"offer": (NOTE, "предложил передать задачу"), "cancel": (NOTE, "отменил предложение передать"),
                                 "decline": (NOTE, "отказался принять задачу")}),
    "released": ("status", {"open": (NOTE, "вернул задачу в очередь"), "blocked": (ASK, "остановил задачу, нужна помощь")}),
}
UNSAID = {"handoff_offer": (NOTE, "изменил предложение о передаче"), "released": (NOTE, "освободил задачу")}
SHOWN = (*MARKS, *BY_DATA)


class Mark(BaseModel):
    at: datetime
    until: datetime
    kind: str
    label: str
    agent: str = ""
    session: str | None = None
    count: int = 1
    reason: str | None = None


def short_reason(value: str | None) -> str | None:
    return (" ".join(redact_view(value).split())[:200] or None) if value else None


def data_for(*kinds: str) -> Any:
    """SQL-колонка data только там, где без неё смысл события неизвестен."""
    return case((Event.kind.in_((*kinds, *BY_DATA)), Event.data)).label("data")


def _meaning(event: Any) -> tuple[str, str]:
    if event.kind in MARKS:
        return MARKS[event.kind]
    field, meanings = BY_DATA[event.kind]
    return meanings.get((event.data or {}).get(field), UNSAID[event.kind])


def marks_of(events: Iterable[Any], start: datetime, end: datetime, where: str = "") -> list[Mark]:
    """События карточки в окне по порядку. Подряд идущие одинаковые сведены в одну отметку."""
    step, found = (end - start) / SLOTS, []
    for event in sorted((e for e in events if e.kind in SHOWN and start <= e.at <= end), key=lambda e: e.at):
        kind, label = _meaning(event)
        mark = Mark(at=event.at, until=event.at, kind=kind, label=label + where, agent=redact_view(event.agent or ""),
                    session=redact_view(event.session) if event.session else None,
                    reason=short_reason(getattr(event, "reason", None)))
        last = found[-1] if found else None
        if (last and (last.label, last.agent, last.session, last.reason) == (mark.label, mark.agent, mark.session, mark.reason)
                and mark.at - last.at < step):
            last.until, last.count = mark.at, last.count + 1
        else:
            found.append(mark)
    return found


async def loose_marks(db: AsyncSession, room: str, rules: Any, start: datetime, now: datetime) -> list[Mark]:
    """То, что нельзя поставить на строку задачи: события рабочих карточек без названий и запросы сотрудников Веры."""
    tasks = await db.scalars(select(Task).options(load_only(Task.task_id, Task.project, Task.refs, Task.paths))
                             .where(Task.room == room, Task.updated_at >= start))
    hidden = [t.task_id for t in tasks if area_of(t, rules) != PERSONAL or redact_view(t.task_id) != t.task_id]
    found: list[Mark] = []
    if hidden:
        found = marks_of(await db.execute(select(Event.kind, Event.at, Event.agent, Event.session, data_for()).where(
            Event.room == room, Event.task_id.in_(hidden), Event.kind.in_(SHOWN), Event.at.between(start, now))),
            start, now, " (рабочая задача)")
    return sorted([*found, *await _role_marks(db, start, now)], key=lambda mark: mark.at)


async def _role_marks(db: AsyncSession, start: datetime, now: datetime) -> list[Mark]:
    """Квитанций сотни в день, поэтому группирует их база: сотрудник, исход и доля периода."""
    tool = Call.meter["agent"].as_string()
    slot = cast(extract("epoch", Call.created_at) / max(1, int((now - start) / timedelta(seconds=SLOTS))), Integer).label("slot")
    rows = await db.execute(select(tool, Call.success, func.min(Call.created_at), func.max(Call.created_at), func.count())
                            .where(Call.created_at.between(start, now), tool.in_(ROLE_BY_TOOL))
                            .group_by(tool, Call.success, slot))
    return [Mark(at=first, until=last, kind=NOTE if success else ASK, count=count,
                 label=f"{ROLES[ROLE_BY_TOOL[name]][0]}: {'ответ готов' if success else 'ошибка запроса'}")
            for name, success, first, last, count in rows]
