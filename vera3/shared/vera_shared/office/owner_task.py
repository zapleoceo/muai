"""Поставил ли карточку сам владелец. Решают только записи сервера, не поля карточки.

Заголовок, refs и note правят агенты, поэтому они не доказательство. Карточка из чужого письма
или чата (`vera-inbox-*`) и карточка, которую завёл агент, поручением владельца не считаются.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.owner_routing import is_owner_message
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room.source_kind import SERVICE
from vera_shared.voice_help.policy import (
    AGENT,
    SOURCE_CONFIRMED,
    help_task_id,
    source_trusted,
    source_uncertain,
)

CONSOLE = "office_dashboard"
CONSOLE_CHANNEL = "console"
OWNER = "owner"
MAX_WORDS = 4000


_owner_acts: ContextVar[bool] = ContextVar("owner_acts", default=False)


@contextmanager
def owner_acts() -> Iterator[None]:
    """Действие из формы пульта. Ставит только её маршрут: агенты отдела зовут те же функции."""
    marker = _owner_acts.set(True)
    try:
        yield
    finally:
        _owner_acts.reset(marker)


def by_owner() -> bool:
    """Форму пульта отправил сам владелец, а не агент через `pult_call`."""
    return _owner_acts.get() and not VIA_MCP.get()


def console_origin() -> dict[str, str]:
    """Источник карточки из пульта; `from_id` ставится только на действие владельца."""
    origin = {"channel": CONSOLE_CHANNEL}
    return {**origin, "from_id": OWNER} if by_owner() else origin


async def owner_words(db: AsyncSession, row: RoomTaskRow) -> str | None:
    """Исходная просьба владельца или None, если карточку поставил не он."""
    if row.created_by == AGENT:
        words = await _voice(db, row)
    elif row.created_by == CONSOLE and (goal := await _prepared_by_pm(db, row)):
        words = goal
    else:
        words = await _accepted(db, row)
    return words[:MAX_WORDS] if words else None


async def _voice(db: AsyncSession, row: RoomTaskRow) -> str | None:
    prefix = help_task_id("")
    if not row.task_id.startswith(prefix):
        return None
    command = await db.get(VoiceCommandRow, row.task_id.removeprefix(prefix))
    if command is None:
        return None
    # Отправка наружу строже карточки: сомнение в тексте и уверенность ниже общего порога
    # тоже требуют ответа владельца.
    sure = (source_trusted(command.confidence, command.source)
            and not source_uncertain(command.confidence, (command.source or {}).get("doubts") or []))
    if not sure and not await _voice_confirmed(db, row):
        return None
    return command.instruction


async def _voice_confirmed(db: AsyncSession, row: RoomTaskRow) -> bool:
    """Владелец ответил «это я»: событие пишет сервер, ref с тем же текстом мог бы вписать агент."""
    event = RoomTaskEventRow
    answers = await db.scalars(select(event.data).where(
        event.room == row.room, event.task_id == row.task_id, event.kind == "answered"))
    if any((data or {}).get("via_mcp") for data in answers):
        return False  # за владельца ответил агент через pult_call
    return await db.scalar(select(event.id).where(
        event.room == row.room, event.task_id == row.task_id, event.agent == AGENT,
        event.source_kind == SERVICE,
        event.data["ref"].as_string() == SOURCE_CONFIRMED).limit(1)) is not None


async def _prepared_by_pm(db: AsyncSession, row: RoomTaskRow) -> str | None:
    item = await db.get(ConsoleStudioItemRow, ("office_pm", row.task_id))
    if item is None or item.body.get("by_owner") is not True:
        return None
    return f"{item.body['title']}\n{item.body['goal']}"


async def _accepted(db: AsyncSession, row: RoomTaskRow) -> str | None:
    source = await db.get(RoomTaskOriginRow, (row.room, row.task_id))
    if source is None or source.creator_principal != row.created_by:
        return None
    principal = OfficePrincipal(source.creator_principal, source.creator_project or "")
    from_console = (principal.name == CONSOLE and source.origin.get("channel") == CONSOLE_CHANNEL
                    and source.origin.get("from_id") == OWNER)
    if not from_console and not is_owner_message(principal, source.origin, source.result_recipient):
        return None
    message = RoomMessageRow
    body = await db.scalar(select(message.body).where(
        message.room == row.room, message.message_id == row.task_id,
        message.from_agent == row.created_by))
    # У адресной карточки вводного сообщения нет. Описание карточки мог поправить агент,
    # поэтому проверяющий видит только исходный заголовок.
    return body or await _first_title(db, row)


async def _first_title(db: AsyncSession, row: RoomTaskRow) -> str:
    event = RoomTaskEventRow
    return await db.scalar(select(event.text).where(
        event.room == row.room, event.task_id == row.task_id, event.kind == "created"
    ).order_by(event.id).limit(1)) or ""
