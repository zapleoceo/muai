"""Одно сообщение для предварительного и проверенного ответа на вопрос владельца."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.owner_task import CONSOLE, _edited
from vera_shared.office.request_terms import from_owner
from vera_shared.redact_view import redact_view
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event

CONFIRM = "Предварительный ответ верен."
REVIEW = (
    "DOT, проверь вопрос по первоисточникам. Сравни с предварительным ответом в истории карточки. "
    "Если он полностью верен, напиши в owner_result «" + CONFIRM + "» "
    "Если его нет или нужна правка, напиши полный ответ в owner_result. "
    "Бот обновит то же сообщение. Отдельно в Telegram не отправляй."
)
_QUESTION = re.compile(
    r"[?？]|^(?:(?:вера|скажи|подскажи|пожалуйста)[, :!—-]+)*"
    r"(?:сколько|когда|где|зачем|почему|откуда|чем|кто|кому|кого|како[йея]|какие|как|"
    r"что|чи|скільки|коли|де|хто|які|what|why|where|how|when|who|which)\b", re.I)
_WORK = re.compile(r"\b(?:it[ -]?step|ит степ|sinos|sinhrm|sintegrum)\b", re.I)


def question(text: str) -> bool:
    text = text.strip()
    return bool(_QUESTION.search(text) and not _WORK.search(text) and not text.startswith("/"))


def target(source: str, meta: dict[str, Any] | None) -> int | None:
    if source != "vera_chat" or not meta or meta.get("private") is not True or not from_owner(source, meta):
        return None
    mid, reply = meta.get("msg_id"), meta.get("verify_reply_id")
    if meta.get("chat_id") != meta.get("sender_id") or type(mid) is not int or type(reply) is not int:
        return None
    return reply if 0 < mid < reply else None


async def note_preview(db: AsyncSession, task_id: str, meta: dict[str, Any]) -> None:
    if text := meta.get("quick_answer"):
        await record_event(db, room="main", task_id=task_id, kind="metadata_updated", agent=CONSOLE,
                           source_kind=SERVICE, text="⚡ Предварительный ответ для сверки (данные):\n" + text,
                           data={"action": "quick_answer"})


async def preview(event_id: int, message_id: int, text: str, edit: Callable[[str], Awaitable[Any]]) -> None:
    # Serialize just the Telegram edit with finalization. Never hold the lock while searching.
    async with get_session() as db:
        event = await db.get(EventRow, event_id, with_for_update=True)
        if event is None or target(event.source, event.metadata_) != message_id:
            return
        meta = event.metadata_ or {}
        if meta.get("answer_final") or meta.get("quick_answer"):
            return
        clean = redact_view(text)
        await edit(clean)
        event.metadata_ = {**meta, "quick_answer": clean}
        task = await db.get(RoomTaskRow, ("main", f"vera-inbox-{event_id}"))
        if task and task.created_by == CONSOLE and task.personal:
            await note_preview(db, task.task_id, event.metadata_)


async def finish(db: AsyncSession, task: RoomTaskRow, result: str) -> tuple[int, int, str] | None:
    """Only the original private event can designate a message. Mutable card refs never do."""
    match = re.fullmatch(r"vera-inbox-([1-9][0-9]{0,17})", task.task_id)
    if not match or task.created_by != CONSOLE or not task.personal:
        return None
    event = await db.get(EventRow, int(match[1]), with_for_update=True)
    if event is None or not (reply := target(event.source, event.metadata_)) or await _edited(db, event.id):
        return None
    meta = event.metadata_ or {}
    if event.source_event_id != f"tg:{meta['chat_id']}:{meta['msg_id']}:user":
        return None
    if result.strip() == CONFIRM:
        result = meta.get("quick_answer") or ""
    event.metadata_ = {**meta, "answer_final": True}
    return reply, meta["msg_id"], result
