"""Допуск к отправке и слова владельца: чья карточка, его «да», одна отправка сообщения за раз."""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.intake_common import CLOSED
from vera_shared.office.outbound_journal import _uncertain
from vera_shared.office.outbound_message import KIND, SendRefused
from vera_shared.office.owner_task import OWNER, owner_words

_YES = frozenset({"да", "ок", "ok", "отправляй", "отправь", "отправляйте", "подтверждаю", "согласен", "можно"})


async def _one_at_a_time(db: AsyncSession, digest: str) -> None:
    """Две карточки не начнут одно сообщение вместе. Берётся после строки карточки, до конца транзакции."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": f"outbound:{digest}"})


async def _agent_may(db: AsyncSession, row: RoomTaskRow, send: dict[str, Any]) -> None:
    """Проверки хватит, только если карточка владельца, получатель не бот и нет неясной попытки."""
    if send.get("owner_only") or await _open_words(db, row) is None:
        raise SendRefused("owner_confirmation_required")
    await _one_at_a_time(db, send["digest"])
    if await _uncertain(db, row.room, row.task_id, send["key"], send["digest"]):
        raise SendRefused("earlier_attempt_unknown_owner_decides")


async def _owner_said_yes(db: AsyncSession, row: RoomTaskRow, send: dict[str, Any]) -> bool:
    """Владелец сам ответил «да» на вопрос с кодом этой подготовки и ни с каким другим.

    В журнале рабочей карточки текста нет, поэтому слова берём из самих записей вопроса и ответа."""
    events = (await db.scalars(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id,
        Event.kind.in_(("question", "answered", KIND))).order_by(Event.id))).all()
    others = {s.get("code") for e in events if (s := (e.data or {}).get("send"))
              and s["key"] != send["key"]} - {None}
    here = (Question.room == row.room, Question.task_id == row.task_id)
    asks = {r.qid: r.question for r in await db.execute(select(Question.qid, Question.question).where(*here))}
    replies = {r.id: r.text for r in await db.execute(
        select(Answer.id, Answer.text).join(Question, Question.qid == Answer.qid).where(*here))}
    asked: set[int] = set()
    said = False
    for event in events:
        data = event.data or {}
        if event.kind == "question":
            question = asks.get(data["qid"], event.text or "")
            if send["code"] in question and not any(code in question for code in others):
                asked.add(data["qid"])
        elif event.kind == "answered" and data.get("qid") in asked:
            answer = replies.get(data.get("answer_id"), event.text or "")
            words = set(re.findall(r"\w+", answer.casefold()))
            said = (event.agent == OWNER and not data.get("via_mcp") and bool(words) and words <= _YES)
    return said


async def _open_words(db: AsyncSession, row: RoomTaskRow) -> str | None:
    return None if row.status in CLOSED else await owner_words(db, row)


async def words_of(room: str, task_id: str) -> str | None:
    """Исходная просьба владельца для проверяющего; None — карточка не его или закрыта."""
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (room, task_id))
        return await _open_words(db, row) if row else None
