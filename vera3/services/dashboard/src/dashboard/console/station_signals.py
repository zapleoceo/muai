"""Последний след участков Офиса, у которых нет своей сессии: сторож, координация и ОТК. Только время, вид и участник."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.redact_view import redact_view

WINDOW = timedelta(days=7)
#: действие сторожа из журнала карточки → слова для владельца
WATCH = {
    "checkpoint": "спросил о ходе работы",
    "escalate": "позвал на помощь координатора",
    "blocked_dispatch": "передал блокировку на разбор",
    "pm_followup": "напомнил координатору",
    "pm_requeue": "вернул карточку в очередь",
    "broker_returned": "вернул карточку в очередь",
}

CHECK = {"qa_passed": "принял работу", "qa_rejected": "вернул на доработку", "qa_running": "начал проверку"}


class StationSignal(BaseModel):
    at: datetime
    what: str
    agent: str | None = None
    session: str | None = None


async def station_signals(db: AsyncSession, room: str, now: datetime) -> dict[str, StationSignal]:
    """now без часового пояса. Участка без следа за неделю в ответе нет."""
    since, found = now - WINDOW, {}
    watch = (await db.execute(
        select(Event.at, Event.data["action"].as_string())
        .where(Event.room == room, Event.kind == "watchdog_action", Event.at.between(since, now))
        .order_by(Event.at.desc(), Event.id.desc()).limit(1))).first()
    if watch:
        found["watch"] = StationSignal(at=watch[0].replace(tzinfo=UTC), what=WATCH.get(watch[1], "проверил карточку"))
    check = (await db.execute(
        select(Event.at, Event.kind).where(Event.room == room, Event.kind.in_(CHECK), Event.at.between(since, now))
        .order_by(Event.at.desc(), Event.id.desc()).limit(1))).first()
    if check:
        found["check"] = StationSignal(at=check[0].replace(tzinfo=UTC), what=CHECK[check[1]])
    # Координирует тот, кто из своей сессии даёт поручения другим агентам. Текст поручения не читается.
    lead = (await db.execute(
        select(Message.created_at, Message.from_agent, Message.from_session)
        .where(Message.room == room, Message.created_at.between(since, now), Message.status == "request",
               Message.from_session.is_not(None), Message.from_session != "",
               Message.to_agent != "", Message.to_agent != Message.from_agent)
        .order_by(Message.created_at.desc(), Message.id.desc()).limit(1))).first()
    if lead and lead[1] == redact_view(lead[1]) and lead[2] == redact_view(lead[2]):
        found["pm"] = StationSignal(at=lead[0].replace(tzinfo=UTC), what="дал поручение", agent=lead[1], session=lead[2])
    return found
