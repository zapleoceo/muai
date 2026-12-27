"""Канал и время входящего, из которого выросла карточка. Текст, отправитель и вложения не читаются."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.read_policy import NAMES, channel
from vera_shared.room import privacy

from dashboard.console.task_source import source_events


class TaskOrigin(BaseModel):
    state: Literal["ready", "none", "hidden"]
    channel: str | None = None
    at: datetime | None = None


async def task_origin(request: Request, room: str, task_id: str,
                      area: Annotated[Literal["", "work", "personal"], Query()] = "") -> TaskOrigin:
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(403, "Источник недоступен")
    async with get_session() as db:
        task = await db.get(Task, (room, task_id))
        if not task:
            raise HTTPException(404, "Задача не найдена")
        linked, _ = await source_events(db, task)
    if not linked:
        return TaskOrigin(state="none")
    ids = [int(value) for value in linked]
    if area == "work":
        # Рабочая карточка может по ошибке ссылаться на личное входящее.
        ids = [ident for ident in ids if await privacy.event_open(ident)]
    first = await repo.first_origin(ids)
    if first is None:
        return TaskOrigin(state="hidden")
    source, at = first
    return TaskOrigin(state="ready", channel=NAMES.get(channel(source), source), at=at)
