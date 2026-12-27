"""Чтение журнала отправок: последний шаг, прежние попытки по отпечатку, карточка сообщения."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.outbound_message import (
    CHECK_LIFE,
    FAILED,
    KIND,
    SENT,
    STARTED,
    UNKNOWN,
    Card,
)
from vera_shared.timeutil import utc_naive_now


async def _last(db: AsyncSession, room: str, task_id: str, key: str) -> dict[str, Any] | None:
    data = await db.scalar(select(Event.data).where(
        Event.room == room, Event.task_id == task_id, Event.kind == KIND,
        Event.data["send"]["key"].as_string() == key).order_by(Event.id.desc()).limit(1))
    return data["send"] if data else None


async def _by_request(db: AsyncSession, room: str, task_id: str, request_id: str) -> dict[str, Any] | None:
    """Последний шаг заявки с этим request_id в этой карточке."""
    data = await db.scalar(select(Event.data).where(
        Event.room == room, Event.task_id == task_id, Event.kind == KIND,
        Event.data["send"]["request_id"].as_string() == request_id).order_by(Event.id.desc()).limit(1))
    return data["send"] if data else None


async def _uncertain(db: AsyncSession, room: str, task_id: str, key: str,
                     digest: str) -> list[dict[str, Any]]:
    """Другие попытки того же сообщения во всех карточках, чей последний шаг не выяснен."""
    rows = await db.execute(select(Event.room, Event.task_id, Event.data).where(
        Event.kind == KIND, Event.data["send"]["digest"].as_string() == digest).order_by(Event.id))
    latest = {(r.room, r.task_id, r.data["send"]["key"]): r.data["send"] for r in rows}
    latest.pop((room, task_id, key), None)
    return [{"task_id": card, "step": send["step"], "at": send["at"]}
            for (_, card, _), send in latest.items() if send["step"] in (STARTED, UNKNOWN)]


async def _settled(db: AsyncSession, digest: str) -> list[dict[str, Any]]:
    """Неясные попытки, которые автор объявил неотправленными, в этой карточке и в других."""
    rows = await db.execute(select(Event.task_id, Event.data).where(
        Event.kind == KIND, Event.data["send"]["digest"].as_string() == digest,
        Event.data["send"]["step"].as_string() == FAILED).order_by(Event.id))
    return [{"task_id": r.task_id, "step": UNKNOWN, "at": send["unclear_at"], "settled": FAILED}
            for r in rows if (send := r.data["send"]).get("unclear_at")]


async def confirm_code(room: str, task_id: str, key: str) -> str | None:
    """Код в вопросе владельцу. У каждой подготовки свой, поэтому прежнее «да» к ней не подходит."""
    async with get_session() as db:
        last = await _last(db, room, task_id, key)
        return last.get("code") if last else None


async def find(key: str) -> Card | None:
    """Карточка, к которой привязано сообщение, и его последний шаг."""
    async with get_session() as db:
        found = (await db.execute(select(Event.room, Event.task_id, Event.data).where(
            Event.kind == KIND, Event.at >= utc_naive_now() - 2 * CHECK_LIFE,
            Event.data["send"]["key"].as_string() == key).order_by(Event.id.desc()).limit(1))).first()
    return Card(found.room, found.task_id, found.data["send"]) if found else None


async def earlier_uncertain(room: str, task_id: str, key: str, digest: str) -> list[dict[str, Any]]:
    """Показать проверяющему прежние попытки с неизвестным исходом.

    Если автор сам уточнил неясный исход до «не отправлено», повтор разрешён, но попытка остаётся
    видна с `settled`: подтверждает её только слово автора.
    """
    async with get_session() as db:
        return await _uncertain(db, room, task_id, key, digest) + await _settled(db, digest)


async def earlier_sent(digest: str) -> list[dict[str, Any]]:
    """Показать проверяющему, что тот же текст этому получателю уже ушёл."""
    async with get_session() as db:
        rows = await db.execute(select(Event.task_id, Event.data).where(
            Event.kind == KIND, Event.data["send"]["digest"].as_string() == digest,
            Event.data["send"]["step"].as_string() == SENT).order_by(Event.id))
        return [{"task_id": r.task_id, "at": r.data["send"]["at"]} for r in rows]


async def exists(room: str, task_id: str) -> bool:
    async with get_session() as db:
        return await db.get(RoomTaskRow, (room, task_id)) is not None
